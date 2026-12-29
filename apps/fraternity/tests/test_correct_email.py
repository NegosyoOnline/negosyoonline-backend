"""manage.py fraternity_correct_email: an operator corrects a member's email."""
import logging
import threading
from datetime import timedelta
from io import StringIO
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core import mail
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.common.errors import ApiError
from apps.fraternity import correct_email, gates, provision, reset, signin
from apps.fraternity.models import FraternityAudit, FraternityClaim, FraternityPassword
from apps.members import contact_gate, otp, sessions
from apps.members import signin as member_signin
from apps.members.models import (
    PENDING, VERIFIED, Member, MemberContactAudit, MemberOtpChallenge, MemberSession,
)
from apps.notifications.services import EmailNotSent
from apps.operators.models import OperatorAuditEntry

from .base import BINDING, FAST_HASHER, PASSWORD, make_fraternity
from .helpers import RouteTestCase

NEW = "Another-Passphrase-9082"
OLD_EMAIL = "lost.mailbox@example.test"
NEW_EMAIL = "found.again@example.test"
CHOSEN = "members.own.choice@example.test"
REASON = "Confirmed by an administrator we know"


def make_staff(username="ops1", **extra):
    return get_user_model().objects.create(username=username, **{"is_staff": True, **extra})


def run(site_id, *, current=OLD_EMAIL, new=NEW_EMAIL, repeat=None, actor="ops1", reason=REASON, apply=True):
    out = StringIO()
    args = ["--site", site_id, "--current-email", current, "--new-email", new,
            "--repeat-new-email", new if repeat is None else repeat, "--actor", actor, "--reason", reason]
    call_command("fraternity_correct_email", *args, *(["--apply"] if apply else []), stdout=out, stderr=out)
    return out.getvalue()


def snapshot():
    """Every row the command could touch."""
    return [list(model.objects.order_by("pk").values()) for model in (
        Member, FraternityPassword, MemberSession, MemberOtpChallenge, OperatorAuditEntry, FraternityAudit,
        MemberContactAudit)]


