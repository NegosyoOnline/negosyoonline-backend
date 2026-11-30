"""hq host: routing, the redirect for the old pages, and the neutral answers (T-HQ, T-HOST).

The sign-in logic is tested against `/staff/v1/` in `test_staff_routes.py`.
"""
import re
from unittest import mock

from django.core import mail
from django.core.checks import Error
from django.test import Client, override_settings

from apps.operators import checks
from apps.operators.models import AdminSession, OperatorAuditEntry
from apps.operators.tests.base import EMAIL, HQ, OTHER, TwoStepTestCase

SESSION, PRE = "__Host-no_hq", "__Host-no_hq_pre"
STAFF = "https://hq-app.example.test"
OLD_PATHS = ("/", "/sign-in/", "/code/", "/verify/")


@override_settings(HQ_HOST=HQ, ALLOWED_HOSTS=[HQ, OTHER, "testserver"])
class HqTestCase(TwoStepTestCase):
    def get(self, path, client=None, host=HQ):
        return (client or self.client).get(path, secure=True, HTTP_HOST=host)

    def post(self, path, data=None, client=None, host=HQ):
        return (client or self.client).post(path, data or {}, secure=True, HTTP_HOST=host)

    def emailed_code(self):
        return re.search(r"code is (\d{6})", mail.outbox[-1].body).group(1)


class HqRedirectTests(HqTestCase):
    def assertNeverCached(self, response):
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

    @override_settings(HQ_STAFF_ORIGIN=STAFF)
    def test_the_old_pages_go_to_the_staff_app_sign_in(self):
        for path in OLD_PATHS:
            with self.subTest(path):
                response = self.get(path)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response["Location"], f"{STAFF}/sign-in/")
                self.assertNeverCached(response)
                self.assertEqual(len(response.cookies), 0)

    def test_with_no_staff_app_they_go_to_the_relative_path_and_then_404(self):
        for path in ("/", "/code/", "/verify/"):
            with self.subTest(path):
                response = self.get(path)
                self.assertEqual((response.status_code, response["Location"]), (303, "/sign-in/"))
                self.assertNeverCached(response)
                self.assertEqual(len(response.cookies), 0)
        # The relative target is the neutral 404, so there is no loop.
        response = self.get("/sign-in/")
        self.assertContains(response, "Page not found.", status_code=404)
        self.assertNeverCached(response)
        self.assertEqual(len(response.cookies), 0)

    @override_settings(HQ_STAFF_ORIGIN="https://hq-app.vercel.app")
    def test_a_refused_staff_origin_is_the_same_as_none(self):
        self.assertEqual(self.get("/").headers["Location"], "/sign-in/")
        self.assertEqual(self.get("/sign-in/").status_code, 404)

    @override_settings(HQ_STAFF_ORIGIN=STAFF)
    def test_a_query_string_is_not_carried_over(self):
        response = self.get("/verify/?method=recovery&code=123456")
        self.assertEqual(response["Location"], f"{STAFF}/sign-in/")

    @override_settings(HQ_STAFF_ORIGIN=STAFF)
    def test_any_other_method_gets_the_neutral_404_and_no_cookie(self):
        self.enrolled()
        strict = Client(enforce_csrf_checks=True)
        for path in OLD_PATHS:
            for client in (self.client, strict):
                with self.subTest(path=path, strict=client is strict):
                    for method in ("post", "put", "patch", "delete"):
                        response = getattr(client, method)(path, secure=True, HTTP_HOST=HQ)
                        self.assertContains(response, "Page not found.", status_code=404)
                        self.assertEqual(len(response.cookies), 0)
                        self.assertNeverCached(response)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(OperatorAuditEntry.objects.exists())
        self.assertFalse(AdminSession.objects.exists())

    def test_the_removed_pages_are_gone(self):
        self.assertEqual(self.get("/sign-out/").status_code, 404)
        self.assertEqual(self.post("/sign-out/").status_code, 404)

    def test_a_django_password_session_opens_nothing_on_hq(self):
        user = self.staff()
        self.client.force_login(user)
        for path in ("/", "/code/", "/verify/"):
            self.assertEqual(self.get(path).status_code, 303, path)
        self.assertEqual(self.get("/nothing-here/").status_code, 404)
        request = self.get("/").wsgi_request
        self.assertTrue(request.user.is_anonymous)
        self.assertIsNone(request.hq_session)


