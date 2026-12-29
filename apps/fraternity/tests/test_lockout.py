"""A stranger cannot keep a member out: sign-in counts by email and address, and the codes of a
password reset and of a claim are counted apart from the platform's and from each other."""
import threading
from unittest import mock, skipUnless

from django.core import mail
from django.core.cache import cache
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import claim as claim_module
from apps.fraternity import limits, passwords, provision, reset, signin
from apps.fraternity.models import FraternityPassword
from apps.members import otp
from apps.members import signin as member_signin
from apps.members.models import VERIFIED, Member, MemberOtpChallenge
from apps.notifications.services import EmailNotSent
from apps.sites.models import Site

from .base import BINDING, FAST_HASHER, PASSWORD, make_fraternity
from .helpers import RouteTestCase

WRONG = "Not-The-Passphrase-1111"
STRANGER = "192.0.2.66"
MEMBERS_OWN = "203.0.113.50"
UNKNOWN = "nobody@example.test"
SIX_A = "2001:db8:1:2::1"
SIX_B = "2001:db8:1:2:ffff:ffff:ffff:9"  # the same /64
SIX_C = "2001:db8:1:3::1"  # another one
CLAIM = dict(first_name="Sample", last_name="Claimant", batch=7, mobile="09175550001", note="", password=PASSWORD)


def address(n):
    return f"198.18.0.{n}"


