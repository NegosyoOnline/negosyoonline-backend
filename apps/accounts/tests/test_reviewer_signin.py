"""The designated-number sign-in for a reviewer (z8uq9myu18, ruling META-REVIEWER-MOBILE-NO-OTP).

Every number here is made up. Each test names the acceptance point it proves (AC1 to AC13).
"""
import json
import re
import subprocess
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import resolve
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts import reviewer
from apps.accounts.models import Account, AccountAuditEvent, ExternalIdentity, Session
from apps.accounts.sessions import device_label
from apps.accounts.tests.base import ApiTestCase
from apps.inquiries.models import InquiryConnection, InquiryConversation, InquiryMessage
from apps.members.models import DistributorInvite, Member
from apps.operators.models import AdminIdentity, User
from apps.sites import templates
from apps.sites.models import Site
from config.api import api

NUMBER = "09000000123"
FORMS = ("09000000123", "639000000123", "+639000000123", "0900 000 0123", "0900-000-0123", " +63 900-000 0123 ")
LOOKALIKE = "09000000124"
REQUEST = "/v1/auth/email-code/request/"
EMAIL = "reviewer@example.test"
BAD = {"error": {"code": "invalid_request", "message": "Some values are missing or invalid.",
                 "fields": {"email": ["Enter a valid email address."]}}}


def stamp(**delta):
    return (timezone.now() + timedelta(**delta)).isoformat()


@override_settings(
    APP_ENVIRONMENT="staging", INQUIRIES_ENABLED=True, INQUIRY_MESSENGER_ENABLED=True,
    META_MESSENGER_APP_ID="123", META_MESSENGER_APP_SECRET="test-app-secret",
)
class ReviewerCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.account = Account.objects.create(email=EMAIL, name="Reviewer", email_verified_at=timezone.now())
        self.site = Site.objects.create(account=self.account, template=templates.SANTE, display_name="Test Store")
        self.member = Member.objects.create(
            site=self.site, full_name="Review Member", mobile="+639000000200", email="member@example.test",
            email_state="verified", mobile_state="verified",
        )
        Site.objects.filter(pk=self.site.pk).update(owner_member=self.member)
        self.configure()

    def configure(self, **changes):
        values = {
            "META_REVIEWER_SIGNIN_ENABLED": True,
            "META_REVIEWER_MOBILE_SECRET": NUMBER,
            "META_REVIEWER_ACCOUNT_ID": self.account.public_id,
            "META_REVIEWER_SITE_ID": self.site.public_id,
            "META_REVIEWER_MEMBER_ID": self.member.public_id,
            "META_REVIEWER_EXPIRES_AT": stamp(days=7),
            **changes,
        }
        patch = override_settings(**values)
        patch.enable()
        self.addCleanup(patch.disable)

    def request_code(self, value=NUMBER, client=None, **extra):
        return self.post(REQUEST, {"email": value}, client=client, **extra)

    def assert_refused(self, response):
        self.assertEqual((response.status_code, response.json()), (400, BAD))
        self.assertNotIn("no_session", response.cookies)

    def signed_in_client(self):
        client = self.client_class()
        response = self.request_code(client=client)
        self.assertEqual(response.status_code, 200)
        return client

    def reasons(self):
        return [e.detail.get("reason") for e in
                AccountAuditEvent.objects.filter(account=self.account, event="reviewer_refused").order_by("pk")]


