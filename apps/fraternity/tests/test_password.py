"""Sign-in with email and password, the reset by code and the change while signed in."""
import logging
import threading
from datetime import timedelta
from unittest import mock, skipUnless

import sentry_sdk
from django.contrib.auth.hashers import MD5PasswordHasher, check_password, make_password
from django.core import mail
from django.core.cache import cache
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.accounts import retention as account_retention
from apps.billing.tests.base import make_account
from apps.common import sentry
from apps.common.errors import ApiError
from apps.fraternity import api_public, claim as claim_module
from apps.fraternity import claims, gates, password_change, passwords, people, provision, reset, signin
from apps.fraternity.models import FraternityAudit, FraternityClaim, FraternityPassword
from apps.members import sessions
from apps.members import signin as member_signin
from apps.members.models import (
    UNVERIFIED, VERIFIED, Member, MemberContactAudit, MemberOtpChallenge,
    MemberSession,
)
from apps.storefront import api as storefront
from apps.storefront.tests.base import SECRET

from .base import BINDING, FAST_HASHER, HOST, NOT_FOUND, OTHER_HOST, PASSWORD, make_fraternity
from .helpers import RouteTestCase

NEW = "Another-Passphrase-9082"
WRONG = "Not-The-Passphrase-1111"
OTHER_BINDING = "another-browser-0123456789abcdef"


class Case(RouteTestCase):
    def member(self, site=None, **kwargs):
        return self.give_password(self.person(site, **kwargs))

    def email_of(self, profile):
        return profile.member.email

    def live(self, profile):
        return MemberSession.objects.filter(member=profile.member, revoked_at__isnull=True).count()

    def forgot(self, email, binding=BINDING, **extra):
        return self.post("password/forgot/", binding=binding, email=email, **extra)

    def reset_with(self, code, password=NEW, binding=BINDING, **extra):
        return self.post("password/reset/", binding=binding, code=code, password=password, **extra)

    def later(self):
        """Past the resend wait and the send limits."""
        self.age_codes(25 * 3600 - 60)
        MemberOtpChallenge.objects.update(expires_at=timezone.now() + timedelta(minutes=9))


