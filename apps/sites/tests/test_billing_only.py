"""The Billing-only rule (L8, plan D11): once a site's subscription is suspended or ended, saving
the site and reading or saving its business profile answer 403 `billing_only`. The site list,
the site detail, the setup and the billing endpoints answer as always.

The billing clock is set by each test; none reads the real one.
"""
import re
from unittest import mock

from django.test import override_settings

from apps.billing import services
from apps.billing.api import router as billing_router
from apps.billing.models import Subscription
from apps.billing.tests.base import days, method_on_file
from apps.catalog.api import router as catalog_router
from apps.meta_ads.api_owner import router as meta_router
from apps.meta_ads.tests.base import KEY as META_KEY, PIXEL as META_PIXEL
from apps.catalog.tests.base import catalog_call
from apps.pack.api_owner import router as pack_router
from apps.pack.api_journey import router as pack_journey_router
from apps.pack.tests.owner_base import pack_call
from apps.inquiries.api_owner import router as inquiries_router
from apps.media_library.api_owner import router as media_library_router
from apps.members.api_notices import router as member_notices_router
from apps.members.api_owner import router as member_recovery_router
from apps.payments.api import router as payments_router
from apps.shop.api_dash import router as shop_settings_router
from apps.statements.api import router as statements_router
from apps.training.api_owner import router as training_router
from apps.accounts.tests.base import ORIGIN
from apps.common import private_files
from apps.payments.tests.base import PNG, payments_call, qr_file, use_local_private_store
from apps.sante.api import router as sante_router
from apps.sites.api import router as sites_router
from apps.sites.models import Site, SiteBusinessProfile
from apps.sites.tests.api_base import SitesApiTestCase
from apps.sites.tests.base import make_site
from apps.sites.tests.test_isolation import PROFILE_BODY, SITE_BODY, routes_under_a_site

