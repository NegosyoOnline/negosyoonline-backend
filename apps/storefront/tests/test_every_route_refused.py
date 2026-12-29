"""Every storefront route is refused on a host that is not served.

The test walks the surface's own `urlpatterns`, so a route added later is covered without anyone
listing it. For each route it asks a suspended host, a trial that ended unpaid and a cancellation
past its service end, and expects the same 404 `not_found` the site call gives. The same walk on
a served host must get something else from most routes: that keeps the walk from passing only
because a switch is off or the path is wrong.
"""
import re

from django.core.cache import cache
from django.test import override_settings

from apps.billing import services
from apps.billing.tests.base import (
    CYCLE_1_END, TRIAL_END, days, make_active, make_attention, make_subscription,
    make_suspended,
)
from apps.storefront import api as storefront
from apps.storefront.tests.base import HOST, NOT_FOUND, SECRET, SurfaceTestCase

METHODS = ("get", "post", "put", "patch", "delete")


def routes():
    """(path, name) for every route of the surface except the catch-all for unknown paths."""
    found = []
    for pattern in storefront.urlpatterns[0]:
        route = str(pattern.pattern)
        if not route or route.startswith("portal/"):
            continue  # the buyer portal is the one named exception: it opens only for a site that is off
            # (apps/pack/tests/test_portal.py walks its routes)
        found.append(("/storefront/v1/" + re.sub(r"<[^>]+>", "1", route), pattern.name))
    return found


def served_routes():
    """The routes the control expects to answer on a served host. The store owner's Santé Dashboard routes
    (member/owner/) answer 404 to everyone but the linked owner, so they cannot show that the walk is live;
    they stay in the refused walk above (apps/members/tests/test_owner_*.py cover them served).
    The fraternity routes answer 404 on every Santé host, so they cannot show it either; they stay in
    the refused walk too (apps/fraternity/tests/test_routes.py covers each of them served)."""
    return [(path, name) for path, name in routes() if "/member/owner/" not in path and "/fraternity/" not in path]


@override_settings(
    PACK_ENABLED=True, MEMBERS_ENABLED=True, SHOP_ENABLED=True, META_EVENTS_ENABLED=True,
    SANTE_CATALOG_ENABLED=True, PAYMENT_METHODS_ENABLED=True, SANTE_AGREEMENT_ENABLED=True,
    INQUIRIES_ENABLED=True, INQUIRY_WEBCHAT_ENABLED=True,  # so the chat routes are walked too
    DISTRIBUTOR_SMS_ENABLED=True,  # so the member SMS routes are walked too (a served host answers 401 with no session)
)
class EveryRouteRefusedTests(SurfaceTestCase):
    def ask(self, method, path, host):
        return getattr(self.client, method)(
            path + f"?host={host}", {"host": host}, content_type="application/json", secure=True,
            HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="203.0.113.7",
        ) if method != "get" else self.client.get(
            path, {"host": host}, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
            HTTP_X_REAL_IP="203.0.113.7",
        )

    def refused(self, response):
        return response.status_code == 404 and response.json() == NOT_FOUND

    def assert_every_route_refused(self, host):
        for path, name in routes():
            answers = {m: self.ask(m, path, host) for m in METHODS}
            with self.subTest(route=name, host=host):
                # a method the route does not have answers 405: only the ones it has are judged
                judged = {m: r for m, r in answers.items() if r.status_code != 405}
                self.assertTrue(judged, f"{path} answers 405 to every method")
                for method, response in judged.items():
                    self.assertTrue(
                        self.refused(response),
                        f"{method.upper()} {path} answered {response.status_code} on {host}: {response.content[:200]}",
                    )

    def served_answers(self, host):
        """How many routes answer something other than the not-found refusal on a served host.
        Routes about data the test site does not have (a seal, a member, a product) also answer
        404 there, so the control asks for most routes, not all."""
        count = 0
        for path, _ in served_routes():
            answers = [self.ask(m, path, host) for m in METHODS]
            if any(r.status_code != 405 and not self.refused(r) for r in answers):
                count += 1
        return count

    def assert_walk_reaches_routes(self):
        self.assertGreater(self.served_answers(HOST), len(served_routes()) * 0.6)

    def test_the_walk_reaches_the_routes_on_a_trial(self):
        make_subscription()
        self.at(TRIAL_END - days(1))

        self.assert_walk_reaches_routes()

    def test_the_walk_reaches_the_routes_on_a_paid_cycle(self):
        make_active()
        self.at(TRIAL_END + days(1))

        self.assert_walk_reaches_routes()

    def test_the_walk_reaches_the_routes_on_payment_requires_attention(self):
        make_attention()
        self.at(CYCLE_1_END + days(3))

        self.assert_walk_reaches_routes()

    def test_a_suspended_host(self):
        make_suspended()
        self.at(CYCLE_1_END + days(8))

        self.assert_every_route_refused(HOST)

    def test_a_trial_that_ended_with_no_payment(self):
        make_subscription()
        self.at(TRIAL_END)

        self.assert_every_route_refused(HOST)

    def test_a_cancellation_past_its_service_end(self):
        subscription = make_active()
        services.cancel(subscription, now=TRIAL_END + days(3))
        self.at(CYCLE_1_END)

        self.assert_every_route_refused(HOST)