class SigninTests(Case):
    def test_the_right_password_opens_a_session(self):
        profile = self.member()
        answer = self.ok(self.sign_in(f"  {self.email_of(profile).upper()} "))
        self.assertEqual(answer["me"]["id"], profile.public_id)
        self.assertEqual(self.post("me/", token=answer["token"]).status_code, 200)
        profile.member.refresh_from_db()
        self.assertIsNotNone(profile.member.first_signed_in_at)

    def test_known_unknown_unconfirmed_and_no_password_answer_alike_after_one_hash_check(self):
        known = self.member()
        unconfirmed = self.member(verified=False)
        no_password = self.person()
        rival = self.member(self.other_site)
        passwords.check("warm", "")  # the dummy is made once per process
        cases = {
            "known": (self.email_of(known), WRONG),
            "unknown": ("nobody@example.test", PASSWORD),
            "unconfirmed": (self.email_of(unconfirmed), PASSWORD),
            "no password": (self.email_of(no_password), PASSWORD),
            "another site's": (self.email_of(rival), PASSWORD),
            "a mobile": (known.member.mobile, PASSWORD),
            "not an email": ("nonsense", PASSWORD),
            "empty password": (self.email_of(known), ""),
            "over long": (self.email_of(known), "x" * 5000),
        }
        answers = set()
        for name, (email, password) in cases.items():
            hasher = MD5PasswordHasher
            with self.subTest(name), \
                    mock.patch.object(hasher, "encode", autospec=True, side_effect=hasher.encode) as ran:
                self.slept.reset_mock()
                response = self.sign_in(email, password)
                self.assert_error(response, 400, "wrong_credentials")
                answers.add(response.content)
                self.assertEqual((ran.call_count, self.slept.call_count), (1, 1))
        self.assertEqual(len(answers), 1)
        self.assertFalse(MemberSession.objects.exists())

    def test_suspended_is_told_only_with_the_right_password(self):
        admin, profile = self.admin(), self.member()
        self.ok(self.as_(admin, "admin/members/suspend/", id=profile.public_id, reason="Test"))
        self.assert_error(self.sign_in(self.email_of(profile), WRONG), 400, "wrong_credentials")
        self.assert_error(self.sign_in(self.email_of(profile)), 403, "account_suspended")
        self.assertEqual(self.live(profile), 0)

    def test_ten_tries_per_email_known_or_not(self):
        profile = self.member()
        answers = {}
        for email in (self.email_of(profile), "nobody@example.test"):
            cache.clear()
            for _ in range(10):
                self.assert_error(self.sign_in(email, WRONG), 400, "wrong_credentials")
            refused = self.sign_in(email)  # even the right password now
            self.assert_error(refused, 429, "rate_limited")
            answers[email] = refused.content
        self.assertEqual(len(set(answers.values())), 1)
        self.assertEqual(self.live(profile), 0)

    def test_thirty_tries_per_address(self):
        for n in range(30):
            self.assert_error(self.sign_in(f"nobody{n}@example.test"), 400, "wrong_credentials")
        self.assert_error(self.sign_in("someone-else@example.test"), 429, "rate_limited")
        self.assert_error(self.sign_in("someone-else@example.test", visitor_ip="203.0.113.99"),
                          400, "wrong_credentials")

    def test_the_try_is_counted_before_the_password_is_checked(self):
        profile = self.member()
        with mock.patch.object(passwords, "check_password", side_effect=RuntimeError("down")):
            for _ in range(10):
                self.assertEqual(self.sign_in(self.email_of(profile)).status_code, 500)
        self.assert_error(self.sign_in(self.email_of(profile)), 429, "rate_limited")

    def test_an_old_hash_is_upgraded_on_success_only(self):
        profile = self.person()
        older = "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher"
        with override_settings(PASSWORD_HASHERS=[FAST_HASHER, older]):
            FraternityPassword.objects.create(
                site=self.site, profile=profile, password=make_password(PASSWORD, hasher="pbkdf2_sha1"),
                set_at=timezone.now())
            self.assert_error(self.sign_in(self.email_of(profile), WRONG), 400, "wrong_credentials")
            self.assertTrue(FraternityPassword.objects.get().password.startswith("pbkdf2_sha1$"))
            self.ok(self.sign_in(self.email_of(profile)))
            upgraded = FraternityPassword.objects.get().password
            self.assertTrue(upgraded.startswith("md5$"))
            self.assertTrue(check_password(PASSWORD, upgraded))

    def test_what_runs_meanwhile_wins(self):
        """A reset, an email change or a suspension between the check and the session."""
        real = passwords.check

        def meanwhile(change):
            def check(password, encoded):
                answer = real(password, encoded)
                change()
                return answer
            return check

        for name, change, code in (
            ("reset", lambda p: FraternityPassword.objects.filter(profile=p).update(password=make_password(NEW)),
             "wrong_credentials"),
            ("email", lambda p: Member.objects.filter(pk=p.member_id).update(email=f"moved{p.pk}@example.test"),
             "wrong_credentials"),
            ("suspension", lambda p: Member.objects.filter(pk=p.member_id).update(deactivated_at=timezone.now()),
             "account_suspended"),
            ("status", lambda p: type(p).objects.filter(pk=p.pk).update(status="suspended"), "account_suspended"),
        ):
            with self.subTest(name):
                cache.clear()
                profile = self.member()
                with mock.patch.object(passwords, "check", meanwhile(lambda: change(profile))):
                    response = self.sign_in(self.email_of(profile))
                self.assertEqual(response.json()["error"]["code"], code)
                self.assertEqual(self.live(profile), 0)


