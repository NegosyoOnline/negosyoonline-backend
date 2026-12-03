"""The store owner link (ClickUp z8uq9mpr5g, S0): the dash link routes, `/me` store_owner, the owner router, and
the direct-prospect attribution of plan section 11."""
import re
from datetime import timedelta
from unittest import mock

from django.apps import apps as django_apps
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.members import owner_link, partnership, referral, retention as member_retention, sessions, signin
from apps.members.models import Member, MemberOtpChallenge
from apps.members.tests.base import HOST, NOT_FOUND, OTHER_HOST, MembersTestCase
from apps.members.tests.test_owner_routes import new_member
from apps.members.tests.test_referral import make_order, make_visit, member_order
from apps.pack.models import PackOrder, PackVisit
from apps.pack import visits
from apps.sites.models import OwnerAttributionBackfill, Site
from apps.sites.tests.api_base import SitesApiTestCase


def link(site, member, at=None):
    Site.objects.filter(pk=site.pk).update(owner_member=member, owner_member_linked_at=at or timezone.now())
    site.refresh_from_db()


@override_settings(MEMBERS_ENABLED=True, SMS_GATEWAY_ENABLED=False)
class DashLinkTests(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        sleeper = mock.patch.object(signin, "_sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.site = Site.objects.get(public_id=self.create_site()["id"])
        self.member = new_member(self.site, name="Ana Owner", email="ana.owner@buyer.test")
        mail.outbox.clear()

    def url(self, tail="", site=None):
        return f"/v1/sites/{(site or self.site).public_id}/owner-link/{tail}"

    def send_code(self, email="ana.owner@buyer.test", **kw):
        return self.post(self.url("send/"), {"email": email}, **kw)

    def code(self):
        return re.search(r"is (\d{6})", mail.outbox[-1].body).group(1)

    def age(self):
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=61))

    def test_send_verify_and_unlink(self):
        self.assertEqual(self.get(self.url()).json(), {"linked": False, "member_email_masked": None, "linked_at": None})
        self.assertEqual(self.send_code().status_code, 200)
        self.assertEqual(mail.outbox[-1].to, ["ana.owner@buyer.test"])
        done = self.post(self.url("verify/"), {"email": "ANA.owner@buyer.test", "code": self.code()})
        self.assertEqual(done.status_code, 200, done.content)
        body = done.json()
        self.assertTrue(body["linked"])
        self.assertNotIn("ana.owner@buyer.test", str(body))
        self.assertIsNotNone(body["linked_at"])
        self.site.refresh_from_db()
        self.assertEqual(self.site.owner_member, self.member)
        self.assertIsNotNone(self.site.owner_member_linked_at)
        self.assertTrue(self.get(self.url()).json()["linked"])
        events = list(AccountAuditEvent.objects.filter(event="owner_link_set"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].detail, {"site": self.site.public_id, "member": self.member.public_id})
        off = self.post(self.url("unlink/"), {})
        self.assertEqual(off.json(), {"linked": False, "member_email_masked": None, "linked_at": None})
        self.site.refresh_from_db()
        self.assertIsNone(self.site.owner_member)
        self.assertIsNone(self.site.owner_member_linked_at)
        self.assertEqual(AccountAuditEvent.objects.filter(event="owner_link_removed").count(), 1)
        self.assertNotIn("buyer.test", str([e.detail for e in AccountAuditEvent.objects.all()]))
        self.assertEqual(self.post(self.url("unlink/"), {}).status_code, 200)  # idempotent

    def test_send_answers_the_same_for_every_email(self):
        self.new_unverified = new_member(self.site, name="Pending Pam", email="pam@buyer.test", email_state="pending")
        ben = Site.objects.get(public_id=self.create_site(client=self.other_client(), subdomain="bens-store")["id"])
        new_member(ben, name="Ben Buyer", email="ben@buyer.test")
        mail.outbox.clear()
        answers = {}
        for email in ("nobody@buyer.test", "pam@buyer.test", "ben@buyer.test"):
            response = self.send_code(email)
            answers[email] = (response.status_code, response.json())
        self.assertEqual(len(mail.outbox), 0)  # unknown, unverified and another site's: decoys, nothing sent
        real = self.send_code()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(map(str, answers.values())) | {str((real.status_code, real.json()))}, {str(answers["nobody@buyer.test"])})

    def test_another_sites_member_cannot_be_linked(self):
        ben = Site.objects.get(public_id=self.create_site(client=self.other_client(), subdomain="bens-store")["id"])
        theirs = new_member(ben, name="Ben Buyer", email="ben@buyer.test")
        mail.outbox.clear()
        self.send_code("ben@buyer.test")
        self.assertEqual(len(mail.outbox), 0)
        # even a code that somehow existed for another site's member would not link: members are looked up per site
        self.error(self.post(self.url("verify/"), {"email": "ben@buyer.test", "code": "123456"}), 400, "wrong_code")
        self.site.refresh_from_db()
        self.assertIsNone(self.site.owner_member)
        self.assertFalse(Site.objects.filter(owner_member=theirs).exists())

    def test_wrong_code_burns_and_a_different_email_does_not_link(self):
        self.send_code()
        for _ in range(4):
            self.error(self.post(self.url("verify/"), {"email": "ana.owner@buyer.test", "code": "000000"}), 400, "wrong_code")
        self.error(self.post(self.url("verify/"), {"email": "ana.owner@buyer.test", "code": "000000"}), 400, "code_burned")
        self.send_code("ana.owner@buyer.test")  # 60 s wait: refused until aged
        self.age()
        self.assertEqual(self.send_code().status_code, 200)
        other = new_member(self.site, name="Other", email="other@buyer.test")
        self.error(self.post(self.url("verify/"), {"email": "other@buyer.test", "code": self.code()}), 400, "wrong_code")
        self.site.refresh_from_db()
        self.assertIsNone(self.site.owner_member)
        self.assertNotEqual(other.pk, self.member.pk)

    def test_the_code_limits(self):
        self.assertEqual(self.send_code().status_code, 200)
        self.error(self.send_code(), 429, "rate_limited")  # the 60 second wait
        for _ in range(2):
            self.age()
            self.assertEqual(self.send_code().status_code, 200)
        self.age()
        self.error(self.send_code(), 429, "rate_limited")  # 3 per 10 minutes
        self.assertEqual(len(mail.outbox), 3)

    def test_the_code_is_single_use_and_not_valid_after_unlinking_member_changes(self):
        self.send_code()
        code = self.code()
        Member.objects.filter(pk=self.member.pk).update(email_state="pending")
        self.error(self.post(self.url("verify/"), {"email": "ana.owner@buyer.test", "code": code}), 400, "code_expired")
        self.site.refresh_from_db()
        self.assertIsNone(self.site.owner_member)

    def test_only_the_signed_in_owner_account_reaches_the_routes(self):
        calls = (("get", self.url(), None), ("post", self.url("send/"), {"email": "a@b.test"}),
                 ("post", self.url("verify/"), {"email": "a@b.test", "code": "1"}), ("post", self.url("unlink/"), {}))
        ben = self.other_client()
        for method, path, data in calls:
            with self.subTest(path=path):
                self.client.cookies.clear()
                self.assertEqual((self.get(path) if method == "get" else self.post(path, data)).status_code, 401)
                self.sign_in()
                self.error(self.get(path, client=ben) if method == "get" else self.post(path, data, client=ben), 404, "not_found")
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.get(self.url()), 404, "not_found")


