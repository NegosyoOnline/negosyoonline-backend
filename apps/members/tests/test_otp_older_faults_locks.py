"""Older lock faults around the member one-time codes (GATES OTP-OLDER-FAULTS). PostgreSQL only.

Every test drives the real functions on two or more connections and forces one order with a pause after a
chosen statement. It asserts the correct behaviour, so a fault shows as a failure. Every wait is bounded."""
from datetime import timedelta
from unittest import expectedFailure, skipUnless

from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings

from apps.common.errors import ApiError
from apps.members import contact_gate, hooks, otp, retention, services, sessions
from apps.members.models import Member, MemberOtpChallenge
from apps.members.tests.base import BINDING
from apps.members.tests.test_otp_verify_lock import EMAIL, WAIT, Request, describe, waiting_for_lock
from apps.sites.models import Site
from apps.sites.tests.base import make_account, make_site


class Paused(Request):
    """A Request that stops after the first statement `after(sql)` picks, until `resume` is set."""

    def __init__(self, call, after):
        super().__init__(call, pause=True)
        self.after = after

    def _after_member_lock(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not self.paused.is_set() and self.after(sql):
            self.paused.set()
            self.resume.wait(WAIT)
        return result


def locked_code_row(sql):
    return 'FROM "members_memberotpchallenge"' in sql and sql.endswith("FOR UPDATE")


def superseded_rows(sql):
    return sql.startswith('UPDATE "members_memberotpchallenge" SET "superseded_at"')


def read_cooldown(sql):
    return sql.startswith("SELECT") and '"delivery" IN' in sql and "ORDER BY" in sql


def nth_member_lock(n):
    seen = []

    def match(sql):
        if 'FROM "members_member"' in sql and "FOR " in sql and "UPDATE" in sql:
            seen.append(sql)
        return len(seen) == n

    return match


class LockCase(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.site = make_site(make_account())
        self.member = services.create_member(
            self.site, full_name="Maria", mobile="09171234567", email=EMAIL, email_state="pending",
        )
        self.requests = []
        self.addCleanup(self.finish_all)

    def finish_all(self):
        for request in self.requests:
            request.resume.set()
        for request in self.requests:
            if request.ident is not None:
                request.join(30)

    def start(self, request):
        self.requests.append(request)
        request.start()
        return request

    def paused(self, call, after):
        request = self.start(Paused(call, after))
        self.assertTrue(request.paused.wait(WAIT), f"never reached the pause: {request.result!r}")
        return request

    def finish(self, *requests):
        for request in requests:
            request.resume.set()
        for request in requests:
            request.join(30)
            self.assertFalse(request.is_alive(), "a request is still running")

    def open_code(self, **extra):
        return otp.open_challenge(
            Site.objects.get(pk=self.site.pk), purpose="signin", channel="email", target=EMAIL,
            binding_raw=BINDING, member=self.member, **extra,
        )

    def check(self, code):
        return lambda: otp.verify_challenge(
            Site.objects.get(pk=self.site.pk), purpose="signin", binding_raw=BINDING, code=code,
        )

    def age(self, seconds):
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=seconds))


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
class ReusedCodeDuringACheckTests(LockCase):
    """(a1, a2) open_challenge(reuse_code=True) reads the live row before the check commits."""

    def resend_during_check(self, submitted):
        check = self.paused(self.check(submitted), locked_code_row)
        resend = self.start(Request(lambda: self.open_code(reuse_code=True)))
        waited = waiting_for_lock(resend)
        self.finish(check, resend)
        self.assertTrue(waited, f"the resend did not wait for the check: {describe(resend.result)}")
        self.assertIsInstance(resend.result, tuple, describe(resend.result))
        return check.result, resend.result

    def test_a_wrong_guess_made_during_a_resend_stays_counted(self):
        _, code = self.open_code(reuse_code=True)
        self.age(61)
        wrong = "000000" if code != "000000" else "111111"

        checked, (new, new_code) = self.resend_during_check(wrong)

        self.assertIsInstance(checked, ApiError, describe(checked))
        self.assertEqual(checked.code, "wrong_code")
        self.assertEqual(new_code, code, "the resend keeps the code")
        new.refresh_from_db()
        self.assertEqual(new.attempts, 1, "the wrong guess is missing from the new row")

    def test_a_code_used_during_a_resend_never_works_again(self):
        _, code = self.open_code(reuse_code=True)
        self.age(61)

        checked, _ = self.resend_during_check(code)

        self.assertIsInstance(checked, MemberOtpChallenge, describe(checked))
        try:
            again = self.check(code)()
        except ApiError:
            return
        self.fail(f"the used code worked a second time (row {checked.pk}, then row {again.pk})")


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
class BlankMembersLockTests(LockCase):
    """(b) retention.blank_members deletes codes and sessions before it locks the members."""

    def blank(self, lock_site=False):
        def call():
            with transaction.atomic():
                if lock_site:  # as apps.lifecycle.erase._lock does
                    Site.objects.select_for_update().get(pk=self.site.pk)
                return retention.blank_members(Site.objects.filter(pk=self.site.pk), ignore_switch=True)
        return call

    def test_erasing_during_a_check_never_deadlocks(self):
        _, code = self.open_code()
        check = self.paused(self.check(code), nth_member_lock(1))
        blank = self.start(Request(self.blank()))
        waiting_for_lock(blank)
        self.finish(check, blank)

        outcome = f"check={describe(check.result)} blank={describe(blank.result)}"
        self.assertTrue(
            isinstance(check.result, MemberOtpChallenge)
            or (isinstance(check.result, ApiError) and check.result.code == "code_expired"), outcome)
        self.assertIsInstance(blank.result, dict, outcome)

    def resend_then_blank(self, lock_site):
        self.open_code()
        resend = self.paused(lambda: self.open_code(resend_wait=False), superseded_rows)
        blank = self.start(Request(self.blank(lock_site)))
        waited = waiting_for_lock(blank)
        self.finish(resend, blank)

        outcome = f"resend={describe(resend.result)} blank={describe(blank.result)}"
        self.assertTrue(waited, "the erasure did not wait for the resend: " + outcome)
        self.assertIsInstance(resend.result, tuple, outcome)
        self.assertIsInstance(blank.result, dict, outcome)

    def test_erasing_during_a_resend_never_deadlocks(self):
        self.resend_then_blank(lock_site=False)

    def test_a_resend_that_overlaps_an_erasure_leaves_no_code_row(self):
        self.resend_then_blank(lock_site=False)

        self.assertEqual(MemberOtpChallenge.objects.filter(requested_contact=EMAIL).count(), 0,
                         "the row the resend inserted survived the erasure")

    @expectedFailure  # the resend's insert waits on the Site lock of apps/lifecycle/erase.py (reported, not edited here)
    def test_erasing_a_locked_site_during_a_resend_never_deadlocks(self):
        self.resend_then_blank(lock_site=True)


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(MEMBERS_ENABLED=True)
class NewVerifyLockTests(LockCase):
    """(c) contact_gate.new_verify locks the member, then updates the Security check rows.

    The state it needs (a used proof and an open code of the same Security check) takes two resends that both
    passed gate_send's checks before the first code was verified; one of them stays in flight to the end."""

    NEW = {"mobile": "09181234567", "email": "maria.new@buyer.test", "alt_email": "maria.alt@buyer.test"}
    OTHER = {"mobile": "09191234567", "email": "maria.other@buyer.test", "alt_email": "maria.alt2@buyer.test"}

    def setUp(self):
        super().setUp()
        self.sms = []
        hooks.register_sms_transport(
            available=lambda: True,
            deliver_code=lambda ch, code, category: self.sms.append(code) or "queued",
            send_notice=lambda site, mobile, body, key: None)
        self.addCleanup(hooks._sms_transport.clear)
        Member.objects.filter(pk=self.member.pk).update(email_state="verified", mobile_state="verified")
        self.member.refresh_from_db()
        self.session, self.raw = sessions.create_session(self.site, self.member)

    def sent_code(self, channel):
        return self.sms[-1] if channel == "sms" else mail.outbox[-1].body.split("code is ")[1][:6]

    def overlap(self, kind):
        args = (self.site, self.member, self.session, self.raw, kind)
        first = contact_gate.gate_send(*args)
        code = self.sent_code(first["channel"])
        self.age(181)
        resends = [self.paused(lambda: contact_gate.gate_send(*args, resend=True), read_cooldown) for _ in range(2)]
        contact_gate.gate_verify(self.site, self.member, self.raw, kind, code=code)
        self.finish(resends[0])
        self.assertIsInstance(resends[0].result, dict, describe(resends[0].result))
        self.assertEqual(MemberOtpChallenge.objects.filter(used_at__isnull=True, superseded_at__isnull=True).count(), 1)
        sent = contact_gate.new_send(*args, raw_value=self.NEW[kind])
        new_code = self.sent_code(sent["channel"])
        # The 1st member lock is verify_challenge's, the 2nd new_verify's own.
        change = self.paused(lambda: contact_gate.new_verify(*args, code=new_code), nth_member_lock(2))
        resends[1].resume.set()
        waiting_for_lock(resends[1])  # the late resend either finishes or waits for the change
        self.finish(change, resends[1])

        outcome = f"change={describe(change.result)} resend={describe(resends[1].result)}"
        self.assertIsInstance(change.result, dict, outcome)
        self.assertIsInstance(resends[1].result, dict, outcome)

    def two_changes(self, kind):
        """A second new_verify, with its own newer code, while the first holds the member."""
        args = (self.site, self.member, self.session, self.raw, kind)
        first = contact_gate.gate_send(*args)
        contact_gate.gate_verify(self.site, self.member, self.raw, kind, code=self.sent_code(first["channel"]))
        sent = contact_gate.new_send(*args, raw_value=self.NEW[kind])
        first_code = self.sent_code(sent["channel"])
        change = self.paused(lambda: contact_gate.new_verify(*args, code=first_code), nth_member_lock(2))
        self.age(181)
        newer = self.start(Request(lambda: contact_gate.new_send(*args, raw_value=self.OTHER[kind])))
        newer.join(30)
        self.assertIsInstance(newer.result, dict, describe(newer.result))
        second_code = self.sent_code(sent["channel"])
        second = self.start(Request(lambda: contact_gate.new_verify(*args, code=second_code)))
        waited = waiting_for_lock(second)
        self.finish(change, second)

        outcome = f"first={describe(change.result)} second={describe(second.result)}"
        self.assertTrue(waited, "the second change did not wait for the first: " + outcome)
        self.assertIsInstance(change.result, dict, outcome)
        self.assertIsInstance(second.result, ApiError, outcome)
        self.assertEqual(second.result.code, "current_proof_required", outcome)  # the first spent the proof

    def test_two_mobile_changes_take_turns(self):
        self.two_changes("mobile")

    def test_two_email_changes_take_turns(self):
        self.two_changes("email")

    def test_two_alt_email_changes_take_turns(self):
        self.two_changes("alt_email")

    def test_a_change_on_a_revoked_session_still_answers_signed_out(self):
        args = (self.site, self.member, self.session, self.raw, "mobile")
        first = contact_gate.gate_send(*args)
        contact_gate.gate_verify(self.site, self.member, self.raw, "mobile", code=self.sent_code(first["channel"]))
        sent = contact_gate.new_send(*args, raw_value=self.NEW["mobile"])
        sessions.revoke_session(self.session)

        with self.assertRaises(ApiError) as raised:
            contact_gate.new_verify(*args, code=self.sent_code(sent["channel"]))

        self.assertEqual((raised.exception.code, raised.exception.message), ("signed_out", "Please sign in again."))
        self.assertEqual(MemberOtpChallenge.objects.filter(replacement_for="mobile", purpose="current_proof",
                                                           superseded_at__isnull=True).count(), 1)

    def test_a_mobile_change_during_a_late_gate_resend_never_deadlocks(self):
        self.overlap("mobile")

    def test_an_email_change_during_a_late_gate_resend_never_deadlocks(self):
        self.overlap("email")

    def test_an_alt_email_change_during_a_late_gate_resend_never_deadlocks(self):
        self.overlap("alt_email")
