"""SHOP-SETTINGS-IN-NEGOSYO-DASH-1500 (ClickUp z8uq9mqquh): the store owner sets the free-shipping minimum in the
NegosyoOnline dashboard, once for the whole store; no row = PHP 1,500."""
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.shop.models import ShopSettings
from apps.shop.tests.owner_base import OwnerTestCase


class ShopSettingsDashTests(OwnerTestCase):
    def path(self, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/shop-settings/"

    def test_default_is_1500_pesos_without_a_row(self):
        res = self.get(self.path())
        self.assertEqual((res.status_code, res.json()), (200, {"free_shipping_minimum_centavos": 150000}))

    def test_owner_saves_and_it_is_audited(self):
        res = self.patch(self.path(), {"free_shipping_minimum_centavos": 250000})
        self.assertEqual((res.status_code, res.json()), (200, {"free_shipping_minimum_centavos": 250000}))
        self.assertEqual(self.get(self.path()).json(), {"free_shipping_minimum_centavos": 250000})
        self.assertEqual(ShopSettings.objects.get(site=self.site).free_shipping_min_centavos, 250000)
        event = AccountAuditEvent.objects.filter(event="shop_free_shipping_minimum_set").latest("id")
        self.assertEqual((event.detail["old"], event.detail["new"]), (150000, 250000))

    def test_zero_is_saved_as_always_free(self):
        res = self.patch(self.path(), {"free_shipping_minimum_centavos": 0})
        self.assertEqual((res.status_code, res.json()), (200, {"free_shipping_minimum_centavos": 0}))
        self.assertEqual(self.get(self.path()).json(), {"free_shipping_minimum_centavos": 0})

    def test_bad_values_are_refused_with_a_message(self):
        for value in (-1, 100_000_001):
            res = self.patch(self.path(), {"free_shipping_minimum_centavos": value})
            self.assertEqual(res.status_code, 422, value)
            self.assertIn("free_shipping_minimum_centavos", res.json()["error"]["fields"])
        self.assertEqual(self.patch(self.path(), {}).status_code, 400)
        self.assertEqual(self.patch(self.path(), {"free_shipping_minimum_centavos": 5, "x": 1}).status_code, 400)
        self.assertFalse(ShopSettings.objects.filter(site=self.site).exists())

    def test_another_account_is_refused(self):
        ben = self.other_client()
        self.assertEqual(self.get(self.path(), client=ben).status_code, 404)
        res = self.send("patch", self.path(), {"free_shipping_minimum_centavos": 5}, client=ben)
        self.assertEqual(res.status_code, 404)
        self.assertFalse(ShopSettings.objects.filter(site=self.site).exists())

    def test_signed_out_is_refused(self):
        from django.test import Client

        self.assertEqual(self.get(self.path(), client=Client()).status_code, 401)

    @override_settings(SHOP_ENABLED=False)
    def test_shop_off_is_the_same_404(self):
        self.assertEqual(self.get(self.path()).status_code, 404)
        self.assertEqual(self.patch(self.path(), {"free_shipping_minimum_centavos": 5}).status_code, 404)

    def test_write_is_rate_limited(self):
        from apps.shop import constants as C

        limit = C.SETTINGS_WRITE_LIMIT[1]  # (scope, limit, window)
        for _ in range(limit):
            self.assertEqual(self.patch(self.path(), {"free_shipping_minimum_centavos": 5}).status_code, 200)
        self.assertEqual(self.patch(self.path(), {"free_shipping_minimum_centavos": 5}).status_code, 429)
