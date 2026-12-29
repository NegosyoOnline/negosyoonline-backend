"""The contact rule compares only sites of the same template (BROADSWORD-SHARED-CHANGES-OK,
2026-12-29): one person may be a member of a Santé store and of a fraternity, never of two Santé
stores or two fraternities."""
from types import SimpleNamespace
from unittest import mock

from django.core import mail
from django.test import override_settings
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.common.errors import ApiError
from apps.fraternity import claims, provision
from apps.fraternity.models import PROVED_EMAIL, FraternityClaim
from apps.fraternity.tests.base import HOST as CLAN_HOST
from apps.fraternity.tests.base import OTHER_HOST as RIVAL_HOST
from apps.fraternity.tests.base import make_fraternity
from apps.fraternity.tests.helpers import RouteTestCase
from apps.members import contact_gate, recovery, services, sessions, signin
from apps.members.models import MemberSession
from apps.pack import checkout
from apps.pack import constants as C
from apps.pack.tests.base import EMAIL, MOBILE
from apps.pack.tests.xendit_base import XenditPackCase

E164 = "+639171234567"


def approve_claim(clan, *, email, mobile):
    """An admin of this fraternity approves a claim that proved its email."""
    admin = provision.add_profile(
        clan, first_name="Sample", last_name="Admin", batch=1, role="admin",
        email=f"admin@{clan.pk}.example.test", mobile="09170000001" if clan.display_name != "Rival Clan" else "09170000002")
    claim = FraternityClaim.objects.create(
        site=clan, first_name="Sample", last_name="Claimant", batch=7, email=email,
        mobile=mobile, proved_channel=PROVED_EMAIL, proved_at=timezone.now())
    claims.approve(SimpleNamespace(site=clan, profile=admin), claim.public_id)
    return clan.members.get(email=email)


@override_settings(FRATERNITY_ENABLED=True)
class CheckoutBesideAFraternityTests(XenditPackCase):
    def setUp(self):
        super().setUp()
        self.clan = make_fraternity("frat@example.test", "broadsword", "Broadsword Clan")

    def assert_paid_with_a_member(self, order):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.webhook(order).status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertIsNotNone(order.member_id)
        self.assertEqual(order.member.site_id, self.site.pk)

    def test_a_claim_approved_between_checkout_and_payment_leaves_the_paid_order_alone(self):
        _, _, order = self.placed_xendit()
        theirs = approve_claim(self.clan, email=EMAIL, mobile=MOBILE)
        self.assert_paid_with_a_member(order)
        self.assertNotEqual(order.member_id, theirs.pk)

    def test_the_holder_of_a_mobile_a_claimant_only_typed_can_check_out(self):
        approve_claim(self.clan, email="claimant@example.test", mobile=MOBILE)
        self.assertEqual(checkout.check_contact(self.site, E164, EMAIL), {})
        _, _, order = self.placed_xendit()
        self.assert_paid_with_a_member(order)


class TwoMembershipsTests(RouteTestCase):
    """One person, a member of a Santé store and then of the fraternity, with the same contacts."""

    SANTE_HOST = "ana-store.negosyotest.com"

    def setUp(self):
        super().setUp()
        self.sante = make_subscription(email="ana@example.test", name="ana-store").site
        self.shopper = services.create_member(
            self.sante, full_name="Same Person", mobile=MOBILE, email=EMAIL, email_state="pending")
        self.brother = approve_claim(self.site, email=EMAIL, mobile=MOBILE)

    def sante_post(self, path, **fields):
        return self.client.post(
            "/storefront/v1/member/" + path,
            {"host": self.SANTE_HOST, "visitor_ip": "203.0.113.50", **fields},
            content_type="application/json", secure=True, HTTP_X_REAL_IP="198.51.100.200",
            HTTP_AUTHORIZATION="Bearer " + self.secret)

    @property
    def secret(self):
        from apps.storefront.tests.base import SECRET

        return SECRET

    def test_both_members_exist_each_only_on_its_own_site(self):
        self.assertNotEqual(self.shopper.pk, self.brother.pk)
        self.assertEqual((self.shopper.mobile, self.shopper.email), (self.brother.mobile, self.brother.email))
        self.assertEqual((self.shopper.site_id, self.brother.site_id), (self.sante.pk, self.site.pk))
        self.assertEqual(self.sante.members.filter(mobile=E164).get(), self.shopper)
        self.assertEqual(self.site.members.filter(mobile=E164).get(), self.brother)

    def test_a_session_of_one_never_opens_the_other(self):
        shop = sessions.create_session(self.sante, self.shopper)[1]
        clan = sessions.create_session(self.site, self.brother)[1]
        self.assertEqual(self.sante_post("me/", token=shop).status_code, 200)
        self.assertEqual(self.post("me/", token=clan).status_code, 200)
        self.assertEqual(self.sante_post("me/", token=clan).status_code, 401)
        self.assertEqual(self.post("me/", token=shop).status_code, 401)

    def test_a_sign_in_code_of_one_never_opens_the_other(self):
        binding = "browser-binding-0123456789abcdef"
        self.sante_post("signin/request/", binding=binding, contact=MOBILE)
        (target, code), = self.texts
        self.assertEqual(target, E164)
        self.assertEqual(self.post("signin/verify/", binding=binding, code=code).status_code, 400)
        self.assertEqual(MemberSession.objects.count(), 0)
        self.assertEqual(self.sante_post("signin/verify/", binding=binding, code=code).status_code, 200)
        self.assertEqual(MemberSession.objects.get().member_id, self.shopper.pk)

        self.age_codes()
        self.ok(self.post("signin/request/", binding=binding, contact=MOBILE))
        code = self.texts[-1][1]
        self.assertEqual(self.sante_post("signin/verify/", binding=binding, code=code).status_code, 400)
        self.ok(self.post("signin/verify/", binding=binding, code=code))
        self.assertEqual(MemberSession.objects.latest("pk").member_id, self.brother.pk)


