"""The staff routes under /staff/v1/ on the hq host: off by default, one origin, today's cookies."""
import json
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from apps.notifications.models import EmailMessage
from apps.operators import audit, checks, hq_auth, two_step
from apps.operators.models import (
    AdminIdentity, AdminSession, AdminSignInChallenge, OperatorAuditEntry,
)
from apps.operators.tests.base import EMAIL, HQ, OTHER
from apps.operators.tests.test_hq import PRE, SESSION, HqTestCase

STAFF = "https://hq-app.example.test"
PATHS = (
    ("POST", "/staff/v1/sign-in/"),
    ("POST", "/staff/v1/sign-in/code/"),
    ("POST", "/staff/v1/sign-in/verify/"),
    ("POST", "/staff/v1/sign-out/"),
    ("GET", "/staff/v1/me/"),
    ("GET", "/staff/v1/console/"),
)
BAD_ORIGINS = (
    "hq-app.example.test",                    # no scheme
    "http://hq-app.example.test",             # not https
    "https://hq-app.example.test/",           # a trailing slash
    "https://hq-app.example.test:8443",       # a port
    "https://hq-app.example.test/sign-in",    # a path
    "https://HQ-APP.example.test",            # upper case
    "https://user@hq-app.example.test",       # a user
    "https://*.example.test",                 # a pattern
    "https://hq.example.test",                # the hq host itself
    "https://hq-app.vercel.app",              # another parent: the cookie would not be sent
    "https://app.hq.example.test",            # not a sibling of the hq host
    "https://dash.example.test",              # the dashboard
    "https://www.example.test",               # the public site
    "https://extra.example.test",             # an API origin
)
on_staff = override_settings(HQ_STAFF_ORIGIN=STAFF)


class StaffOriginCheckTests(HqTestCase):
    @on_staff
    def test_a_good_origin_passes_the_check(self):
        self.assertEqual(checks.staff_origin_problem(), "")
        self.assertEqual(checks.active_staff_origin(), STAFF)
        self.assertEqual(checks.check_staff_origin(None), [])

    def test_an_empty_origin_is_off_and_is_not_an_error(self):
        self.assertEqual(checks.active_staff_origin(), "")
        self.assertEqual(checks.check_staff_origin(None), [])

    @override_settings(
        DASHBOARD_URL="https://dash.example.test", SITE_URL="https://www.example.test",
        API_ALLOWED_ORIGINS=["https://dash.example.test", "https://extra.example.test"],
    )
    def test_a_bad_origin_is_refused_and_the_routes_stay_off(self):
        for value in BAD_ORIGINS:
            cache.clear()
            with self.subTest(value), override_settings(HQ_STAFF_ORIGIN=value):
                errors = checks.check_staff_origin(None)
                self.assertEqual([e.id for e in errors], ["operators.E002"])
                with self.assertLogs("apps.operators.checks", "ERROR") as logs:
                    self.assertEqual(checks.active_staff_origin(), "")
                self.assertIn("hq-staff-origin-refused:", logs.output[0])
                # Said once an hour, not on every request.
                with self.assertNoLogs("apps.operators.checks", "ERROR"):
                    self.assertEqual(checks.active_staff_origin(), "")

    @override_settings(HQ_HOST="", HQ_STAFF_ORIGIN=STAFF)
    def test_an_origin_without_an_hq_host_is_refused(self):
        self.assertEqual([e.id for e in checks.check_staff_origin(None)], ["operators.E002"])

    @override_settings(SITE_PARENT_HOST="example.test", HQ_STAFF_ORIGIN="https://tindahan.example.test")
    def test_an_origin_a_subscriber_site_could_take_is_refused(self):
        # hq.example.test itself is reserved, so HQ_HOST passes; "tindahan" is a name anyone can take.
        self.assertEqual([e.id for e in checks.check_staff_origin(None)], ["operators.E002"])

    @override_settings(DEBUG=True, HQ_STAFF_ORIGIN="http://hq-app.example.test:3002")
    def test_local_development_may_use_http_and_a_port(self):
        self.assertEqual(checks.staff_origin_problem(), "")


class StaffTestCase(HqTestCase):
    def call(self, method, path, data=None, origin=STAFF, client=None, host=HQ):
        extra = {"secure": True, "HTTP_HOST": host}
        if origin:
            extra["HTTP_ORIGIN"] = origin
        client = client or self.client
        if method == "GET":
            return client.get(path, **extra)
        if method == "OPTIONS":
            return client.options(path, HTTP_ACCESS_CONTROL_REQUEST_METHOD=data, **extra)
        return client.post(
            path, data=json.dumps(data or {}), content_type="application/json", **extra
        )

    def assertError(self, response, status, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json()["error"]["code"], code)

    def staff_email_step(self, email=EMAIL):
        self.assertEqual(self.call("POST", "/staff/v1/sign-in/", {"email": email}).status_code, 204)
        response = self.call("POST", "/staff/v1/sign-in/code/", {"code": self.emailed_code()})
        self.assertEqual(response.status_code, 204)
        return response

    def staff_sign_in(self, email=EMAIL):
        self.staff_email_step(email)
        response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        self.assertEqual(response.status_code, 204)
        return response