class SignInTests(ReviewerCase):
    def test_ac3_every_form_of_the_number_signs_in_and_reaches_the_account(self):
        for form in FORMS:
            cache.clear()
            client = self.client_class()
            response = self.request_code(form, client=client)
            self.assertEqual((response.status_code, response.json()), (200, {"signed_in": True}), form)
            self.assertEqual(self.get("/v1/me/", client).json()["account"]["id"], self.account.public_id)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(Account.objects.count(), 1)

    def test_ac3_the_cookie_is_set_as_verify_sets_it(self):
        self.request_code()
        verify = self.client_class()
        self.sign_in("other@example.test", client=verify)
        ours, theirs = self.client.cookies["no_session"], verify.cookies["no_session"]
        for key in ("httponly", "secure", "samesite", "path", "max-age", "domain"):
            self.assertEqual(ours[key], theirs[key], key)

    def test_ac3_the_comparison_is_constant_time(self):
        with mock.patch("apps.accounts.reviewer.hmac.compare_digest", return_value=False) as compare:
            self.assert_refused(self.request_code())
        compare.assert_called()

    def test_ac4_other_numbers_answer_byte_for_byte_the_same_on_and_off(self):
        values = (LOOKALIKE, "09171234000", "+639000000122", "12345", "090000001234", "abc", "0900000012a", "")
        for value in values:
            seen = []
            for on in (True, False):
                cache.clear()
                with override_settings(META_REVIEWER_SIGNIN_ENABLED=on):
                    r = self.request_code(value, client=self.client_class())
                seen.append((r.status_code, r.content, sorted(r.headers.items()), sorted(r.cookies.keys())))
            self.assertEqual(seen[0], seen[1], value)
            self.assertEqual(seen[0][0], 400, value)

    def test_ac4_a_look_alike_number_is_not_signed_in_and_not_recorded(self):
        self.assert_refused(self.request_code(LOOKALIKE))
        self.assertEqual(AccountAuditEvent.objects.count(), 0)

    def test_ac4_a_disallowed_origin_is_still_refused_first(self):
        response = self.request_code(HTTP_ORIGIN="https://evil.example")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Session.objects.count(), 0)

    def test_ac4_a_failure_inside_the_shortcut_falls_back_to_the_normal_answer(self):
        with mock.patch("apps.accounts.reviewer.start_session", side_effect=RuntimeError("x")):
            self.assert_refused(self.request_code())


class SettingsTests(ReviewerCase):
    BROKEN = (
        {"META_REVIEWER_SIGNIN_ENABLED": False},
        {"META_REVIEWER_MOBILE_SECRET": ""},
        {"META_REVIEWER_MOBILE_SECRET": "not-a-number"},
        {"META_REVIEWER_MOBILE_SECRET": "\u0660\u0669"},
        {"META_REVIEWER_ACCOUNT_ID": ""},
        {"META_REVIEWER_ACCOUNT_ID": "acc_nothing"},
        {"META_REVIEWER_SITE_ID": ""},
        {"META_REVIEWER_SITE_ID": "site_nothing"},
        {"META_REVIEWER_EXPIRES_AT": ""},
        {"META_REVIEWER_EXPIRES_AT": "soon"},
        {"META_REVIEWER_EXPIRES_AT": "2099-01-01T00:00:00"},  # no time zone
        {"META_REVIEWER_EXPIRES_AT": "2099-01-01"},
        {"META_REVIEWER_EXPIRES_AT": "2000-01-01T00:00:00+08:00"},  # past
    )

    def test_ac1_every_missing_malformed_or_past_setting_is_off(self):
        for broken in self.BROKEN:
            cache.clear()
            with override_settings(**broken):
                self.assert_refused(self.request_code(client=self.client_class()))
        self.assertEqual(Session.objects.count(), 0)

    def test_ac1_off_by_default_and_the_environment_is_read_without_crashing(self):
        env = {"PATH": "/usr/bin:/bin", "DJANGO_DEBUG": "true", "DJANGO_SECRET_KEY": "x" * 50,
               "META_REVIEWER_EXPIRES_AT": "junk", "META_REVIEWER_MOBILE": "junk"}
        code = ("import django; django.setup(); from django.conf import settings; "
                "from apps.accounts import reviewer; print(settings.META_REVIEWER_SIGNIN_ENABLED, reviewer.config())")
        import sys
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env={**env, "DJANGO_SETTINGS_MODULE": "config.settings"})
        self.assertEqual(out.stdout.strip(), "False None", out.stderr)

    def test_ac1_email_code_sign_in_is_unaffected_for_the_reviewer_account(self):
        for on in (True, False):
            with override_settings(META_REVIEWER_SIGNIN_ENABLED=on):
                response = self.sign_in(EMAIL, client=self.client_class())
            self.assertEqual(response.status_code, 200)

    def test_ac2_environment_guard(self):
        for debug, name, allowed in (
            (False, "staging", True), (True, "", True), (True, "local", True),
            (False, "", False), (False, "local", False), (False, "production", False),
            (True, "production", False), (False, "stagingx", False), (True, "preview", False),
        ):
            cache.clear()
            with override_settings(DEBUG=debug, APP_ENVIRONMENT=name):
                response = self.request_code(client=self.client_class())
            self.assertEqual(response.status_code, 200 if allowed else 400, (debug, name))
            if not allowed:
                self.assert_refused(response)


