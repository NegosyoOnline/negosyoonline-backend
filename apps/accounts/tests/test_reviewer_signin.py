"""The designated-address sign-in for a reviewer (z8uq9myu18, rulings META-REVIEWER-EMAIL-NO-OTP
and META-REVIEWER-NEGOSYOONLINE-ONLY).

Every address here is made up. Each test names the acceptance point it proves (AC1 to AC13).
"""
import json
import re
import subprocess
import sys
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.core import mail
from django.core.cache import cache
from django.db import OperationalError
from django.test import RequestFactory, override_settings
from django.urls import URLResolver, get_resolver, resolve
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts import reviewer
from apps.accounts.models import Account, AccountAuditEvent, ExternalIdentity, Session
from apps.accounts.sessions import device_label
from apps.accounts.tests.base import ORIGIN, ApiTestCase
from apps.common.errors import ApiError
from apps.inquiries import messenger
from apps.inquiries.models import InquiryCommentSettings, InquiryConnection, InquiryConversation, InquiryMessage
from apps.inquiries.tests.test_messenger import PAGE_A, FakeMeta, messenger_on, switched_on
from apps.members.models import DistributorInvite, Member
from apps.operators.models import AdminIdentity, User
from apps.sites import templates
from apps.sites.models import Site, SiteBusinessProfile
from config.api import api

DESIGNATED = "kit.review@example.test"
SECRET_PART = "kit.review"  # must appear in no log, row or description
FORMS = (DESIGNATED, DESIGNATED.upper(), f"  {DESIGNATED.title()}  ")
LOOKALIKE = "kit.reviews@example.test"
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
        self.configure()

    def configure(self, **changes):
        values = {
            "META_REVIEWER_SIGNIN_ENABLED": True,
            "META_REVIEWER_EMAIL_SECRET": DESIGNATED,
            "META_REVIEWER_ACCOUNT_ID": self.account.public_id,
            "META_REVIEWER_SITE_ID": self.site.public_id,
            "META_REVIEWER_EXPIRES_AT": stamp(days=7),
            **changes,
        }
        patch = override_settings(**values)
        patch.enable()
        self.addCleanup(patch.disable)

    def request_code(self, value=DESIGNATED, client=None, **extra):
        return self.post(REQUEST, {"email": value}, client=client, **extra)

    def assert_refused(self, response):
        """The ordinary answer: a code is emailed and nothing is signed in."""
        self.assertEqual(response.status_code, 204, response.content)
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
    def test_ac3_every_spelling_of_the_address_signs_in_and_reaches_the_account(self):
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

    def test_ac4_other_values_answer_byte_for_byte_the_same_on_and_off(self):
        values = (
            LOOKALIKE, "kit.review+meta@example.test", "kitreview@example.test", "xkit.review@example.test",
            "kit.review@example.tests", "kit.review@sub.example.test", f"a {DESIGNATED}", f"<{DESIGNATED}>",
            f"mailto:{DESIGNATED}", f"{DESIGNATED},other@example.test", "\u212ait.review@example.test",
            "09000000123", "+639000000123", "abc", "",
        )
        for value in values:
            seen = []
            for on in (True, False):
                cache.clear()
                with override_settings(META_REVIEWER_SIGNIN_ENABLED=on):
                    r = self.request_code(value, client=self.client_class())
                seen.append((r.status_code, r.content, sorted(r.headers.items()), sorted(r.cookies.keys())))
            self.assertEqual(seen[0], seen[1], value)
            self.assertIn(seen[0][0], (204, 400), value)
        self.assertEqual(Session.objects.count(), 0)
        self.assertEqual(AccountAuditEvent.objects.count(), 0)

    def test_ac4_a_look_alike_address_is_not_signed_in_and_not_recorded(self):
        self.assert_refused(self.request_code(LOOKALIKE))
        self.assertEqual(AccountAuditEvent.objects.count(), 0)

    def test_ac3_the_address_may_be_the_accounts_own(self):
        with override_settings(META_REVIEWER_EMAIL_SECRET=EMAIL):
            self.assertEqual(self.request_code(EMAIL).json(), {"signed_in": True})
        self.assertEqual(mail.outbox, [])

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
        {"META_REVIEWER_EMAIL_SECRET": ""},
        {"META_REVIEWER_EMAIL_SECRET": "not-an-address"},
        {"META_REVIEWER_EMAIL_SECRET": f"{DESIGNATED},other@example.test"},
        {"META_REVIEWER_EMAIL_SECRET": "\u212ait.review@example.test"},
        {"META_REVIEWER_EMAIL_SECRET": "a" * 250 + "@example.test"},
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
               "META_REVIEWER_EXPIRES_AT": "junk", "META_REVIEWER_EMAIL": "junk"}
        code = ("import django; django.setup(); from django.conf import settings; "
                "from apps.accounts import reviewer; print(settings.META_REVIEWER_SIGNIN_ENABLED, reviewer.config())")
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
            self.assertEqual(response.status_code, 200 if allowed else 204, (debug, name))
            if not allowed:
                self.assert_refused(response)


    def test_ac2_production_needs_both_switches_and_the_second_does_nothing_elsewhere(self):
        for name in ("staging", "production", "local", "", "preview"):
            for debug in (False, True):
                for main in (False, True):
                    for second in (False, True):
                        usable = main and (
                            name == "staging" or (name == "production" and second) or (debug and name in ("", "local"))
                        )
                        with self.subTest(name=name, debug=debug, main=main, second=second), override_settings(
                            APP_ENVIRONMENT=name, DEBUG=debug, META_REVIEWER_SIGNIN_ENABLED=main,
                            META_REVIEWER_PRODUCTION_ENABLED=second,
                        ):
                            self.assertEqual(not reviewer.config().refusal, usable)

    def test_ac2_on_production_it_signs_in_and_ends_when_the_second_switch_goes_off(self):
        with override_settings(APP_ENVIRONMENT="production", META_REVIEWER_PRODUCTION_ENABLED=True):
            client = self.signed_in_client()
            self.assertEqual(self.get("/v1/me/", client).status_code, 200)
        with override_settings(APP_ENVIRONMENT="production"):
            self.assertEqual(self.get("/v1/me/", client).status_code, 401)

    def test_ac2_the_second_switch_is_exactly_1_and_off_by_default(self):
        code = ("import django; django.setup(); from django.conf import settings; "
                "print(settings.META_REVIEWER_PRODUCTION_ENABLED)")
        env = {"PATH": "/usr/bin:/bin", "DJANGO_DEBUG": "true", "DJANGO_SECRET_KEY": "x" * 50,
               "DJANGO_SETTINGS_MODULE": "config.settings"}
        for value, expected in ((None, "False"), ("", "False"), ("true", "False"), (" 1", "False"), ("1", "True")):
            extra = {} if value is None else {"META_REVIEWER_PRODUCTION_ENABLED": value}
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**env, **extra})
            self.assertEqual(out.stdout.strip(), expected, (value, out.stderr))


