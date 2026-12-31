"""ClickUp z8uq9n2hqu: an activation code sent by email opens an existing member's account only when it went to that
member's own current email. Everything goes through the real routes. Every name, number and address is made up."""
from datetime import timedelta

from django.core import mail
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.members import claim, messaging
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge, MemberSession
from apps.members.tests.test_claim_email_change import NEW, OLD, OVERSEAS, PH, THIRD, ClaimEmailChangeCase


class ExistingMemberCase(ClaimEmailChangeCase):
    def member_on(self, mobile=OVERSEAS, email=NEW, **extra):
        extra.setdefault("site", self.site)
        return Member.objects.create(full_name="Mina Member", mobile=mobile, email=email, mobile_state="pending",
                                     email_state="verified", source="onboarding", **extra)

    def unclaimed_invite(self, mobile=OVERSEAS, email=OLD, **extra):
        self.invite = DistributorInvite.objects.create(site=self.site, username="Dist1", mobile=mobile,
                                                       full_name="Dina Distributor", email=email, **extra)

    def ask(self, username="dist1", mobile=OVERSEAS):
        """The sign-in number step, then the username step posted directly, whatever the number step answered."""
        self.assertEqual(self.member_post("signin/request/", contact=mobile).status_code, 200)
        return self.member_post("signin/username/", username=username)


class UsernameStepTests(ExistingMemberCase):
    def test_the_old_address_cannot_open_the_members_account(self):
        member = self.member_on()
        self.unclaimed_invite()
        answer = self.ask()
        code = self.mail_code() if any(m.to == [OLD] for m in mail.outbox) else "000000"  # whatever reached that mailbox
        ticket = self.verify(code).json().get("ticket", "")
        done = self.finish(ticket, OLD)
        self.assertEqual(MemberSession.objects.filter(member=member).count(), 0, done.content)
        wrong = self.member_post("signin/username/", username="nobody")
        self.assertEqual((answer.status_code, answer.json()), (wrong.status_code, wrong.json()))
        self.assertEqual((answer.status_code, answer.json()["next"], answer.json()["message"]),
                         (200, "username_mismatch", messaging.CLAIM_MISMATCH))
        self.assertFalse(any(m.to == [OLD] for m in mail.outbox))
        self.assertFalse(MemberOtpChallenge.objects.filter(purpose="claim").exists())

    def test_the_right_username_is_throttled_exactly_like_a_wrong_one(self):
        self.member_on()
        self.unclaimed_invite()
        self.member_post("signin/request/", contact=OVERSEAS)
        answers = [self.member_post("signin/username/", username="dist1") for _ in range(6)]
        self.assertEqual([a.status_code for a in answers], [200] * 5 + [429])

    def test_inside_the_wait_after_an_earlier_send_it_is_still_a_mismatch(self):
        self.start_claim()  # a code has just gone out, then the number is found on a member
        self.member_on()
        again = self.member_post("signin/username/", username="dist1")
        self.assertEqual((again.status_code, again.json()["next"]), (200, "username_mismatch"), again.content)

    def test_another_sites_member_does_not_block_the_claim(self):
        self.member_on(site=make_subscription(email="ben@example.test", name="bens-store").site)
        self.unclaimed_invite()
        self.assertEqual(self.ask().json()["next"], "code_sent")
        # Through verify only: finish keeps one number to one store of a kind, a separate older rule.
        self.assertEqual(self.verify(self.mail_code()).status_code, 200)

    def test_a_member_with_a_ph_number_and_another_email_still_claims_by_text(self):
        member = self.member_on(mobile=PH)
        self.unclaimed_invite(mobile=PH)
        # The number step texts a member their sign-in code; the username step still works when posted directly.
        self.assertEqual(self.ask(mobile=PH).json()["next"], "code_sent")
        done = self.finish(self.ticket(self.sent[-1][1]), OLD)
        self.assertEqual(done.status_code, 200, done.content)
        member.refresh_from_db()
        self.assertEqual((member.membership_type, member.email), ("distributor", NEW))