class AccountCheckTests(ReviewerCase):
    def _member(self, **fields):
        other = Account.objects.create(email="store2@example.test")
        site = Site.objects.create(account=other, template=templates.SANTE, display_name="Other")
        values = {"site": site, "full_name": "M", "mobile": "+639000000001", "email": "m@example.test", **fields}
        return Member.objects.create(**values)

    def cases(self):
        def closed():
            Account.objects.filter(pk=self.account.pk).update(closed_at=timezone.now())

        def second_site():
            Site.objects.create(account=self.account, template=templates.SANTE, display_name="Two")

        def site_deleted():
            Site.objects.filter(pk=self.site.pk).update(deleted_at=timezone.now())

        def other_site_only():
            other = Account.objects.create(email="x@example.test")
            Site.objects.filter(pk=self.site.pk).update(account=other)

        def staff_user():
            User.objects.create_user(username="s", email=EMAIL.upper(), password="x")

        def admin_identity():
            user = User.objects.create_user(username="h", email="h@example.test", password="x")
            AdminIdentity.objects.create(user=user, email=EMAIL)

        def owner_link():
            member = self._member()
            Member.objects.filter(pk=member.pk).update(site=self.site)
            Site.objects.filter(pk=self.site.pk).update(owner_member=member)

        def no_owner_link():
            Site.objects.filter(pk=self.site.pk).update(owner_member=None)

        def invite():
            member = self._member()
            DistributorInvite.objects.create(site=member.site, username="u", mobile="+639000000002", email=EMAIL)

        return {
            "closed": (closed, "closed"),
            "second_site": (second_site, "site"),
            "site_deleted": (site_deleted, "site"),
            "other_site_only": (other_site_only, "site"),
            "staff_user": (staff_user, "staff"),
            "admin_identity": (admin_identity, "staff"),
            "member": (lambda: self._member(email=EMAIL), "member"),
            "member_alt": (lambda: self._member(alt_email=EMAIL), "member"),
            "owner_link": (owner_link, "member"),
            "no_owner_link": (no_owner_link, "member"),
            "invite": (invite, "member"),
        }

    def test_ac5_each_account_check_refuses_sign_in_and_ends_an_open_session(self):
        from django.db import transaction
        for name in self.cases():
            with self.subTest(name), transaction.atomic():
                cache.clear()
                client = self.signed_in_client()
                change, reason = self.cases()[name]
                change()
                self.assertEqual(self.get("/v1/me/", client).status_code, 401)
                self.assert_refused(self.request_code(client=self.client_class()))
                self.assertEqual(self.reasons()[-1], reason)
                transaction.set_rollback(True)


