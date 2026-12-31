"""ClickUp z8uq9n2hy9 (CLAIM-UNVERIFIED-EMAIL-STAFF-ONLY): for a number a member holds, an emailed activation code
counts only at that member's current email AND only when that email is verified or store staff typed it in the order
popup. A referring member can set a pending email, so a pending email alone opens nothing. Everything goes through the
real routes. Every name, number and address is made up."""
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.members import claim, hooks, messaging
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge, MemberSession
from apps.members.tests.base import BINDING
from apps.members.tests.test_order_contact_update import OVERSEAS
from apps.members.tests.test_owner_orders import HOST, SECRET
from apps.members.tests.test_popup_email_signin import EMAIL, STAFF_ROUTES, PopupSigninCase
from apps.pack import constants as PC
from apps.pack.tests.owner_base import make_order

MEMBER = "/storefront/v1/member/"
PH = "+639000000177"


@override_settings(DISTRIBUTOR_CLAIM_ENABLED=True)
class UnverifiedEmailCase(PopupSigninCase):
    def setUp(self):
        super().setUp()
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, precheck=None, would_refuse=lambda site: False,
                                     deliver_code=lambda ch, code, category: self.codes.append(code) or "queued")
        self.codes = []

    def member_post(self, path, **fields):
        body = {"host": HOST, "binding": BINDING, "visitor_ip": "203.0.113.50", **fields}
        return self.client.post(MEMBER + path, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def invite(self, email=EMAIL, mobile=OVERSEAS):
        self.row = DistributorInvite.objects.create(site=self.site, username="Dist1", mobile=mobile,
                                                    full_name="Dina Distributor", email=email)

    def holder(self, state, mobile=OVERSEAS, email=EMAIL):
        """The order's member holds the number, with the invite's email in the given state and no staff mark."""
        Member.objects.filter(pk=self.member.pk).update(mobile=mobile, email=email, email_state=state,
                                                        mobile_state="pending")

    def ask(self, mobile=OVERSEAS, username="dist1"):
        self.assertEqual(self.member_post("signin/request/", contact=mobile).status_code, 200)
        mail.outbox.clear()  # the number step's own sign-in code, when it emails one
        return self.member_post("signin/username/", username=username)

    def mailed_code(self):
        return self.code() if mail.outbox else "000000"  # whatever reached that mailbox

    def finish(self, ticket):
        return self.member_post("claim/finish/", ticket=ticket, full_name="Dina D", email=EMAIL, username="Dist1")

    def snapshot(self):
        return (list(Member.objects.values().order_by("pk")),
                list(MemberSession.objects.values().order_by("pk")),
                list(DistributorInvite.objects.values().order_by("pk")))

    def assert_refused_as_expired(self, response):
        self.assertEqual((response.status_code, response.json().get("error", {}).get("code")), (400, "code_expired"),
                         response.content)


class WholePathTests(UnverifiedEmailCase):
    def test_a_referring_member_cannot_open_the_buyers_account(self):
        self.credit(self.buyer)
        self.invite()
        self.assertIsNone(self.member.first_signed_in_at)
        saved = self.sales(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assertEqual(saved.status_code, 200, saved.content)
        before = self.snapshot()

        # The username answer and the empty mailbox are the proof: with no code mailed, verify and finish below run
        # with a dummy code.
        answer = self.ask()
        ticket = self.member_post("claim/verify/", code=self.mailed_code()).json().get("ticket", "")
        done = self.finish(ticket)

        self.assertEqual(MemberSession.objects.filter(member=self.member, revoked_at__isnull=True).count(), 0,
                         done.content)
        self.assertEqual(self.snapshot(), before)  # no member change, no session, invite unclaimed
        self.assertEqual(mail.outbox, [])
        self.assertFalse(MemberOtpChallenge.objects.filter(purpose="claim").exists())
        wrong = self.member_post("signin/username/", username="nobody")
        self.assertEqual((answer.status_code, answer.json()), (wrong.status_code, wrong.json()))
        self.assertEqual(answer.json()["message"], messaging.CLAIM_MISMATCH)

    def test_an_email_that_is_neither_verified_nor_staff_set_is_a_wrong_username(self):
        self.invite()
        for state in ("unverified", "pending"):
            with self.subTest(state=state):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()  # past the wait between sends
                self.holder(state)
                answer = self.ask()
                self.assertEqual((answer.status_code, answer.json()["next"]), (200, "username_mismatch"))
                self.assertEqual(mail.outbox, [])

    def test_a_deactivated_member_at_an_unverified_email_is_a_wrong_username_too(self):
        self.invite()
        self.holder("unverified")
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=timezone.now())
        self.assertEqual(self.ask().json()["next"], "username_mismatch")
        self.assertEqual(mail.outbox, [])

    def test_a_deactivated_member_at_a_staff_typed_pending_email_is_a_wrong_username(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.invite()
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=timezone.now())
        answer = self.ask()
        self.assertEqual((answer.status_code, answer.json()["next"]), (200, "username_mismatch"))
        self.assertEqual(mail.outbox, [])


class StopsQualifyingAfterTheSendTests(UnverifiedEmailCase):
    """The code went out while the email qualified; the same address then stops qualifying."""

    STATES = ("unverified", "pending")  # pending here has no staff mark

    def sent_code(self):
        cache.clear()
        MemberOtpChallenge.objects.all().delete()
        DistributorInvite.objects.filter(site=self.site).delete()
        self.holder("verified")
        self.invite()
        self.assertEqual(self.ask().json()["next"], "code_sent")
        return self.code()

    def test_resend(self):
        for state in self.STATES:
            with self.subTest(state=state):
                self.sent_code()
                self.holder(state)
                self.age()
                mail.outbox.clear()
                response = self.member_post("claim/resend/")
                self.assertEqual((response.status_code, response.json()["message"]), (200, claim.GENERIC),
                                 response.content)
                self.assertEqual(mail.outbox, [])
                latest = MemberOtpChallenge.objects.filter(purpose="claim").latest("pk")
                self.assertTrue(latest.code_hash.startswith("decoy:"))

    def test_verify(self):
        for state in self.STATES:
            with self.subTest(state=state):
                code = self.sent_code()
                self.holder(state)
                before = self.snapshot()
                response = self.member_post("claim/verify/", code=code)
                self.assert_refused_as_expired(response)
                self.assertNotIn("ticket", response.json())
                self.assertEqual(self.snapshot(), before)

    def test_finish(self):
        verified = self.member_post("claim/verify/", code=self.sent_code())
        self.assertEqual(verified.status_code, 200, verified.content)
        self.holder("pending")
        before = self.snapshot()
        self.assert_refused_as_expired(self.finish(verified.json()["ticket"]))
        self.assertEqual(self.snapshot(), before)


class ReferrerChangesAStaffTypedEmailTests(UnverifiedEmailCase):
    """Store staff typed the email (it qualifies); the crediting referrer then changes it through My Sales, which
    leaves the address pending with no staff mark of its own."""

    def setUp(self):
        super().setUp()
        self.credit(self.buyer)
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)

    def test_the_referrers_new_address_is_a_wrong_username(self):
        changed = "moved@buyer.test"
        self.save("sales", new_email=changed)
        self.invite(email=changed)  # the address matches, so only the missing staff mark refuses
        answer = self.ask()
        self.assertEqual((answer.status_code, answer.json()["next"]), (200, "username_mismatch"), answer.content)
        self.assertEqual(mail.outbox, [])

    def test_changing_away_and_back_after_verify_refuses_finish(self):
        self.invite()
        self.assertEqual(self.ask().json()["next"], "code_sent")
        verified = self.member_post("claim/verify/", code=self.code())
        self.assertEqual(verified.status_code, 200, verified.content)
        self.save("sales", new_email="moved@buyer.test")
        self.save("sales", new_email=EMAIL)
        self.member.refresh_from_db()
        self.assertEqual((self.member.email, self.member.email_state), (EMAIL, "pending"))
        before = self.snapshot()
        self.assert_refused_as_expired(self.finish(verified.json()["ticket"]))
        self.assertEqual(self.snapshot(), before)


