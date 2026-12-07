"""The owner order detail returns the courier CODE (so the dash's Edit shipment prefills), while the
stored text and the buyer notice keep the readable name."""
from django.test import SimpleTestCase

from apps.shop import api_owner as shop, constants as C
from apps.shop.api_owner import courier_code
from apps.shop.tests.owner_base import OwnerTestCase, make_order


class CourierCodeTests(SimpleTestCase):
    def test_label_maps_back_to_code(self):
        self.assertEqual(courier_code("LBC"), ("lbc", ""))
        self.assertEqual(courier_code("J&T Express"), ("jnt", ""))
        self.assertEqual(courier_code(""), ("", ""))

    def test_typed_name_is_other(self):
        self.assertEqual(courier_code("My Rider"), ("other", "My Rider"))


class OwnerDetailCourierTests(OwnerTestCase):
    def test_detail_returns_code_after_ship_and_correct(self):
        account = self.site.account
        order, _ = make_order(self.site, status=C.VERIFIED)
        data = shop.ship_order(account, self.site, order.public_id, order.state_version, "lbc", "T9", None)
        order.refresh_from_db()
        self.assertEqual(order.courier, "LBC")  # stored readable (buyer notice)
        self.assertEqual((data["courier"], data["courier_other_name"], data["courier_label"]), ("lbc", "", "LBC"))
        data = shop.correct_order_shipment(
            account, self.site, order.public_id, order.state_version, "other", "T9", None, courier_other_name="My Rider",
        )
        self.assertEqual((data["courier"], data["courier_other_name"]), ("other", "My Rider"))
        self.assertEqual(shop.order_out(self.site, order.public_id)["courier"], "other")