class ResetTests(Case):
    def code_for(self, profile, binding=BINDING):
        self.ok(self.forgot(self.email_of(profile), binding=binding))
        return self.mailed_code()

    def test_known_and_unknown_answer_alike_and_only_a_member_is_mailed(self):
        profile = self.member()
        known = self.ok(self.forgot(self.email_of(profile)))
        unknown = self.ok(self.forgot("nobody@example.test", binding=OTHER_BINDING))
        self.assertEqual(known, unknown)
        self.assertEqual(known["step"], "code")
        (message,) = mail.outbox
        self.assertEqual(message.subject, "Reset your Broadsword Clan password")
        for words in ("10 minutes", "ignore", "Never share"):
            self.assertIn(words, message.body)
        self.assertNotIn("\\", message.body)
        self.assertIn("10 minutes.\nIf you did not ask", message.body)
        rows = MemberOtpChallenge.objects.order_by("pk").values_list("purpose", "channel", "attempts")
        self.assertEqual(list(rows), [("password_reset", "email", 0)] * 2)
        self.assertEqual(self.texts, [])

    def test_who_gets_no_code(self):
        admin = self.admin()
        suspended = self.member()
        self.ok(self.as_(admin, "admin/members/suspend/", id=suspended.public_id, reason="Test"))
        deactivated = self.member()
        Member.objects.filter(pk=deactivated.member_id).update(deactivated_at=timezone.now())
        unconfirmed_with_password = self.member(verified=False)
        unverified = self.person(verified=False)
        Member.objects.filter(pk=unverified.member_id).update(email_state=UNVERIFIED)
        rival = self.member(self.other_site)
        for n, profile in enumerate((suspended, deactivated, unconfirmed_with_password, unverified, rival)):
            cache.clear()
            self.ok(self.forgot(self.email_of(profile), binding=f"{BINDING}-{n}"))
        self.assertEqual(mail.outbox, [])
        self.assertFalse(MemberOtpChallenge.objects.filter(member__isnull=False).exists())

    def test_resend_answers_alike_and_keeps_no_guess_count(self):
        profile = self.member()
        answers = []
        for email, binding in ((self.email_of(profile), BINDING), ("nobody@example.test", OTHER_BINDING)):
            self.ok(self.forgot(email, binding=binding))
            wrong = [self.reset_with("000000", binding=binding).json()["error"]["code"] for _ in range(4)]
            self.later()
            self.ok(self.post("password/resend/", binding=binding))
            wrong += [self.reset_with("000000", binding=binding).json()["error"]["code"] for _ in range(5)]
            answers.append(wrong)
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0], ["wrong_code"] * 8 + ["code_burned"])
        self.assert_error(self.post("password/resend/", binding="no-code-asked-0123456789"), 400, "code_expired")

    def test_reset_sets_the_password_and_ends_every_session(self):
        profile = self.member()
        tokens = [self.ok(self.sign_in(self.email_of(profile)))["token"] for _ in range(2)]
        answer = self.ok(self.reset_with(self.code_for(profile)))
        self.assertEqual(answer, {"reset": True})
        self.assertEqual(self.live(profile), 0)
        for token in tokens:
            self.assert_error(self.post("me/", token=token), 401, "signed_out")
        self.assert_error(self.sign_in(self.email_of(profile)), 400, "wrong_credentials")
        self.ok(self.sign_in(self.email_of(profile), NEW))
        audit = FraternityAudit.objects.get(action="password_reset")
        self.assertEqual((audit.target, audit.detail), (profile.public_id, {}))

    def test_a_refused_password_does_not_use_up_the_code(self):
        profile = self.member()
        code = self.code_for(profile)
        for weak in ("short1", "password", "x" * 129, self.email_of(profile)):
            response = self.reset_with(code, password=weak)
            self.assert_error(response, 400, "invalid_request")
            self.assertIn("password", response.json()["error"]["fields"])
        self.ok(self.reset_with(code))

    def test_a_code_works_once_in_its_own_browser_on_its_own_site(self):
        profile = self.member()
        code = self.code_for(profile)
        self.assert_error(self.reset_with(code, binding=OTHER_BINDING), 400, "code_expired")
        self.assert_error(self.reset_with(code, host=OTHER_HOST), 400, "code_expired")
        self.ok(self.reset_with(code))
        self.assert_error(self.reset_with(code, password=f"{NEW}-again"), 400, "code_expired")

    def test_a_code_dies_when_the_email_changes(self):
        profile = self.member()
        code = self.code_for(profile)
        Member.objects.filter(pk=profile.member_id).update(email="moved@example.test")
        self.assert_error(self.reset_with(code), 400, "code_expired")
        self.assertTrue(check_password(PASSWORD, FraternityPassword.objects.get().password))

    def test_a_code_dies_with_a_suspension(self):
        admin, profile = self.admin(), self.member()
        code = self.code_for(profile)
        self.ok(self.as_(admin, "admin/members/suspend/", id=profile.public_id, reason="Test"))
        self.assert_error(self.reset_with(code), 400, "code_expired")

    def test_a_reset_supersedes_the_other_open_codes(self):
        profile = self.member()
        first = self.code_for(profile)
        self.age_codes()
        second = self.code_for(profile, binding=OTHER_BINDING)
        self.ok(self.reset_with(second, binding=OTHER_BINDING))
        self.assert_error(self.reset_with(first), 400, "code_expired")

    def test_the_first_admin_from_provision_to_signed_in(self):
        owner = make_account("owner9@example.test")
        provision.provision(
            owner_email=owner.email, display_name="New Clan", subdomain="new-clan", apply=True,
            admin={"first_name": "First", "last_name": "Admin", "batch": 1, "email": "first@example.test",
                   "mobile": "09175550077"})
        host = "new-clan.negosyotest.com"
        self.assert_error(self.sign_in("first@example.test", host=host), 400, "wrong_credentials")
        self.ok(self.forgot("first@example.test", host=host))
        self.ok(self.reset_with(self.mailed_code(), host=host))
        member = Member.objects.get(email="first@example.test")
        self.assertEqual((member.email_state, member.mobile_state), ("verified", "pending"))
        audit = MemberContactAudit.objects.get(member=member)
        self.assertEqual((audit.kind, audit.field), ("first_verification", "email"))
        self.assertTrue(FraternityAudit.objects.filter(action="password_set").exists())
        answer = self.ok(self.sign_in("first@example.test", NEW, host=host))
        self.assertEqual(answer["me"]["role"], "admin")
        self.assertEqual(self.post("admin/summary/", host=host, token=answer["token"]).status_code, 200)