# Command Center step 2d (ClickUp z8uq9m92fv): the owner's Store Settings routes
# (apps/members/api_owner_settings.py) are in the walk above; this block also names them, so a route lost from the
# router, or one that answers a caller without the server credential, is caught by name.
SETTINGS_TAILS = (
    "site/", "site/update/", "business-profile/", "business-profile/update/", "business-profile/seal/",
    "business-profile/seal/upload/", "business-profile/seal/remove/", "payment-methods/", "payment-methods/update/",
    "payment-methods/accounts/add/", "payment-methods/accounts/{id}/update/", "payment-methods/accounts/{id}/remove/",
    "payment-methods/xendit/save/", "payment-methods/xendit/remove/",
    "sante/", "sante/update/", "shop/", "shop/update/",  # the Santé Username row and the Shop settings card (Business tab)
)


class OwnerSettingsRoutesRefusedTests(SurfaceTestCase):
    def paths(self):
        return ["/storefront/v1/member/owner/settings/" + tail.replace("{id}", "pay_00000000000000000000") for tail in SETTINGS_TAILS]

    def test_every_settings_route_is_in_the_surface(self):
        listed = {path for path, _name in routes()}
        for path in self.paths():
            with self.subTest(path=path):
                self.assertIn(re.sub(r"pay_00000000000000000000", "1", path), listed)

    def test_anonymous_is_refused_without_the_server_credential(self):
        for path in self.paths():
            with self.subTest(path=path):
                cache.clear()  # the credential check counts failures per caller
                response = self.client.post(path, {"host": HOST, "token": "x"}, content_type="application/json", secure=True)
                self.assertEqual(response.status_code, 401)

    def test_a_caller_without_a_session_gets_the_plain_404(self):
        for path in self.paths():
            with self.subTest(path=path):
                cache.clear()
                response = self.client.post(path, {"host": HOST, "token": ""}, content_type="application/json", secure=True,
                                            HTTP_AUTHORIZATION=f"Bearer {SECRET}")
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))


# Command Center 2f (ClickUp z8uq9m92fv): the owner's Product Information routes.
@override_settings(MEMBERS_ENABLED=True)
class OwnerPimRoutesRefusedTests(SurfaceTestCase):
    PATHS = ("/storefront/v1/member/owner/pim/c/me/", "/storefront/v1/member/owner/pim/c/categories/",
             "/storefront/v1/member/owner/pim/u/media/")

    def test_the_pim_routes_are_walked_by_the_refused_test(self):
        found = [path for path, _ in routes() if "/member/owner/pim/" in path]
        self.assertEqual(len(found), 2)

    def test_an_anonymous_call_and_a_call_without_a_session_are_the_plain_404(self):
        for path in self.PATHS:
            with self.subTest(path=path):
                anonymous = self.client.post(path, {"host": HOST, "token": "x"}, content_type="application/json", secure=True)
                self.assertNotEqual(anonymous.status_code, 200)
                signed_out = self.client.post(path, {"host": HOST, "token": "x"}, content_type="application/json", secure=True,
                                              HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="203.0.113.7")
                self.assertEqual((signed_out.status_code, signed_out.json()), (404, NOT_FOUND))