class SessionRuleTests(ReviewerCase):
    def test_ac7_switch_off_expiry_and_changed_settings_end_sessions_on_the_next_request(self):
        client = self.signed_in_client()
        for broken in (
            {"META_REVIEWER_SIGNIN_ENABLED": False},
            {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
            {"META_REVIEWER_ACCOUNT_ID": "acc_00000000000000000000"},
            {"META_REVIEWER_SITE_ID": "site_00000000000000000000"},
            {"META_REVIEWER_MOBILE_SECRET": ""},
            {"APP_ENVIRONMENT": "production"},
        ):
            with override_settings(**broken):
                self.assertEqual(self.get("/v1/me/", client).status_code, 401, broken)
                self.assertEqual(self.send("post", "/v1/auth/logout/", client=client).status_code, 401, broken)
        self.assertEqual(self.get("/v1/me/", client).status_code, 200)

    def test_ac7_the_session_never_outlives_the_expiry(self):
        expires = stamp(hours=2)
        with override_settings(META_REVIEWER_EXPIRES_AT=expires):
            self.signed_in_client()
        self.assertEqual(Session.objects.get().expires_at, parse_datetime(expires))
        cache.clear()
        with override_settings(META_REVIEWER_EXPIRES_AT=stamp(days=400)):
            self.signed_in_client()
        self.assertLess(Session.objects.latest("pk").expires_at, timezone.now() + timedelta(days=31))

    def test_ac8_two_reviewers_at_once_and_nothing_else_is_signed_out(self):
        ordinary = self.client_class()
        self.sign_in(EMAIL, client=ordinary)
        cache.clear()
        first, second = self.signed_in_client(), self.signed_in_client()
        for client in (ordinary, first, second):
            self.assertEqual(self.get("/v1/me/", client).status_code, 200)

    def test_ac6_no_user_agent_can_forge_or_hide_the_marker(self):
        for agent in (reviewer.MARKER, f"{reviewer.MARKER}Chrome/ iPhone", "x" * 500, "", None):
            self.assertFalse(device_label(agent).startswith(reviewer.MARKER))
        client = self.client_class()
        self.request_code(client=client, HTTP_USER_AGENT="x" * 500)
        label = Session.objects.get().device_label
        self.assertTrue(label.startswith(reviewer.MARKER))
        self.assertLessEqual(len(label), 80)

    def test_ac6_an_ordinary_session_on_the_reviewer_account_is_not_limited(self):
        client = self.client_class()
        self.sign_in(EMAIL, client=client)
        self.assertEqual(self.send("patch", "/v1/account/", {"name": "New"}, client=client).status_code, 200)

    def test_ac6_the_reviewer_session_cannot_change_the_account_and_can_sign_out(self):
        client = self.signed_in_client()
        response = self.send("patch", "/v1/account/", {"name": "New"}, client=client)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "forbidden")
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, "Reviewer")
        self.assertEqual(self.get("/v1/account/", client).status_code, 200)
        self.assertEqual(self.send("post", "/v1/auth/logout/", client=client).status_code, 204)
        self.assertEqual(self.get("/v1/me/", client).status_code, 401)

    def test_ac6_a_reviewer_session_cannot_finish_linking_a_sign_in(self):
        from django.test import RequestFactory

        from apps.accounts.api import finish_connect
        client = self.signed_in_client()
        session = Session.objects.get()
        request = RequestFactory().get("/v1/auth/google/callback/")
        request.META["HTTP_COOKIE"] = f"no_session={client.cookies['no_session'].value}"
        request.resolver_match = resolve("/v1/auth/google/callback/")
        fetch = mock.Mock(return_value="provider-user")
        started = {"state": "s", "session": session.public_id, "account": self.account.public_id}
        response = finish_connect(request, started, "google", "s", "code", "", fetch)
        self.assertEqual(response.status_code, 302)
        self.assertIn("failed", response["Location"])
        fetch.assert_not_called()
        self.assertEqual(ExternalIdentity.objects.count(), 0)


class MessengerAllowlistTests(ReviewerCase):
    def setUp(self):
        super().setUp()
        self.client_r = self.signed_in_client()
        self.base = f"/v1/sites/{self.site.public_id}/inquiries"

    def conversation(self, provider):
        ref = InquiryConversation.REF_PREFIX[provider] + "0123456789abcdef01234567"
        now = timezone.now()
        row = InquiryConversation.objects.create(
            site=self.site, provider=provider, external_id=ref, stores_history=True, display_name="Sample",
            status="open", unread=True, last_message_at=now, last_inbound_at=now,
        )
        InquiryMessage.objects.create(site=self.site, conversation=row, direction="in", sender_kind="customer",
                                      body="Hello", created_at=now)
        return ref

    def call(self, path, data=None, method="post"):
        return self.send(method, self.base + path, data, client=self.client_r)

    def test_ac6_messenger_reads_and_conversation_work_is_allowed(self):
        ref = self.conversation(InquiryConversation.MESSENGER)
        self.assertEqual(self.get(self.base + "/messenger/connection/", self.client_r).status_code, 200)
        self.assertEqual(self.get(self.base + "/messenger/start/", self.client_r).status_code, 302)
        self.assertEqual(self.get(self.base + "/messenger/pages/", self.client_r).status_code, 410)
        self.assertEqual(self.get(self.base + f"/conversations/{ref}/", self.client_r).status_code, 200)
        for action in ("read", "close", "reopen"):
            self.assertEqual(self.call(f"/conversations/{ref}/{action}/").status_code, 200, action)
        reply = self.call(f"/conversations/{ref}/reply/", {"text": "Hi", "idempotency_key": "abcdefgh1234"})
        self.assertNotEqual(reply.status_code, 403, reply.content)
        self.assertEqual(self.call("/messenger/connect/", {"page_id": "1"}).status_code, 410)
        self.assertEqual(self.call("/messenger/connection/", method="delete").status_code, 204)

    def test_ac6_sms_email_and_chat_conversations_cannot_be_written(self):
        for provider in (InquiryConversation.SMS, InquiryConversation.EMAIL, InquiryConversation.WEBCHAT):
            ref = self.conversation(provider)
            for action in ("reply", "read", "close", "reopen"):
                response = self.call(f"/conversations/{ref}/{action}/", {"text": "Hi", "idempotency_key": "abcdefgh1234"})
                self.assertEqual(response.status_code, 403, (provider, action))
        self.assertEqual(mail.outbox, [])
        self.assertFalse(InquiryMessage.objects.filter(direction="out").exists())

    def test_ac6_another_site_id_cannot_be_written(self):
        response = self.send("delete", "/v1/sites/site_other/inquiries/messenger/connection/", client=self.client_r)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(InquiryConnection.objects.count(), 0)