class StaffRoutesOffTests(StaffTestCase):
    def test_unset_every_staff_path_answers_as_an_unknown_path_does_today(self):
        self.enrolled()
        # The second client checks the form token as a browser's request is checked.
        strict = Client(enforce_csrf_checks=True)
        for method, path in PATHS:
            for origin in (None, STAFF):
                with self.subTest(path=path, origin=origin):
                    got = self.call("GET", path, origin=origin)
                    want = self.call("GET", "/no-such-page/", origin=origin)
                    self.assertEqual((got.status_code, got.content), (404, want.content))
                    self.assertEqual(sorted(got.headers.items()), sorted(want.headers.items()))
                    got = self.call("POST", path, {"email": EMAIL}, origin=origin, client=strict)
                    want = self.call(
                        "POST", "/no-such-page/", {"email": EMAIL}, origin=origin, client=strict
                    )
                    self.assertEqual((got.status_code, got.content), (403, want.content))
                    self.assertNotIn("Access-Control-Allow-Origin", got.headers)
                    self.assertNotIn(PRE, got.cookies)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(OperatorAuditEntry.objects.exists())

    @override_settings(HQ_STAFF_ORIGIN="https://hq-app.vercel.app")
    def test_a_refused_value_leaves_the_routes_off(self):
        got = self.call("GET", "/staff/v1/me/", origin="https://hq-app.vercel.app")
        self.assertEqual((got.status_code, got.content), (404, self.get("/no-such-page/").content))

    @on_staff
    @override_settings(HQ_HOST="")
    def test_with_no_hq_host_the_routes_do_not_exist(self):
        self.assertEqual(self.call("GET", "/staff/v1/me/", host=OTHER).status_code, 404)

    @on_staff
    def test_other_hosts_serve_no_staff_route(self):
        for method, path in PATHS:
            response = self.call(method, path, host=OTHER)
            self.assertEqual(response.status_code, 404, path)
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)


