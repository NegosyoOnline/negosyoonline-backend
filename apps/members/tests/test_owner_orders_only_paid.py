"""ORDERS-ONLY-PAID for the Shop (ClickUp z8uq9mrmax): the Santé Dashboard owner routes never list or open an unpaid Xendit shop order."""
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.shop import constants as SC
from apps.shop.tests.owner_base import make_order as shop_order


class OwnerShopOnlyPaidTests(OwnerOrdersCase):
    def test_list_and_detail_hide_unpaid_xendit(self):
        hidden = [shop_order(self.site, status=s, method=SC.XENDIT)[0] for s in
                  (SC.AWAITING_XENDIT, SC.XENDIT_EXPIRED, SC.XENDIT_MISMATCH, SC.XENDIT_CLOSED)]
        paid = shop_order(self.site, status=SC.VERIFIED, method=SC.XENDIT)[0]
        bank = shop_order(self.site)[0]
        ids = {r["id"] for r in self.o("shop/orders/").json()["orders"]}
        self.assertEqual(ids, {paid.public_id, bank.public_id})
        for order in hidden:
            self.assertEqual(self.o(f"shop/orders/{order.public_id}/").status_code, 404)
        self.assertEqual(self.o(f"shop/orders/{paid.public_id}/").status_code, 200)