class AccountCheckTests(ReviewerCase):
    def _member(self, **fields):
        other = Account.objects.create(email="store2@example.test")
        site = Site.objects.create(account=other, template=templates.SANTE, display_name="Other")
        values = {"site": site, "full_name": "M", "mobile": "+639000000001", "email": "m@example.test", **fields}
        return Member.objects.create(**values)

    def cases(self, address):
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
            User.objects.create_user(username="s", email=address.upper(), password="x")

        def admin_identity():
            user = User.objects.create_user(username="h", email="h@example.test", password="x")
            AdminIdentity.objects.create(user=user, email=address)

        def owner_link():
            member = self._member()
            Member.objects.filter(pk=member.pk).update(site=self.site)
            Site.objects.filter(pk=self.site.pk).update(owner_member=member)

        def owner_link_on_a_removed_site():
            site = Site.objects.create(account=self.account, template=templates.SANTE, display_name="Old",
                                       deleted_at=timezone.now())
            Site.objects.filter(pk=site.pk).update(owner_member=self._member())

        def invite():
            member = self._member()
            DistributorInvite.objects.create(site=member.site, username="u", mobile="+639000000002", email=address)

        return {
            "closed": (closed, "closed"),
            "second_site": (second_site, "site"),
            "site_deleted": (site_deleted, "site"),
            "other_site_only": (other_site_only, "site"),
            "staff_user": (staff_user, "staff"),
            "admin_identity": (admin_identity, "staff"),
            "member": (lambda: self._member(email=address), "member"),
            "member_alt": (lambda: self._member(alt_email=address), "member"),
            "owner_link": (owner_link, "member"),
            "owner_link_on_a_removed_site": (owner_link_on_a_removed_site, "member"),
            "invite": (invite, "member"),
            "other_account": (lambda: Account.objects.create(email=DESIGNATED), "account"),
        }

    def test_ac5_each_account_check_refuses_sign_in_and_ends_an_open_session(self):
        from django.db import transaction
        for name, address in ((n, a) for a in (EMAIL, DESIGNATED) for n in self.cases(a)):
            with self.subTest(name, address=address), transaction.atomic():
                cache.clear()
                client = self.signed_in_client()
                change, reason = self.cases(address)[name]
                change()
                self.assertEqual(self.get("/v1/me/", client).status_code, 401)
                self.assert_refused(self.request_code(client=self.client_class()))
                self.assertEqual(self.reasons()[-1], reason)
                transaction.set_rollback(True)

    def test_ac5_the_reviewer_account_may_use_the_designated_address(self):
        Account.objects.filter(pk=self.account.pk).update(email=DESIGNATED)
        self.signed_in_client()

    def test_ac5_the_account_checks_stay_at_seven_queries(self):
        account, cfg = self.account, reviewer.config()
        with self.assertNumQueries(7):
            self.assertEqual(reviewer.account_refusal(account, cfg), "")