@override_settings(MEMBERS_ENABLED=True)
class OwnerSurfaceTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.owner = self.new_member(email="owner@buyer.test", mobile="09170000001", name="Olive Owner")
        self.buyer = self.new_member(email="buyer@buyer.test", mobile="09170000002", name="Bea Buyer")
        link(self.site, self.owner)
        self.owner_token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    def test_me_store_owner_is_true_only_for_the_owner(self):
        for token, expected in ((self.owner_token, True), (self.buyer_token, False)):
            body = self.post("me/", token=token).json()
            self.assertIs(body["member"]["capabilities"]["store_owner"], expected)
        link(self.site, None)
        self.assertIs(self.post("me/", token=self.owner_token).json()["member"]["capabilities"]["store_owner"], False)

    def test_me_on_another_site_never_says_owner(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        token = sessions.create_session(self.other_site, ben)[1]
        self.assertIs(self.post("me/", host=OTHER_HOST, token=token).json()["member"]["capabilities"]["store_owner"], False)

    def test_ping_ok_for_the_owner_only(self):
        response = self.post("owner/ping/", token=self.owner_token)
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True}))
        self.assertEqual(self.post("owner/ping/", token=self.buyer_token).json(), NOT_FOUND)
        self.assertEqual(self.post("owner/ping/", token=self.buyer_token).status_code, 404)

    def test_ping_is_404_for_a_missing_session_another_site_and_an_unknown_host(self):
        for kwargs in ({"token": ""}, {"token": "nope"}, {"token": self.owner_token, "host": OTHER_HOST},
                       {"token": self.owner_token, "host": "nowhere.example.test"}):
            with self.subTest(kwargs=kwargs):
                response = self.post("owner/ping/", **kwargs)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND["error"] and NOT_FOUND))

    def test_the_owner_of_another_site_is_not_this_sites_owner(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        link(self.other_site, ben)
        token = sessions.create_session(self.other_site, ben)[1]
        self.assertEqual(self.post("owner/ping/", host=OTHER_HOST, token=token).status_code, 200)
        self.assertEqual(self.post("owner/ping/", token=token).status_code, 404)
        self.assertEqual(self.post("owner/ping/", token=self.owner_token, host=OTHER_HOST).status_code, 404)

    def test_the_actor_helper(self):
        account, label = owner_link.owner_actor(self.site)
        self.assertEqual(account, self.site.account)
        self.assertTrue(label.endswith("(Santé Dashboard)"))


def prospects(member):
    return partnership.prospects(Member.objects.get(pk=member.pk))


def team(member):
    return partnership.team(Member.objects.get(pk=member.pk))


class AttributionTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.new_member(email="owner@buyer.test", mobile="09170000001", name="Olive Owner")
        self.buyer = self.new_member(email="buyer@buyer.test", mobile="09170000002", name="Bea Buyer")
        self.linked_at = timezone.now() - timedelta(days=1)
        link(self.site, self.owner, self.linked_at)
        self.n = 100

    def order(self, member=None, site=None, **fields):
        self.n += 1
        order = make_order(site or self.site, self.n, **fields) if member is None else member_order(member, self.n, **fields)
        return PackOrder.objects.get(pk=order.pk)  # fresh, as a request loads it (a member holds a stale Site)

    def test_a_direct_order_goes_to_the_owner_and_so_does_the_new_member(self):
        order = self.order(self.buyer)
        self.assertEqual(referral.attach_referrer(order), self.owner)
        order.refresh_from_db()
        self.buyer.refresh_from_db()
        self.assertEqual((order.referred_by, self.buyer.referred_by), (self.owner, self.owner))

    def test_no_link_stays_null(self):
        link(self.site, None)
        order = self.order(self.buyer)
        self.assertIsNone(referral.attach_referrer(order))
        order.refresh_from_db()
        self.buyer.refresh_from_db()
        self.assertEqual((order.referred_by, self.buyer.referred_by), (None, None))

    def test_a_referred_order_keeps_its_referrer(self):
        sponsor = self.new_member(email="s@buyer.test", mobile="09170000003", name="Sam Sponsor")
        order = self.order(self.buyer)
        make_visit(self.site, "a", referrer=sponsor, order=order)
        self.assertEqual(referral.attach_referrer(order), sponsor)
        order.refresh_from_db()
        self.buyer.refresh_from_db()
        self.assertEqual((order.referred_by, self.buyer.referred_by), (sponsor, sponsor))

    def test_an_existing_member_referrer_is_never_overwritten(self):
        sponsor = self.new_member(email="s@buyer.test", mobile="09170000003", name="Sam Sponsor")
        Member.objects.filter(pk=self.buyer.pk).update(referred_by=sponsor)
        self.buyer.refresh_from_db()
        order = self.order(self.buyer)
        referral.attach_referrer(order)
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.referred_by, sponsor)

    def test_direct_then_a_ref_visit_ends_as_the_referrer_and_is_not_the_owners_prospect(self):
        sponsor = self.new_member(email="s@buyer.test", mobile="09170000003", name="Sam Sponsor")
        Member.objects.filter(pk=sponsor.pk).update(referral_username="SamS")
        ref = visits.begin(self.site, None, ip="")
        self.assertEqual([p["name"] for p in prospects(self.owner)], ["Visitor"])
        self.assertEqual(visits.begin(self.site, ref, ip="", referrer="SamS"), ref)
        self.assertEqual(PackVisit.objects.get(visitor_ref=ref).referrer, sponsor)
        self.assertEqual(prospects(self.owner), [])
        self.assertEqual(len(prospects(sponsor)), 1)

    def test_the_owner_buying_on_their_own_store_is_not_attributed(self):
        order = self.order(self.owner)
        self.assertIsNone(referral.attach_referrer(order))
        order.refresh_from_db()
        self.assertIsNone(order.referred_by)
        same_mobile = self.order(None, buyer_mobile=self.owner.mobile)
        self.assertIsNone(referral.attach_referrer(same_mobile))

    def test_an_erased_owner_or_an_owner_of_another_site_gives_none(self):
        other = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        Site.objects.filter(pk=self.site.pk).update(owner_member=other)  # bypassing the link service
        self.site.refresh_from_db()
        self.assertIsNone(referral.attach_referrer(self.order(self.buyer)))
        link(self.site, self.owner, self.linked_at)
        member_retention.blank_members([self.site], only_member=self.owner, ignore_switch=True)
        self.site.refresh_from_db()
        second = self.new_member(email="s2@buyer.test", mobile="09170000005", name="Sue Second")
        self.assertIsNone(referral.attach_referrer(self.order(second)))
        self.assertEqual(prospects(Member.objects.get(pk=self.owner.pk)), [])

    def test_a_pre_link_order_is_not_rewritten_and_a_pre_link_visit_is_hidden(self):
        link(self.site, None)
        old_order = self.order(self.buyer)
        old_visit = make_visit(self.site, "o", landed_at=timezone.now() - timedelta(days=3))
        link(self.site, self.owner, timezone.now() - timedelta(hours=1))
        make_visit(self.site, "n", landed_at=timezone.now())
        old_order.refresh_from_db()
        self.assertIsNone(old_order.referred_by)
        self.assertEqual(len(prospects(self.owner)), 1)
        self.assertEqual(PackVisit.objects.get(pk=old_visit.pk).referrer_id, None)

    def test_after_an_unlink_old_rows_keep_the_owner_and_new_direct_orders_stay_null(self):
        first = self.order(self.buyer)
        referral.attach_referrer(first)
        owner_link.unlink(self.site, self.site.account)
        self.site.refresh_from_db()
        later_buyer = self.new_member(email="l@buyer.test", mobile="09170000004", name="Lia Later")
        second = self.order(later_buyer)
        self.assertIsNone(referral.attach_referrer(second))
        first.refresh_from_db()
        second.refresh_from_db()
        self.buyer.refresh_from_db()
        self.assertEqual((first.referred_by, self.buyer.referred_by, second.referred_by), (self.owner, self.owner, None))

    def test_my_team_includes_a_direct_attributed_member_who_paid(self):
        order = self.order(self.buyer, paid_at=timezone.now())
        referral.attach_referrer(order)
        self.assertEqual([m["name"] for m in team(self.owner)], ["Bea B."])

    def test_the_owners_own_visits_are_not_prospects(self):
        make_visit(self.site, "m", contact_mobile=self.owner.mobile)
        make_visit(self.site, "p", contact_mobile="09179999999", contact_name="Pia Prospect")
        self.assertEqual([p["name"] for p in prospects(self.owner)], ["Pia P."])

    def test_two_sites_two_owners_stay_apart(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        buyer_b = self.new_member(self.other_site, email="bb@buyer.test", mobile="09175550121", name="Bo Buyer")
        make_visit(self.other_site, "b", contact_name="Bela B")
        make_visit(self.site, "a", contact_name="Ana A")
        self.assertEqual(prospects(ben), [])  # site B has no link
        order_b = self.order(buyer_b)
        self.assertIsNone(referral.attach_referrer(order_b))
        link(self.other_site, ben, self.linked_at)
        buyer_c = self.new_member(self.other_site, email="bc@buyer.test", mobile="09175550122", name="Cy Buyer")
        self.assertEqual(referral.attach_referrer(self.order(buyer_c)), ben)
        self.assertEqual([p["name"] for p in prospects(ben)], ["Bela B."])
        self.assertEqual([p["name"] for p in prospects(self.owner)], ["Ana A."])

    def test_attribution_creates_or_changes_no_billing_or_credit_rows(self):
        labels = ("billing", "ledger")
        models = [m for label in labels for m in django_apps.get_app_config(label).get_models()]

        def snapshot():
            return {m: list(m.objects.order_by("pk").values()) for m in models}

        before = snapshot()
        order = self.order(self.buyer, paid_at=timezone.now())
        referral.attach_referrer(order)
        partnership.overview(self.owner)
        self.assertEqual(snapshot(), before)


class BackfillLogModelTests(MembersTestCase):
    def test_the_log_row_saves_and_only_the_three_kinds_are_valid(self):
        for kind in ("visit", "order", "member"):
            row = OwnerAttributionBackfill(site=self.site, kind=kind, object_id=7, run_id="run-1")
            row.full_clean()
            row.save()
        self.assertEqual(OwnerAttributionBackfill.objects.filter(site=self.site, run_id="run-1").count(), 3)
        with self.assertRaises(ValidationError):
            OwnerAttributionBackfill(site=self.site, kind="contact", object_id=1, run_id="run-1").full_clean()