@on_staff
@override_settings(DASHBOARD_URL="https://dash.example.test")
class StaffOriginTests(StaffTestCase):
    def test_any_other_origin_is_refused_on_every_route(self):
        self.enrolled()
        others = (
            None, "https://dash.example.test", "https://hq-app-git-x.vercel.app",
            f"https://{HQ}", STAFF + "/", "null",
        )
        for method, path in PATHS:
            for origin in others:
                for verb in (method, "OPTIONS"):
                    with self.subTest(path=path, origin=origin, verb=verb):
                        data = method if verb == "OPTIONS" else {"email": EMAIL}
                        response = self.call(verb, path, data, origin=origin)
                        self.assertError(response, 403, "origin_not_allowed")
                        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
                        self.assertNotIn("Access-Control-Allow-Credentials", response.headers)
                        self.assertEqual(len(response.cookies), 0)
                        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(mail.outbox, [])
        self.assertFalse(OperatorAuditEntry.objects.exists())

    def test_another_origin_cannot_tell_a_route_from_no_route(self):
        there = self.call("GET", "/staff/v1/me/", origin="https://dash.example.test")
        absent = self.call("GET", "/staff/v1/nothing/", origin="https://dash.example.test")
        self.assertEqual((there.status_code, there.content), (absent.status_code, absent.content))

    def test_a_preflight_from_the_staff_origin_is_answered(self):
        for method, path in PATHS:
            response = self.call("OPTIONS", path, method)
            self.assertEqual(response.status_code, 204, path)
            self.assertEqual(response["Access-Control-Allow-Origin"], STAFF)
            self.assertEqual(response["Access-Control-Allow-Credentials"], "true")
            self.assertEqual(response["Access-Control-Allow-Methods"], f"{method}, OPTIONS")
            self.assertEqual(response["Access-Control-Allow-Headers"], "content-type")
            self.assertIn("Origin", response["Vary"])

    def test_an_unknown_path_and_a_wrong_method(self):
        self.assertError(self.call("GET", "/staff/v1/nothing/"), 404, "not_found")
        self.assertError(self.call("GET", "/staff/v1/sign-in/"), 405, "method_not_allowed")
        self.assertError(self.call("POST", "/staff/v1/me/"), 405, "method_not_allowed")
        self.assertError(self.call("GET", "/staff/v1/me"), 404, "not_found")

    def test_every_answer_is_uncached_unindexed_and_names_the_origin(self):
        response = self.call("GET", "/staff/v1/me/")
        self.assertError(response, 401, "unauthenticated")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-Robots-Tag"], "noindex")
        self.assertEqual(response["Access-Control-Allow-Origin"], STAFF)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_every_staff_answer_may_not_be_framed_or_sniffed(self):
        # X-Frame-Options is set by dispatch(): XFrameOptionsMiddleware is skipped.
        # X-Content-Type-Options comes from SecurityMiddleware, which still runs.
        answers = [
            self.call("GET", "/staff/v1/me/"),                                  # 401
            self.call("POST", "/staff/v1/sign-in/", {"email": "nobody@example.test"}),  # 204
            self.call("OPTIONS", "/staff/v1/sign-in/", "POST"),                 # preflight
            self.call("GET", "/staff/v1/nothing/"),                             # 404
            self.call("GET", "/staff/v1/me/", origin="https://dash.example.test"),  # 403
            self.call("GET", "/staff/v1/me/", origin=None),                     # 403
        ]
        with mock.patch("apps.operators.staff_views.hq_session.load_session", side_effect=RuntimeError):
            with self.assertLogs("apps.operators.staff_views", "ERROR"):
                answers.append(self.call("GET", "/staff/v1/me/"))               # 500
        for response in answers:
            with self.subTest(status=response.status_code):
                self.assertEqual(response["X-Frame-Options"], "DENY")
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_a_failing_route_answers_a_plain_json_error(self):
        with mock.patch("apps.operators.staff_views.hq_session.load_session", side_effect=RuntimeError):
            with self.assertLogs("apps.operators.staff_views", "ERROR"):
                response = self.call("GET", "/staff/v1/me/")
        self.assertError(response, 500, "server_error")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Access-Control-Allow-Origin"], STAFF)

    def test_the_api_prefix_is_still_not_found_on_the_hq_host(self):
        self.assertEqual(self.call("GET", "/v1/account/").status_code, 404)

    def test_health_is_untouched(self):
        self.assertEqual(self.client.get("/healthz/").status_code, 200)
        with override_settings(ALLOWED_HOSTS=["healthcheck.railway.app", HQ]):
            response = self.client.get("/healthz/", HTTP_HOST="healthcheck.railway.app")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_health_over_plain_http_is_untouched(self):
        from django.conf import settings

        self.assertEqual(settings.SECURE_REDIRECT_EXEMPT, [r"^healthz/$"])
        hosts = ["healthcheck.railway.app", HQ, "testserver"]
        with override_settings(SECURE_SSL_REDIRECT=True, ALLOWED_HOSTS=hosts):
            # Railway's check: plain http, its own host name. Answered, not redirected.
            response = self.client.get("/healthz/", HTTP_HOST="healthcheck.railway.app")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "ok")
            # A staff path over plain http is still redirected, like every other path.
            self.assertEqual(self.client.get("/staff/v1/me/", HTTP_HOST=HQ).status_code, 301)

    def test_the_staff_origin_changes_no_allowed_host(self):
        from pathlib import Path

        from django.conf import settings

        # Read as text: the settings module is never loaded a second time inside the suite.
        source = (Path(settings.BASE_DIR) / "config" / "settings.py").read_text()
        code = [line for line in source.splitlines() if not line.lstrip().startswith("#")]
        self.assertEqual(
            [line for line in code if "HQ_STAFF_ORIGIN" in line],
            ['HQ_STAFF_ORIGIN = os.environ.get("HQ_STAFF_ORIGIN", "").strip()'],
        )
        self.assertEqual(
            [line for line in code if "SECURE_REDIRECT_EXEMPT" in line],
            ['SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]'],
        )
        # Under this class's override the staff host is still not a host the service answers on.
        self.assertNotIn("hq-app.example.test", settings.ALLOWED_HOSTS)


def _attributes(morsel):
    return {k: morsel[k] for k in ("path", "domain", "secure", "httponly", "samesite")}