class ChangeTests(Case):
    def change(self, token, current=PASSWORD, new=NEW):
        return self.post("me/password/", token=token, current_password=current, new_password=new)

    def test_the_others_are_signed_out_and_this_one_stays(self):
        profile = self.member()
        mine, other = self.token(profile), self.token(profile)
        self.assertEqual(self.ok(self.change(mine)), {"ended": 1})
        self.ok(self.post("me/", token=mine))
        self.assert_error(self.post("me/", token=other), 401, "signed_out")
        self.assert_error(self.sign_in(self.email_of(profile)), 400, "wrong_credentials")
        self.ok(self.sign_in(self.email_of(profile), NEW))
        audit = FraternityAudit.objects.get(action="password_changed")
        self.assertEqual((audit.target, audit.detail), (profile.public_id, {}))

    def test_the_current_password_and_a_good_different_new_one_are_asked(self):
        profile = self.member()
        token = self.token(profile)
        response = self.change(token, current=WRONG)
        self.assert_error(response, 400, "wrong_password")
        self.assertIn("current_password", response.json()["error"]["fields"])
        for new in (PASSWORD, "short1", "x" * 129):
            response = self.change(token, new=new)
            self.assert_error(response, 400, "invalid_request")
            self.assertIn("new_password", response.json()["error"]["fields"])
        self.assertTrue(check_password(PASSWORD, FraternityPassword.objects.get().password))

    def test_ten_tries_per_member(self):
        profile = self.member()
        token = self.token(profile)
        for _ in range(10):
            self.assert_error(self.change(token, current=WRONG), 400, "wrong_password")
        self.assert_error(self.change(token), 429, "rate_limited")

    def test_a_session_ended_meanwhile_changes_nothing(self):
        profile = self.member()
        token = self.token(profile)
        real = passwords.hashed

        def revoke_first(password):
            sessions.revoke_sessions(profile.member)
            return real(password)

        with mock.patch.object(passwords, "hashed", revoke_first):
            self.assert_error(self.change(token), 401, "signed_out")
        self.assertTrue(check_password(PASSWORD, FraternityPassword.objects.get().password))