class HqHostTests(HqTestCase):
    HQ_PATHS = ("/sign-in/", "/code/", "/verify/", "/sign-out/")

    def test_the_hq_host_serves_only_hq(self):
        for path in ("/admin/", "/static/admin/css/base.css", "/static/", "/healthz/",
                     "/v1/openapi.json", "/v1/account", "/sign-in", "/sign-out/"):
            response = self.get(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertContains(response, "Page not found.", status_code=404)
            self.assertEqual(response["Cache-Control"], "no-store")
        response = self.client.post(
            "/v1/auth/email/request", "{}", content_type="application/json", secure=True,
            HTTP_HOST=HQ, HTTP_ORIGIN="https://evil.example",
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_the_hq_host_matches_with_a_port_and_any_case(self):
        self.assertEqual(self.get("/", host=f"{HQ.upper()}:8003").status_code, 303)

    def test_other_hosts_serve_no_hq_path(self):
        for host in (OTHER, "testserver"):
            for path in self.HQ_PATHS + ("/",):
                self.assertEqual(self.get(path, host=host).status_code, 404, path)
            self.assertEqual(self.get("/healthz/", host=host).status_code, 200)
            response = self.get("/healthz/", host=host)
            self.assertNotIn("X-Robots-Tag", response.headers)

    @override_settings(HQ_HOST="")
    def test_with_no_hq_host_hq_does_not_exist(self):
        for host in (HQ, OTHER):
            for path in self.HQ_PATHS + ("/",):
                self.assertEqual(self.get(path, host=host).status_code, 404, path)
            self.assertEqual(self.get("/healthz/", host=host).status_code, 200)

    def test_the_neutral_answers(self):
        from apps.operators import hq_views

        request = self.get("/sign-in/").wsgi_request
        for view, status, sentence in (
            (hq_views.bad_request, 400, "This page is not available right now."),
            (hq_views.forbidden, 403, "This page is not available right now."),
            (hq_views.not_found, 404, "Page not found."),
        ):
            response = view(request, Exception())
            self.assertEqual(response.status_code, status)
            self.assertContains(response, sentence, status_code=status)
        response = hq_views.server_error(request)
        self.assertContains(response, "This page is not available right now.", status_code=500)

    def test_a_server_error_on_hq_is_neutral_and_carries_the_headers(self):
        self.client.raise_request_exception = False
        with mock.patch("apps.operators.hq_views.checks.active_staff_origin", side_effect=RuntimeError("boom")):
            response = self.get("/sign-in/")
        self.assertEqual(response.status_code, 500)
        self.assertContains(response, "This page is not available right now.", status_code=500)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_a_clashing_or_malformed_host_is_refused_and_hq_stays_off(self):
        cases = {
            "hq.example.test:8003": {},
            "https://hq.example.test": {},
            "hq.example.test/": {},
            "localhost": {},
            "dash.example.test": {"DASHBOARD_URL": "https://dash.example.test"},
            "www.example.test": {"SITE_URL": "https://www.example.test"},
            "app.example.test": {"API_ALLOWED_ORIGINS": ["https://x.test", "https://app.example.test"]},
            "mystore.example.test": {"SITE_PARENT_HOST": "example.test"},
            "example.test": {"SITE_PARENT_HOST": "example.test"},
        }
        for host, extra in cases.items():
            with self.subTest(host), override_settings(
                HQ_HOST=host, ALLOWED_HOSTS=["*"], **extra
            ), self.assertLogs("apps.operators", level="ERROR"):
                self.assertTrue(checks.hq_host_problem())
                self.assertEqual(checks.active_hq_host(), "")
                errors = checks.check_hq_host(None)
                self.assertEqual([type(e) for e in errors], [Error])
                self.assertEqual(errors[0].id, "operators.E001")
                bare = host.split("/")[-1].split(":")[0] or "hq.example.test"
                self.assertEqual(self.get("/sign-in/", host=bare).status_code, 404)

    def test_the_real_platform_hosts_pass_beside_each_other(self):
        for parent, suffix, extra in (
            ("negosyoonline.com", "", "www"),
            ("negosyonline.com", "-staging", "www-staging"),
        ):
            with self.subTest(parent), override_settings(
                SITE_PARENT_HOST=parent,
                HQ_HOST=f"hq-api{suffix}.{parent}",
                HQ_STAFF_ORIGIN=f"https://hq-app{suffix}.{parent}",
                DASHBOARD_URL=f"https://dash{suffix}.{parent}",
                SITE_URL=f"https://{extra}.{parent}",
                API_ALLOWED_ORIGINS=[f"https://dash{suffix}.{parent}"],
                DEBUG=False,
            ):
                self.assertEqual(checks.hq_host_problem(), "")
                self.assertEqual(checks.staff_origin_problem(), "")

    def test_a_good_host_passes_the_check(self):
        with override_settings(SITE_PARENT_HOST="example.test"):
            self.assertEqual(checks.hq_host_problem(), "")
            self.assertEqual(checks.check_hq_host(None), [])
            self.assertEqual(self.get("/").status_code, 303)
        with override_settings(HQ_HOST=""):
            self.assertEqual(checks.check_hq_host(None), [])