# Every route under sites/{site_id}/ is in exactly one of these two lists.
TURNED_OFF = [
    ("PATCH", "/sites/{site_id}/"),
    ("GET", "/sites/{site_id}/business-profile/"),
    ("PATCH", "/sites/{site_id}/business-profile/"),
    ("GET", "/sites/{site_id}/business-profile/seal/"),
    ("POST", "/sites/{site_id}/business-profile/seal/"),
    ("DELETE", "/sites/{site_id}/business-profile/seal/"),
    ("GET", "/sites/{site_id}/sante/settings/"),
    ("PATCH", "/sites/{site_id}/sante/settings/"),
    ("GET", "/sites/{site_id}/catalog/products/"),
    ("GET", "/sites/{site_id}/payment-methods/"),
    ("PATCH", "/sites/{site_id}/payment-methods/"),
    ("POST", "/sites/{site_id}/payment-methods/accounts/"),
    ("POST", "/sites/{site_id}/payment-methods/accounts/{account_id}/"),
    ("DELETE", "/sites/{site_id}/payment-methods/accounts/{account_id}/"),
    ("GET", "/sites/{site_id}/shop-settings/"),
    ("PATCH", "/sites/{site_id}/shop-settings/"),
    ("GET", "/sites/{site_id}/pack/journey/"),
    ("GET", "/sites/{site_id}/pack/activation-cards/"),
    ("POST", "/sites/{site_id}/pack/activation-cards/load/"),
    ("POST", "/sites/{site_id}/pack/activation-cards/{card_id}/restore/"),
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/card/"),
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/card/not-working/"),
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/card/put-back/"),
    ("GET", "/sites/{site_id}/pack/journey/prospects/"),
    ("GET", "/sites/{site_id}/pack/orders/"),
    ("GET", "/sites/{site_id}/pack/orders/{order_id}/"),
    ("GET", "/sites/{site_id}/pack/orders/{order_id}/proofs/{proof_id}/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/address/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/contact/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/onboarding-link/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/approve/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/registration-entry/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/reject/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/shipment/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/shipment/correct/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/delivery/"),
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/return/"),
    ("GET", "/sites/{site_id}/pack/payment-problems/"),
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/recheck/"),
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/accept/"),
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/contact/"),
    ("POST", "/sites/{site_id}/pack/payment-problems/{order_id}/close/"),
    ("GET", "/sites/{site_id}/pack/registrations/"),
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/start/"),
    ("POST", "/sites/{site_id}/pack/registrations/{member_id}/registered/"),
    ("GET", "/sites/{site_id}/meta/"),
    ("PUT", "/sites/{site_id}/meta/"),
    ("DELETE", "/sites/{site_id}/meta/token/"),
    ("POST", "/sites/{site_id}/meta/test/"),
    # Owner help for members, content and inquiries (training); each is reached through a Santé site.
    ("GET", "/sites/{site_id}/training/courses/"),
    ("POST", "/sites/{site_id}/training/courses/"),
    ("POST", "/sites/{site_id}/training/courses/reorder/"),
    ("GET", "/sites/{site_id}/training/courses/{course_id}/"),
    ("PATCH", "/sites/{site_id}/training/courses/{course_id}/"),
    ("DELETE", "/sites/{site_id}/training/courses/{course_id}/"),
    ("GET", "/sites/{site_id}/training/courses/{course_id}/watch/"),
    ("POST", "/sites/{site_id}/training/lessons/{lesson_id}/video/upload/"),
    ("GET", "/sites/{site_id}/training/lessons/{lesson_id}/video/"),
    ("DELETE", "/sites/{site_id}/training/lessons/{lesson_id}/video/"),
    ("POST", "/sites/{site_id}/training/courses/{course_id}/image/"),
    ("DELETE", "/sites/{site_id}/training/courses/{course_id}/image/"),
    ("POST", "/sites/{site_id}/training/courses/{course_id}/modules/"),
    ("POST", "/sites/{site_id}/training/courses/{course_id}/modules/reorder/"),
    ("PATCH", "/sites/{site_id}/training/lessons/{lesson_id}/"),
    ("DELETE", "/sites/{site_id}/training/lessons/{lesson_id}/"),
    ("POST", "/sites/{site_id}/training/lessons/{lesson_id}/image/"),
    ("DELETE", "/sites/{site_id}/training/lessons/{lesson_id}/image/"),
    ("GET", "/sites/{site_id}/training/live/"),
    ("POST", "/sites/{site_id}/training/live/"),
    ("PATCH", "/sites/{site_id}/training/live/{live_id}/"),
    ("DELETE", "/sites/{site_id}/training/live/{live_id}/"),
    ("POST", "/sites/{site_id}/training/live/{live_id}/thumbnail/"),
    ("DELETE", "/sites/{site_id}/training/live/{live_id}/thumbnail/"),
    ("PATCH", "/sites/{site_id}/training/modules/{module_id}/"),
    ("DELETE", "/sites/{site_id}/training/modules/{module_id}/"),
    ("POST", "/sites/{site_id}/training/modules/{module_id}/lessons/"),
    ("POST", "/sites/{site_id}/training/modules/{module_id}/lessons/reorder/"),
    # Owner help for members, content and inquiries (media); each is reached through a Santé site.
    ("GET", "/sites/{site_id}/media/"),
    ("POST", "/sites/{site_id}/media/"),
    ("POST", "/sites/{site_id}/media/reorder/"),
    ("PATCH", "/sites/{site_id}/media/{asset_id}/"),
    ("DELETE", "/sites/{site_id}/media/{asset_id}/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/image/"),
    ("DELETE", "/sites/{site_id}/media/{asset_id}/image/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/image/token/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/image/attach/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/publish/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/unpublish/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/video/attach/"),
    ("POST", "/sites/{site_id}/media/{asset_id}/video/token/"),
    # Owner help for members, content and inquiries (recovery); each is reached through a Santé site.
    ("GET", "/sites/{site_id}/members/"),
    ("POST", "/sites/{site_id}/members/{member_id}/username/"),
    ("POST", "/sites/{site_id}/members/{member_id}/inactive/"),
    ("POST", "/sites/{site_id}/members/{member_id}/reactivate/"),
    # Owner help for members, content and inquiries (notices); each is reached through a Santé site.
    ("GET", "/sites/{site_id}/member-notices/"),
    ("POST", "/sites/{site_id}/member-notices/"),
    ("PATCH", "/sites/{site_id}/member-notices/{notice_id}/"),
    ("DELETE", "/sites/{site_id}/member-notices/{notice_id}/"),
    ("POST", "/sites/{site_id}/member-notices/{notice_id}/image/"),
    ("DELETE", "/sites/{site_id}/member-notices/{notice_id}/image/"),
    # Owner help for members, content and inquiries (inquiries); each is reached through a Santé site.
    ("GET", "/sites/{site_id}/inquiries/channels/"),
    ("PUT", "/sites/{site_id}/inquiries/channels/"),
    ("GET", "/sites/{site_id}/inquiries/conversations/"),
    ("GET", "/sites/{site_id}/inquiries/conversations/{ref}/"),
    ("GET", "/sites/{site_id}/inquiries/unread/"),
    ("GET", "/sites/{site_id}/inquiries/messenger/images/{image_id}/"),
    ("GET", "/sites/{site_id}/inquiries/sms/status/"),
    ("POST", "/sites/{site_id}/inquiries/sms/compose/"),
    ("GET", "/sites/{site_id}/inquiries/sms/templates/"),
    ("POST", "/sites/{site_id}/inquiries/sms/templates/"),
    ("PATCH", "/sites/{site_id}/inquiries/sms/templates/{template_id}/"),
    ("DELETE", "/sites/{site_id}/inquiries/sms/templates/{template_id}/"),
    ("GET", "/sites/{site_id}/inquiries/email/status/"),
    ("GET", "/sites/{site_id}/inquiries/email/settings/"),
    ("PUT", "/sites/{site_id}/inquiries/email/settings/"),
    ("POST", "/sites/{site_id}/inquiries/email/compose/"),
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/status/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/audience/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/preview/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/test/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/batches/"),
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/batches/"),
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/stop/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/continue/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/scheduled/"),
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/scheduled/"),
    ("GET", "/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/"),
    ("PATCH", "/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/"),
    ("POST", "/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/cancel/"),
    ("POST", "/sites/{site_id}/inquiries/bulk-close/"),
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/close/"),
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/read/"),
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/reopen/"),
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/reply/"),
    ("POST", "/sites/{site_id}/inquiries/conversations/{ref}/reply-image/"),
]
# These answer 201 when they work.
CREATED = [
    ("POST", "/sites/{site_id}/payment-methods/accounts/"),
]
# A route that is let through but answers something else than 200 or 201 with the empty settings
# used here: sending the test event needs a saved Pixel, token and code first.
OTHER_WHEN_WORKING = {
    ("POST", "/sites/{site_id}/meta/test/"): 409,
    # served, and refused by its own rule: the fixture order has no registration to enter (no terms on record)
    ("POST", "/sites/{site_id}/pack/orders/{order_id}/registration-entry/"): 409,
}
# The routes of the help for members, the training, the media library, the member notices and the
# inquiries are reached only through a Santé site and need a body, a file or a stored record to
# do anything. They are gated before any of that is read, so a request with made-up ids and an empty
# body proves the gate: 403 billing_only when the site is closed, anything but 403 when it is served.
GATE_ONLY_PREFIXES = (
    "/sites/{site_id}/training/", "/sites/{site_id}/media/", "/sites/{site_id}/members/",
    "/sites/{site_id}/member-notices/", "/sites/{site_id}/inquiries/",
    "/sites/{site_id}/pack/payment-problems/",  # z8uq9mbbkk: gated by the pack router's sign-in step
    "/sites/{site_id}/pack/activation-cards/",  # z8uq9n2uth: the same step, behind the cards switch
    "/sites/{site_id}/pack/registrations/{member_id}/card/",
)
STAYS_ON = [
    ("GET", "/sites/{site_id}/"),
    ("GET", "/sites/{site_id}/billing/"),
    ("POST", "/sites/{site_id}/billing/cancel/"),
    ("POST", "/sites/{site_id}/billing/reactivate/"),
    # Paying by bank transfer (B2a): a suspended or ended site must still be able to pay.
    ("GET", "/sites/{site_id}/billing/payment/"),
    ("GET", "/sites/{site_id}/billing/usage/"),  # a closed site still sees what it owes
    ("GET", "/sites/{site_id}/billing/meters/"),  # display only; a closed site sees it too
    ("GET", "/sites/{site_id}/billing/payments/"),
    ("POST", "/sites/{site_id}/billing/payments/"),
    # Paying a bill the Subscription Credit covers (B6): a closed site must still be able to pay.
    ("POST", "/sites/{site_id}/billing/pay-with-credit/"),
    ("GET", "/sites/{site_id}/billing/payments/{payment_id}/"),
    ("GET", "/sites/{site_id}/billing/payments/{payment_id}/proof/"),
    # The invoice copies (B5): billing records, like the payments, stay readable.
    ("GET", "/sites/{site_id}/billing/invoices/"),
    ("GET", "/sites/{site_id}/billing/invoices/{invoice_id}/copy/"),
    # The billing profile and the statements (billing records) stay open to a closed site.
    ("GET", "/sites/{site_id}/billing/profile/"),
    ("PUT", "/sites/{site_id}/billing/profile/"),
    ("GET", "/sites/{site_id}/billing/statements/"),
    ("GET", "/sites/{site_id}/billing/statements/{number}/"),
    ("GET", "/sites/{site_id}/billing/statements/{number}/pdf/"),
]
MESSAGE = "This site is limited to Billing until its subscription continues."
SANTE_BODY = {"sponsor_id": "TAKEN-1"}