class Case(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.profile = self.give_password(self.person())
        self.email = self.profile.member.email
        self.asked = 0

    def later(self):
        """Past the 60-second resend wait, inside every limit's window."""
        self.age_codes(70)

    def forgot(self, email=None, ip=STRANGER, binding=None):
        self.asked += 1
        return self.post("password/forgot/", binding=binding or f"{BINDING}-{self.asked}",
                         email=email or self.email, visitor_ip=ip)

    def claim(self, email=None, ip=STRANGER, binding=None):
        self.asked += 1
        return self.post("claim/start/", binding=binding or f"{BINDING}-{self.asked}",
                         **{**CLAIM, "email": email or self.email}, visitor_ip=ip)

    def assert_reset_code_mailed(self, **kwargs):
        sent = len(mail.outbox)
        self.ok(self.forgot(**kwargs))
        self.assertEqual(len(mail.outbox), sent + 1)
        self.assertEqual(mail.outbox[-1].subject, "Reset your Broadsword Clan password")

    def security_check(self, token):
        return self.post("me/contact/gate-send/", token=token, kind="mobile")

    def same_answer(self, first, second):
        self.assertEqual(
            (first.status_code, first.content, dict(first.headers)),
            (second.status_code, second.content, dict(second.headers)))


class SigninLockoutTests(Case):
    def wrong(self, ip, email=None):
        return self.sign_in(email or self.email, WRONG, visitor_ip=ip)

    def fill_total(self, email):
        for n in range(5):
            for _ in range(10):
                self.assert_error(self.wrong(address(n), email), 400, "wrong_credentials")

    def test_one_address_cannot_lock_the_member_out(self):
        for _ in range(10):
            self.assert_error(self.wrong(STRANGER), 400, "wrong_credentials")
        for _ in range(60):  # refused tries are not added to the email's total
            self.assert_error(self.wrong(STRANGER), 429, "rate_limited")
        total = f"throttle:{signin.EMAIL_LIMIT[0]}:{limits.contact_key(self.site, self.email)}"
        self.assertEqual(cache.get(total), 10)
        self.ok(self.sign_in(self.email, visitor_ip=MEMBERS_OWN))

    def test_fifty_tries_over_many_addresses_known_or_not(self):
        answers = []
        for email in (self.email, UNKNOWN):
            cache.clear()
            self.fill_total(email)
            refused = self.sign_in(email, visitor_ip=MEMBERS_OWN)  # the right password, a new address
            self.assert_error(refused, 429, "rate_limited")
            answers.append(refused)
        self.same_answer(*answers)

    def test_a_full_address_count_answers_alike_known_or_not(self):
        answers = []
        for email in (self.email, UNKNOWN):
            cache.clear()
            for _ in range(10):
                self.wrong(STRANGER, email)
            answers.append(self.wrong(STRANGER, email))
        self.assertEqual(answers[0].status_code, 429)
        self.same_answer(*answers)

    def test_one_slash_64_is_one_address(self):
        for ip in (SIX_A, SIX_B):
            for _ in range(5):
                self.assert_error(self.wrong(ip), 400, "wrong_credentials")
        self.assert_error(self.wrong(SIX_B), 429, "rate_limited")
        self.assert_error(self.wrong(SIX_C), 400, "wrong_credentials")

    def test_one_slash_64_shares_the_address_only_count(self):
        for n in range(30):
            self.wrong(SIX_A if n % 2 else SIX_B, f"nobody{n}@example.test")
        self.assert_error(self.wrong(SIX_A, "another@example.test"), 429, "rate_limited")
        self.assert_error(self.wrong(SIX_C, "another@example.test"), 400, "wrong_credentials")

    def test_no_address(self):
        self.ok(self.sign_in(self.email, visitor_ip=""))
        cache.clear()
        for _ in range(10):  # one shared bucket
            self.assert_error(self.wrong(""), 400, "wrong_credentials")
        self.assert_error(self.wrong(""), 429, "rate_limited")
        cache.clear()
        self.fill_total(self.email)  # the total holds for a call with no address too
        self.assert_error(self.sign_in(self.email, visitor_ip=""), 429, "rate_limited")


class CodeLockoutTests(Case):
    def test_forgot_calls_from_one_address_leave_the_members_own_working(self):
        for _ in range(3):
            self.ok(self.forgot())
        self.assert_error(self.forgot(), 429, "rate_limited")
        self.assert_reset_code_mailed(ip=MEMBERS_OWN)

    def test_claim_calls_from_one_address_leave_the_members_reset_working(self):
        for _ in range(3):
            self.ok(self.claim())
        self.assert_error(self.claim(), 429, "rate_limited")
        self.assert_reset_code_mailed(ip=MEMBERS_OWN)

    def test_claims_and_resets_leave_the_security_check_free(self):
        for n in range(6):
            self.ok(self.claim(ip=address(n)))
            self.ok(self.forgot(ip=address(n)))
        token = self.token(self.profile)
        sent = len(mail.outbox)
        self.assertEqual(self.ok(self.security_check(token))["channel"], "email")
        self.assertEqual(len(mail.outbox), sent + 1)

    def test_the_security_check_leaves_claims_and_resets_free(self):
        token = self.token(self.profile)
        for _ in range(3):
            self.assertTrue(self.ok(self.security_check(token))["sent"])
            self.age_codes(185)  # past its own 3-minute wait, all three still inside 10 minutes
        self.assert_error(self.security_check(token), 429, "rate_limited")
        self.assert_reset_code_mailed(ip=MEMBERS_OWN)
        known = self.forgot(ip=address(1))
        self.same_answer(known, self.forgot(UNKNOWN, ip=address(2)))
        sent = len(mail.outbox)
        self.ok(self.claim(ip=MEMBERS_OWN))
        self.assertEqual(len(mail.outbox), sent + 1)

    def test_a_reset_and_a_claim_each_have_their_own_total(self):
        for call in (self.forgot, self.claim):
            with self.subTest(call.__name__):
                sent = len(mail.outbox)
                for n in range(6):
                    self.ok(call(ip=address(n)))
                self.assert_error(call(ip=address(7)), 429, "rate_limited")
                self.assertEqual(len(mail.outbox), sent + 6)

    def test_ten_a_day_for_one_contact(self):
        for n in range(10):
            self.ok(self.forgot(ip=address(n)))
            self.age_codes(11 * 60)
        self.assert_error(self.forgot(ip=address(11)), 429, "rate_limited")

    def test_four_a_day_from_one_address(self):
        def ten_minutes_on():
            cache.delete_many([limits.code_key(self.site, reset.PURPOSE, self.email, STRANGER, "10m")])
            self.age_codes(11 * 60)

        for _ in range(3):
            self.ok(self.forgot())
        ten_minutes_on()
        self.ok(self.forgot())
        ten_minutes_on()
        self.assert_error(self.forgot(), 429, "rate_limited")

    def ten_minutes_on(self, ip):
        """Past the 10-minute windows: the address's cached one and the contact's total."""
        cache.delete_many([limits.code_key(self.site, purpose, self.email, ip, "10m")
                           for purpose in (reset.PURPOSE, claim_module.PURPOSE)])
        self.age_codes(11 * 60)

    def assert_the_rest_of_the_day(self, call, ip, used):
        """`used` of the address's 4 codes a day are spent: all the others still come, then it is refused."""
        for n in range(used, 4):
            if n == 3:
                self.ten_minutes_on(ip)  # 3 in 10 minutes
            else:
                self.later()
            sent = len(mail.outbox)
            self.ok(call())
            self.assertEqual(len(mail.outbox), sent + 1)
        self.ten_minutes_on(ip)
        self.assert_error(call(), 429, "rate_limited")

    def forgot_again(self):
        return self.forgot(binding=BINDING)

    def claim_again(self):
        return self.claim(binding=BINDING)

    def resend_claim(self, ip=STRANGER):
        return self.post("claim/resend/", binding=BINDING, visitor_ip=ip)

    def test_calls_refused_by_the_resend_wait_do_not_count(self):
        for name, first, again in (("forgot", self.forgot_again, self.forgot_again),
                                   ("claim start", self.claim_again, self.claim_again),
                                   ("claim resend", self.claim_again, self.resend_claim)):
            with self.subTest(name):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()
                self.ok(first())
                for _ in range(4):
                    self.assert_error(again(), 429, "rate_limited")
                self.assert_the_rest_of_the_day(again, STRANGER, used=1)

    def test_calls_refused_by_the_total_do_not_count(self):
        def forgot():
            return self.forgot(ip=MEMBERS_OWN, binding=BINDING)

        def claim():
            return self.claim(ip=MEMBERS_OWN, binding=BINDING)

        def resend():
            return self.resend_claim(ip=MEMBERS_OWN)

        for name, first, call, stranger in (("forgot", None, forgot, self.forgot),
                                            ("claim start", None, claim, self.claim),
                                            ("claim resend", claim, resend, self.claim)):
            with self.subTest(name):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()
                used = 0
                if first:
                    self.ok(first())
                    used = 1
                for n in range(6 - used):  # other addresses fill the 10-minute total
                    self.ok(stranger(ip=address(n)))
                self.later()
                for _ in range(4):
                    self.assert_error(call(), 429, "rate_limited")
                self.ten_minutes_on(MEMBERS_OWN)
                self.assert_the_rest_of_the_day(call, MEMBERS_OWN, used=used)

    def resend_reset(self, ip=STRANGER):
        return self.post("password/resend/", binding=BINDING, visitor_ip=ip)

    def address_counts(self, purpose, ip):
        return [cache.get(limits.code_key(self.site, purpose, self.email, ip, name))
                for name, _, _ in limits.CODE_WINDOWS]

    def test_calls_refused_by_the_hourly_address_limit_do_not_count(self):
        """A shared connection: others used up its sends for the hour."""
        def forgot():
            return self.forgot(ip=MEMBERS_OWN, binding=BINDING)

        def claim():
            return self.claim(ip=MEMBERS_OWN, binding=BINDING)

        def resend():
            return self.resend_claim(ip=MEMBERS_OWN)

        def password_resend():
            return self.resend_reset(ip=MEMBERS_OWN)

        for name, first, call, purpose in (("forgot", None, forgot, reset.PURPOSE),
                                           ("password resend", forgot, password_resend, reset.PURPOSE),
                                           ("claim start", None, claim, claim_module.PURPOSE),
                                           ("claim resend", claim, resend, claim_module.PURPOSE)):
            with self.subTest(name):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()
                used = 0
                if first:
                    self.ok(first())
                    used = 1
                for n in range(otp.IP_SEND_LIMIT[1] - used):
                    self.ok(self.forgot(f"other{n}@example.test", ip=MEMBERS_OWN))
                before = self.address_counts(purpose, MEMBERS_OWN)
                self.later()
                for _ in range(4):
                    self.assert_error(call(), 429, "rate_limited")
                self.assertEqual(self.address_counts(purpose, MEMBERS_OWN), before)
                cache.delete(f"throttle:{otp.IP_SEND_LIMIT[0]}:{MEMBERS_OWN}")  # the hour has passed
                self.ten_minutes_on(MEMBERS_OWN)
                self.assert_the_rest_of_the_day(call, MEMBERS_OWN, used=used)

    def test_tries_past_the_members_own_limit_leave_the_shared_address_free(self):
        colleague = self.give_password(self.person()).member.email

        def forgot():
            return self.forgot(ip=MEMBERS_OWN, binding=BINDING)

        def claim():
            return self.claim(ip=MEMBERS_OWN, binding=BINDING)

        def resend():
            return self.resend_claim(ip=MEMBERS_OWN)

        def password_resend():
            return self.resend_reset(ip=MEMBERS_OWN)

        hourly = f"throttle:{otp.IP_SEND_LIMIT[0]}:{MEMBERS_OWN}"
        for name, first, call in (("forgot", forgot, forgot), ("password resend", forgot, password_resend),
                                  ("claim start", claim, claim), ("claim resend", claim, resend)):
            with self.subTest(name):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()
                self.ok(first())
                for _ in range(2):  # 3 in 10 minutes: the member's own limit
                    self.later()
                    self.ok(call())
                self.later()  # past the resend wait, so that is not what refuses
                for _ in range(otp.IP_SEND_LIMIT[1]):
                    self.assert_error(call(), 429, "rate_limited")
                self.assertEqual(cache.get(hourly), 3)
                self.assert_reset_code_mailed(email=colleague, ip=MEMBERS_OWN)

    def test_a_refused_forgot_answers_alike_known_or_not(self):
        waiting, full = [], []
        for n, email in enumerate((self.email, UNKNOWN)):
            binding = f"{BINDING}-same-{n}"
            self.ok(self.forgot(email, binding=binding))
            waiting.append(self.forgot(email, binding=binding))
            for other in range(5):
                self.ok(self.forgot(email, ip=address(other)))
            full.append(self.forgot(email, ip=MEMBERS_OWN))
        for answers in (waiting, full):
            self.assertEqual(answers[0].status_code, 429)
            self.same_answer(*answers)

    def test_a_resend_counts_against_the_address(self):
        self.ok(self.forgot(binding=BINDING))
        for _ in range(2):
            self.later()
            self.ok(self.post("password/resend/", binding=BINDING, visitor_ip=STRANGER))
        self.later()
        self.assert_error(self.post("password/resend/", binding=BINDING, visitor_ip=STRANGER), 429, "rate_limited")
        cache.clear()
        MemberOtpChallenge.objects.all().delete()
        self.ok(self.claim(binding=BINDING))
        for _ in range(2):
            self.later()
            self.ok(self.post("claim/resend/", binding=BINDING, visitor_ip=STRANGER))
        self.later()
        self.assert_error(self.post("claim/resend/", binding=BINDING, visitor_ip=STRANGER), 429, "rate_limited")

    def test_a_full_address_count_answers_alike_known_or_not(self):
        for call in (self.forgot, self.claim):
            with self.subTest(call.__name__):
                cache.clear()
                answers = []
                for email in (self.email, UNKNOWN):
                    for _ in range(3):
                        self.ok(call(email))
                    answers.append(call(email))
                self.assertEqual(answers[0].status_code, 429)
                self.same_answer(*answers)

    def test_a_full_total_answers_alike_known_or_not(self):
        for call in (self.forgot, self.claim):
            with self.subTest(call.__name__):
                answers = []
                for email in (self.email, UNKNOWN):
                    for n in range(6):
                        self.ok(call(email, ip=address(n)))
                    answers.append(call(email, ip=address(7)))
                self.assertEqual(answers[0].status_code, 429)
                self.same_answer(*answers)

    def test_one_slash_64_shares_the_count_of_a_contact(self):
        for call in (self.forgot, self.claim):
            with self.subTest(call.__name__):
                self.ok(call(ip=SIX_A))
                self.ok(call(ip=SIX_B))
                self.ok(call(ip=SIX_A))
                self.assert_error(call(ip=SIX_B), 429, "rate_limited")
                self.ok(call(ip=SIX_C))

    def test_no_address_shares_one_bucket_and_the_total_holds(self):
        for call in (self.forgot, self.claim):
            with self.subTest(call.__name__):
                for _ in range(3):
                    self.ok(call(ip=""))
                self.assert_error(call(ip=""), 429, "rate_limited")
                for n in range(3):
                    self.ok(call(ip=address(n)))
                cache.clear()  # the address counts forgotten: the contact's total alone refuses
                self.assert_error(call(ip=""), 429, "rate_limited")

    def test_the_claim_has_its_own_purpose_and_keeps_its_words(self):
        self.ok(self.claim(UNKNOWN, binding=BINDING))
        self.assertEqual(MemberOtpChallenge.objects.get().purpose, "fraternity_claim")
        self.assertEqual(MemberOtpChallenge.objects.get().delivery, "sent")
        (message,) = mail.outbox
        self.assertEqual(message.subject, "Confirm your email for Broadsword Clan")
        self.assertTrue(message.body.startswith(
            f"Your email confirmation code is {self.mailed_code()}. It expires in 10 minutes.\n"
            "If you did not ask for this code, you can ignore this email."), message.body)
        self.ok(self.post("claim/finish/", binding=BINDING, code=self.mailed_code()))

    def test_a_claim_email_that_fails_is_still_said(self):
        with mock.patch.object(claim_module, "send_store_email", side_effect=EmailNotSent):
            self.assert_error(self.claim(), 503, "mail_failed")
        self.assertEqual(MemberOtpChallenge.objects.get().delivery, "failed")


@skipUnless(connection.vendor == "postgresql", "parallel requests need PostgreSQL")
@override_settings(PASSWORD_HASHERS=[FAST_HASHER], MEMBERS_ENABLED=True, FRATERNITY_ENABLED=True,
                   BILLING_ENABLED=True, SITE_PARENT_HOST="negosyotest.com")
class ParallelSigninTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        sleeper = mock.patch.object(member_signin, "_sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.site = make_fraternity("frat@example.test", "broadsword", "Broadsword Clan")
        profile = provision.add_profile(
            self.site, first_name="Sample", last_name="Person", batch=1, email="racer@example.test",
            mobile="09175550123")
        Member.objects.filter(pk=profile.member_id).update(email_state=VERIFIED)
        FraternityPassword.objects.create(
            site=self.site, profile=profile, password=passwords.hashed(PASSWORD), set_at=timezone.now())

    def test_twenty_at_once_from_one_address_reach_ten_password_checks(self):
        site = Site.objects.get(pk=self.site.pk)
        start = threading.Barrier(20)
        checked, codes = [], []
        real = passwords.check

        def check(password, encoded):
            checked.append(1)
            return real(password, encoded)

        def run():
            try:
                start.wait(10)
                signin.sign_in(site, email="racer@example.test", password=WRONG, ip=STRANGER)
            except ApiError as error:
                codes.append(error.code)
            except Exception as error:  # noqa: BLE001 - reported by the test
                codes.append(repr(error))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, daemon=True) for _ in range(20)]
        with mock.patch.object(passwords, "check", check):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(checked), 10)
        self.assertEqual(sorted(codes), ["rate_limited"] * 10 + ["wrong_credentials"] * 10)
