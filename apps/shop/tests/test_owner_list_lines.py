"""ONE-ORDERS-LIST (ClickUp z8uq9mqquh): the owner's shop list rows carry the product names, the tracking number and the ship and
delivery days, so the one Orders table needs no read of each order."""
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.shop import api_owner as shop, constants as C
from apps.shop.models import ShopOrderLine
from apps.shop.tests.owner_base import OwnerTestCase, make_order


class OwnerListLinesTests(OwnerTestCase):
    def test_row_has_lines_tracking_and_days(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True, delivered=True)
        ShopOrderLine.objects.create(
            order=order, position=2, product_id="prod_y", code="FX-B", name="Fixture B", revision=1, srp_centavos=500,
            earnings_rate="0.3500", quantity=3, line_srp_total_centavos=1500, line_earnings_centavos=525,
            line_members_total_centavos=975, line_charged_centavos=1500,
        )
        row = shop.list_orders(self.site)["orders"][0]
        self.assertEqual(row["lines"], [{"name": "Fixture A", "quantity": 1}, {"name": "Fixture B", "quantity": 3}])
        self.assertEqual((row["courier_label"], row["tracking_no"]), ("J&T", "T123"))
        self.assertTrue(row["shipped_on"] and row["delivered_on"])

    def test_unshipped_row_has_empty_days(self):
        make_order(self.site)
        row = shop.list_orders(self.site)["orders"][0]
        self.assertEqual((row["tracking_no"], row["shipped_on"], row["delivered_on"]), ("", None, None))

    def test_lines_are_not_one_query_per_order(self):
        make_order(self.site)
        with CaptureQueriesContext(connection) as few:
            shop.list_orders(self.site)
        for _ in range(4):
            make_order(self.site)
        with CaptureQueriesContext(connection) as many:
            shop.list_orders(self.site)
        self.assertEqual(len(many), len(few))

    def test_other_site_orders_are_not_listed(self):
        _ben, _site, order, _proof = self.other_site()
        self.assertEqual(shop.list_orders(self.site)["orders"], [])