@on_staff
class StaffSignInTests(StaffTestCase):
    def actions(self):
        return list(OperatorAuditEntry.objects.order_by("pk").values_list("action", flat=True))

    def test_the_full_path(self):
        identity = self.enrolled()
        self.assertError(self.call("GET", "/staff/v1/me/"), 401, "unauthenticated")

        response = self.call("POST", "/staff/v1/sign-in/", {"email": f"  {EMAIL.upper()} "})
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertEqual(response.cookies[PRE]["max-age"], 600)
        self.assertEqual(len(mail.outbox), 1)

        response = self.call("POST", "/staff/v1/sign-in/code/", {"code": self.emailed_code()})
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertEqual(response.cookies[PRE].value, "")
        self.assertEqual(response.cookies[SESSION]["max-age"], 12 * 3600)
        first_token = response.cookies[SESSION].value
        self.assertError(self.call("GET", "/staff/v1/me/"), 401, "second_step_required")
        self.assertError(self.call("GET", "/staff/v1/console/"), 401, "second_step_required")

        response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertNotEqual(response.cookies[SESSION].value, first_token)
        self.assertLessEqual(response.cookies[SESSION]["max-age"], 12 * 3600)

        session = AdminSession.objects.get()
        body = self.call("GET", "/staff/v1/me/").json()
        self.assertEqual(body, {"email": EMAIL, "expires_at": session.expires_at.isoformat()})

        body = self.call("GET", "/staff/v1/console/").json()
        self.assertEqual(
            sorted(body), ["email", "events", "expires_at", "verified_at"]
        )
        self.assertEqual(body["verified_at"], session.verified_at.isoformat())
        self.assertEqual(
            [(e["action"], e["surface"], e["step"]) for e in body["events"]],
            [("admin_sign_in_ok", "hq", "totp")],
        )
        self.assertEqual(sorted(body["events"][0]), ["action", "at", "step", "surface"])

        response = self.call("POST", "/staff/v1/sign-out/")
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertEqual(response.cookies[SESSION].value, "")
        self.assertIsNotNone(AdminSession.objects.get().revoked_at)
        self.assertError(self.call("GET", "/staff/v1/me/"), 401, "unauthenticated")
        self.assertEqual(self.actions(), ["admin_sign_in_ok", "admin_sign_out"])
        self.assertEqual(
            OperatorAuditEntry.objects.filter(target_id=str(identity.pk)).count(), 2
        )

    def test_no_answer_holds_a_token_or_a_code(self):
        self.enrolled()
        self.staff_sign_in()
        token = self.client.cookies[SESSION].value
        for path in ("/staff/v1/me/", "/staff/v1/console/"):
            text = self.call("GET", path).content.decode()
            self.assertNotIn(token, text)
            self.assertNotIn(self.secret, text)

    def test_the_cookies_are_the_hq_cookies(self):
        self.enrolled()
        asked = self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        via_route = self.call("POST", "/staff/v1/sign-in/code/", {"code": self.emailed_code()})
        want = {"path": "/", "domain": "", "secure": True, "httponly": True, "samesite": "Strict"}
        self.assertEqual(_attributes(asked.cookies[PRE]), want)
        self.assertEqual(_attributes(via_route.cookies[SESSION]), want)

    def test_every_well_formed_address_gets_the_same_answer(self):
        self.enrolled()
        answers = []
        for email in (EMAIL, "nobody@example.test"):
            response = self.call("POST", "/staff/v1/sign-in/", {"email": email}, client=Client())
            answers.append((response.status_code, response.content, sorted(response.cookies)))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(len(mail.outbox), 1)

    def test_an_over_limit_address_gets_the_same_answer_and_no_mail(self):
        self.enrolled()
        for _ in range(5):
            self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        sent = len(mail.outbox)
        response = self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        self.assertEqual(response.status_code, 204)
        self.assertIn(PRE, response.cookies)
        self.assertEqual(len(mail.outbox), sent)

    def test_a_malformed_address_or_body_is_refused_before_any_counter(self):
        bodies = ({"email": "not-an-address"}, {"email": 5}, {}, [], "x")
        with mock.patch("apps.operators.hq_auth.within_limits") as limits:
            for body in bodies:
                response = self.call("POST", "/staff/v1/sign-in/", body)
                self.assertError(response, 400, "invalid_email")
                self.assertNotIn(PRE, response.cookies)
            raw = self.client.post(
                "/staff/v1/sign-in/", data="{", content_type="application/json",
                secure=True, HTTP_HOST=HQ, HTTP_ORIGIN=STAFF,
            )
            self.assertError(raw, 400, "invalid_email")
            big = self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL, "pad": "x" * 3000})
            self.assertError(big, 400, "invalid_email")
        limits.assert_not_called()

    def test_a_wrong_code_is_refused_and_audited(self):
        self.enrolled()
        self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        wrong = "000000" if self.emailed_code() != "000000" else "111111"
        response = self.call("POST", "/staff/v1/sign-in/code/", {"code": wrong})
        self.assertError(response, 400, "invalid_code")
        self.assertNotIn(SESSION, response.cookies)
        self.assertEqual(self.actions(), ["admin_sign_in_failed"])

    def test_a_code_without_the_ten_minute_cookie_gets_the_same_refusal(self):
        self.enrolled()
        self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        answers = []
        for client in (self.client, Client()):
            response = self.call("POST", "/staff/v1/sign-in/code/", {"code": "12345"}, client=client)
            answers.append((response.status_code, response.content))
        self.assertEqual(answers[0], answers[1])
        self.assertError(
            self.call("POST", "/staff/v1/sign-in/code/", {"code": self.emailed_code()}, client=Client()),
            400, "invalid_code",
        )
        self.assertFalse(AdminSession.objects.exists())

    def test_the_second_step_needs_the_first(self):
        self.enrolled()
        response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        self.assertError(response, 401, "unauthenticated")

    def test_a_recovery_code_passes_the_second_step_once(self):
        self.enrolled()
        self.staff_email_step()
        recovery = self.recovery_codes[0]
        spaced = f"{recovery[:5]}-{recovery[5:]}".lower()
        response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": spaced})
        self.assertEqual(response.status_code, 204)
        entry = OperatorAuditEntry.objects.get(action="admin_sign_in_ok")
        self.assertEqual(entry.detail, {"surface": "hq", "step": "recovery"})
        again = Client()
        self.staff_email_step_for(again)
        self.assertError(
            self.call("POST", "/staff/v1/sign-in/verify/", {"code": recovery}, client=again),
            400, "invalid_code",
        )

    def staff_email_step_for(self, client):
        self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL}, client=client)
        self.call("POST", "/staff/v1/sign-in/code/", {"code": self.emailed_code()}, client=client)

    def test_a_wrong_second_step_code_is_refused_and_audited(self):
        self.enrolled()
        self.staff_email_step()
        response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.wrong_code()})
        self.assertError(response, 400, "invalid_code")
        self.assertEqual(self.actions(), ["admin_sign_in_failed"])
        self.assertError(self.call("GET", "/staff/v1/me/"), 401, "second_step_required")

    def test_five_wrong_codes_pause_and_end_every_session(self):
        identity = self.enrolled()
        elsewhere = Client()
        self.staff_email_step_for(elsewhere)
        self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()}, client=elsewhere)
        self.staff_email_step()
        mail.outbox.clear()
        with self.committed():
            for _ in range(4):
                self.assertError(
                    self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.wrong_code()}),
                    400, "invalid_code",
                )
            response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.wrong_code()})
        self.assertError(response, 403, "sign_in_paused")
        self.assertEqual(response.cookies[SESSION].value, "")
        self.assertEqual(response.cookies[PRE].value, "")
        self.assertEqual(self.actions()[-1], "admin_locked")
        identity.refresh_from_db()
        self.assertGreater(identity.locked_until, timezone.now() + timedelta(minutes=14))
        self.assertEqual([m.subject for m in mail.outbox], ["NegosyoOnline admin sign-in paused"])
        self.assertError(self.call("GET", "/staff/v1/me/", client=elsewhere), 401, "unauthenticated")

    def test_a_signed_in_person_is_told_so(self):
        self.enrolled()
        self.staff_sign_in()
        sent = len(mail.outbox)
        for path, body in (
            ("/staff/v1/sign-in/", {"email": EMAIL}),
            ("/staff/v1/sign-in/code/", {"code": "123456"}),
            ("/staff/v1/sign-in/verify/", {"code": self.code(1)}),
        ):
            self.assertError(self.call("POST", path, body), 409, "already_signed_in")
        self.assertEqual(len(mail.outbox), sent)

    def test_sign_out_without_a_session_answers_the_same(self):
        response = self.call("POST", "/staff/v1/sign-out/")
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertFalse(OperatorAuditEntry.objects.exists())

    def test_an_ended_or_expired_session_reads_nothing(self):
        self.enrolled()
        self.staff_sign_in()
        AdminSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertError(self.call("GET", "/staff/v1/console/"), 401, "unauthenticated")


