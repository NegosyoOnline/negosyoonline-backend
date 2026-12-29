"""The row locks of otp.verify_challenge. PostgreSQL only (CI's "PostgreSQL and Redis" job).

Each test stops a check right after it locked the Member, starts a second request on another
connection, and lets the first go on once the second has finished or is waiting for a lock. Every
wait has a time limit, so a failure cannot hang the suite."""
import threading
import time
from unittest import skipUnless

from django.db import connection
from django.test import TransactionTestCase

from apps.common.errors import ApiError
from apps.members import otp, services
from apps.members.models import MemberOtpChallenge
from apps.members.tests.base import BINDING
from apps.sites.models import Site
from apps.sites.tests.base import make_account, make_site

EMAIL = "maria@buyer.test"
WAIT = 10  # seconds


class Request(threading.Thread):
    """One call on its own thread and connection. `result` is what it returned or raised.
    With `pause`, it stops after it locked the Member until `resume` is set."""

    def __init__(self, call, pause=False):
        super().__init__(daemon=True)
        self.call, self.pause = call, pause
        self.result = self.pid = None
        self.started, self.paused, self.resume = threading.Event(), threading.Event(), threading.Event()

    def run(self):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', '10s', false), "
                               "set_config('statement_timeout', '20s', false), pg_backend_pid()")
                self.pid = cursor.fetchone()[2]
            self.started.set()
            with connection.execute_wrapper(self._after_member_lock):
                self.result = self.call()
        except Exception as exc:  # the test inspects what the call raised
            self.result = exc
        finally:
            connection.close()

    def _after_member_lock(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (self.pause and not self.paused.is_set()
                and 'FROM "members_member"' in sql and "FOR " in sql and "UPDATE" in sql):
            self.paused.set()
            self.resume.wait(WAIT)
        return result


def waiting_for_lock(request):
    """True once the request's connection waits for a lock, False if it finished without waiting."""
    deadline = time.monotonic() + WAIT
    if not request.started.wait(WAIT):
        raise AssertionError(f"the second request never started: {request.result!r}")
    while time.monotonic() < deadline:
        if not request.is_alive():
            return False
        with connection.cursor() as cursor:
            cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [request.pid])
            row = cursor.fetchone()
        if row and row[0] == "Lock":
            return True
        time.sleep(0.02)
    raise AssertionError("the second request neither finished nor waited for a lock")


def describe(result):
    if isinstance(result, ApiError):  # open_challenge answers a database error as a 429
        cause = f" <- {result.__context__!r}" if result.__context__ else ""
        return f"ApiError({result.code}){cause}"
    return repr(result)


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
class VerifyChallengeLockTests(TransactionTestCase):
    def setUp(self):
        self.site = make_site(make_account())
        self.member = services.create_member(
            self.site, full_name="Maria", mobile="09171234567", email=EMAIL, email_state="pending",
        )

    def open_code(self, **extra):
        return otp.open_challenge(
            Site.objects.get(pk=self.site.pk), purpose="signin", channel="email", target=EMAIL,
            binding_raw=BINDING, member=self.member, **extra,
        )

    def check(self, code):
        return lambda: otp.verify_challenge(
            Site.objects.get(pk=self.site.pk), purpose="signin", binding_raw=BINDING, code=code,
        )

    def run_overlapping(self, first_call, second_call, hold=0):
        """(first, second, whether the second waited for a lock while the first held the Member)."""
        first, second = Request(first_call, pause=True), Request(second_call)
        first.start()
        try:
            self.assertTrue(first.paused.wait(WAIT), f"the check never locked the Member: {first.result!r}")
            second.start()
            waited = waiting_for_lock(second)
            if waited:
                time.sleep(hold)
        finally:
            first.resume.set()
            for request in (first, second):
                if request.ident is not None:
                    request.join(30)
        self.assertFalse(first.is_alive() or second.is_alive(), "a request is still running")
        return first, second, waited

    def test_a_resend_during_a_check_never_deadlocks(self):
        failures = []
        for round_no in range(20):
            MemberOtpChallenge.objects.all().delete()  # a fresh send limit for each round
            _, code = self.open_code()
            # PostgreSQL ends the transaction that looks for a deadlock first. Held for longer than
            # deadlock_timeout (1s) after the resend began to wait, that is the check, else the resend.
            check, resend, _ = self.run_overlapping(
                self.check(code), lambda: self.open_code(resend_wait=False), hold=1.5 if round_no % 2 else 0,
            )
            checked = (isinstance(check.result, MemberOtpChallenge)
                       or (isinstance(check.result, ApiError) and check.result.code == "code_expired"))
            if not checked or not isinstance(resend.result, tuple):
                failures.append(f"round {round_no}: check={describe(check.result)} resend={describe(resend.result)}")
            if len(failures) >= 2:  # one of each victim is evidence enough
                break
        self.assertEqual(failures, [], "\n" + "\n".join(failures))

    def test_two_right_codes_at_once_let_exactly_one_in(self):
        _, code = self.open_code()

        first, second, waited = self.run_overlapping(self.check(code), self.check(code))

        self.assertTrue(waited, "the second check did not wait for the first")
        self.assertIsInstance(first.result, MemberOtpChallenge, describe(first.result))
        self.assertIsInstance(second.result, ApiError, describe(second.result))
        self.assertEqual(second.result.code, "code_expired")
        self.assertEqual(MemberOtpChallenge.objects.get().attempts, 1)

    def test_two_wrong_codes_at_once_are_both_counted(self):
        _, code = self.open_code()
        wrong = "000000" if code != "000000" else "111111"

        first, second, waited = self.run_overlapping(self.check(wrong), self.check(wrong))

        self.assertTrue(waited, "the second check did not wait for the first")
        for request in (first, second):
            self.assertIsInstance(request.result, ApiError, describe(request.result))
            self.assertEqual(request.result.code, "wrong_code")
        self.assertEqual(MemberOtpChallenge.objects.get().attempts, 2)