class SentBeforeTheMemberCase(ExistingMemberCase):
    """The code goes out first; the member appears, or their email changes, afterwards."""

    def appears(self):
        self.member_on()

    def moves(self):
        Member.objects.filter(site=self.site, mobile=OVERSEAS).update(email=NEW)

    def sent_code(self, change):
        if change == self.moves:  # a member already holds the number, at the invite's address
            self.member_on(email=OLD)
            self.unclaimed_invite()
            self.assertEqual(self.ask().json()["next"], "code_sent")
        else:
            self.start_claim()

    def assert_refused(self, response, before):
        self.assert_expired(response)
        self.assert_nothing_claimed(before)


class ResendTests(SentBeforeTheMemberCase):
    def age_codes(self):
        """Past the one-minute wait between sends."""
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=61))

    def _resend(self, change):
        self.sent_code(change)
        change()
        self.age_codes()
        mails = len(mail.outbox)
        response = self.member_post("claim/resend/")
        self.assertEqual((response.status_code, response.json()["message"]), (200, claim.GENERIC), response.content)
        self.assertEqual(len(mail.outbox), mails)
        self.assertTrue(MemberOtpChallenge.objects.filter(purpose="claim").latest("pk").code_hash.startswith("decoy:"))

    def test_the_member_appeared(self):
        self._resend(self.appears)

    def test_the_members_email_changed(self):
        self._resend(self.moves)


class VerifyTests(SentBeforeTheMemberCase):
    def _verify(self, change):
        self.sent_code(change)
        code = self.mail_code()
        change()
        before = self.snapshot()
        self.assert_refused(self.verify(code), before)

    def test_the_member_appeared(self):
        self._verify(self.appears)

    def test_the_members_email_changed(self):
        self._verify(self.moves)


class FinishTests(SentBeforeTheMemberCase):
    def _finish(self, change, typed, prove=False):
        self.sent_code(change)
        ticket = self.ticket(self.mail_code())
        if prove:
            self.prove(ticket, typed)
        change()
        before = self.snapshot()
        members = list(Member.objects.values().order_by("pk"))
        self.assert_refused(self.finish(ticket, typed), before)
        self.assertEqual(list(Member.objects.values().order_by("pk")), members)

    def test_the_member_appeared(self):
        self._finish(self.appears, OLD)

    def test_the_member_appeared_and_another_address_was_proved(self):
        self._finish(self.appears, THIRD, prove=True)

    def test_the_members_email_changed(self):
        self._finish(self.moves, OLD)

    def test_the_members_email_changed_and_their_new_address_is_typed(self):
        self._finish(self.moves, NEW)


class InactiveTests(ExistingMemberCase):
    def deactivate(self):
        Member.objects.filter(site=self.site, mobile=OVERSEAS).update(deactivated_at=timezone.now())

    def test_a_deactivated_member_at_their_own_address_is_still_told_plainly(self):
        self.member_on(email=OLD)
        self.unclaimed_invite()
        self.assertEqual(self.ask().json()["next"], "code_sent")
        self.deactivate()
        response = self.verify(self.mail_code())
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "member_inactive"))

    def test_deactivated_after_verify_at_their_own_address_is_told_plainly_at_finish(self):
        self.member_on(email=OLD)
        self.unclaimed_invite()
        self.ask()
        ticket = self.ticket(self.mail_code())
        self.deactivate()
        response = self.finish(ticket, OLD)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "member_inactive"))

    def test_a_deactivated_member_at_another_address_is_a_mismatch(self):
        self.member_on(deactivated_at=timezone.now())
        self.unclaimed_invite()
        self.assertEqual(self.ask().json()["next"], "username_mismatch")

    def _inactive_after_send(self):
        self.start_claim()
        code = self.mail_code()
        self.member_on(deactivated_at=timezone.now())
        return code

    def test_the_old_address_learns_nothing_about_a_deactivated_member_at_verify(self):
        code = self._inactive_after_send()
        self.assert_expired(self.verify(code))

    def test_the_old_address_learns_nothing_about_a_deactivated_member_at_finish(self):
        self.start_claim()
        ticket = self.ticket(self.mail_code())
        self.member_on(deactivated_at=timezone.now())
        self.assert_expired(self.finish(ticket, OLD))