GENERIC = "invalid_code"


@on_staff
class StaffEmailCodeTests(StaffTestCase):
    """The first step, through /staff/v1/sign-in/code/. Ported from the old Django-page tests."""

    def request_code(self, email=EMAIL, client=None):
        response = self.call("POST", "/staff/v1/sign-in/", {"email": email}, client=client)
        self.assertEqual(response.status_code, 204)
        return response

    def assertRefused(self, response):
        self.assertError(response, 400, GENERIC)
        self.assertNotIn(SESSION, response.cookies)
        self.assertFalse(AdminSession.objects.exists())

    def post_code(self, code, client=None):
        return self.call("POST", "/staff/v1/sign-in/code/", {"code": code}, client=client)

    def wrong_email_code(self):
        return "000000" if self.emailed_code() != "000000" else "111111"

    def test_a_wrong_code_is_audited_with_who_and_where(self):
        identity = self.enrolled()
        self.request_code()
        self.assertRefused(self.post_code(self.wrong_email_code()))
        entry = OperatorAuditEntry.objects.get()
        self.assertEqual(entry.action, "admin_sign_in_failed")
        self.assertEqual(entry.detail, {"surface": "hq", "step": "email"})
        self.assertEqual((entry.operator, entry.target_id), (identity.user, str(identity.pk)))
        self.assertEqual(entry.personal, {})

    def test_a_malformed_code_is_refused(self):
        self.enrolled()
        self.request_code()
        for code in ("", "12345", "abcdef", "1234567", 123456, None):
            self.assertRefused(self.post_code(code))

    def test_an_expired_code_is_refused(self):
        self.enrolled()
        self.request_code()
        AdminSignInChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertRefused(self.post_code(self.emailed_code()))

    def test_a_code_works_once(self):
        self.enrolled()
        self.request_code()
        pre = self.client.cookies[PRE].value
        self.assertEqual(self.post_code(self.emailed_code()).status_code, 204)
        other = Client()
        other.cookies[PRE] = pre
        self.assertError(self.post_code(self.emailed_code(), client=other), 400, GENERIC)
        self.assertEqual(AdminSession.objects.count(), 1)

    def test_the_sixth_try_is_refused_even_when_right(self):
        self.enrolled()
        self.request_code()
        for _ in range(5):
            self.assertRefused(self.post_code(self.wrong_email_code()))
        self.assertRefused(self.post_code(self.emailed_code()))
        self.assertEqual(AdminSignInChallenge.objects.get().attempts, 5)

    def test_a_new_code_replaces_the_old_one(self):
        self.enrolled()
        self.request_code()
        old_code, old_pre = self.emailed_code(), self.client.cookies[PRE].value
        self.request_code()
        stale = Client()
        stale.cookies[PRE] = old_pre
        self.assertError(self.post_code(old_code, client=stale), 400, GENERIC)
        self.assertEqual(self.post_code(self.emailed_code()).status_code, 204)

    def test_a_code_is_bound_to_the_browser_that_asked(self):
        self.enrolled()
        self.request_code()
        code = self.emailed_code()
        self.request_code(client=Client())  # another browser replaces the code
        self.assertRefused(self.post_code(code))

    def test_a_forged_or_stale_ten_minute_cookie_is_refused(self):
        self.enrolled()
        self.request_code()
        value = self.client.cookies[PRE].value
        code = self.emailed_code()
        self.client.cookies[PRE] = value[:-2] + "xx"
        self.assertRefused(self.post_code(code))
        self.client.cookies[PRE] = value
        with mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 601):
            self.assertRefused(self.post_code(code))
        self.assertEqual(self.post_code(code).status_code, 204)  # still good inside the ten minutes

    def test_an_unknown_address_gets_the_same_refusal(self):
        self.request_code("nobody@example.test")
        self.assertEqual(mail.outbox, [])
        self.assertRefused(self.post_code("123456"))
        self.assertFalse(OperatorAuditEntry.objects.exists())

    def test_a_locked_identity_gets_the_generic_refusal_not_the_paused_answer(self):
        identity = self.enrolled()
        self.request_code()
        code = self.emailed_code()
        AdminIdentity.objects.filter(pk=identity.pk).update(
            locked_until=timezone.now() + timedelta(minutes=15)
        )
        self.assertRefused(self.post_code(code))
        mail.outbox.clear()
        self.request_code()
        self.assertEqual(mail.outbox, [])  # no code is sent while paused

    def test_the_email_and_the_challenge(self):
        self.enrolled()
        self.request_code()
        self.assertEqual(len(mail.outbox), 1)
        message, code = mail.outbox[0], self.emailed_code()
        self.assertEqual(message.to, [EMAIL])
        self.assertEqual(message.subject, "Your NegosyoOnline admin sign-in code")
        self.assertEqual(
            message.body,
            f"Your NegosyoOnline admin sign-in code is {code}. It expires in 10 minutes. "
            "If you did not ask for it, ignore this email.",
        )
        self.assertTrue(EmailMessage.objects.filter(category="admin_signin_code").exists())
        self.assertNotIn(code, AdminSignInChallenge.objects.get().code_hmac)