@override_settings(FRATERNITY_ENABLED=True)
class SameTemplateStillRefusedTests(XenditPackCase):
    def setUp(self):
        super().setUp()
        # self.other_site and self.site are two Santé stores
        self.held = services.create_member(self.other_site, full_name="Held There", mobile=MOBILE, email=EMAIL)
        self.clan = make_fraternity("frat@example.test", "broadsword", "Broadsword Clan")
        self.rival = make_fraternity("rival@example.test", "rival-clan", "Rival Clan")

    def refused(self, call, field):
        with self.assertRaises(ApiError) as caught:
            call()
        self.assertEqual(caught.exception.code, "contact_in_use")
        self.assertIn(field, "".join(caught.exception.fields))
        self.assertNotIn(self.other_site.public_id, caught.exception.message + str(caught.exception.fields))

    def test_another_sante_store_is_refused_at_create_member_and_at_checkout(self):
        for field, mobile, email in (
            ("mobile", MOBILE, "free@buyer.test"), ("email", "09175550001", EMAIL),
        ):
            with self.subTest(field=field):
                self.refused(lambda: services.create_member(self.site, full_name="Two", mobile=mobile, email=email), field)
                response = self.contact(mobile=mobile, email=email)
                self.assertEqual(response.json()["error"]["code"], "contact_in_use", response.content)
        self.assertEqual(set(checkout.check_contact(self.site, E164, EMAIL)), {"mobile", "email"})

    def test_another_sante_store_is_refused_at_contact_change_and_a_fraternity_is_not(self):
        member = services.create_member(self.site, full_name="Mover", mobile="09175550002", email="mover@buyer.test")
        provision.add_profile(self.clan, first_name="Sample", last_name="Brother", batch=2,
                              email="brother@example.test", mobile="09175550003")
        for field, value in (("mobile", E164), ("email", EMAIL)):
            with self.subTest(field=field):
                self.refused(lambda: recovery.update_contact(
                    self.site, member.pk, actor_type="owner", actor_ref=1, actor_label="owner",
                    **{f"new_{field}": value}), field)
                self.refused(lambda: contact_gate._in_use(field, self.site, member, value), "value")
        for field, value in (("mobile", "+639175550003"), ("email", "brother@example.test")):
            contact_gate._in_use(field, self.site, member, value)
        recovery.update_contact(
            self.site, member.pk, new_mobile="09175550003", new_email="brother@example.test",
            actor_type="owner", actor_ref=1, actor_label="owner")

    def test_a_released_contact_still_passes(self):
        services.release_contacts(self.other_site, self.held)
        services.create_member(self.site, full_name="Next", mobile=MOBILE, email=EMAIL)

    def test_another_fraternity_is_refused(self):
        provision.add_profile(self.clan, first_name="Sample", last_name="Brother", batch=2,
                              email="brother@example.test", mobile="09175550003")
        for field, mobile, email in (
            ("mobile", "09175550003", "free@example.test"), ("email", "09175550004", "brother@example.test"),
        ):
            with self.subTest(field=field):
                self.refused(lambda: provision.add_profile(
                    self.rival, first_name="Sample", last_name="Twin", batch=2, email=email, mobile=mobile), field)
