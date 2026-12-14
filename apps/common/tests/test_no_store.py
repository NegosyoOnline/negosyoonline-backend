"""NoStoreMiddleware (z8uq9mte71): personal API replies are never stored; public reads keep their headers."""
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from apps.accounts.tests.base import ApiTestCase
from apps.common.middleware import NO_STORE, NoStoreMiddleware, is_public_cacheable
from apps.operators.tests.test_staff_routes import StaffTestCase, on_staff
from apps.storefront.tests.base import HOST, SurfaceTestCase


def run(method, path, existing=None):
    def view(request):
        response = HttpResponse("x")
        if existing:
            response["Cache-Control"] = existing
        return response

    return NoStoreMiddleware(view)(getattr(RequestFactory(), method)(path))


class MiddlewareUnitTests(SimpleTestCase):
    def test_a_personal_path_gets_no_store_on_every_prefix(self):
        for path in ("/v1/me/", "/storefront/v1/member/me/", "/gateway/v1/poll", "/v1/sites/s/billing/"):
            with self.subTest(path):
                self.assertEqual(run("get", path)["Cache-Control"], NO_STORE)

    def test_an_existing_cache_control_is_kept(self):
        for value in ("private, no-cache", "no-cache, no-transform", "public, max-age=60", "no-store"):
            with self.subTest(value):
                self.assertEqual(run("get", "/v1/me/", existing=value)["Cache-Control"], value)

    def test_other_paths_are_untouched(self):
        for path in ("/healthz/", "/readyz/", "/staff/v1/me/", "/other/"):
            with self.subTest(path):
                self.assertNotIn("Cache-Control", run("get", path))

    def test_the_allowlist_is_left_alone_for_reads(self):
        public = (
            "/v1/plan/", "/v1/openapi.json", "/v1/public/sites/by-host/", "/storefront/v1/site/",
            "/storefront/v1/seal/", "/storefront/v1/pack/", "/storefront/v1/policies/terms/",
            "/storefront/v1/pack/agreement/7/pdf/", "/storefront/v1/payment-accounts/pa_1/qr/",
        )
        for path in public:
            for method in ("get", "head"):
                with self.subTest(path=path, method=method):
                    self.assertTrue(is_public_cacheable(getattr(RequestFactory(), method)(path)))
                    self.assertNotIn("Cache-Control", run(method, path))

    def test_a_write_to_an_allowlisted_path_is_no_store(self):
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method):
                self.assertEqual(run(method, "/v1/plan/")["Cache-Control"], NO_STORE)
                self.assertEqual(run(method, "/storefront/v1/pack/")["Cache-Control"], NO_STORE)

    def test_near_misses_are_not_public(self):
        for path in (
            "/v1/plan", "/v1/plan/x/", "/storefront/v1/policies/", "/storefront/v1/policies/a/b/",
            "/storefront/v1/pack/agreement/7/", "/v1/referrals/ABC/", "/storefront/v1/pack/orders/",
        ):
            with self.subTest(path):
                self.assertEqual(run("get", path)["Cache-Control"], NO_STORE)


class DashboardApiTests(ApiTestCase):
    def assert_no_store(self, response):
        self.assertEqual(response["Cache-Control"], NO_STORE, response.content)

    def test_signed_out_and_error_replies(self):
        for path in ("/v1/me/", "/v1/account/", "/v1/sites/", "/v1/sites/x/billing/", "/v1/no-such/"):
            with self.subTest(path):
                self.assert_no_store(self.get(path))

    def test_sign_in_and_otp_routes(self):
        self.assert_no_store(self.post("/v1/auth/email-code/request/", {"email": "ana@example.test"}))
        self.assert_no_store(self.post("/v1/auth/email-code/verify/", {"email": "ana@example.test", "code": "000000"}))
        self.assert_no_store(self.post("/v1/auth/logout/"))

    def test_signed_in_account_sites_and_billing(self):
        self.sign_in()
        for path in ("/v1/me/", "/v1/account/", "/v1/sites/", "/v1/account/setup/"):
            with self.subTest(path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assert_no_store(response)

    def test_referral_lookup_is_no_store(self):
        self.assert_no_store(self.get("/v1/referrals/ABC123/"))

    def test_public_reads_keep_their_headers(self):
        plan = self.get("/v1/plan/")
        self.assertEqual(plan.status_code, 200)
        self.assertNotEqual(plan.get("Cache-Control"), NO_STORE)
        self.assertNotEqual(self.get("/v1/openapi.json").get("Cache-Control"), NO_STORE)
        missing = self.get("/v1/public/sites/by-host/?host=nobody.example.test")
        self.assertTrue(missing["Cache-Control"].startswith("public, max-age="))

    def test_a_write_to_a_public_path_is_no_store(self):
        self.assert_no_store(self.post("/v1/plan/"))


class StorefrontTests(SurfaceTestCase):
    def post(self, path, **kw):
        return self.call(path=path, method="post", **kw)

    def test_member_owner_checkout_and_onboarding_routes(self):
        paths = (
            "/storefront/v1/member/me/", "/storefront/v1/member/orders/",
            "/storefront/v1/member/signin/request/", "/storefront/v1/member/owner/ping/",
            "/storefront/v1/member/owner/pack/orders/", "/storefront/v1/checkout/payment-status/",
            "/storefront/v1/checkout/state/", "/storefront/v1/onboarding/state/",
        )
        for path in paths:
            with self.subTest(path):
                self.assertEqual(self.post(path)["Cache-Control"], "no-store")
                self.assertEqual(self.post(path, secret=None)["Cache-Control"], "no-store")

    def test_public_reads_are_unchanged(self):
        for path in ("/storefront/v1/site/", "/storefront/v1/pack/", "/storefront/v1/seal/"):
            with self.subTest(path):
                response = self.call(path=path)
                self.assertEqual(response["Cache-Control"], "no-store")  # server_only already sets it


class HealthTests(SimpleTestCase):
    def test_healthz_and_readyz_are_unchanged(self):
        self.assertNotIn("Cache-Control", self.client.get("/healthz/", secure=True))
        self.assertNotEqual(self.client.get("/readyz/", secure=True).get("Cache-Control"), NO_STORE)


@on_staff
class StaffTests(StaffTestCase):
    def test_signed_out_and_in(self):
        self.assertEqual(self.call("GET", "/staff/v1/me/")["Cache-Control"], "no-store")
        self.enrolled()
        self.staff_sign_in()
        response = self.call("GET", "/staff/v1/me/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