class SessionRuleTests(ReviewerCase):
    def test_ac7_switch_off_expiry_and_changed_settings_end_sessions_on_the_next_request(self):
        for broken in (
            {"META_REVIEWER_SIGNIN_ENABLED": False},
            {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
            {"META_REVIEWER_ACCOUNT_ID": "acc_00000000000000000000"},
            {"META_REVIEWER_SITE_ID": "site_00000000000000000000"},
            {"META_REVIEWER_EMAIL_SECRET": ""},
            {"APP_ENVIRONMENT": "production"},
        ):
            cache.clear()
            client = self.signed_in_client()
            with override_settings(**broken):
                self.assertEqual(self.get("/v1/me/", client).status_code, 401, broken)
                self.assertEqual(self.send("post", "/v1/auth/logout/", client=client).status_code, 401, broken)
            self.assertEqual(self.get("/v1/me/", client).status_code, 401, broken)
        self.assertFalse(Session.objects.filter(revoked_at__isnull=True).exists())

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
        self.assertEqual(self.get("/v1/account/", client).status_code, 403)
        self.assertEqual(self.send("post", "/v1/auth/logout/", client=client).status_code, 204)
        self.assertEqual(self.get("/v1/me/", client).status_code, 401)

    def test_ac6_a_reviewer_session_cannot_finish_linking_a_sign_in(self):

        from apps.accounts.api import finish_connect
        client = self.signed_in_client()
        session = Session.objects.get()
        request = RequestFactory().get("/v1/auth/google/callback/")
        request.META["HTTP_COOKIE"] = f"no_session={client.cookies['no_session'].value}"
        request.resolver_match = resolve("/v1/auth/google/callback/")
        fetch = mock.Mock(return_value="provider-user")
        started = {"state": "s", "session": session.public_id, "account": self.account.public_id}
        with self.assertRaises(ApiError) as refused:  # the callback is not on its list
            finish_connect(request, started, "google", "s", "code", "", fetch)
        self.assertEqual(refused.exception.status, 403)
        fetch.assert_not_called()
        self.assertEqual(ExternalIdentity.objects.count(), 0)


class RevokeOnRefusalTests(ReviewerCase):
    """META-LOGIN-REVOKE-ON-REFUSAL: a reviewer session that fails its check is revoked there and then."""

    def setUp(self):
        super().setUp()
        self.ordinary = self.client_class()
        self.sign_in(EMAIL, client=self.ordinary)
        self.ordinary_session = Session.objects.get()
        cache.clear()
        self.reviewing = self.signed_in_client()
        self.session = Session.objects.exclude(pk=self.ordinary_session.pk).get()

    def revoked_at(self, session):
        return Session.objects.values_list("revoked_at", flat=True).get(pk=session.pk)

    def me(self, client):
        return self.get("/v1/me/", client).status_code

    def both(self, first, second):
        return "; ".join(f"no_session={client.cookies['no_session'].value}" for client in (first, second))

    def off(self):
        return override_settings(META_REVIEWER_SIGNIN_ENABLED=False)

    def test_off_one_request_on_again_the_session_stays_refused(self):
        with self.off():
            self.assertEqual(self.me(self.reviewing), 401)
        self.assertIsNotNone(self.revoked_at(self.session))
        self.assertEqual(self.me(self.reviewing), 401)

    def test_a_past_expiry_then_a_future_one_does_not_bring_the_session_back(self):
        with override_settings(META_REVIEWER_EXPIRES_AT=stamp(seconds=-1)):
            self.assertEqual(self.me(self.reviewing), 401)
        with override_settings(META_REVIEWER_EXPIRES_AT=stamp(days=30)):
            self.assertEqual(self.me(self.reviewing), 401)

    def test_a_failed_account_check_that_is_put_right_does_not_bring_the_session_back(self):
        second = Site.objects.create(account=self.account, template=templates.SANTE, display_name="Two")
        self.assertEqual(self.me(self.reviewing), 401)
        second.delete()
        self.assertEqual(self.me(self.reviewing), 401)

    def test_an_ordinary_session_on_the_same_account_is_not_revoked(self):
        with self.off():
            self.assertEqual(self.me(self.reviewing), 401)
            self.assertEqual(self.me(self.ordinary), 200)
        self.assertIsNone(self.revoked_at(self.ordinary_session))

    def test_both_cookies_in_one_request_revoke_the_reviewer_session_only(self):
        with self.off():
            response = self.client_class().get(
                "/v1/me/", secure=True, HTTP_COOKIE=self.both(self.reviewing, self.ordinary)
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("inbox_only", response.json())
        self.assertIsNotNone(self.revoked_at(self.session))
        self.assertIsNone(self.revoked_at(self.ordinary_session))

    def test_the_revocation_stays_when_the_request_then_rolls_back(self):
        from django.db import connection, transaction

        def fail(*args, **kwargs):
            with transaction.atomic():
                raise ApiError("invalid_request", "No.")

        self.assertFalse(connection.settings_dict["ATOMIC_REQUESTS"])  # the sign-in step is in no transaction
        with self.off(), mock.patch("apps.accounts.api.services.update_account", side_effect=fail):
            response = self.client_class().patch(
                "/v1/account/", data=json.dumps({"name": "New"}), content_type="application/json", secure=True,
                HTTP_ORIGIN=ORIGIN, HTTP_COOKIE=self.both(self.reviewing, self.ordinary),
            )
        self.assertEqual(response.status_code, 400)
        self.assertIsNotNone(self.revoked_at(self.session))

    def test_a_403_from_the_allowlist_does_not_revoke(self):
        response = self.send("patch", "/v1/account/", {"name": "New"}, client=self.reviewing)
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.revoked_at(self.session))
        self.assertEqual(self.me(self.reviewing), 200)

    def test_the_live_feed_revokes_a_refused_session_and_not_a_valid_one(self):
        url = f"/v1/sites/{self.site.public_id}/inquiries/stream/"
        self.assertEqual(self.get(url, self.reviewing).status_code, 403)
        self.assertIsNone(self.revoked_at(self.session))
        with self.off():
            self.assertEqual(self.get(url, self.reviewing).status_code, 401)
        self.assertIsNotNone(self.revoked_at(self.session))
        self.assertEqual(self.me(self.reviewing), 401)

    def test_an_error_while_checking_is_not_a_refusal(self):
        self.reviewing.raise_request_exception = False
        with mock.patch("apps.accounts.reviewer.account_refusal", side_effect=OperationalError("down")):
            self.assertEqual(self.me(self.reviewing), 500)
        self.assertIsNone(self.revoked_at(self.session))
        self.assertEqual(self.me(self.reviewing), 200)

    def test_known_limit_a_session_that_made_no_request_while_off_works_again(self):
        with self.off():
            pass
        self.assertEqual(self.me(self.reviewing), 200)

    def test_a_full_email_code_sign_in_ends_every_session_of_the_account(self):
        with self.off():
            self.assertEqual(self.sign_in(EMAIL, client=self.client_class()).status_code, 200)
        self.assertIsNotNone(self.revoked_at(self.session))
        self.assertIsNotNone(self.revoked_at(self.ordinary_session))
        self.assertEqual(self.me(self.reviewing), 401)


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
        latest = self.get(self.base + "/messenger/latest-post/", self.client_r)
        self.assertEqual((latest.status_code, latest.json()), (200, {"status": "unavailable", "post": None}))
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


@override_settings(SMS_GATEWAY_ENABLED=True, INQUIRY_SMS_ENABLED=True, EMAIL_MARKETING_ENABLED=True,
                   INQUIRY_WEBCHAT_ENABLED=True, INQUIRY_CONTACT_INBOX_ENABLED=True)
class DashInboxTests(ReviewerCase):
    """The dash Inbox of a reviewer session: the site list says it is here, and it holds Messenger alone."""

    def setUp(self):
        super().setUp()
        SiteBusinessProfile.objects.create(site=self.site, business_name="Test Store")
        self.refs = {}
        now = timezone.now()
        for provider in (InquiryConversation.MESSENGER, InquiryConversation.SMS, InquiryConversation.EMAIL,
                         InquiryConversation.WEBCHAT):
            ref = self.refs[provider] = InquiryConversation.REF_PREFIX[provider] + "0123456789abcdef01234567"
            InquiryConversation.objects.create(
                site=self.site, provider=provider, external_id=ref, stores_history=True, display_name="Sample",
                status="open", unread=True, last_message_at=now, last_inbound_at=now,
            )

    def ordinary_client(self):
        client = self.client_class()
        self.sign_in(EMAIL, client=client)
        return client

    def inbox(self, client, path):
        return self.get(f"/v1/sites/{self.site.public_id}/inquiries/{path}", client)

    def listed(self, client, query):
        response = self.inbox(client, "conversations/" + query)
        self.assertEqual(response.status_code, 200, response.content)
        return sorted(item["ref"] for item in response.json()["items"])

    def site_items(self, client):
        return self.get("/v1/sites/", client).json()["items"]

    def test_only_a_reviewer_session_is_told_the_inbox_is_here(self):
        ordinary = self.ordinary_client()
        before = self.get("/v1/sites/", ordinary).content
        self.assertNotIn(b"inbox_here", before)
        cache.clear()
        item, = self.site_items(self.signed_in_client())
        self.assertIs(item.pop("inbox_here"), True)
        self.assertEqual([item], self.site_items(ordinary))
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            self.assertEqual(self.get("/v1/sites/", ordinary).content, before)

    def test_me_says_inbox_only_to_a_reviewer_session_alone(self):
        ordinary = self.ordinary_client()
        before = self.get("/v1/me/", ordinary).content
        self.assertEqual(list(json.loads(before)), ["account"])  # absent, not false
        cache.clear()
        reviewing = self.signed_in_client()
        answer = self.get("/v1/me/", reviewing).json()
        self.assertIs(answer.pop("inbox_only"), True)
        self.assertEqual(answer, self.get("/v1/me/", ordinary).json())
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            self.assertEqual(self.get("/v1/me/", ordinary).content, before)
            self.assertEqual(self.get("/v1/me/", reviewing).status_code, 401)

    def test_the_reviewer_lists_and_counts_messenger_only(self):
        client = self.signed_in_client()
        for query in ("", "?channel=", "?channel=nosms"):
            with self.subTest(query=query):
                self.assertEqual(self.listed(client, query), [self.refs[InquiryConversation.MESSENGER]])
                self.assertEqual(self.inbox(client, "unread/" + query).json(), {"count": 1})
        for channel, status in (("sms", 403), ("email", 403), ("messenger", 422), ("bogus", 422)):
            for path in ("conversations/", "unread/"):
                with self.subTest(path=path, channel=channel):
                    self.assertEqual(self.inbox(client, f"{path}?channel={channel}").status_code, status)

    def test_an_ordinary_owner_session_keeps_every_channel(self):
        client = self.ordinary_client()
        self.assertEqual(self.listed(client, ""), sorted(self.refs.values()))
        self.assertEqual(self.inbox(client, "unread/").json(), {"count": 4})
        self.assertEqual(self.inbox(client, "conversations/?channel=messenger").status_code, 422)


@switched_on
@messenger_on
@override_settings(INQUIRY_COMMENTS_ENABLED=True, META_COMMENTS_CONFIG_ID="")
class NoCommentsForReviewerTests(ReviewerCase):
    """A reviewer's Page connect never turns on Facebook comment collection."""

    def setUp(self):
        super().setUp()
        self.meta = FakeMeta()
        self.meta.permissions += list(messenger.COMMENT_PERMISSIONS)  # granted earlier
        patch = mock.patch.object(messenger, "_transport", self.meta)
        patch.start()
        self.addCleanup(patch.stop)
        self.base = f"/v1/sites/{self.site.public_id}/inquiries/messenger/"

    def ordinary_client(self):
        client = self.client_class()
        self.sign_in(EMAIL, client=client)
        return client

    def start(self, client):
        response = self.get(self.base + "start/?comments=1", client)
        self.assertEqual(response.status_code, 302, response.content)
        return parse_qs(urlparse(response["Location"]).query)

    def callback(self, client, state):
        response = self.get(f"/v1/inquiries/messenger/callback/?code=c&state={state}", client)
        self.assertEqual(response["Location"].split("?")[1], "messenger=pick")

    def connect(self, client):
        response = self.send("post", self.base + "connect/", {"page_id": PAGE_A}, client=client)
        self.assertEqual(response.status_code, 200, response.content)
        form, = [f for m, p, _, f, _ in self.meta.calls if m == "POST" and p.endswith("/subscribed_apps")]
        return form["subscribed_fields"].split(",")

    def test_start_does_not_ask_a_reviewer_for_the_comment_permissions(self):
        query = self.start(self.signed_in_client())
        for permission in messenger.COMMENT_PERMISSIONS:
            self.assertNotIn(permission, query["scope"][0])

    def test_a_reviewer_missing_the_comment_permissions_still_gets_a_pick_list(self):
        client = self.signed_in_client()
        self.meta.permissions = [p for p in self.meta.permissions if p not in messenger.COMMENT_PERMISSIONS]
        self.callback(client, self.start(client)["state"][0])

    def test_a_reviewer_connects_without_comments_though_the_permissions_are_granted(self):
        client = self.signed_in_client()
        self.callback(client, self.start(client)["state"][0])
        self.assertNotIn(messenger.FEED_FIELD, self.connect(client))
        self.assertEqual(InquiryCommentSettings.objects.count(), 0)

    def test_a_reviewer_gets_no_comments_from_a_pick_list_the_owner_made(self):
        owner = self.ordinary_client()
        self.callback(owner, self.start(owner)["state"][0])  # the pick list is kept per account and site
        reviewing = self.signed_in_client()
        self.assertNotIn(messenger.FEED_FIELD, self.connect(reviewing))
        self.assertEqual(InquiryCommentSettings.objects.count(), 0)

    def test_a_reviewers_connect_marks_an_existing_comment_setting_not_subscribed(self):
        InquiryCommentSettings.objects.create(
            site=self.site, feed_subscribed=True, page_id=PAGE_A, subscribed_at=timezone.now())
        client = self.signed_in_client()
        self.callback(client, self.start(client)["state"][0])
        self.assertNotIn(messenger.FEED_FIELD, self.connect(client))
        row = InquiryCommentSettings.objects.get()
        self.assertEqual((row.site, row.feed_subscribed, row.page_id), (self.site, False, ""))

    def test_a_reviewers_callback_does_not_take_comments_from_the_owners_later_connect(self):
        owner = self.ordinary_client()
        self.callback(owner, self.start(owner)["state"][0])
        reviewing = self.signed_in_client()
        self.callback(reviewing, self.start(reviewing)["state"][0])  # replaces the shared pick list
        self.assertIn(messenger.FEED_FIELD, self.connect(owner))
        self.assertIs(InquiryCommentSettings.objects.get(site=self.site).feed_subscribed, True)

    def test_a_reviewer_finishing_the_owners_comments_start_is_not_asked_for_the_permissions(self):
        state = self.start(self.ordinary_client())["state"][0]
        self.meta.permissions = [p for p in self.meta.permissions if p not in messenger.COMMENT_PERMISSIONS]
        self.callback(self.signed_in_client(), state)

    def test_an_ordinary_owner_still_gets_comments(self):
        client = self.ordinary_client()
        query = self.start(client)
        for permission in messenger.COMMENT_PERMISSIONS:
            self.assertIn(permission, query["scope"][0])
        self.callback(client, query["state"][0])
        self.assertIn(messenger.FEED_FIELD, self.connect(client))
        self.assertIs(InquiryCommentSettings.objects.get(site=self.site).feed_subscribed, True)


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


_V1 = "sites/{site_id}/inquiries/"
# Every read a reviewer's owner session may make. Anything else is a 403.
ALLOWED_READS = {
    "me/", "sites/", "account/setup/", "inquiries/messenger/callback/",
    _V1 + "channels/", _V1 + "messenger/start/", _V1 + "messenger/pages/", _V1 + "messenger/connection/",
    _V1 + "messenger/latest-post/", _V1 + "conversations/", _V1 + "unread/", _V1 + "conversations/{ref}/",
}
# Reads with no session sign-in: anyone may make them. A new one must be added here on purpose.
PUBLIC_READS = {
    "referrals/{code}/", "auth/google/start/", "auth/google/callback/", "auth/facebook/start/",
    "auth/facebook/callback/", "webhooks/facebook/data-deletion/{code}/", "plan/", "public/sites/by-host/",
    "email/unsubscribe/{token}/", "webhooks/messenger/", "webhooks/messenger/data-deletion/{code}/",
}
STREAM = "v1/sites/<str:site_id>/inquiries/stream/"
# The /v1/ routes that are plain Django views, not API operations: the live feed, the API's own
# description and the not-found catch-all.
PLAIN_ROUTES = {STREAM, "v1/openapi.json", "v1/docs", "v1/", "^v1/"}
EVERY_SWITCH = dict(
    BILLING_ENABLED=True, BILLING_BANK_TRANSFER_ENABLED=True, BILLING_REFERRALS_ENABLED=True,
    PAYMENT_METHODS_ENABLED=True, XENDIT_ENABLED=True, SANTE_SETTINGS_ENABLED=True, MEMBERS_ENABLED=True,
    PACK_ENABLED=True, SANTE_CATALOG_ENABLED=True, SANTE_AGREEMENT_ENABLED=True, INQUIRY_COMMENTS_ENABLED=True,
    INQUIRY_COMMENT_AUTOMATION_ENABLED=True, INQUIRY_SMS_ENABLED=True, SMS_GATEWAY_ENABLED=True,
    SMS_SITE_LINES_ENABLED=True, STORE_BULK_SMS_ENABLED=True, STORE_CONTACTS_ENABLED=True,
    SMS_CONTACTS_ENABLED=True, EMAIL_MARKETING_ENABLED=True,
)


def url_routes(patterns=None, prefix=""):
    """Every route in the URL configuration, as `resolver_match.route` names it."""
    for pattern in get_resolver().url_patterns if patterns is None else patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from url_routes(pattern.url_patterns, route)
        else:
            yield route


def api_route(path):
    return "v1/" + path.replace("{", "<").replace("}", ">")


class ReadWalkTests(ReviewerCase):
    """AC6 for reads: default deny. Every owner route is walked, so a route added later is refused."""

    def reads(self):
        return [(path, op) for method, path, op in registered_operations() if method == "GET"]

    def test_ac6_the_configuration_has_no_unknown_route(self):
        operations = {api_route(path) for _m, path, _op in registered_operations()}
        plain = {r for r in url_routes() if r.lstrip("^").startswith("v1/")
                 and re.sub(r"<(?:\w+:)?(\w+)>", r"<\1>", r) not in operations}
        plain |= {r for r in url_routes() if r.startswith("v1/") and "<str:" in r}
        self.assertEqual(plain - PLAIN_ROUTES, set())  # v1/docs exists only with DEBUG
        self.assertIn(STREAM, plain)

    def test_ac6_every_public_read_is_listed(self):
        public = {path for path, op in self.reads() if not op.auth_callbacks}
        # The Messenger callback has no sign-in step of its own but asks who is signed in.
        self.assertEqual(public - {"inquiries/messenger/callback/"} - PUBLIC_READS, set())

    def test_ac6_the_gate_lets_only_the_allowlisted_reads_through(self):
        paths = {path for _m, path, _op in registered_operations()}
        self.assertGreater(len(paths), 150)
        urls = {path: concrete(path, self.site.public_id) for path in paths}
        urls["stream"] = f"/v1/sites/{self.site.public_id}/inquiries/stream/"
        for method, expected in (("GET", ALLOWED_READS), ("HEAD", set())):
            passed = set()
            for path, url in urls.items():
                request = RequestFactory().generic(method, url)
                request.resolver_match = resolve(url)
                if reviewer.request_allowed(request, reviewer.config()):
                    passed.add(path)
            self.assertEqual(passed, expected, method)

    @override_settings(**EVERY_SWITCH)
    def test_ac6_no_refused_read_handler_runs_over_http(self):
        client = self.signed_in_client()
        ran, refused = [], 0
        for path, op in self.reads():
            if not op.auth_callbacks or path in ALLOWED_READS:
                continue

            def spy(*args, _path=path, **kwargs):
                ran.append(_path)
                raise AssertionError("handler ran")

            with mock.patch.object(op, "view_func", spy):
                response = self.get(concrete(path, self.site.public_id), client)
            # 403 from the gate, or 404 from a route whose switch is off and answers before sign-in.
            self.assertIn(response.status_code, (403, 404), (path, response.content))
            refused += response.status_code == 403
        self.assertEqual(ran, [])
        self.assertGreater(refused, 60)

    @override_settings(**EVERY_SWITCH, REDIS_URL="")
    def test_ac6_contacts_orders_members_billing_bulk_comments_and_the_live_feed_are_refused(self):
        client = self.signed_in_client()
        base = f"/v1/sites/{self.site.public_id}"
        for path in (
            "/contacts/", "/contacts/status/", "/pack/journey/prospects/", "/inquiries/sms/bulk/batches/",
            "/inquiries/sms/bulk/scheduled/", "/email/bulk/", "/inquiries/comments/", "/inquiries/comments/status/",
            "/pack/orders/", "/members/", "/members/distributors/", "/billing/", "/billing/payments/",
            "/inquiries/stream/",
        ):
            with self.subTest(path=path):
                response = self.get(base + path, client)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "forbidden"))

    def test_ac6_another_site_id_cannot_be_read(self):
        client = self.signed_in_client()
        base = "/v1/sites/site_other/inquiries/"
        for path in ("channels/", "messenger/connection/", "messenger/latest-post/", "messenger/pages/",
                     "messenger/start/", "conversations/", "unread/", "conversations/fm_0123456789abcdef01234567/", "stream/"):
            with self.subTest(path=path):
                self.assertEqual(self.get(base + path, client).status_code, 403)

    def test_ac6_the_allowlisted_reads_answer_and_preflight_still_works(self):
        SiteBusinessProfile.objects.create(site=self.site, business_name="Test Store")  # every real Site has one
        client = self.signed_in_client()
        base = f"/v1/sites/{self.site.public_id}/inquiries/"
        for url in ("/v1/me/", "/v1/sites/", "/v1/account/setup/", base + "channels/", base + "conversations/",
                    base + "unread/", base + "messenger/connection/", base + "messenger/latest-post/"):
            with self.subTest(url=url):
                self.assertEqual(self.get(url, client).status_code, 200)
        preflight = client.options("/v1/me/", secure=True, HTTP_ORIGIN=ORIGIN,
                                   HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET")
        self.assertLess(preflight.status_code, 300)

    @override_settings(**EVERY_SWITCH, REDIS_URL="")
    def test_ac6_an_ordinary_owner_session_reads_as_before(self):
        client = self.client_class()
        self.sign_in(EMAIL, client=client)
        base = f"/v1/sites/{self.site.public_id}"
        for path in ("/contacts/status/", "/pack/journey/prospects/", "/billing/", "/members/"):
            with self.subTest(path=path):
                self.assertNotEqual(self.get(base + path, client).status_code, 403)
        stream = self.get(base + "/inquiries/stream/", client)
        self.assertEqual((stream.status_code, stream.json()["error"]["code"]), (503, "stream_unavailable"))


class AuditAndLimitTests(ReviewerCase):
    def test_ac9_use_and_refusals_are_recorded_without_the_number(self):
        self.signed_in_client()
        with override_settings(META_REVIEWER_EXPIRES_AT=stamp(days=-1)):
            self.assert_refused(self.request_code(client=self.client_class()))
        cache.clear()
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            self.assert_refused(self.request_code(client=self.client_class()))
        cache.clear()
        with override_settings(APP_ENVIRONMENT="production"):
            self.assert_refused(self.request_code(client=self.client_class()))
        events = list(AccountAuditEvent.objects.filter(account=self.account).values_list("event", "detail"))
        self.assertEqual([e for e, _ in events], ["reviewer_signin"] + ["reviewer_refused"] * 3)
        self.assertEqual(self.reasons(), ["expired", "off", "environment"])
        self.assertNotIn(SECRET_PART, json.dumps(events))

    def test_ac10_attempts_are_limited_per_ip_with_the_same_answer(self):
        for n in range(reviewer.IP_LIMIT):
            self.assert_refused(self.request_code(f"x{n}@example.test", client=self.client_class(),
                                                  HTTP_X_REAL_IP="192.0.2.1"))
        self.assert_refused(self.request_code(client=self.client_class(), HTTP_X_REAL_IP="192.0.2.1"))
        self.assertEqual(self.reasons(), ["rate_limited"])
        # wrong addresses from one IP never lock the reviewer out from another
        response = self.request_code(client=self.client_class(), HTTP_X_REAL_IP="192.0.2.2")
        self.assertEqual(response.status_code, 200)

    def test_ac10_successes_are_limited_per_hour(self):
        with mock.patch.object(reviewer, "SUCCESS_LIMIT", 2):
            for n in range(2):
                self.assertEqual(self.request_code(client=self.client_class()).status_code, 200)
            self.assert_refused(self.request_code(client=self.client_class()))
        self.assertEqual(self.reasons(), ["rate_limited"])

    def test_ac10_going_over_the_limit_leaves_ordinary_sign_in_alone(self):
        for _ in range(reviewer.IP_LIMIT + 5):
            cache.delete_many([f"account-code:cooldown:signin:{DESIGNATED}"])
            self.request_code(client=self.client_class())
        self.assertEqual(self.request_code("someone@example.test").status_code, 204)

    def test_ac10_only_email_shaped_values_count_and_only_while_usable(self):
        def many(value):
            for n in range(reviewer.IP_LIMIT + 2):
                self.request_code(value.format(n), client=self.client_class())

        many("abc{}")
        for broken in ({"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
                       {"APP_ENVIRONMENT": "production"}, {"META_REVIEWER_EMAIL_SECRET": ""}):
            cache.delete_many(["account-code:ip-hour:any:127.0.0.1"])
            with override_settings(**broken):
                many("y{}@example.test")
        self.assertEqual(self.request_code(client=self.client_class()).status_code, 200)

    def test_ac10_a_redis_failure_leaves_ordinary_sign_in_alone(self):
        with mock.patch("apps.accounts.reviewer.throttle") as broken:
            broken.hit.side_effect = ConnectionError("down")
            self.assert_refused(self.request_code("someone@example.test", client=self.client_class()))
            self.assert_refused(self.request_code(client=self.client_class()))
        self.assertEqual([m.to for m in mail.outbox], [["someone@example.test"], [DESIGNATED]])
        self.assertEqual(Session.objects.count(), 0)

    def test_ac11_the_address_is_in_no_log_response_cookie_session_or_openapi(self):
        with self.assertLogs(level="DEBUG") as logs:
            import logging
            logging.getLogger("security").warning("marker")
            client = self.signed_in_client()
            self.send("patch", "/v1/account/", {"name": "x"}, client=client)
            with mock.patch("apps.accounts.reviewer.start_session", side_effect=RuntimeError(DESIGNATED)):
                response = self.request_code(client=self.client_class())
        stored = list(Session.objects.values()) + list(AccountAuditEvent.objects.values())
        for text in ("\n".join(logs.output), response.content.decode(), str(stored),
                     self.get("/v1/account/", client).content.decode(),
                     self.get("/v1/openapi.json").content.decode(), str(client.cookies)):
            self.assertNotIn(SECRET_PART, text)

    def test_ac13_no_migration_is_pending(self):
        from django.core.management import call_command
        call_command("makemigrations", "accounts", check=True, dry_run=True, verbosity=0)