class Case(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.staff = make_staff()
        self.profile = self.give_password(self.person(email=OLD_EMAIL))
        self.member = self.profile.member

    def refused(self, needle, site=None, **kwargs):
        before, sent = snapshot(), len(mail.outbox)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaises(CommandError) as raised:
                run(site or self.site.public_id, apply=apply, **kwargs)
            self.assertIn(needle, str(raised.exception))
        self.assertEqual(snapshot(), before)
        self.assertEqual(len(mail.outbox), sent)

    def waiting_reset_code(self):
        self.ok(self.post("password/forgot/", binding=BINDING, email=OLD_EMAIL))
        return self.mailed_code()

    def start_email_change(self, token, value=CHOSEN):
        """A change of email the member started: the gate by text, then a code to the new address."""
        self.ok(self.post("me/contact/gate-send/", token=token, kind="email"))
        self.ok(self.post("me/contact/gate-verify/", token=token, kind="email", code=self.texts[-1][1]))
        self.ok(self.post("me/contact/new-send/", token=token, kind="email", value=value))
        return self.mailed_code()


class CommandTests(Case):
    def test_the_dry_run_writes_and_sends_nothing(self):
        self.token(self.profile)
        self.waiting_reset_code()
        before, sent = snapshot(), len(mail.outbox)
        out = run(self.site.public_id, apply=False)
        self.assertIn("DRY RUN", out)
        self.assertIn(self.member.public_id, out)
        self.assertEqual(snapshot(), before)
        self.assertEqual(len(mail.outbox), sent)

    def test_apply_ends_every_old_way_in_and_forgot_password_opens_the_new_one(self):
        tokens = [self.token(self.profile), self.token(self.profile)]
        old_code = self.waiting_reset_code()
        self.age_codes()
        del mail.outbox[:]
        run(self.site.public_id, new=f"  {NEW_EMAIL.upper()} ")
        self.member.refresh_from_db()
        self.assertEqual((self.member.email, self.member.email_state, self.member.email_verified_at),
                         (NEW_EMAIL, PENDING, None))
        self.assertFalse(FraternityPassword.objects.filter(profile=self.profile).exists())
        self.assertFalse(MemberSession.objects.filter(member=self.member, revoked_at__isnull=True).exists())
        self.assertFalse(MemberOtpChallenge.objects.filter(
            member=self.member, used_at__isnull=True, superseded_at__isnull=True).exists())
        for token in tokens:
            self.assert_error(self.post("me/", token=token), 401, "signed_out")
        (notice,) = mail.outbox
        self.assertEqual(notice.to, [OLD_EMAIL])
        self.assertIn("The email on your account was changed on ", notice.body)
        self.assertIn("If this was not you, contact your fraternity administrator.", notice.body)
        self.assertNotIn(NEW_EMAIL, notice.body + notice.subject + str(getattr(notice, "alternatives", "")))
        self.assertNotRegex(notice.body.split("\n--\n")[0], r"https?://|\b\d{6}\b")

        for email in (OLD_EMAIL, NEW_EMAIL):
            self.assert_error(self.sign_in(email), 400, "wrong_credentials")
        self.assert_error(self.post("password/reset/", binding=BINDING, code=old_code, password=NEW),
                          400, "code_expired")
        del mail.outbox[:]
        self.ok(self.post("password/forgot/", binding=BINDING, email=OLD_EMAIL))
        self.assertEqual(mail.outbox, [])
        self.age_codes()
        self.ok(self.post("password/forgot/", binding=BINDING, email=NEW_EMAIL))
        self.assertEqual(mail.outbox[-1].to, [NEW_EMAIL])
        self.ok(self.post("password/reset/", binding=BINDING, code=self.mailed_code(), password=NEW))
        answer = self.ok(self.sign_in(NEW_EMAIL, NEW))
        self.assertEqual(answer["me"]["id"], self.profile.public_id)
        self.member.refresh_from_db()
        self.assertEqual(self.member.email_state, VERIFIED)

    def test_the_three_audit_entries(self):
        run(self.site.public_id)
        entry = OperatorAuditEntry.objects.get(action="fraternity_email_corrected")
        self.assertEqual((entry.operator, entry.reason, entry.target_type, entry.target_id, entry.detail),
                         (self.staff, REASON, "site", self.site.public_id, {"member": self.member.public_id}))
        self.assertEqual(entry.personal, {})
        note = FraternityAudit.objects.get(action="member_email_corrected")
        self.assertEqual((note.site_id, note.actor, note.target, note.detail),
                         (self.site.pk, None, self.profile.public_id, {}))
        contact = MemberContactAudit.objects.get(member=self.member)
        self.assertEqual((contact.field, contact.actor_type, contact.actor_ref, contact.old_masked,
                          contact.new_masked),
                         ("email", "operator", self.staff.pk, "l***@example.test", "f***@example.test"))

    def test_who_may_run_it(self):
        make_staff("plain", is_staff=False)
        make_staff("gone", is_active=False)
        for actor in ("plain", "gone", "nobody"):
            self.refused("--actor", actor=actor)
        self.refused("--reason", reason="   ")

    def test_a_reason_that_holds_an_address_is_refused_without_repeating_it(self):
        for reason in ("asked @ the meeting", f"Lost {OLD_EMAIL}", f"  Now {NEW_EMAIL.upper()}  "):
            self.refused("no email address", reason=reason)
            for apply in (False, True):
                out = StringIO()
                with self.subTest(apply=apply), self.assertRaises(CommandError) as raised:
                    call_command(
                        "fraternity_correct_email", "--site", self.site.public_id,
                        "--current-email", OLD_EMAIL, "--new-email", NEW_EMAIL,
                        "--repeat-new-email", NEW_EMAIL, "--actor", "ops1", "--reason", reason,
                        *(["--apply"] if apply else []), stdout=out, stderr=out)
                said = (out.getvalue() + str(raised.exception)).lower()
                for private in (reason.strip().lower(), OLD_EMAIL, NEW_EMAIL, "@"):
                    self.assertNotIn(private, said)

    def test_a_site_that_is_not_a_live_fraternity_site_and_a_santé_member_are_refused(self):
        sante = make_subscription(email="sante@example.test", name="sante-shop").site
        Member.objects.create(site=sante, full_name="Sample Buyer", email="buyer@example.test",
                              mobile="+639175550001")
        self.refused("fraternity site", site=sante.public_id, current="buyer@example.test")
        self.refused("fraternity site", site="site_nothing")
        self.refused("No member", current="buyer@example.test")
        self.refused("No member", current="nobody@example.test")
        self.refused("No member", site=self.other_site.public_id)
        type(self.site).objects.filter(pk=self.site.pk).update(deleted_at=timezone.now())
        self.refused("fraternity site")

    def test_the_new_email_must_be_typed_twice_valid_and_different(self):
        self.refused("differ", repeat="found.agian@example.test")
        self.refused("valid", new="not-an-email")
        self.refused("already", new=f" {OLD_EMAIL.upper()}")

    def test_an_email_held_by_another_fraternity_member_is_refused(self):
        here = self.person(email="taken.here@example.test")
        there = self.person(self.other_site, email="taken.there@example.test")
        for taken in (here, there):
            self.refused("another member", new=taken.member.email)

    def test_the_same_email_on_a_santé_site_is_allowed(self):
        sante = make_subscription(email="sante@example.test", name="sante-shop").site
        Member.objects.create(site=sante, full_name="Sample Buyer", email=NEW_EMAIL, mobile="+639175550001")
        run(self.site.public_id)
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, NEW_EMAIL)

    def test_a_suspended_or_deactivated_member_is_refused(self):
        type(self.profile).objects.filter(pk=self.profile.pk).update(status="suspended")
        self.refused("Restore")
        type(self.profile).objects.filter(pk=self.profile.pk).update(status="active")
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=timezone.now())
        self.refused("Restore")

    def test_a_waiting_claim_with_the_new_email_is_warned_about(self):
        claim = dict(site=self.site, first_name="New", last_name="Claimant", batch=2, email=NEW_EMAIL,
                     mobile="+639175550999", proved_channel="email", proved_at=timezone.now())
        self.assertNotIn("claim", run(self.site.public_id, apply=False))
        FraternityClaim.objects.create(**claim)
        for apply in (False, True):
            self.assertIn("claim", run(self.site.public_id, apply=apply))

    def test_no_full_email_name_or_password_in_the_output_logs_or_audits(self):
        self.token(self.profile)
        encoded = FraternityPassword.objects.get(profile=self.profile).password
        lines = []

        class Keep(logging.Handler):
            def emit(self, record):
                lines.append(logging.Formatter().format(record))

        handler = Keep(level=1)
        loggers = [logging.getLogger()] + [
            x for x in logging.Logger.manager.loggerDict.values()
            if isinstance(x, logging.Logger) and not x.propagate]
        for logger in loggers:
            self.addCleanup(logger.removeHandler, handler)
            self.addCleanup(logger.setLevel, logger.level)
            logger.addHandler(handler)
            logger.setLevel(1)
        out = [run(self.site.public_id, apply=False)]
        down = OSError(f"recipient refused: {OLD_EMAIL}")
        with mock.patch("apps.notifications.services._deliver", side_effect=down):
            out.append(run(self.site.public_id))
        self.assertTrue(lines)  # the failed notice is logged
        audits = list(OperatorAuditEntry.objects.values()) + list(FraternityAudit.objects.values())
        everything = "\n".join([*out, *lines, str(audits)])
        for secret in (OLD_EMAIL, NEW_EMAIL, "lost.mailbox", "found.again", "Sample", "Person", PASSWORD, encoded):
            self.assertNotIn(secret, everything, secret[:12])
        self.assertNotIn("@example.test", str(audits))

    def test_a_failed_notice_keeps_the_change_and_says_so(self):
        for n, error in enumerate((EmailNotSent(), ValueError("bad sender"))):
            new = f"round{n}@example.test"
            Member.objects.filter(pk=self.member.pk).update(email=OLD_EMAIL, email_state=VERIFIED)
            with mock.patch.object(correct_email, "send_store_email", side_effect=error):
                out = run(self.site.public_id, new=new)
            self.assertIn("could not be sent", out)
            self.member.refresh_from_db()
            self.assertEqual(self.member.email, new)

    def test_an_unconfirmed_old_address_gets_no_mail(self):
        for state in (PENDING, "unverified"):
            Member.objects.filter(pk=self.member.pk).update(email=OLD_EMAIL, email_state=state)
            out = run(self.site.public_id)
            self.assertIn("not told", out)
            self.assertEqual(mail.outbox, [])

    def test_a_change_of_email_started_before_cannot_finish_afterwards(self):
        token = self.token(self.profile)
        code = self.start_email_change(token)
        run(self.site.public_id)
        self.assert_error(self.post("me/contact/new-verify/", token=token, kind="email", code=code),
                          401, "signed_out")
        # Not with the code alone, past the sign-in of the route, and not with a new session either.
        self.member.refresh_from_db()
        session = MemberSession.objects.get(member=self.member)
        fresh = sessions.create_session(self.site, self.member)
        for held, raw in ((session, token), fresh):
            with self.assertRaises(ApiError) as refused:
                contact_gate.new_verify(self.site, self.member, held, raw, "email", code=code)
            self.assertEqual(refused.exception.code, "code_expired")
        # Nor does the passed security check let the change be asked for again.
        with self.assertRaises(ApiError) as refused:
            contact_gate.new_send(self.site, self.member, fresh[0], fresh[1], "email", raw_value=CHOSEN)
        self.assertEqual(refused.exception.code, "current_proof_required")
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, NEW_EMAIL)

    def test_a_change_whose_code_was_accepted_just_before_the_correction_is_not_written(self):
        token = self.token(self.profile)
        code = self.start_email_change(token)
        real = contact_gate.gate_passed

        def meanwhile(*args, **kwargs):
            passed = real(*args, **kwargs)
            run(self.site.public_id)
            return passed

        with mock.patch.object(contact_gate, "gate_passed", meanwhile):
            response = self.post("me/contact/new-verify/", token=token, kind="email", code=code)
        self.assert_error(response, 401, "signed_out")
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, NEW_EMAIL)

    def test_a_change_of_email_that_finished_first_is_not_overwritten_unseen(self):
        token = self.token(self.profile)
        code = self.start_email_change(token)
        self.ok(self.post("me/contact/new-verify/", token=token, kind="email", code=code))
        self.refused("No member")
        run(self.site.public_id, current=CHOSEN)
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, NEW_EMAIL)
        self.assert_error(self.post("me/", token=token), 401, "signed_out")
        self.assertFalse(FraternityPassword.objects.filter(profile=self.profile).exists())


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(PASSWORD_HASHERS=[FAST_HASHER], MEMBERS_ENABLED=True, FRATERNITY_ENABLED=True,
                   BILLING_ENABLED=True, SITE_PARENT_HOST="negosyotest.com")
