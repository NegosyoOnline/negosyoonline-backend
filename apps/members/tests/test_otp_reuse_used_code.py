"""A new code asked after a code was used (GATES OTP-OLDER-FAULTS a3, a4). No overlapping requests.

a3 (send, resend, verify, ask again) asserts the correct behaviour, so the fault shows as a failure.
a4 (send, verify, ask again) is today's correct behaviour and must keep passing."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.utils import timezone

from apps.common.errors import ApiError
from apps.members import hooks, otp, signin
from apps.members.models import MemberOtpChallenge
from apps.members.tests.base import BINDING, EMAIL, MOBILE, MembersTestCase

ANSWER = {"step": "code", "message": signin.GENERIC, "offer_email": False, "next": "code_sent", "sent_to": ""}


class UsedCodeCase(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.ahead = timedelta(0)
        real_now = timezone.now
        clock = mock.patch("django.utils.timezone.now", lambda: real_now() + self.ahead)
        clock.start()
        self.addCleanup(clock.stop)
        self.sms = []
        hooks.register_sms_transport(
            available=lambda: True,
            deliver_code=lambda ch, code, category: self.sms.append(code) or "queued")
        self.addCleanup(hooks._sms_transport.clear)

    def later(self, seconds=61):
        self.ahead += timedelta(seconds=seconds)

    def newest(self):
        return MemberOtpChallenge.objects.order_by("-pk").first()

    # -- at the otp level -------------------------------------------------------------------------

    def open_code(self, **extra):
        return otp.open_challenge(self.site, purpose="signin", channel="email", target=EMAIL,
                                  binding_raw=BINDING, member=self.member, reuse_code=True, **extra)

    def check(self, code):
        return otp.verify_challenge(self.site, purpose="signin", binding_raw=BINDING, code=code)

    # -- through the sign-in endpoints ------------------------------------------------------------

    def ask(self, path="signin/request/"):
        extra = {"contact": MOBILE} if path == "signin/request/" else {}
        response = self.post(path, **extra)
        self.assertEqual((response.status_code, response.json()), (200, ANSWER), response.content)
        return response

    def enter(self, code):
        return self.post("signin/verify/", code=code)


class SendResendVerifyAskTests(UsedCodeCase):
    """(a3) The row the resend superseded is still unused, so it is picked up again."""

    def test_the_code_layer_never_hands_out_a_used_code(self):
        _, first = self.open_code()
        self.later()
        second, resent = self.open_code()
        self.assertEqual(resent, first)
        with self.assertRaises(ApiError):
            self.check("000000" if first != "000000" else "111111")
        self.assertEqual(self.check(first).pk, second.pk)
        self.later()

        third, code = self.open_code()

        third.refresh_from_db()
        self.assertNotEqual(code, first, f"the used code was handed out again, with {third.attempts} wrong guesses "
                                         "counted where the series had 1")

    def test_the_sign_in_endpoints_never_send_a_used_code_to_the_same_binding(self):
        self.ask()
        self.later()
        self.ask("signin/resend/")
        used = self.sms[-1]
        self.assertEqual(self.sms, [used, used])
        self.assertEqual(self.enter(used).status_code, 200)
        self.later()

        self.ask()

        replay = self.enter(used)
        self.assertNotEqual(
            self.sms[-1], used,
            f"the used code was texted again; entering it answered {replay.status_code} "
            f"{sorted(replay.json())}; the new row expires in "
            f"{int((self.newest().expires_at - timezone.now()).total_seconds())} s")


class OutOfOrderSendTests(UsedCodeCase):
    """open_challenge takes `now` before it takes the contact lock, so the send that writes second can carry the
    earlier time. The later row is still the live one."""

    def send_and_resend_out_of_order(self):
        at = timezone.now()
        _, first = self.open_code(now=at + timedelta(seconds=1))
        second, resent = self.open_code(now=at, resend_wait=False)
        self.assertEqual(resent, first)
        return second, first

    def test_a_used_code_is_never_handed_out_again(self):
        second, code = self.send_and_resend_out_of_order()
        self.assertEqual(self.check(code).pk, second.pk)
        self.later(120)

        _, new_code = self.open_code()

        self.assertNotEqual(new_code, code, "the used code was handed out again")

    def test_the_wrong_guesses_stay_counted(self):
        _, code = self.send_and_resend_out_of_order()
        for _ in range(2):
            with self.assertRaises(ApiError):
                self.check("000000" if code != "000000" else "111111")
        self.later(120)

        third, new_code = self.open_code()

        third.refresh_from_db()
        self.assertEqual(new_code, code, "an unused series keeps its code")
        self.assertEqual(third.attempts, 2, "the wrong guesses are missing from the new row")


class SendVerifyAskTests(UsedCodeCase):
    """(a4) No superseded row is left behind, so a new series starts."""

    def test_the_code_layer_starts_a_new_series(self):
        first_row, first = self.open_code()
        self.assertEqual(self.check(first).pk, first_row.pk)
        self.later()
        asked_at = timezone.now()

        row, code = self.open_code()

        row.refresh_from_db()
        self.assertNotEqual(row.pk, first_row.pk)
        self.assertNotEqual(code, first)
        self.assertEqual((row.attempts, row.used_at, row.superseded_at), (0, None, None))
        self.assertAlmostEqual((row.expires_at - asked_at).total_seconds(), 600, delta=2)

    def test_the_sign_in_endpoints_send_a_new_code_with_the_same_answer(self):
        first_answer = self.ask()
        used = self.sms[-1]
        self.assertEqual(self.enter(used).status_code, 200)
        self.later()

        answer = self.ask()  # ask() pins status 200 and every field: the same as in the a3 sequence

        self.assertEqual(sorted(answer.json()), ["message", "next", "offer_email", "sent_to", "step"])
        self.assertEqual(answer.json(), first_answer.json())
        self.assertNotEqual(self.sms[-1], used)
        self.assertEqual(self.enter(used).status_code, 400)
        self.assertEqual(self.enter(self.sms[-1]).status_code, 200)