class CodeSigninGoneTests(Case):
    """Nothing on a fraternity host reaches the platform's code sign-in."""

    def test_the_code_routes_are_gone_and_mobile_never_signs_in(self):
        profile = self.member()
        for path in ("signin/request/", "signin/resend/", "signin/verify/"):
            response = self.post(path, binding=BINDING, contact=profile.member.mobile, code="1")
            self.assertEqual(response.status_code, 404, path)
        self.assert_error(self.sign_in(profile.member.mobile), 400, "wrong_credentials")
        self.assert_error(self.forgot(profile.member.mobile), 400, "invalid_request")
        response = self.post("signin/", contact=profile.member.mobile, password=PASSWORD)
        self.assert_error(response, 400, "invalid_request")
        self.assertEqual((self.texts, MemberSession.objects.count()), ([], 0))

    @override_settings(PACK_ENABLED=True, SHOP_ENABLED=True)
    def test_no_other_route_of_the_surface_reaches_it_on_a_fraternity_host(self):
        profile = self.member()
        routes = [str(p.pattern) for p in storefront.urlpatterns[0]]
        routes = [r for r in routes if ("signin" in r or "claim/" in r) and not r.startswith("fraternity/")]
        self.assertTrue({"member/signin/request/", "member/signin/verify/", "portal/signin/request/"}
                        <= set(routes), routes)
        forbidden = AssertionError("the code sign-in was reached")
        with mock.patch.multiple(member_signin, request_code=mock.Mock(side_effect=forbidden),
                                 verify=mock.Mock(side_effect=forbidden), resend=mock.Mock(side_effect=forbidden),
                                 accept_email=mock.Mock(side_effect=forbidden)):
            for route in routes:
                response = self.client.post(
                    f"/storefront/v1/{route}",
                    {"host": HOST, "visitor_ip": "203.0.113.50", "binding": BINDING,
                     "contact": profile.member.mobile, "code": "000000", "username": "x"},
                    content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                    HTTP_X_REAL_IP="198.51.100.200")
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), route)
        self.assertEqual((self.texts, mail.outbox, MemberSession.objects.count()), ([], [], 0))


class _Keep(logging.Handler):
    def __init__(self):
        super().__init__(level=1)
        self.lines = []

    def emit(self, record):
        line = logging.Formatter().format(record)  # message and traceback
        self.lines.append(f"{line} {record.__dict__}")


class SecrecyTests(Case):
    """No password and no hash reaches a log line, a Sentry event, an audit row, the export, an
    answer or a repr."""

    def capture(self):
        handler = _Keep()
        loggers = [logging.getLogger()] + [
            logger for logger in logging.Logger.manager.loggerDict.values()
            if isinstance(logger, logging.Logger) and not logger.propagate]
        for logger in loggers:
            level = logger.level
            logger.addHandler(handler)
            logger.setLevel(1)
            self.addCleanup(logger.removeHandler, handler)
            self.addCleanup(logger.setLevel, level)
        events = []

        class Kept(sentry_sdk.transport.Transport):
            def capture_envelope(self, envelope):
                events.append(envelope.get_event())

        real = sentry_sdk.init
        with mock.patch.object(sentry_sdk, "init", lambda **options: real(**options, transport=Kept())):
            sentry.init("https://key@sentry.invalid/1")
        self.addCleanup(lambda: sentry_sdk.get_global_scope().set_client(None))
        return handler.lines, events

    def test_nothing_secret_leaves(self):
        lines, events = self.capture()
        admin = self.admin()
        answers, hashes = [], set()

        def call(response):
            answers.append(response.content.decode())
            return response

        def note_hashes():
            hashes.update(FraternityPassword.objects.values_list("password", flat=True))
            hashes.update(FraternityClaim.objects.exclude(password="").values_list("password", flat=True))

        email = "claimant@example.test"
        call(self.post("claim/start/", binding=BINDING, first_name="Sample", last_name="Claimant", batch=7,
                       email=email, mobile="09175550001", note="", password=PASSWORD))
        hashes.add(cache.get(claim_module._key(self.site, BINDING))["password"])
        call(self.post("claim/finish/", binding=BINDING, code=self.mailed_code()))
        note_hashes()
        call(self.as_(admin, "admin/claims/"))
        call(self.as_(admin, "admin/claims/approve/", id=FraternityClaim.objects.get().public_id))
        call(self.sign_in(email, WRONG))
        token = call(self.sign_in(email)).json()["token"]
        call(self.post("me/password/", token=token, current_password=PASSWORD, new_password=NEW))
        note_hashes()
        call(self.post("me/", token=token))
        call(self.as_(admin, "admin/members/"))
        call(self.as_(admin, "admin/members/export/"))
        call(self.as_(admin, "admin/audit/"))
        self.age_codes()
        call(self.forgot(email))
        third = "Third-Passphrase-5550"
        call(self.reset_with(self.mailed_code(), password=third))
        note_hashes()
        # A crash in the middle of each, and values no schema accepts.
        with mock.patch.object(sessions, "create_session", side_effect=RuntimeError("boom")):
            self.assertEqual(call(self.sign_in(email, third)).status_code, 500)
        for bad in (918273645546, ["Listed-Passphrase-1"], "Nul-Passphrase\x00-2", "\ud800Surrogate-Passphrase-3",
                    {"k": "Nested-Passphrase-4"}):
            self.assertEqual(call(self.sign_in(email, bad)).status_code, 400, repr(bad))
            self.assertEqual(call(self.reset_with("000000", password=bad)).status_code, 400, repr(bad))
        data = account_retention.export_account_data(self.site.account, actor=None, request_ref="DSR-1")
        audit = list(FraternityAudit.objects.values()) + list(MemberContactAudit.objects.values())
        self.assertTrue(events)
        self.assertEqual(len(hashes), 3)  # the claim's (cached, then moved), the changed one, the reset one
        everything = "\n".join([*lines, str(events), str(data), str(audit), *answers])
        for secret in (PASSWORD, NEW, WRONG, third, "918273645546", "Listed-Passphrase", "Nul-Passphrase",
                       "Surrogate-Passphrase", "Nested-Passphrase", *hashes):
            self.assertNotIn(secret, everything, secret[:12])

    def test_no_repr_shows_one(self):
        schemas = (api_public.SigninIn(password=PASSWORD), api_public.ResetIn(password=PASSWORD),
                   api_public.ClaimIn(password=PASSWORD))
        for schema in schemas:
            self.assertNotIn(PASSWORD, repr(schema) + str(schema) + str(schema.dict()))
        row = FraternityPassword.objects.get(profile=self.member())
        self.assertNotIn(row.password, repr(row) + str(row))


