"""The Affiliate Shop routes (apps/shop/api_affiliate.py): the gate, products, quote, placement,
the affiliate discount, and the isolation of an affiliate's own orders."""
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.members.models import Member
from apps.shop import affiliate
from apps.shop.models import ShopOrder
from apps.shop.tests.base import MANILA_ADDRESS, NOT_FOUND, PNG, ShopTestCase

import json


class AffiliateShopTests(ShopTestCase):
    def affiliate_member(self, email="aff@example.test", mobile="09181234567", site=None):
        member = self.member(email=email, mobile=mobile, name="Ana Affiliate", site=site)
        Member.objects.filter(pk=member.pk).update(membership_type="affiliate")
        member.refresh_from_db()
        return member

    def call(self, path, member, **fields):
        return self.post(f"member/shop/{path}", token=self.token(member), **fields)

    def affiliate_place(self, member, token=None, key="k1", lines=None):
        token = token or self.token(member)
        lines = lines or self.cart(2, 0)
        priced = self.post("member/shop/quote/", token=token, lines=lines, address=MANILA_ADDRESS).json()
        body = {
            "host": "anas-store.negosyotest.com", "visitor_ip": "203.0.113.50", "token": token,
            "lines": json.dumps(lines), "address": json.dumps(MANILA_ADDRESS),
            "receiver_name": "Lola Receiver", "receiver_mobile": "09171112222",
            "fingerprint": priced.get("fingerprint", ""), "submit_key": key, "account_id": self.account.public_id,
            "reference_number": "REF9", "amount_sent": "200.00",
            "proof": SimpleUploadedFile("p.png", PNG, content_type="image/png"),
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                "/storefront/v1/member/shop/orders/place/", body, secure=True, **self.headers()), priced

    # -- the gate
    def test_signed_out_and_non_affiliate_get_the_plain_404(self):
        member = self.member()
        for path in ("products/", "payment/", "orders/", "quote/"):
            self.assertEqual(self.post(f"member/shop/{path}", token="").json(), NOT_FOUND)
            response = self.call(path, member)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    def test_another_sites_affiliate_session_is_refused(self):
        member = self.affiliate_member(site=self.other_site)
        token = self.token(member)
        self.assertEqual(self.post("member/shop/products/", token=token).status_code, 404)

    @override_settings(SHOP_ENABLED=False)
    def test_shop_off_is_404(self):
        self.assertEqual(self.call("products/", self.affiliate_member()).status_code, 404)

    # -- products and quote
    def test_products_list_active_only_with_srp(self):
        self.product("FX-OFF", 5000, "0.1000", active=False)
        body = self.call("products/", self.affiliate_member()).json()
        self.assertEqual([p["code"] for p in body["products"]], ["FX-A", "FX-B"])
        self.assertEqual(body["products"][0]["srp_centavos"], 10000)
        self.assertEqual(body["products"][0]["price_centavos"], 10000)
        self.assertTrue(body["products"][0]["shipping_ready"])
        self.assertNotIn("earnings_rate", json.dumps(body))

    def test_quote_srp_and_no_member_fields(self):
        member = self.affiliate_member()
        body = self.call("quote/", member, lines=self.cart(2, 1)).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["subtotal_centavos"], 2 * 10000 + 25050)
        self.assertNotIn("home_address", body)
        self.assertEqual(body["lines"][0]["unit_members_price_centavos"], None)
        self.assertTrue(body["fingerprint"])

    def test_discount_zero_and_twenty(self):
        self.assertEqual(affiliate.unit_centavos(25050), 25050)
        member = self.affiliate_member()
        with override_settings(SHOP_AFFILIATE_DISCOUNT_PCT=20):
            self.assertEqual(affiliate.unit_centavos(25050), 20040)  # 250.50 x 0.8
            self.assertEqual(affiliate.unit_centavos(10001), 8001)  # 8000.8 rounds to 8001
            body = self.call("quote/", member, lines=self.cart(2, 1)).json()
            self.assertEqual(body["subtotal_centavos"], 2 * 8000 + 20040)
            self.assertEqual(self.call("products/", member).json()["products"][1]["price_centavos"], 20040)

    # -- placement
    def test_place_charges_srp_and_keeps_both_prices(self):
        member = self.affiliate_member()
        response, priced = self.affiliate_place(member)
        self.assertEqual(response.status_code, 200, response.content)
        order = ShopOrder.objects.get(public_id=response.json()["order_id"])
        self.assertEqual(order.member, member)
        self.assertEqual(order.buyer_kind, "member")  # TODO(migration): "affiliate"
        self.assertEqual(order.ship_mode, "guest")
        self.assertEqual(order.subtotal_centavos, 20000)
        self.assertEqual(order.total_centavos, priced["total_centavos"])
        self.assertEqual(order.delivery_address["city"], "Quezon City")

    @override_settings(SHOP_AFFILIATE_DISCOUNT_PCT=20)
    def test_place_with_discount(self):
        member = self.affiliate_member()
        response, _ = self.affiliate_place(member, lines=self.cart(2, 1))
        self.assertEqual(response.status_code, 200, response.content)
        order = ShopOrder.objects.get(public_id=response.json()["order_id"])
        line = order.lines.first()
        self.assertEqual((line.srp_centavos, line.line_srp_total_centavos, line.line_charged_centavos), (10000, 20000, 16000))
        self.assertEqual(order.subtotal_centavos, 16000 + 20040)

    def test_place_replay_and_non_affiliate_member_refused(self):
        member = self.affiliate_member()
        first, _ = self.affiliate_place(member, key="same")
        again, _ = self.affiliate_place(member, key="same")
        self.assertTrue(again.json()["replay"])
        self.assertEqual(again.json()["order_id"], first.json()["order_id"])
        plain = self.member()
        refused, _ = self.affiliate_place(plain, key="x")
        self.assertEqual(refused.status_code, 404)

    # -- own orders only
    def test_own_orders_isolated(self):
        mine, other = self.affiliate_member(), self.affiliate_member("aff2@example.test", "09191234567")
        order_a = self.affiliate_place(mine, key="a")[0].json()["order_id"]
        order_b = self.affiliate_place(other, key="b")[0].json()["order_id"]
        listed = [o["id"] for o in self.call("orders/", mine).json()["orders"]]
        self.assertEqual(listed, [order_a])
        self.assertEqual(self.call(f"orders/{order_a}/", mine).json()["lines"][0]["code"], "FX-A")
        hidden = self.call(f"orders/{order_b}/", mine)
        self.assertEqual((hidden.status_code, hidden.json()), (404, NOT_FOUND))

    def test_other_site_orders_not_visible(self):
        mine = self.affiliate_member()
        ShopOrder.objects.create(
            site=self.other_site, order_number="SO00001", buyer_kind="member", member=mine, ship_mode="guest",
            receiver_name="X", receiver_mobile="09171234567", delivery_address={}, payment_status="pending_review",
            subtotal_centavos=100, total_centavos=100, shipping_policy="zero", quote_fingerprint="f",
            idempotency_key="i", view_token_hash="h",
        )
        self.assertEqual(self.call("orders/", mine).json(), {"orders": []})