class StillWorksTests(UnverifiedEmailCase):
    def assert_claims(self, code, member):
        ticket = self.member_post("claim/verify/", code=code)
        self.assertEqual(ticket.status_code, 200, ticket.content)
        done = self.finish(ticket.json()["ticket"])
        self.assertEqual(done.status_code, 200, done.content)
        member.refresh_from_db()
        self.row.refresh_from_db()
        self.assertEqual((member.membership_type, self.row.claimed_member), ("distributor", member))
        self.assertEqual(MemberSession.objects.filter(member=member, revoked_at__isnull=True).count(), 1)

    def test_a_verified_current_email(self):
        self.holder("verified")
        self.invite()
        self.assertEqual(self.ask().json()["next"], "code_sent")
        self.assert_claims(self.code(), self.member)

    def test_an_email_store_staff_typed_in_the_order_popup(self):
        for i, route in enumerate(STAFF_ROUTES):
            with self.subTest(route=route):
                username = f"Dist{i}"
                order, _ = make_order(self.site, status=PC.VERIFIED)
                mobile, email = f"+1415555013{i}", f"r{i}@buyer.test"
                self.save(route, order, new_mobile=mobile, new_email=email)
                DistributorInvite.objects.create(site=self.site, username=username, mobile=mobile,
                                                 full_name="Dina Distributor", email=email)
                self.assertEqual(self.ask(mobile, username).json()["next"], "code_sent")
                ticket = self.member_post("claim/verify/", code=self.code())
                self.assertEqual(ticket.status_code, 200, ticket.content)
                done = self.member_post("claim/finish/", ticket=ticket.json()["ticket"], full_name="Dina D",
                                        email=email, username=username)
                self.assertEqual(done.status_code, 200, done.content)
                self.assertEqual(MemberSession.objects.filter(member=order.member, revoked_at__isnull=True).count(), 1)

    def test_a_ph_number_still_claims_by_text_whatever_the_email_state(self):
        self.holder("unverified", mobile=PH)
        self.invite(mobile=PH)
        self.assertEqual(self.ask(PH).json()["next"], "code_sent")
        self.assert_claims(self.codes[-1], self.member)