def registered_operations():
    """(method, path under /v1/, operation) of every route the API serves, read from its URL patterns."""
    seen = set()
    for pattern in api.urls[0]:
        closure = getattr(pattern.callback, "__closure__", None)
        view = closure[0].cell_contents if closure else None
        for operation in getattr(view, "operations", []):
            path = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", str(pattern.pattern))
            for method in operation.methods:
                if (method, path) not in seen:
                    seen.add((method, path))
                    yield method, path, operation


ALLOWED_WRITES = {
    ("POST", "sites/{site_id}/inquiries/messenger/connect/"),
    ("DELETE", "sites/{site_id}/inquiries/messenger/connection/"),
    ("POST", "sites/{site_id}/inquiries/conversations/{ref}/reply/"),
    ("POST", "sites/{site_id}/inquiries/conversations/{ref}/read/"),
    ("POST", "sites/{site_id}/inquiries/conversations/{ref}/close/"),
    ("POST", "sites/{site_id}/inquiries/conversations/{ref}/reopen/"),
    ("POST", "auth/logout/"),
}
# Writes with no session sign-in: anyone may call them, and they use no reviewer power. A new one
# must be added here on purpose.
PUBLIC_WRITES = {
    ("POST", "auth/email-code/request/"),
    ("POST", "auth/email-code/verify/"),
    ("POST", "auth/facebook/confirm-email/"),
    ("POST", "webhooks/facebook/data-deletion/"),
    ("POST", "webhooks/messenger/"),
    ("POST", "webhooks/messenger/deauthorize/"),
    ("POST", "webhooks/messenger/data-deletion/"),
    ("POST", "webhooks/email/inbound/"),
    ("POST", "webhooks/xendit/{webhook_key}/"),
    ("POST", "email/unsubscribe/{token}/"),
}
SAFE = ("GET", "HEAD", "OPTIONS")


def concrete(path, site_id):
    out = path.replace("{site_id}", site_id).replace("{ref}", "fm_0123456789abcdef01234567")
    while "{" in out:
        start, end = out.index("{"), out.index("}")
        out = out[:start] + "x" + out[end + 1:]
    return "/v1/" + out


class RouteWalkTests(ReviewerCase):
    """AC6: default deny. Every registered write route is walked, so a route added later is refused."""

    def writes(self):
        return [(m, p, op) for m, p, op in registered_operations() if m not in SAFE]

    def test_ac6_every_public_write_is_listed_and_every_other_needs_the_session(self):
        public = {(m, p) for m, p, op in self.writes() if not op.auth_callbacks}
        self.assertEqual(public - PUBLIC_WRITES, set())

    def test_ac6_the_gate_lets_only_the_allowlisted_writes_through(self):
        from django.test import RequestFactory
        writes = self.writes()
        self.assertGreater(len(writes), 100)
        passed = set()
        for method, path, _op in writes:
            url = concrete(path, self.site.public_id)
            request = RequestFactory().generic(method, url)
            request.resolver_match = resolve(url)
            if reviewer.request_allowed(request, reviewer.config()):
                passed.add((method, path))
        self.assertEqual(passed, ALLOWED_WRITES)

    @override_settings(
        BILLING_ENABLED=True, BILLING_BANK_TRANSFER_ENABLED=True, BILLING_REFERRALS_ENABLED=True,
        PAYMENT_METHODS_ENABLED=True, XENDIT_ENABLED=True, SANTE_SETTINGS_ENABLED=True, MEMBERS_ENABLED=True,
        PACK_ENABLED=True, SANTE_CATALOG_ENABLED=True, SANTE_AGREEMENT_ENABLED=True, INQUIRY_COMMENTS_ENABLED=True,
        INQUIRY_COMMENT_AUTOMATION_ENABLED=True, INQUIRY_SMS_ENABLED=True, SMS_GATEWAY_ENABLED=True,
        SMS_SITE_LINES_ENABLED=True, STORE_BULK_SMS_ENABLED=True, STORE_CONTACTS_ENABLED=True,
        SMS_CONTACTS_ENABLED=True, EMAIL_MARKETING_ENABLED=True,
    )
    def test_ac6_no_refused_write_handler_runs_over_http(self):
        client = self.signed_in_client()
        ran, statuses = [], {}
        for method, path, op in self.writes():
            if not op.auth_callbacks or (method, path) in ALLOWED_WRITES:
                continue

            def spy(*args, _key=(method, path), **kwargs):
                ran.append(_key)
                raise AssertionError("handler ran")

            with mock.patch.object(op, "view_func", spy):
                response = self.send(method.lower(), concrete(path, self.site.public_id), client=client)
            statuses.setdefault(response.status_code, []).append((method, path))
            # 403 from the gate, or 404 from a route whose switch is off and answers before sign-in.
            self.assertIn(response.status_code, (403, 404), (method, path, response.content))
        self.assertEqual(ran, [])
        self.assertGreater(len(statuses[403]), 130)