@on_staff
class StaffNoLeakTests(StaffTestCase):
    """The answer at the first step never depends on whether the address is known."""

    def shape(self, response):
        cookie = response.cookies[PRE]
        attributes = {k: v for k, v in cookie.items() if v and k != "expires"}
        return (
            response.status_code, response.content, sorted(k.lower() for k in response.headers),
            sorted(response.cookies), attributes,
        )

    def submit(self, email):
        return self.shape(self.call("POST", "/staff/v1/sign-in/", {"email": email}, client=Client()))

    def test_locked_off_and_unenrolled_addresses_get_the_same_answer(self):
        self.enrolled("known@example.test")
        self.enrolled("locked@example.test", self.staff("locked"))
        AdminIdentity.objects.filter(email="locked@example.test").update(
            locked_until=timezone.now() + timedelta(minutes=5)
        )
        AdminIdentity.objects.create(user=self.staff("off"), email="off@example.test", is_active=False)
        AdminIdentity.objects.create(user=self.staff("new"), email="unenrolled@example.test")
        known = self.submit("known@example.test")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(known[0], 204)
        self.assertEqual(
            known[4], {"path": "/", "max-age": 600, "secure": True, "httponly": True, "samesite": "Strict"}
        )
        for email in ("nobody@example.test", "off@example.test", "unenrolled@example.test",
                      "locked@example.test"):
            self.assertEqual(self.submit(email), known, email)
        self.assertEqual(len(mail.outbox), 1)

    def test_seven_asks_for_one_address_send_five_mails_with_one_answer(self):
        self.enrolled("known@example.test")
        answers = [self.submit("known@example.test") for _ in range(7)]
        self.assertEqual(len(set(map(repr, answers))), 1)
        self.assertEqual(len(mail.outbox), 5)

    def test_the_limit_is_also_per_ip(self):
        self.enrolled("known@example.test")
        for n in range(5):
            self.submit(f"someone{n}@example.test")
        self.submit("known@example.test")
        self.assertEqual(mail.outbox, [])

    def test_the_request_only_hands_the_work_over(self):
        self.enrolled()
        self.run_later.side_effect = None
        with self.assertNumQueries(0):
            response = self.call("POST", "/staff/v1/sign-in/", {"email": f"  {EMAIL.upper()} "})
        self.assertEqual(response.status_code, 204)
        self.run_later.assert_called_once()
        fn, email, nonce = self.run_later.call_args.args
        self.assertEqual((fn, email), (hq_auth.issue_email_code, EMAIL))
        self.assertTrue(nonce)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AdminSignInChallenge.objects.exists())

    def test_a_failing_hand_over_changes_nothing(self):
        self.enrolled()
        normal = self.submit(EMAIL)
        self.run_later.side_effect = RuntimeError("no thread")
        with self.assertLogs("apps.operators", level="ERROR"):
            failed = self.submit(EMAIL)
        self.assertEqual(failed, normal)

    def test_a_failing_email_changes_nothing(self):
        self.enrolled()
        with mock.patch("apps.operators.hq_auth.send_email", side_effect=RuntimeError("smtp down")):
            # The real run_later logs and swallows; here the step runs inline, so it must not escape.
            self.run_later.side_effect = lambda fn, *args: None
            response = self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        self.assertEqual(response.status_code, 204)

    def test_with_no_secrets_key_nothing_is_sent_and_one_line_is_logged(self):
        from apps.operators.tests.base import TEST_KEY

        with override_settings(ADMIN_SECRETS_KEY=TEST_KEY):
            self.enrolled()
            normal = self.submit(EMAIL)
            mail.outbox.clear()
        with override_settings(ADMIN_SECRETS_KEY=""):
            with self.assertLogs("apps.operators", level="ERROR") as logs:
                first = self.submit(EMAIL)
                self.submit("nobody@example.test")
        self.assertEqual(first, normal)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(len([line for line in logs.output if "admin-secrets-key-empty" in line]), 1)