@override_settings(
    BILLING_ENABLED=True, SANTE_SETTINGS_ENABLED=True, SANTE_CATALOG_ENABLED=True,
    PAYMENT_METHODS_ENABLED=True, PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True,
    SHOP_ENABLED=True, META_EVENTS_ENABLED=True, META_CREDENTIALS_KEY=META_KEY,
    MEMBERS_ENABLED=True, INQUIRIES_ENABLED=True, BILLING_STATEMENTS_ENABLED=True, ACTIVATION_CARDS_ENABLED=True,
)
class BillingOnlyTestCase(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        use_local_private_store(self)
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        SiteBusinessProfile.objects.filter(site=self.site).update(  # a stored badge, so the seal GET has one to answer
            seal_key=private_files.save("sites/seal/site-1", PNG, "image/png"))
        self.subscription = Subscription.objects.get(site=self.site)
        self.start = self.subscription.trial_start_at
        self.trial_end = self.subscription.trial_end_at
        patcher = mock.patch("apps.billing.services.timezone")
        self.clock = patcher.start()
        self.addCleanup(patcher.stop)
        self.at(self.start + days(1))

    def at(self, moment):
        self.clock.now.return_value = moment
        return moment

    def call(self, method, template, client=None, site_id=None):
        path = "/v1" + template.replace("{site_id}", site_id or self.site_id)
        if template.startswith(GATE_ONLY_PREFIXES):
            path = re.sub(r"\{\w+\}", "x", path)  # made-up ids: the gate answers before any is read
            return self.send(method.lower(), path, None, client=client) if method != "GET" else self.get(path, client=client)
        if "/catalog/" in path:
            return catalog_call(self, method, path, client=client)
        if "/pack/" in path:
            return pack_call(self, method, path, client=client)
        if "/payment-methods/" in path:
            return payments_call(self, method, path, client=client)
        if "/shop-settings/" in path:
            if method == "GET":
                return self.get(path, client=client)
            return self.send("patch", path, {"free_shipping_minimum_centavos": 150000}, client=client)
        if path.endswith("/business-profile/seal/"):
            if method == "POST":
                return (client or self.client).post(
                    path, data={"seal": qr_file(name="seal.png")}, secure=True, HTTP_ORIGIN=ORIGIN)
            if method == "GET":  # the walk may have removed the badge just before
                SiteBusinessProfile.objects.filter(site__public_id=site_id or self.site_id, seal_key="").update(
                    seal_key=private_files.save("sites/seal/site-1", PNG, "image/png"))
        if method == "GET":
            return self.get(path, client=client)
        if "/meta/" in path:
            return self.send(method.lower(), path, {"pixel_id": META_PIXEL} if method == "PUT" else None, client=client)
        body = PROFILE_BODY if "business-profile" in path else SITE_BODY
        if "/sante/" in path:
            body = SANTE_BODY
        if "billing" in path:
            body = None
        return self.send(method.lower(), path, body, client=client)

    def assert_worked(self, method, template, response):
        if template.startswith(GATE_ONLY_PREFIXES):
            self.assertNotIn(response.status_code, (401, 403), response.content)
            self.assertLess(response.status_code, 500, response.content)
            return
        expected = OTHER_WHEN_WORKING.get((method, template), 201 if (method, template) in CREATED else 200)
        self.assertEqual(response.status_code, expected, response.content)

    def pay_first_cycle(self):
        with method_on_file():
            services.first_payment_succeeded(
                self.subscription, paid_at=self.trial_end, reference="first-1"
            )
        return self.subscription.cycles.get(sequence=1)

    def suspend(self):
        """Paid once, the renewal failed, 7 days passed and the sweep wrote it."""
        cycle = self.pay_first_cycle()
        services.renewal_failed(self.subscription, at=cycle.end_at)
        services.sweep(now=cycle.end_at + days(7))
        return self.at(cycle.end_at + days(8))

    def rows(self):
        return (
            list(Site.objects.order_by("pk").values()),
            list(SiteBusinessProfile.objects.order_by("pk").values()),
        )

    def assert_turned_off(self, client=None, site_id=None):
        before = self.rows()
        for method, template in TURNED_OFF:
            with self.subTest(method=method, template=template):
                body = self.error(
                    self.call(method, template, client=client, site_id=site_id),
                    403, "billing_only",
                )
                self.assertEqual(body, {"code": "billing_only", "message": MESSAGE})
        self.assertEqual(self.rows(), before)

    def assert_working(self):
        for method, template in TURNED_OFF:
            with self.subTest(method=method, template=template):
                self.assert_worked(method, template, self.call(method, template))


class BillingOnlyTests(BillingOnlyTestCase):
    def test_a_suspended_site(self):
        self.suspend()

        self.assert_turned_off()

    def test_the_billing_only_403_writes_one_security_line_without_email_ip_or_ids(self):
        self.suspend()

        with self.assertLogs("security", level="WARNING") as logs:
            response = self.call("GET", "/sites/{site_id}/business-profile/")

        self.assertEqual(self.error(response, 403, "billing_only")["message"], MESSAGE)
        self.assertEqual(len(logs.output), 1, logs.output)
        line = logs.output[0]
        self.assertIn("event=billing_only ", line)
        self.assertIn("reason=billing_only ", line)
        self.assertIn("authenticated=yes", line)
        self.assertIn("route=v1/sites/<site_id>/business-profile/", line)
        for text in ("example.test", "@", "203.0.113", self.site_id, str(self.account.public_id)):
            self.assertNotIn(text, line)

    def test_a_site_past_the_due_date_plus_7_days_even_if_the_sweep_never_ran(self):
        cycle = self.pay_first_cycle()
        self.at(cycle.end_at + days(7))

        self.assert_turned_off()
        self.assertEqual(Subscription.objects.get(pk=self.subscription.pk).state, "active")

    def test_a_trial_that_ended_with_no_payment_method_swept_or_not(self):
        self.at(self.trial_end)
        self.assert_turned_off()

        services.sweep(now=self.trial_end)
        self.at(self.trial_end + days(1))
        self.assert_turned_off()

    def test_a_cancelled_trial(self):
        services.cancel(self.subscription, now=self.start + days(2))
        self.at(self.start + days(2))

        self.assert_turned_off()

    def test_a_paid_cancellation_at_and_after_its_service_end(self):
        cycle = self.pay_first_cycle()
        services.cancel(self.subscription, now=self.trial_end + days(3))

        for moment in (cycle.end_at, cycle.end_at + days(30)):
            with self.subTest(moment=moment):
                self.at(moment)
                self.assert_turned_off()

    def test_everything_works_while_the_site_is_served(self):
        self.assert_working()  # on trial

        cycle = self.pay_first_cycle()
        self.at(self.trial_end + days(1))
        self.assert_working()  # paid
        self.at(cycle.end_at + days(7) - days(1))
        self.assert_working()  # past the cycle end, no outcome yet, inside the 7 days

        services.renewal_failed(self.subscription, at=cycle.end_at)
        self.assert_working()  # payment needs attention

    def test_everything_works_for_a_cancellation_inside_its_paid_period(self):
        cycle = self.pay_first_cycle()
        services.cancel(self.subscription, now=self.trial_end + days(3))
        self.at(cycle.end_at - days(1))

        self.assert_working()

    def test_an_exempt_site_is_never_billing_only(self):
        services.sweep(now=self.trial_end)
        Subscription.objects.filter(pk=self.subscription.pk).update(billing_exempt=True)
        self.at(self.trial_end + days(400))

        self.assert_working()

    def test_a_site_with_no_subscription_is_never_billing_only(self):
        self.subscription.transitions.all().delete()
        self.subscription.cycles.all().delete()
        self.subscription.delete()

        self.assert_working()

    def test_with_the_switch_off_nothing_is_refused(self):
        self.suspend()

        with override_settings(BILLING_ENABLED=False):
            self.assert_working()

    def test_another_accounts_site_still_answers_404_never_403(self):
        self.suspend()
        ben = self.other_client()

        for method, template in TURNED_OFF:
            with self.subTest(method=method, template=template):
                self.error(self.call(method, template, client=ben), 404, "not_found")

    def test_a_signed_out_request_still_answers_401(self):
        self.suspend()
        self.client.cookies.clear()

        for method, template in TURNED_OFF:
            with self.subTest(method=method, template=template):
                self.error(self.call(method, template), 401, "unauthenticated")

    def test_my_second_site_keeps_working_while_my_first_is_suspended(self):
        self.suspend()
        site = make_site(self.account, name="second-store", first=False)
        second = services.start_subscription(site, self.account)
        Subscription.objects.filter(pk=second.pk).update(billing_exempt=True)
        other = site.public_id

        self.assert_turned_off()
        for method, template in TURNED_OFF:
            with self.subTest(method=method, template=template):
                self.assert_worked(method, template, self.call(method, template, site_id=other))


class RouteInventoryTests(BillingOnlyTestCase):
    def routes(self):
        return (
            routes_under_a_site(sites_router)
            + routes_under_a_site(billing_router)
            + routes_under_a_site(sante_router)
            + routes_under_a_site(catalog_router)
            + routes_under_a_site(payments_router)
            + routes_under_a_site(shop_settings_router)
            + routes_under_a_site(pack_router)
            + routes_under_a_site(pack_journey_router)
            + routes_under_a_site(meta_router)
            + routes_under_a_site(training_router)
            + routes_under_a_site(media_library_router)
            + routes_under_a_site(member_recovery_router)
            + routes_under_a_site(member_notices_router)
            + routes_under_a_site(inquiries_router)
            + routes_under_a_site(statements_router)
        )

    def test_every_route_under_a_site_is_turned_off_or_allowed_by_name(self):
        self.assertEqual(
            sorted(self.routes()), sorted(TURNED_OFF + STAYS_ON),
            "A route under sites/{site_id}/ was added or removed: decide whether a suspended "
            "or ended site may use it, and list it in TURNED_OFF or STAYS_ON.",
        )
        self.assertFalse(set(TURNED_OFF) & set(STAYS_ON))

    def test_a_suspended_site_gets_403_on_the_first_list_and_never_on_the_second(self):
        self.suspend()

        for method, template in TURNED_OFF:
            with self.subTest(method=method, template=template):
                self.error(self.call(method, template), 403, "billing_only")
        for method, template in STAYS_ON:
            with self.subTest(method=method, template=template):
                response = self.call(method, template)
                self.assertNotEqual(response.status_code, 403, response.content)


class UnchangedEndpointsTests(BillingOnlyTestCase):
    """GET sites/, GET sites/{id}/ and GET account/setup/ answer for a suspended and for an
    ended site byte for byte what they answer for the same site on trial."""

    def answers(self):
        found = {}
        for path in ("/v1/sites/", f"/v1/sites/{self.site_id}/", "/v1/account/setup/"):
            response = self.get(path)
            self.assertEqual(response.status_code, 200, response.content)
            found[path] = response.content
        return found

    def test_a_suspended_site(self):
        on_trial = self.answers()

        self.suspend()

        self.assertEqual(self.answers(), on_trial)

    def test_an_ended_site(self):
        on_trial = self.answers()

        self.at(self.trial_end)
        self.assertEqual(self.answers(), on_trial)  # ended by the time, not yet swept

        services.sweep(now=self.trial_end)
        self.at(self.trial_end + days(1))
        self.assertEqual(self.answers(), on_trial)

    def test_a_cancelled_site_after_its_service_end(self):
        on_trial = self.answers()

        cycle = self.pay_first_cycle()
        services.cancel(self.subscription, now=self.trial_end + days(3))
        self.at(cycle.end_at)

        self.assertEqual(self.answers(), on_trial)

    def test_the_setup_carries_no_billing_state_or_new_blocked_reason(self):
        on_trial = self.get("/v1/account/setup/").json()

        self.suspend()
        suspended = self.get("/v1/account/setup/").json()

        self.assertEqual(suspended, on_trial)
        self.assertEqual(
            (suspended.get("state"), suspended.get("blocked_reason")),
            (on_trial.get("state"), on_trial.get("blocked_reason")),
        )
        self.assertNotIn("billing", str(suspended).lower())
