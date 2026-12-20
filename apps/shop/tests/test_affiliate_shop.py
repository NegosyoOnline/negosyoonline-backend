"""The Affiliate Shop (apps/shop/api_affiliate.py): the gate, products, quote, discount, free shipping,
Xendit placement and payment, recipients, own-orders isolation. All Xendit traffic is the fake."""
import json

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.members.models import Member
from apps.payments import fake_xendit
from apps.payments.models import XenditEvent
from apps.pack.tests.xendit_base import FERNET_KEY, give_key, post_webhook
from apps.shop import affiliate, constants as C, recipients, xendit
from apps.shop.models import ShopOrder, ShopRecipient, ShopSettings
from apps.shop.tests.base import HOST, MANILA_ADDRESS, NOT_FOUND, PNG, ShopTestCase


@override_settings(XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY)
class AffiliateShopTests(ShopTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        self.cred = give_key(self.site)

    def affiliate_member(self, email="aff@example.test", mobile="09181234567", site=None):
        member = self.member(email=email, mobile=mobile, name="Ana Affiliate", site=site)
        Member.objects.filter(pk=member.pk).update(membership_type="affiliate")
        member.refresh_from_db()
        return member

    def call(self, path, member, **fields):
        return self.post(f"member/shop/{path}", token=self.token(member), **fields)

    def place_as(self, member, key="k1", lines=None, token=None, proof=False, **extra):
        token = token or self.token(member)
        lines = lines or self.cart(2, 0)
        priced = self.post("member/shop/quote/", token=token, lines=lines, address=MANILA_ADDRESS).json()
        body = {
            "host": "anas-store.negosyotest.com", "visitor_ip": "203.0.113.50", "token": token,
            "lines": json.dumps(lines), "address": json.dumps(MANILA_ADDRESS),
            "receiver_name": "Lola Receiver", "receiver_mobile": "09171112222",
            "contact_email": "lola@example.test",
            "fingerprint": priced.get("fingerprint", ""), "submit_key": key,
        }
        body.update(extra)
        if proof:
            body["proof"] = SimpleUploadedFile("p.png", PNG, content_type="image/png")
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                "/storefront/v1/member/shop/orders/place/", body, secure=True, **self.headers())

    def placed(self, member, **kw):
        response = self.place_as(member, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), ShopOrder.objects.get(public_id=response.json()["order_id"])

    def webhook(self, order, status="PAID", **doc_fields):
        doc = dict(fake_xendit.get(order.xendit_invoice_id))
        doc.update(doc_fields)
        doc["status"] = status
        if status in ("PAID", "SETTLED"):
            doc.setdefault("paid_at", "2026-11-18T10:00:00.000Z")
            doc.setdefault("paid_amount", doc["amount"])
            fake_xendit._invoices[doc["id"]] = dict(doc)
        from apps.pack.tests.xendit_base import TOKEN
        return post_webhook(self.client, self.cred, doc, token=TOKEN)

    # -- the gate
    def test_signed_out_and_non_affiliate_get_the_plain_404(self):
        member = self.member()
        for path in ("products/", "payment/", "orders/", "quote/", "recipients/"):
            self.assertEqual(self.post(f"member/shop/{path}", token="").json(), NOT_FOUND)
            response = self.call(path, member)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    def test_another_sites_affiliate_session_is_refused(self):
        member = self.affiliate_member(site=self.other_site)
        self.assertEqual(self.post("member/shop/products/", token=self.token(member)).status_code, 404)

    @override_settings(SHOP_ENABLED=False)
    def test_shop_off_is_404(self):
        self.assertEqual(self.call("products/", self.affiliate_member()).status_code, 404)

    # -- products, quote, discount
    def test_products_list_active_only_with_srp(self):
        self.product("FX-OFF", 5000, "0.1000", active=False)
        body = self.call("products/", self.affiliate_member()).json()
        self.assertEqual([p["code"] for p in body["products"]], ["FX-A", "FX-B"])
        self.assertEqual(body["products"][0]["srp_centavos"], 10000)
        self.assertEqual(body["products"][0]["price_centavos"], 10000)
        self.assertNotIn("earnings_rate", json.dumps(body))

    def test_quote_srp_and_aliases(self):
        member = self.affiliate_member()
        body = self.call("quote/", member, lines=self.cart(2, 1)).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["subtotal_centavos"], 2 * 10000 + 25050)
        self.assertNotIn("home_address", body)
        alias = self.call("quote/", member, lines=[{"product_id": self.a.public_id, "quantity": 2}]).json()
        self.assertEqual(alias["subtotal_centavos"], 20000)

    def test_discount_zero_and_twenty(self):
        self.assertEqual(affiliate.unit_centavos(25050), 25050)
        member = self.affiliate_member()
        with override_settings(SHOP_AFFILIATE_DISCOUNT_PCT=20):
            self.assertEqual(affiliate.unit_centavos(25050), 20040)
            self.assertEqual(affiliate.unit_centavos(10001), 8001)  # 8000.8 rounds half up
            body = self.call("quote/", member, lines=self.cart(2, 1)).json()
            self.assertEqual(body["subtotal_centavos"], 2 * 8000 + 20040)

    # -- free shipping
    @override_settings(SHOP_SHIPPING_POLICY="charge")
    def test_free_shipping_minimum(self):
        member = self.affiliate_member()
        default = self.call("quote/", member, lines=self.cart(1, 0), address=MANILA_ADDRESS).json()  # no row = PHP 1,500
        self.assertGreater(default["shipping"]["charged_centavos"], 0)
        self.assertEqual(default["shipping"]["more_for_free_centavos"], 150000 - 10000)
        ShopSettings.objects.create(site=self.site, free_shipping_min_centavos=0)  # a saved 0 = always free (promo)
        free = self.call("quote/", member, lines=self.cart(1, 0), address=MANILA_ADDRESS).json()
        self.assertEqual((free["shipping"]["charged_centavos"], free["shipping"]["more_for_free_centavos"]), (0, None))
        ShopSettings.objects.filter(site=self.site).update(free_shipping_min_centavos=150000)
        below = self.call("quote/", member, lines=self.cart(1, 0), address=MANILA_ADDRESS).json()
        self.assertGreater(below["shipping"]["charged_centavos"], 0)
        self.assertEqual(below["shipping"]["more_for_free_centavos"], 150000 - 10000)
        self.assertEqual(below["total_centavos"], 10000 + below["shipping"]["charged_centavos"])
        ShopSettings.objects.filter(site=self.site).update(free_shipping_min_centavos=10000)
        reached = self.call("quote/", member, lines=self.cart(1, 0), address=MANILA_ADDRESS).json()
        self.assertEqual((reached["shipping"]["charged_centavos"], reached["shipping"]["more_for_free_centavos"]), (0, None))

    # -- placement and payment (Xendit only)
    def test_place_makes_an_awaiting_xendit_order_with_an_invoice(self):
        member = self.affiliate_member()
        body, order = self.placed(member)
        self.assertEqual(order.buyer_kind, "affiliate")
        self.assertEqual(order.ship_mode, "guest")
        self.assertEqual((order.payment_method, order.payment_status), ("xendit", "awaiting_xendit"))
        self.assertRegex(order.xendit_external_id, rf"^sp-{self.site.pk}-[0-9a-f]{{24}}$")
        self.assertEqual(body["invoice_url"], order.xendit_invoice_url)
        self.assertEqual(fake_xendit.get(order.xendit_invoice_id)["amount"], order.total_centavos / 100)
        self.assertFalse(hasattr(order, "proof"))
        self.assertEqual(len(mail.outbox), 0)  # emails go out when it is paid
        self.assertEqual(body["order_number"], order.order_number)

    def test_invoice_return_url_is_the_affiliate_shop_page(self):
        _, order = self.placed(self.affiliate_member())
        invoice = fake_xendit.get(order.xendit_invoice_id)
        want = f"https://{HOST}{C.RETURN_PATH}?order={order.public_id}"
        self.assertEqual(C.RETURN_PATH, "/dashboard/shop/return/")
        self.assertEqual((invoice["success_redirect_url"], invoice["failure_redirect_url"]), (want, want))

    def test_a_proof_is_refused(self):
        member = self.affiliate_member()
        response = self.place_as(member, proof=True)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "proof_not_accepted")
        self.assertFalse(ShopOrder.objects.exists())

    @override_settings(SHOP_AFFILIATE_DISCOUNT_PCT=20)
    def test_place_with_discount_keeps_srp_and_charged(self):
        _, order = self.placed(self.affiliate_member(), lines=self.cart(2, 1))
        line = order.lines.first()
        self.assertEqual((line.srp_centavos, line.line_srp_total_centavos, line.line_charged_centavos), (10000, 20000, 16000))
        self.assertEqual(order.subtotal_centavos, 16000 + 20040)

    def test_replay_and_non_affiliate_refused(self):
        member = self.affiliate_member()
        first, _ = self.placed(member, key="same")
        again, _ = self.placed(member, key="same")
        self.assertTrue(again["replay"])
        self.assertEqual(again["order_id"], first["order_id"])
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(self.place_as(self.member(), key="x").status_code, 404)

    def test_paid_webhook_verifies_and_emails(self):
        member = self.affiliate_member()
        _, order = self.placed(member)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.webhook(order)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.payment_method), ("verified", "xendit"))
        self.assertIsNotNone(order.verified_at)
        self.assertEqual(XenditEvent.objects.get().outcome, "applied")
        self.assertIn("xendit_paid", [e.kind for e in order.events.all()])
        self.assertTrue(any(m.to == ["lola@example.test"] for m in mail.outbox))
        detail = self.call(f"orders/{order.public_id}/", member).json()
        self.assertEqual((detail["payment_state"], detail["payment_status"], detail["can_pay_again"]), ("verified", "verified", False))

    def test_wrong_amount_is_held_and_expiry_allows_pay_again(self):
        member = self.affiliate_member()
        _, order = self.placed(member)
        self.webhook(order, amount=1.0, paid_amount=1.0)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "xendit_mismatch")
        _, second = self.placed(member, key="k2")
        self.webhook(second, status="EXPIRED")
        second.refresh_from_db()
        self.assertEqual(second.payment_status, "xendit_expired")
        detail = self.call(f"orders/{second.public_id}/", member).json()
        self.assertEqual((detail["payment_state"], detail["can_pay_again"]), ("expired", True))
        old = second.xendit_external_id
        again = self.call(f"orders/{second.public_id}/pay/", member).json()
        second.refresh_from_db()
        self.assertTrue(again["invoice_url"])
        self.assertNotEqual(second.xendit_external_id, old)
        self.assertEqual(second.payment_status, "awaiting_xendit")

    def test_reconcile_applies_a_paid_invoice(self):
        from apps.payments import reconcile
        from django.utils import timezone
        from datetime import timedelta
        _, order = self.placed(self.affiliate_member())
        ShopOrder.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(minutes=30))
        fake_xendit.pay(order.xendit_invoice_id)
        self.assertEqual(reconcile.run(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")

    def test_pack_reference_does_not_reach_shop(self):
        self.assertIsNone(xendit.handle(self.site, type("S", (), {"external_id": "np-1-abc"})()))

    # -- recipients
    def test_recipients_add_list_archive_isolated(self):
        mine, other = self.affiliate_member(), self.affiliate_member("aff2@example.test", "09191234567")
        added = self.call("recipients/add/", mine, name="Lola", mobile="09171112222", address=MANILA_ADDRESS)
        self.assertEqual(added.status_code, 200, added.content)
        rid = added.json()["id"]
        self.assertEqual([r["name"] for r in self.call("recipients/", mine).json()["recipients"]], ["Lola"])
        self.assertEqual(self.call("recipients/", other).json(), {"recipients": []})
        self.assertEqual(self.call(f"recipients/{rid}/archive/", other).status_code, 404)
        self.assertEqual(self.call(f"recipients/{rid}/archive/", mine).json(), {"archived": True})
        self.assertEqual(self.call("recipients/", mine).json(), {"recipients": []})
        self.assertEqual(ShopRecipient.objects.count(), 1)  # archived, never deleted
        bad = self.call("recipients/add/", mine, name="", mobile="1", address={})
        self.assertEqual(bad.status_code, 422)

    def add_recipient(self, member, **extra):
        fields = {"name": "Lola", "mobile": "09171112222", "address": MANILA_ADDRESS, **extra}
        return self.call("recipients/add/", member, **fields)

    def test_recipient_email_blank_is_fine_and_returned_empty(self):
        mine = self.affiliate_member()
        for extra in ({}, {"email": ""}, {"email": "   "}):
            added = self.add_recipient(mine, **extra)
            self.assertEqual((added.status_code, added.json()["email"]), (200, ""), extra)
        self.assertEqual({r["email"] for r in self.call("recipients/", mine).json()["recipients"]}, {""})

    def test_recipient_email_saved_trimmed_and_listed(self):
        mine = self.affiliate_member()
        added = self.add_recipient(mine, email="  Lola@Example.TEST ")
        self.assertEqual(added.status_code, 200, added.content)
        self.assertEqual(added.json()["email"], "lola@example.test")
        self.assertEqual(self.call("recipients/", mine).json()["recipients"][0]["email"], "lola@example.test")
        self.assertEqual(ShopRecipient.objects.get().email, "lola@example.test")

    def test_recipient_email_invalid_is_refused(self):
        mine = self.affiliate_member()
        for bad in ("lola", "lola@", "lola@example", "a b@c.test"):
            response = self.add_recipient(mine, email=bad)
            self.assertEqual(response.status_code, 422, bad)
            self.assertIn("email", response.json()["error"]["fields"], bad)
        self.assertEqual(ShopRecipient.objects.count(), 0)

    def test_another_member_cannot_read_or_use_the_recipient_email(self):
        mine, other = self.affiliate_member(), self.affiliate_member("aff2@example.test", "09191234567")
        rid = self.add_recipient(mine, email="lola@example.test").json()["id"]
        self.assertEqual(self.call("recipients/", other).json(), {"recipients": []})
        self.assertEqual(recipients.email_for(self.site, other, rid), "")
        self.assertEqual(recipients.email_for(self.site, mine, rid), "lola@example.test")
        # the other member's order naming my recipient does not pick up its email: it keeps today's address
        _, order = self.placed(other, key="x", contact_email="", recipient_id=rid)
        self.assertEqual(order.contact_email, "")

    def test_order_updates_go_to_the_recipient_email_when_set(self):
        mine = self.affiliate_member()
        rid = self.add_recipient(mine, email="Lola@Example.test").json()["id"]
        _, order = self.placed(mine, key="r1", contact_email="", recipient_id=rid)
        self.assertEqual(order.contact_email, "lola@example.test")
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order)
        self.assertTrue(any(m.to == ["lola@example.test"] for m in mail.outbox))
        self.assertFalse(any(m.to == [mine.email] for m in mail.outbox))

    def test_order_updates_keep_todays_address_when_the_recipient_email_is_blank(self):
        mine = self.affiliate_member()
        rid = self.add_recipient(mine).json()["id"]
        _, order = self.placed(mine, key="r2", contact_email="", recipient_id=rid)
        self.assertEqual(order.contact_email, "")  # the notices then use the account's email, as before
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order)
        self.assertTrue(any(m.to == [mine.email] for m in mail.outbox))
        # no recipient_id at all: the posted contact_email still wins, exactly as before
        _, plain = self.placed(mine, key="r3")
        self.assertEqual(plain.contact_email, "lola@example.test")

    # -- own orders only
    def test_own_orders_isolated(self):
        mine, other = self.affiliate_member(), self.affiliate_member("aff2@example.test", "09191234567")
        order_a = self.placed(mine, key="a")[0]["order_id"]
        order_b = self.placed(other, key="b")[0]["order_id"]
        self.assertEqual([o["id"] for o in self.call("orders/", mine).json()["orders"]], [order_a])
        self.assertEqual(self.call(f"orders/{order_a}/", mine).json()["lines"][0]["code"], "FX-A")
        hidden = self.call(f"orders/{order_b}/", mine)
        self.assertEqual((hidden.status_code, hidden.json()), (404, NOT_FOUND))
        self.assertEqual(self.call(f"orders/{order_b}/pay/", mine).status_code, 404)

    def test_other_site_orders_not_visible(self):
        mine = self.affiliate_member()
        ShopOrder.objects.create(
            site=self.other_site, order_number="SO00001", buyer_kind="affiliate", member=mine, ship_mode="guest",
            receiver_name="X", receiver_mobile="09171234567", delivery_address={}, payment_status="pending_review",
            subtotal_centavos=100, total_centavos=100, shipping_policy="zero", quote_fingerprint="f",
            idempotency_key="i", view_token_hash="h",
        )
        self.assertEqual(self.call("orders/", mine).json(), {"orders": []})