@on_staff
class StaffSessionTests(StaffTestCase):
    """The second step and the life of a session. Ported from the old Django-page tests."""

    def test_verify_needs_the_email_step(self):
        self.enrolled()
        self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})  # a ten-minute cookie, no session
        response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        self.assertError(response, 401, "unauthenticated")

    def test_the_session_rows_and_the_rotated_token(self):
        identity = self.enrolled()
        first = self.staff_email_step()
        first_token = first.cookies[SESSION].value
        session = AdminSession.objects.get()
        self.assertEqual(session.stage, "email_ok")
        self.assertNotEqual(session.token_hash, first_token)
        self.assertEqual(len(session.token_hash), 64)
        verified = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        self.assertNotEqual(verified.cookies[SESSION].value, first_token)  # rotated
        session.refresh_from_db()
        self.assertEqual(session.stage, "verified")
        self.assertEqual(session.credential_version, identity.credential_version)
        self.assertAlmostEqual(
            session.expires_at - session.created_at, timedelta(hours=12), delta=timedelta(seconds=2)
        )
        stale = Client()  # the token from the first step is dead
        stale.cookies[SESSION] = first_token
        self.assertError(self.call("GET", "/staff/v1/me/", client=stale), 401, "unauthenticated")

    def test_a_replayed_authenticator_code_is_refused(self):
        self.enrolled()
        self.staff_sign_in()
        used = self.code()
        self.call("POST", "/staff/v1/sign-out/")
        self.staff_email_step()
        for code in (used, self.wrong_code()):
            self.assertError(
                self.call("POST", "/staff/v1/sign-in/verify/", {"code": code}), 400, "invalid_code"
            )
        self.assertError(self.call("GET", "/staff/v1/me/"), 401, "second_step_required")

    def test_sign_out_revokes_clears_and_audits(self):
        identity = self.enrolled()
        self.staff_sign_in()
        token = self.client.cookies[SESSION].value
        response = self.call("POST", "/staff/v1/sign-out/")
        for name in (SESSION, PRE):
            self.assertEqual(response.cookies[name].value, "")
            self.assertEqual(response.cookies[name]["max-age"], 0)
        self.assertIsNotNone(AdminSession.objects.get().revoked_at)
        entry = OperatorAuditEntry.objects.filter(action="admin_sign_out").get()
        self.assertEqual((entry.operator, entry.target_id), (identity.user, str(identity.pk)))
        self.assertEqual(entry.detail, {"surface": "hq"})
        again = Client()
        again.cookies[SESSION] = token
        self.assertError(self.call("GET", "/staff/v1/me/", client=again), 401, "unauthenticated")

    def test_disable_reset_or_lock_elsewhere_ends_access_on_the_next_request(self):
        def disable(identity):
            identity.is_active = False

        def lock(identity):
            identity.locked_until = timezone.now() + timedelta(minutes=15)

        def demote(identity):
            identity.user.is_staff = False
            identity.user.save()

        def reset(identity):
            two_step.clear_enrolment(identity, timezone.now())

        def bump(identity):
            identity.credential_version += 1

        for n, change in enumerate((disable, lock, demote, reset, bump)):
            with self.subTest(change.__name__):
                self.client = Client()
                mail.outbox.clear()
                identity = self.enrolled(f"admin{n}@example.test", self.staff(f"admin{n}"))
                self.staff_sign_in(identity.email)
                self.assertEqual(self.call("GET", "/staff/v1/me/").status_code, 200)
                change(identity)
                identity.save()
                self.assertError(self.call("GET", "/staff/v1/me/"), 401, "unauthenticated")

    def test_a_lock_between_the_check_and_the_session_leaves_a_dead_session(self):
        identity = self.enrolled()
        self.staff_email_step()
        real = two_step.verify_second_step

        def verify_then_lock(*args, **kwargs):
            result = real(*args, **kwargs)
            row = AdminIdentity.objects.get(pk=identity.pk)
            two_step.bump_credentials(row, timezone.now())
            row.save()
            return result

        with mock.patch("apps.operators.two_step.verify_second_step", verify_then_lock):
            response = self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        self.assertEqual(response.status_code, 204)
        self.assertError(self.call("GET", "/staff/v1/me/"), 401, "unauthenticated")

    def test_old_challenges_and_sessions_are_purged_when_a_code_is_issued(self):
        identity = self.enrolled()
        now = timezone.now()
        old_challenge = AdminSignInChallenge.objects.create(
            identity=identity, code_hmac="x", nonce="old", expires_at=now - timedelta(hours=25)
        )
        kept_challenge = AdminSignInChallenge.objects.create(
            identity=identity, code_hmac="x", nonce="kept", expires_at=now - timedelta(hours=23),
            consumed_at=now,
        )

        def session(token, **fields):
            return AdminSession.objects.create(
                identity=identity, token_hash=token, credential_version=1, **fields
            )

        old_expired = session("a", expires_at=now - timedelta(days=31))
        old_revoked = session("b", expires_at=now, revoked_at=now - timedelta(days=31))
        kept = session("c", expires_at=now - timedelta(days=29))
        self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        self.assertFalse(AdminSignInChallenge.objects.filter(pk=old_challenge.pk).exists())
        self.assertTrue(AdminSignInChallenge.objects.filter(pk=kept_challenge.pk).exists())
        self.assertEqual(
            set(AdminSession.objects.values_list("pk", flat=True)), {kept.pk},
            (old_expired.pk, old_revoked.pk),
        )