class CorrectionRaceTests(TransactionTestCase):
    """The correction against a sign-in, a reset and an email change on other connections, each side
    holding the locks first."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        sleeper = mock.patch.object(member_signin, "_sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        make_staff()
        self.site = make_fraternity("frat@example.test", "broadsword", "Broadsword Clan")
        self.profile = provision.add_profile(
            self.site, first_name="Sample", last_name="Person", batch=1, email=OLD_EMAIL, mobile="09175550123")
        Member.objects.filter(pk=self.profile.member_id).update(email_state=VERIFIED, mobile_state=VERIFIED)
        FraternityPassword.objects.create(
            site=self.site, profile=self.profile, password=make_password(PASSWORD), set_at=timezone.now())

    def ordered(self, module, name, first, second):
        """`first` runs up to `module.name` and pauses there holding its locks while `second` starts and
        waits for them. {"first": outcome, "second": outcome}, an outcome "ok", a code or a message."""
        real, reached, waited, results, threads = getattr(module, name), threading.Event(), [], {}, {}

        def paused(*args, **kwargs):
            if threading.current_thread() is threads["first"] and not reached.is_set():
                reached.set()
                threads["second"].start()
                threads["second"].join(1)
                waited.append(threads["second"].is_alive())
            return real(*args, **kwargs)

        def work(key, call):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '20s'")
                call()
                results[key] = "ok"
            except ApiError as error:
                results[key] = error.code
            except Exception as error:  # noqa: BLE001 - reported by the test
                results[key] = str(error)
            finally:
                connections.close_all()

        threads.update(first=threading.Thread(target=work, args=("first", first), daemon=True),
                       second=threading.Thread(target=work, args=("second", second), daemon=True))
        with mock.patch.object(module, name, paused):
            threads["first"].start()
            self.assertTrue(reached.wait(10), results)
            for thread in threads.values():
                thread.join(30)
                self.assertFalse(thread.is_alive())
        self.assertEqual(waited, [True], results)
        return results

    def correct(self):
        run(self.site.public_id)

    def assert_corrected(self):
        member = Member.objects.get(pk=self.profile.member_id)
        self.assertEqual((member.email, member.email_state), (NEW_EMAIL, PENDING))
        self.assertFalse(FraternityPassword.objects.filter(profile=self.profile).exists())
        self.assertFalse(MemberSession.objects.filter(revoked_at__isnull=True).exists())

    def sign_in(self):
        signin.sign_in(self.site, email=OLD_EMAIL, password=PASSWORD, ip="")

    def test_a_sign_in_that_holds_the_locks_first(self):
        results = self.ordered(sessions, "create_session", self.sign_in, self.correct)
        self.assertEqual(results, {"first": "ok", "second": "ok"})
        self.assert_corrected()

    def test_a_sign_in_that_comes_second(self):
        results = self.ordered(sessions, "revoke_sessions", self.correct, self.sign_in)
        self.assertEqual(results, {"first": "ok", "second": "wrong_credentials"})
        self.assert_corrected()

    def reset_call(self):
        sent = []
        with mock.patch.object(reset, "_mail", lambda site, challenge, code: sent.append(code)):
            reset.forgot(self.site, OLD_EMAIL, binding=BINDING, ip="")
        return lambda: reset.reset(self.site, binding=BINDING, code=sent[0], password=NEW, ip="")

    def test_a_reset_that_holds_the_locks_first(self):
        results = self.ordered(sessions, "revoke_sessions", self.reset_call(), self.correct)
        self.assertEqual(results, {"first": "ok", "second": "ok"})
        self.assert_corrected()

    def test_a_reset_that_comes_second(self):
        results = self.ordered(sessions, "revoke_sessions", self.correct, self.reset_call())
        self.assertEqual(results, {"first": "ok", "second": "code_expired"})
        self.assert_corrected()

    def test_a_resend_of_a_reset_code_during_the_correction(self):
        """The resend holds the old code's row and has not written the new one: neither side
        deadlocks, and the code it writes is stopped too."""
        self.reset_call()
        MemberOtpChallenge.objects.update(created_at=timezone.now() - timedelta(seconds=90))

        def resend():
            with mock.patch.object(reset, "_mail", lambda site, challenge, code: None):
                reset.resend(self.site, binding=BINDING, ip="")

        results = self.ordered(otp, "_code_hash", resend, self.correct)
        self.assertEqual(results, {"first": "ok", "second": "ok"})
        self.assertEqual(MemberOtpChallenge.objects.filter(member=self.profile.member_id).count(), 2)
        self.assertFalse(MemberOtpChallenge.objects.filter(used_at__isnull=True, superseded_at__isnull=True).exists())
        self.assert_corrected()

    def change_call(self):
        """(the member's waiting email change, ready to verify)."""
        member = Member.objects.get(pk=self.profile.member_id)
        session, raw = sessions.create_session(self.site, member)
        gate = gates.Gate(site=self.site, profile=self.profile, session=session, token=raw)
        texts, mails = [], []

        def keep(store):
            def deliver(challenge, code, **kwargs):
                store.append(code)
                return "emailed"
            return deliver

        with mock.patch.object(contact_gate.messaging, "require_transport"), \
                mock.patch.object(contact_gate.messaging, "deliver_code", keep(texts)):
            contact_gate.gate_send(gate.site, member, session, raw, "email")
            contact_gate.gate_verify(gate.site, member, raw, "email", code=texts[0])
        with mock.patch.object(contact_gate.messaging, "deliver_code", keep(mails)):
            contact_gate.new_send(gate.site, member, session, raw, "email", raw_value=CHOSEN)
        return lambda: contact_gate.new_verify(self.site, member, session, raw, "email", code=mails[0])

    def test_an_email_change_that_comes_second(self):
        results = self.ordered(sessions, "revoke_sessions", self.correct, self.change_call())
        self.assertIn(results["second"], ("signed_out", "code_expired"), results)
        self.assertEqual(results["first"], "ok")
        self.assert_corrected()

    def test_an_email_change_that_holds_the_locks_first(self):
        """The correction waits, then finds the email gone from the member and writes nothing."""
        results = self.ordered(sessions, "revoke_other_sessions", self.change_call(), self.correct)
        self.assertEqual(results["first"], "ok")
        self.assertIn("No member", results["second"])
        self.assertEqual(Member.objects.get(pk=self.profile.member_id).email, CHOSEN)
        self.assertFalse(OperatorAuditEntry.objects.exists())
        run(self.site.public_id, current=CHOSEN)
        self.assert_corrected()
