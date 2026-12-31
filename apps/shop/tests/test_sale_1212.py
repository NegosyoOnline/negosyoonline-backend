"""The 12.12 Mega Sale (apps/shop/api_sale_1212.py, sale_order.py, sale_stock.py): spec section 28 tests 1-10.
All Xendit traffic is the fake."""
import json
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.members.models import Member
from apps.pack.tests.xendit_base import FERNET_KEY, give_key, post_webhook
from apps.payments import fake_xendit
from apps.shop import constants as C, sale_1212, sale_stock, xendit
from apps.shop.models import ShopCampaignStock, ShopOrder
from apps.shop.tests.base import HOST, MANILA_ADDRESS, NOT_FOUND, ShopTestCase

A, B, CC = "SALE1212-A", "SALE1212-B", "SALE1212-C"
DURING = "2026-12-12T10:00:00+08:00"


def lines(a=0, b=0, c=0):
    return [{"id": i, "qty": q} for i, q in ((A, a), (B, b), (CC, c)) if q]


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class Sale1212Tests(ShopTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        self.cred = give_key(self.site)
        self.canister = self.product("SPHN01005", 28000, "0.1000")
        self.box = self.product("SPHN01001", 7400, "0.1000")
        self.set_stock(100, 100)
        self.override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.buyer = self.member(benefits=True)

    def set_stock(self, canisters, boxes):
        for code, units in (("SPHN01005", canisters), ("SPHN01001", boxes)):
            ShopCampaignStock.objects.update_or_create(
                site=self.site, campaign="sale_1212", component_code=code, defaults={"units_left": units})

    def left(self):
        return sale_stock.units_left(self.site)

    def call(self, path, member=None, **fields):
        token = self.token(member) if member is not None else ""
        return self.post(f"sale-1212/{path}", token=token, **fields)

    def affiliate_member(self):
        member = self.member(email="aff@example.test", mobile="09181234567", name="Ana Affiliate")
        Member.objects.filter(pk=member.pk).update(membership_type="affiliate")
        member.refresh_from_db()
        return member

    def place_as(self, member, cart, key="k1", fingerprint=None):
        token = self.token(member)
        if fingerprint is None:
            fingerprint = self.post("sale-1212/quote/", token=token, lines=cart).json().get("fingerprint", "")
        body = {
            "host": HOST, "visitor_ip": "203.0.113.50", "token": token, "lines": json.dumps(cart),
            "address": json.dumps(MANILA_ADDRESS), "receiver_name": "Lola Receiver",
            "receiver_mobile": "09171112222", "contact_email": "lola@example.test",
            "fingerprint": fingerprint, "submit_key": key,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/storefront/v1/sale-1212/orders/place/", body, secure=True, **self.headers())

    def placed(self, member, cart, **kw):
        response = self.place_as(member, cart, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), ShopOrder.objects.get(public_id=response.json()["order_id"])

    # -- tests 1-4: prices and component requirements
    def test_each_bundle_price_and_components(self):
        for cart, subtotal, need in (
            (lines(a=1), 168000, {"SPHN01005": 2}),
            (lines(b=1), 177600, {"SPHN01001": 8}),
            (lines(c=1), 172800, {"SPHN01005": 1, "SPHN01001": 4}),
        ):
            body = self.call("quote/", self.buyer, lines=cart).json()
            self.assertEqual((body["subtotal_centavos"], body["total_centavos"]), (subtotal, subtotal), cart)
            self.assertEqual(body["components_required"], need)
            self.assertEqual(body["shipping_centavos"], 0)

    def test_one_of_each(self):
        body = self.call("quote/", self.buyer, lines=lines(1, 1, 1)).json()
        self.assertEqual(
            (body["subtotal_centavos"], body["retail_total_centavos"], body["discount_centavos"],
             body["shipping_centavos"], body["total_centavos"]),
            (518400, 1728000, 1209600, 0, 518400))
        self.assertEqual(body["components_required"], {"SPHN01005": 3, "SPHN01001": 12})

    def test_quantity_changes_and_bad_lines(self):
        body = self.call("quote/", self.buyer, lines=lines(3, 2, 4)).json()
        self.assertEqual(body["components_required"], {"SPHN01005": 10, "SPHN01001": 32})
        self.assertEqual(body["subtotal_centavos"], 3 * 168000 + 2 * 177600 + 4 * 172800)
        self.assertEqual(self.call("quote/", self.buyer, lines=[{"id": self.a.public_id, "qty": 1}]).json()["error"]["code"], "invalid_line")
        self.assertEqual(self.call("quote/", self.buyer, lines=[{"id": A, "qty": 100}]).json()["error"]["code"], "invalid_quantity")
        self.assertEqual(self.call("quote/", self.buyer, lines=[]).json()["error"]["code"], "empty_cart")

    # -- test 6: oversell
    def test_oversell_refused_and_nothing_written(self):
        self.set_stock(9, 100)  # 3A+2B+4C needs 10 canisters
        quote = self.call("quote/", self.buyer, lines=lines(3, 2, 4))
        self.assertEqual((quote.status_code, quote.json()["error"]["code"]), (409, "sold_out"))
        response = self.place_as(self.buyer, lines(3, 2, 4), fingerprint="x")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "sold_out"))
        self.assertEqual(ShopOrder.objects.count(), 0)
        self.assertEqual(self.left(), {"SPHN01005": 9, "SPHN01001": 100})

    def test_aggregate_check_and_deduction(self):
        self.set_stock(10, 32)
        self.assertEqual(self.call("quote/", self.buyer, lines=lines(3, 2, 4)).status_code, 200)
        _, order = self.placed(self.buyer, lines(3, 2, 4))
        self.assertEqual(self.left(), {"SPHN01005": 0, "SPHN01001": 0})
        self.assertEqual(self.call("quote/", self.buyer, lines=lines(a=1)).json()["error"]["code"], "sold_out")
        state = self.call("state/", self.buyer).json()
        self.assertTrue(all(b["sold_out"] for b in state["bundles"]))
        self.assertNotIn("units_left", json.dumps(state))

    def test_state_sold_out_per_bundle(self):
        self.set_stock(0, 8)
        sold = {b["id"]: b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]}
        self.assertEqual(sold, {A: True, B: False, CC: True})

    # -- test 7: schedule, server side
    def test_schedule_before_during_after(self):
        for now, state, code in (
            ("2026-12-09T23:59:59+08:00", "before", "sale_not_started"),
            ("2026-12-10T00:00:00+08:00", "during", None),
            ("2026-12-15T23:59:59+08:00", "during", None),
            ("2026-12-16T00:00:00+08:00", "after", "sale_ended"),
        ):
            with override_settings(SALE_1212_TEST_NOW=now):
                self.assertEqual(self.call("state/", self.buyer).json()["state"], state)
                quote = self.call("quote/", self.buyer, lines=lines(a=1))
                if code:
                    self.assertEqual((quote.status_code, quote.json()["error"]["code"]), (409, code))
                    placed = self.place_as(self.buyer, lines(a=1), fingerprint="x")
                    self.assertEqual(placed.json()["error"]["code"], code)
                else:
                    self.assertEqual(quote.status_code, 200)
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_state_shape(self):
        body = self.call("state/", self.buyer).json()
        self.assertEqual(body["state"], "during")
        self.assertTrue(body["eligible"])
        self.assertIsNone(body["reason"])
        self.assertEqual(body["payment_methods"], ["xendit"])
        self.assertTrue(body["server_now"].endswith("+08:00"))
        self.assertEqual(body["starts_at"], "2026-12-10T00:00:00+08:00")
        self.assertEqual(body["ends_at"], "2026-12-16T00:00:00+08:00")
        bundle_c = body["bundles"][2]
        self.assertEqual(
            (bundle_c["id"], bundle_c["retail_centavos"], bundle_c["price_centavos"], bundle_c["savings_centavos"]),
            (CC, 576000, 172800, 403200))
        self.assertEqual([c["code"] for c in bundle_c["components"]], ["SPHN01005", "SPHN01001"])
        self.assertEqual([c["qty"] for c in bundle_c["components"]], [1, 4])
        self.assertIn("image_url", bundle_c["components"][0])

    @override_settings(SALE_1212_ALLOW_TEST_NOW=False)
    def test_test_clock_ignored_without_permission(self):
        with override_settings(SALE_1212_TEST_NOW="2020-01-01T00:00:00+08:00", DEBUG=False):
            self.assertEqual(sale_1212.now().year, timezone.now().astimezone(sale_1212.TZ).year)

    # -- test 8: eligibility
    def test_eligibility(self):
        def reason(member):
            return self.call("state/", member).json()
        affiliate = self.affiliate_member()
        self.assertEqual(reason(None)["reason"], "signed_out")
        self.assertEqual(reason(affiliate)["reason"], "affiliate")
        plain = self.member(email="plain@example.test", mobile="09190000001")
        self.assertEqual(reason(plain)["reason"], "no_benefits")
        distributor = self.member(email="dist@example.test", mobile="09190000002", benefits=True)
        Member.objects.filter(pk=distributor.pk).update(membership_type="distributor")
        self.assertTrue(reason(distributor)["eligible"])
        self.assertTrue(reason(self.buyer)["eligible"])
        for member in (None, affiliate, plain):
            quote = self.call("quote/", member, lines=lines(a=1))
            body = quote.json()
            self.assertEqual((quote.status_code, body["error"]["code"]), (409, "not_eligible"))
        self.assertEqual(self.call("quote/", None, lines=lines(a=1)).json()["error"]["fields"]["reason"], ["signed_out"])
        response = self.place_as(plain, lines(a=1), fingerprint="x")
        self.assertEqual(response.json()["error"]["code"], "not_eligible")
        self.assertEqual(ShopOrder.objects.count(), 0)

    # -- SALE-1212-LEGACY-ELIGIBLE (Coach Ed, 2026-12-10): a legacy distributor claim is eligible without a pack order
    def legacy_claim(self, email="legacy@example.test", mobile="09190000003", membership_type="distributor"):
        member = self.member(email=email, mobile=mobile)
        Member.objects.filter(pk=member.pk).update(source="distributor_claim", membership_type=membership_type)
        member.refresh_from_db()
        return member

    def test_legacy_claim_distributor_eligible_without_pack(self):
        legacy = self.legacy_claim()
        state = self.call("state/", legacy).json()
        self.assertEqual((state["eligible"], state["reason"]), (True, None))
        self.assertEqual(self.call("quote/", legacy, lines=lines(a=1)).status_code, 200)
        _, order = self.placed(legacy, lines(a=1))
        self.assertEqual(order.member_id, legacy.pk)

    def test_legacy_claim_affiliate_refused(self):
        legacy = self.legacy_claim(membership_type="affiliate")
        self.assertEqual(self.call("state/", legacy).json()["reason"], "affiliate")
        self.assertEqual(self.call("quote/", legacy, lines=lines(a=1)).json()["error"]["code"], "not_eligible")

    def test_non_legacy_without_benefits_still_no_benefits(self):
        plain = self.member(email="plain2@example.test", mobile="09190000004")
        Member.objects.filter(pk=plain.pk).update(membership_type="distributor")  # source stays onboarding
        self.assertEqual(self.call("state/", plain).json()["reason"], "no_benefits")

    def test_legacy_claim_source_but_member_type_needs_benefits(self):
        legacy = self.legacy_claim(email="lm@example.test", mobile="09190000005", membership_type="member")
        self.assertEqual(self.call("state/", legacy).json()["reason"], "no_benefits")

    def test_signed_out_state_still_lists_bundles(self):
        body = self.call("state/", None).json()
        self.assertFalse(body["eligible"])
        self.assertEqual(len(body["bundles"]), 3)

    def test_other_sites_session_is_signed_out(self):
        stranger = self.member(email="o@example.test", mobile="09190000003", site=self.other_site)
        body = self.post("sale-1212/state/", token=self.token(stranger)).json()
        self.assertEqual(body["reason"], "signed_out")

    # -- site gate
    def test_site_not_enabled_is_404(self):
        with override_settings(SALE_1212_SITE_PUBLIC_IDS=""):
            for path in ("state/", "quote/", "orders/place/", "orders/x/pay/"):
                response = self.call(path, self.buyer)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        with override_settings(SALE_1212_SITE_PUBLIC_IDS=self.other_site.public_id):
            self.assertEqual(self.call("state/", self.buyer).status_code, 404)
        with override_settings(SHOP_ENABLED=False):
            self.assertEqual(self.call("state/", self.buyer).status_code, 404)

    def test_regular_shop_still_refuses_members(self):
        response = self.call("quote/", self.buyer, lines=lines(a=1))
        self.assertEqual(response.status_code, 200)
        from apps.common.errors import ApiError
        from apps.shop import quote as shop_quote

        with self.assertRaises(ApiError) as caught:
            shop_quote.quote(self.site, self.cart(1, 0), member_token=self.token(self.buyer))
        self.assertEqual(caught.exception.code, "member_use_app")

    # -- tests 9-10: order, payment, commission
    def test_place_records_the_order(self):
        body, order = self.placed(self.buyer, lines(1, 1, 1))
        self.assertEqual((order.buyer_kind, order.ship_mode, order.campaign), ("member", "guest", "sale_1212"))
        self.assertEqual((order.payment_method, order.payment_status), ("xendit", "awaiting_xendit"))
        self.assertEqual((order.shipping_policy, order.shipping_charged_centavos), ("zero", 0))
        self.assertEqual((order.subtotal_centavos, order.total_centavos), (518400, 518400))
        self.assertEqual(order.member_id, self.buyer.pk)
        self.assertEqual(body["invoice_url"], order.xendit_invoice_url)
        self.assertEqual(fake_xendit.get(order.xendit_invoice_id)["amount"], 5184)
        self.assertFalse(hasattr(order, "proof"))
        # Invoice lasts two hours.
        self.assertLess(order.xendit_expires_at - timezone.now(), timedelta(hours=2, minutes=1))
        for line in order.lines.all():
            self.assertEqual((line.line_earnings_centavos, line.earnings_rate), (0, 0))
            self.assertEqual(line.code, line.product_id)
        first = order.lines.first()
        self.assertEqual((first.srp_centavos, first.line_charged_centavos, first.revision), (560000, 168000, 1))
        self.assertEqual(self.left(), {"SPHN01005": 97, "SPHN01001": 88})

    def test_invoice_return_url_is_the_sale_page(self):
        _, order = self.placed(self.buyer, lines(1, 1, 1))
        invoice = fake_xendit.get(order.xendit_invoice_id)
        want = f"https://{HOST}{C.SALE_RETURN_PATH}?order={order.public_id}"
        self.assertEqual(C.SALE_RETURN_PATH, "/dashboard/sale-1212/return/")
        self.assertEqual((invoice["success_redirect_url"], invoice["failure_redirect_url"]), (want, want))

    def test_replay_does_not_deduct_twice(self):
        cart = lines(a=1)
        first, _ = self.placed(self.buyer, cart, key="same")
        second = self.place_as(self.buyer, cart, key="same").json()
        self.assertTrue(second["replay"])
        self.assertEqual(second["order_id"], first["order_id"])
        self.assertEqual(self.left()["SPHN01005"], 98)

    def test_stale_fingerprint_refused(self):
        response = self.place_as(self.buyer, lines(a=1), fingerprint="stale")
        self.assertEqual(response.json()["error"]["code"], "prices_changed")
        self.assertEqual((ShopOrder.objects.count(), self.left()["SPHN01005"]), (0, 100))

    def test_pay_route_own_sale_orders_only(self):
        body, order = self.placed(self.buyer, lines(a=1))
        answer = self.call(f"orders/{order.public_id}/pay/", self.buyer)
        self.assertEqual(answer.json()["invoice_url"], order.xendit_invoice_url)
        other = self.member(email="other@example.test", mobile="09190000009", benefits=True)
        self.assertEqual(self.call(f"orders/{order.public_id}/pay/", other).status_code, 404)

    def test_paid_order_keeps_stock(self):
        _, order = self.placed(self.buyer, lines(a=1))
        self.webhook(order, "PAID")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")
        self.assertEqual(self.left()["SPHN01005"], 98)

    def webhook(self, order, status):
        doc = dict(fake_xendit.get(order.xendit_invoice_id))
        doc["status"] = status
        if status in ("PAID", "SETTLED"):
            doc.setdefault("paid_at", "2026-12-12T10:00:00.000Z")
            doc.setdefault("paid_amount", doc["amount"])
            fake_xendit._invoices[doc["id"]] = dict(doc)
        from apps.pack.tests.xendit_base import TOKEN
        return post_webhook(self.client, self.cred, doc, token=TOKEN)

    # -- stock release, exactly once
    def test_expiry_releases_once(self):
        _, order = self.placed(self.buyer, lines(1, 0, 1))
        self.assertEqual(self.left(), {"SPHN01005": 97, "SPHN01001": 96})
        self.webhook(order, "EXPIRED")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "xendit_expired")
        self.assertEqual(self.left(), {"SPHN01005": 100, "SPHN01001": 100})
        self.webhook(order, "EXPIRED")  # a repeat changes nothing
        self.assertFalse(sale_stock.release(order))
        self.assertEqual(self.left(), {"SPHN01005": 100, "SPHN01001": 100})
        self.assertEqual(order.events.filter(kind="stock_released").count(), 1)
        self.assertFalse(xendit.can_pay_again(order))

    def test_window_expiry_releases_once(self):
        _, order = self.placed(self.buyer, lines(a=1))
        ShopOrder.objects.filter(pk=order.pk).update(xendit_expires_at=timezone.now() - timedelta(hours=3))
        now = timezone.now()
        self.assertTrue(xendit.expire_overdue(self.site, order.xendit_external_id, now))
        self.assertTrue(xendit.expire_overdue(self.site, order.xendit_external_id, now))
        self.assertEqual(self.left()["SPHN01005"], 100)
        self.assertEqual(order.events.filter(kind="stock_released").count(), 1)

    def test_invoiceless_expiry_releases(self):
        _, order = self.placed(self.buyer, lines(b=1))
        ShopOrder.objects.filter(pk=order.pk).update(xendit_invoice_id="")
        self.assertTrue(xendit.handle_invoiceless(self.site, order.xendit_external_id, None))
        self.assertEqual(self.left()["SPHN01001"], 100)

    def test_cancel_releases_once_and_never_for_paid(self):
        _, order = self.placed(self.buyer, lines(a=1))
        order.payment_status, order.cancel_note = C.CANCELLED, "test"
        order.save()
        self.assertTrue(sale_stock.release(order))
        self.assertFalse(sale_stock.release(order))
        self.assertEqual(self.left()["SPHN01005"], 100)
        _, paid = self.placed(self.buyer, lines(a=1), key="k2")
        self.webhook(paid, "PAID")
        paid.refresh_from_db()
        self.assertFalse(sale_stock.release(paid))
        self.assertEqual(self.left()["SPHN01005"], 98)

    def test_late_payment_holds_stock_again(self):
        _, order = self.placed(self.buyer, lines(a=1))
        self.webhook(order, "EXPIRED")
        self.assertEqual(self.left()["SPHN01005"], 100)
        self.webhook(order, "PAID")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")
        self.assertEqual(self.left()["SPHN01005"], 98)

    # -- the member's own sale orders
    def test_own_orders_list_and_detail(self):
        mine = self.placed(self.buyer, lines(a=1), key="m1")[1]
        newer = self.placed(self.buyer, lines(b=1), key="m2")[1]
        other = self.member(email="other@example.test", mobile="09190000009", benefits=True)
        theirs = self.placed(other, lines(a=1), key="o1")[1]
        rows = self.call("orders/", self.buyer).json()["orders"]
        self.assertEqual([r["id"] for r in rows], [newer.public_id, mine.public_id])
        self.assertEqual(rows[0]["payment_state"], "awaiting_payment")
        self.assertEqual(rows[0]["total_centavos"], 177600)
        detail = self.call(f"orders/{mine.public_id}/", self.buyer).json()
        self.assertEqual(detail["id"], mine.public_id)
        self.assertEqual(detail["lines"][0]["code"], A)
        self.assertEqual(detail["lines"][0]["line_charged_centavos"], 168000)
        self.assertIn("status", detail)
        hidden = self.call(f"orders/{theirs.public_id}/", self.buyer)
        self.assertEqual((hidden.status_code, hidden.json()), (404, NOT_FOUND))

    def test_own_orders_after_sale_ended_and_without_benefits(self):
        order = self.placed(self.buyer, lines(a=1))[1]
        with override_settings(SALE_1212_TEST_NOW="2026-12-20T10:00:00+08:00"):
            self.assertEqual(len(self.call("orders/", self.buyer).json()["orders"]), 1)
            self.assertEqual(self.call(f"orders/{order.public_id}/", self.buyer).status_code, 200)
        from apps.pack.models import PackOrder
        PackOrder.objects.filter(member=self.buyer).update(benefits_active_at=None)
        self.assertEqual(len(self.call("orders/", self.buyer).json()["orders"]), 1)

    def test_own_orders_refuse_affiliate_and_signed_out(self):
        order = self.placed(self.buyer, lines(a=1))[1]
        affiliate = self.affiliate_member()
        for member in (affiliate, None):
            for path in ("orders/", f"orders/{order.public_id}/"):
                response = self.call(path, member)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        with override_settings(SALE_1212_SITE_PUBLIC_IDS=""):
            self.assertEqual(self.call("orders/", self.buyer).status_code, 404)

    # -- the stock command
    def test_stock_command(self):
        out = StringIO()
        call_command("shop_sale_stock", site=self.site.public_id, stdout=out)
        self.assertIn("SPHN01005: 100", out.getvalue())
        out = StringIO()
        call_command("shop_sale_stock", site=self.site.public_id, set=["SPHN01005=7"], stdout=out)
        self.assertIn("SPHN01005: 100 -> 7", out.getvalue())
        self.assertEqual(self.left()["SPHN01005"], 100)  # dry run
        call_command("shop_sale_stock", site=self.site.public_id, set=["SPHN01005=7", "SPHN01001=0"], apply=True, stdout=StringIO())
        self.assertEqual(self.left(), {"SPHN01005": 7, "SPHN01001": 0})
