"""ClickUp z8uq9n2hgu: an activation code sent by email stops working once the invite's email is no longer the one it
was emailed to. Everything goes through the real routes: the sign-in number and username steps, the claim routes and
the store owner's row edit. Every name, number and address is made up."""
import re
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from apps.members import hooks, signin
from apps.members.tests import test_owner_routes
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge, MemberSession
from apps.members.tests.base import BINDING
from apps.members.tests.test_owner_contacts import HOST, OwnerContactsCase
from apps.storefront.tests.base import SECRET

OVERSEAS = "+14155550111"
PH = "+639000000111"
OLD = "old.holder@example.test"
NEW = "new.holder@example.test"
THIRD = "third.address@example.test"


@override_settings(DISTRIBUTOR_CLAIM_ENABLED=True)
class ClaimEmailChangeCase(OwnerContactsCase):
    def setUp(self):
        # new_member numbers mobiles from one run-wide counter, and later tests type numbers in its range: count apart.
        counter = mock.patch.object(test_owner_routes, "_n", [0])
        counter.start()
        self.addCleanup(counter.stop)
        super().setUp()
        cache.clear()
        sleeper = mock.patch.object(signin, "_sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.sent = []
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=self._deliver, precheck=None)
        self.addCleanup(hooks._sms_transport.clear)

    def _deliver(self, challenge, code, category):
        self.sent.append((challenge.target, code))
        return "queued"

    def member_post(self, path, **fields):
        body = {"host": HOST, "binding": BINDING, "visitor_ip": "203.0.113.50", **fields}
        return self.client.post("/storefront/v1/member/" + path, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def start_claim(self, mobile=OVERSEAS, email=OLD):
        """An unclaimed invite whose activation code has just been sent."""
        self.invite = DistributorInvite.objects.create(site=self.site, username="Dist1", mobile=mobile,
                                                       full_name="Dina Distributor", email=email)
        first = self.member_post("signin/request/", contact=mobile)
        self.assertEqual(first.json()["next"], "username", first.content)
        second = self.member_post("signin/username/", username="dist1")
        self.assertEqual(second.json()["next"], "code_sent", second.content)

    def mail_code(self, to=OLD):
        self.assertEqual(mail.outbox[-1].to, [to])
        return re.search(r"code is (\d{6})", mail.outbox[-1].body).group(1)

    def correct(self, email):
        """The store owner saves the row's email through the real edit route."""
        response = self.o(f"members/distributors/{self.invite.public_id}/edit/", email=email)
        self.assertEqual(response.status_code, 200, response.content)
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.email, email.lower())

    def verify(self, code):
        return self.member_post("claim/verify/", code=code)

    def ticket(self, code):
        response = self.verify(code)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["ticket"]

    def finish(self, ticket, email):
        return self.member_post("claim/finish/", ticket=ticket, full_name="Dina D", email=email, username="Dist1")

    def prove(self, ticket, email):
        """Prove another address by its own email_verify code."""
        sent = self.member_post("claim/email/send/", ticket=ticket, email=email)
        self.assertEqual(sent.status_code, 200, sent.content)
        done = self.member_post("claim/email/verify/", ticket=ticket, code=self.mail_code(email))
        self.assertEqual(done.status_code, 200, done.content)

    def assert_expired(self, response):
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "code_expired"),
                         response.content)
        self.assertNotIn("ticket", response.json())

    def snapshot(self):
        return Member.objects.count(), MemberSession.objects.count()

    def assert_nothing_claimed(self, before):
        self.assertEqual(self.snapshot(), before)
        self.invite.refresh_from_db()
        self.assertEqual((self.invite.claimed_at, self.invite.claimed_member), (None, None))


class OldAddressTests(ClaimEmailChangeCase):
    def test_email_corrected_before_verify_is_refused(self):
        self.start_claim()
        code = self.mail_code()
        before = self.snapshot()
        self.correct(NEW)
        self.assert_expired(self.verify(code))
        self.assert_nothing_claimed(before)

    def test_email_removed_before_verify_is_refused(self):
        self.start_claim()
        code = self.mail_code()
        self.correct("")
        self.assert_expired(self.verify(code))

    def _corrected_after_verify(self, new_email, typed, prove=False):
        self.start_claim()
        ticket = self.ticket(self.mail_code())
        if prove:
            self.prove(ticket, typed)
        before = self.snapshot()
        self.correct(new_email)
        self.assert_expired(self.finish(ticket, typed))
        self.assert_nothing_claimed(before)

    def test_email_corrected_after_verify_refuses_the_old_address(self):
        self._corrected_after_verify(NEW, OLD)

    def test_email_corrected_after_verify_refuses_the_new_address(self):
        self._corrected_after_verify(NEW, NEW)

    def test_email_corrected_after_verify_refuses_another_proved_address(self):
        self._corrected_after_verify(NEW, THIRD, prove=True)

    def test_email_removed_after_verify_is_refused(self):
        self._corrected_after_verify("", OLD)

    def test_email_removed_after_verify_refuses_another_proved_address(self):
        self._corrected_after_verify("", THIRD, prove=True)


class StillWorksTests(ClaimEmailChangeCase):
    def test_a_resend_after_the_correction_sends_a_different_code_to_the_new_address_and_it_activates(self):
        self.start_claim()
        old_code = self.mail_code()
        self.correct(NEW)
        self.age_codes()
        self.assertEqual(self.member_post("claim/resend/").status_code, 200)
        new_code = self.mail_code(NEW)
        self.assertNotEqual(new_code, old_code)
        self.assertEqual(self.verify(old_code).json()["error"]["code"], "wrong_code")
        done = self.finish(self.ticket(new_code), NEW)
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=OVERSEAS)
        self.assertEqual((member.email, member.email_state), (NEW, "verified"))

    def test_an_unchanged_email_saved_again_in_other_letter_case_still_activates(self):
        self.start_claim()
        code = self.mail_code()
        self.correct(OLD.upper())
        done = self.finish(self.ticket(code), OLD)
        self.assertEqual(done.status_code, 200, done.content)

    def test_a_ph_invite_whose_email_is_edited_still_activates_by_its_text_code(self):
        self.start_claim(mobile=PH)
        self.assertEqual((self.sent[-1][0], mail.outbox), (PH, []))
        self.correct(NEW)
        ticket = self.ticket(self.sent[-1][1])
        self.correct(THIRD)
        done = self.finish(ticket, OLD)
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(MemberOtpChallenge.objects.get(purpose="claim", used_at__isnull=False).channel, "sms")

    def age_codes(self):
        """Past the one-minute wait between sends."""
        from datetime import timedelta

        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=61))