class PasswordChangeCodeTests(Case):
    def test_a_reset_code_asked_for_before_a_password_change_is_dead_after_it(self):
        profile = self.member()
        token = self.token(profile)
        self.ok(self.forgot(self.email_of(profile)))
        code = self.mailed_code()
        self.ok(self.post("me/password/", token=token, current_password=PASSWORD, new_password=NEW))
        self.assert_error(self.reset_with(code, password="Third-Passphrase-5550"), 400, "code_expired")


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(PASSWORD_HASHERS=[FAST_HASHER], MEMBERS_ENABLED=True, FRATERNITY_ENABLED=True,
                   BILLING_ENABLED=True, SITE_PARENT_HOST="negosyotest.com")
class RaceTests(TransactionTestCase):
    """A sign-in that has locked the person, against a suspension and against a reset on other
    connections: whatever commits last, no session outlives either."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        sleeper = mock.patch.object(member_signin, "_sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.site = make_fraternity("frat@example.test", "broadsword", "Broadsword Clan")
        self.profile = provision.add_profile(
            self.site, first_name="Sample", last_name="Person", batch=1, email="racer@example.test",
            mobile="09175550123")
        Member.objects.filter(pk=self.profile.member_id).update(email_state=VERIFIED)
        FraternityPassword.objects.create(
            site=self.site, profile=self.profile, password=make_password(PASSWORD), set_at=timezone.now())
        self.admin = provision.add_profile(
            self.site, first_name="Sample", last_name="Admin", batch=1, email="boss@example.test",
            mobile="09175550124", role="admin")

    def race(self, other):
        """Signs in; while the sign-in holds its locks, `other` starts on its own connection."""
        errors, started = [], []

        def run():
            try:
                other()
            except Exception as error:  # noqa: BLE001 - reported by the test
                errors.append(error)
            finally:
                connections.close_all()

        thread = threading.Thread(target=run)
        real = sessions.create_session

        def create(*args, **kwargs):
            thread.start()
            thread.join(1)
            started.append(thread.is_alive())  # it waits for our lock
            return real(*args, **kwargs)

        with mock.patch.object(sessions, "create_session", create):
            signin.sign_in(self.site, email="racer@example.test", password=PASSWORD, ip="")
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual((errors, started), ([], [True]))
        self.assertEqual(MemberSession.objects.filter(revoked_at__isnull=True).count(), 0)

    def test_a_suspension(self):
        gate = mock.Mock(site=self.site, profile=self.admin)
        self.race(lambda: people.suspend(gate, self.profile.public_id, "Test"))
        with self.assertRaises(ApiError) as refused:
            signin.sign_in(self.site, email="racer@example.test", password=PASSWORD, ip="")
        self.assertEqual(refused.exception.code, "account_suspended")

    def test_a_reset(self):
        sent = []
        with mock.patch.object(reset, "_mail", lambda site, challenge, code: sent.append(code)):
            reset.forgot(self.site, "racer@example.test", binding=BINDING, ip="")
        self.race(lambda: reset.reset(self.site, binding=BINDING, code=sent[0], password=NEW, ip=""))
        with self.assertRaises(ApiError) as refused:
            signin.sign_in(self.site, email="racer@example.test", password=PASSWORD, ip="")
        self.assertEqual(refused.exception.code, "wrong_credentials")

    def ordered(self, module, name, first, second):
        """`first` runs up to `module.name` and pauses there holding its locks while `second` starts; both
        must finish, so neither is a deadlock's loser."""
        real, reached, results, threads = getattr(module, name), threading.Event(), {}, {}

        def paused(*args, **kwargs):
            if threading.current_thread() is threads["first"] and not reached.is_set():
                reached.set()
                threads["second"].start()
                threads["second"].join(0.3)
            return real(*args, **kwargs)

        def run(key, call):
            try:
                call()
                results[key] = "ok"
            except Exception as error:  # noqa: BLE001 - reported by the test
                results[key] = repr(error)
            finally:
                connections.close_all()

        threads.update(first=threading.Thread(target=run, args=("first", first)),
                       second=threading.Thread(target=run, args=("second", second)))
        with mock.patch.object(module, name, paused):
            threads["first"].start()
            self.assertTrue(reached.wait(10), results)
            for thread in threads.values():
                thread.join(30)
        self.assertEqual(results, {"first": "ok", "second": "ok"})

    def gate(self, profile):
        profile.member.refresh_from_db()
        session, token = sessions.create_session(self.site, profile.member)
        return gates.Gate(site=self.site, profile=profile, session=session, token=token)

    def approval(self):
        """(the approving admin's call, the claim), the admin set up to sign in."""
        Member.objects.filter(pk=self.admin.member_id).update(email_state=VERIFIED)
        FraternityPassword.objects.create(
            site=self.site, profile=self.admin, password=make_password(PASSWORD), set_at=timezone.now())
        claim = FraternityClaim.objects.create(
            site=self.site, first_name="New", last_name="Claimant", batch=2, email="new@example.test",
            mobile="09175550999", proved_channel="email", proved_at=timezone.now(), password=make_password(NEW))
        gate = self.gate(self.admin)
        return lambda: claims.approve(gate, claim.public_id), claim

    def test_the_approver_signing_in_while_approving(self):
        approve, claim = self.approval()
        self.ordered(sessions, "create_session",
                     lambda: signin.sign_in(self.site, email="boss@example.test", password=PASSWORD, ip=""), approve)
        claim.refresh_from_db()
        self.assertEqual(claim.state, "approved")

    def test_the_approver_changing_the_password_while_approving(self):
        approve, claim = self.approval()
        gate = self.gate(self.admin)
        self.ordered(sessions, "revoke_other_sessions",
                     lambda: password_change.change(gate, current=PASSWORD, new=NEW), approve)
        claim.refresh_from_db()
        self.assertEqual(claim.state, "approved")

    def two_reset_codes(self):
        """A code waiting in each of two browsers, old enough to ask again. The second one's code."""
        sent = []
        with mock.patch.object(reset, "_mail", lambda site, challenge, code: sent.append(code)):
            for binding in (BINDING, OTHER_BINDING):
                reset.forgot(self.site, "racer@example.test", binding=binding, ip="")
                MemberOtpChallenge.objects.update(created_at=timezone.now() - timedelta(seconds=90))
        return sent[1]

    def ask_again(self):
        with mock.patch.object(reset, "_mail", lambda site, challenge, code: None):
            reset.resend(self.site, binding=BINDING, ip="")

    def test_a_resend_against_a_reset(self):
        code = self.two_reset_codes()
        self.ordered(passwords, "drop_reset_codes",
                     lambda: reset.reset(self.site, binding=OTHER_BINDING, code=code, password=NEW, ip=""),
                     self.ask_again)

    def test_a_resend_against_a_password_change(self):
        self.two_reset_codes()
        gate = self.gate(self.profile)
        self.ordered(passwords, "drop_reset_codes",
                     lambda: password_change.change(gate, current=PASSWORD, new=NEW), self.ask_again)