class AuditAndLimitTests(ReviewerCase):
    def test_ac9_use_and_refusals_are_recorded_without_the_number(self):
        self.signed_in_client()
        with override_settings(META_REVIEWER_EXPIRES_AT=stamp(days=-1)):
            self.assert_refused(self.request_code(client=self.client_class()))
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            self.assert_refused(self.request_code(client=self.client_class()))
        with override_settings(APP_ENVIRONMENT="production"):
            self.assert_refused(self.request_code(client=self.client_class()))
        events = list(AccountAuditEvent.objects.filter(account=self.account).values_list("event", "detail"))
        self.assertEqual([e for e, _ in events], ["reviewer_signin"] + ["reviewer_refused"] * 3)
        self.assertEqual(self.reasons(), ["expired", "off", "environment"])
        self.assertNotIn("9000000123", json.dumps(events))

    def test_ac10_attempts_are_limited_per_ip_with_the_same_answer(self):
        for _ in range(reviewer.IP_LIMIT):
            self.assert_refused(self.request_code(LOOKALIKE, client=self.client_class(), HTTP_X_REAL_IP="192.0.2.1"))
        self.assert_refused(self.request_code(client=self.client_class(), HTTP_X_REAL_IP="192.0.2.1"))
        self.assertEqual(self.reasons(), ["rate_limited"])
        # wrong numbers from one address never lock the reviewer out from another
        response = self.request_code(client=self.client_class(), HTTP_X_REAL_IP="192.0.2.2")
        self.assertEqual(response.status_code, 200)

    def test_ac10_successes_are_limited_per_hour(self):
        with mock.patch.object(reviewer, "SUCCESS_LIMIT", 2):
            for n in range(2):
                self.assertEqual(self.request_code(client=self.client_class()).status_code, 200)
            self.assert_refused(self.request_code(client=self.client_class()))
        self.assertEqual(self.reasons(), ["rate_limited"])

    def test_ac10_email_code_limits_are_untouched(self):
        for _ in range(reviewer.IP_LIMIT + 5):
            self.request_code(client=self.client_class())
        self.assertEqual(self.request_code("someone@example.test").status_code, 204)

    def test_ac11_the_number_is_in_no_log_response_cookie_session_or_openapi(self):
        with self.assertLogs(level="DEBUG") as logs:
            import logging
            logging.getLogger("security").warning("marker")
            client = self.signed_in_client()
            self.send("patch", "/v1/account/", {"name": "x"}, client=client)
            with mock.patch("apps.accounts.reviewer.start_session", side_effect=RuntimeError(NUMBER)):
                response = self.request_code(client=self.client_class())
        stored = list(Session.objects.values()) + list(AccountAuditEvent.objects.values())
        for text in ("\n".join(logs.output), response.content.decode(), str(stored),
                     self.get("/v1/account/", client).content.decode(),
                     self.get("/v1/openapi.json").content.decode(), str(client.cookies)):
            self.assertNotIn("9000000123", text)

    def test_ac13_no_migration_is_pending(self):
        from django.core.management import call_command
        call_command("makemigrations", "accounts", check=True, dry_run=True, verbosity=0)