@on_staff
class StaffConsoleTests(StaffTestCase):
    def test_the_console_lists_this_admins_last_ten_events_newest_first(self):
        other = self.enrolled("other@example.test", self.staff("other"))
        identity = self.enrolled()
        audit.record(
            other.user, "admin_sign_in_ok", target_type="admin_identity", target_id=other.pk,
            detail={"surface": "hq", "step": "totp"},
        )
        audit.record(
            identity.user, "admin_sign_out", target_type="admin_identity", target_id=identity.pk,
            detail={"surface": "django_admin"},
        )
        audit.record(
            identity.user, "admin_locked", target_type="admin_identity", target_id=identity.pk,
            detail={"surface": "django_admin", "step": "recovery"},
        )
        self.call("POST", "/staff/v1/sign-in/", {"email": EMAIL})
        wrong = "000000" if self.emailed_code() != "000000" else "111111"
        self.call("POST", "/staff/v1/sign-in/code/", {"code": wrong})
        self.call("POST", "/staff/v1/sign-in/code/", {"code": self.emailed_code()})
        self.call("POST", "/staff/v1/sign-in/verify/", {"code": self.code()})
        events = self.call("GET", "/staff/v1/console/").json()["events"]
        # Newest first: this sign-in, the wrong email code, then the two older events.
        # The other admin's event is not shown. The old surface name is kept for old rows.
        self.assertEqual(
            [(e["action"], e["surface"], e["step"]) for e in events],
            [
                ("admin_sign_in_ok", "hq", "totp"),
                ("admin_sign_in_failed", "hq", "email"),
                ("admin_locked", "django_admin", "recovery"),
                ("admin_sign_out", "django_admin", None),
            ],
        )

    def test_the_console_lists_at_most_ten_events(self):
        identity = self.enrolled()
        for _ in range(14):
            audit.record(
                identity.user, "admin_sign_in_failed", target_type="admin_identity",
                target_id=identity.pk, detail={"surface": "hq", "step": "totp"},
            )
        self.staff_sign_in()
        self.assertEqual(len(self.call("GET", "/staff/v1/console/").json()["events"]), 10)
