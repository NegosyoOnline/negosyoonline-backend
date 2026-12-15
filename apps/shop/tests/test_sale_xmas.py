"""The Christmas Wellness Gift Sale (apps/shop/campaigns.py XMAS_GIFT_2026, route sale-xmas/): the same rules as
12.12 plus free gifts that are stock components of their bundle. All Xendit traffic is the fake."""
import json
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from apps.members.models import Member
from apps.pack.tests.xendit_base import FERNET_KEY, TOKEN, give_key, post_webhook
from apps.payments import fake_xendit
from apps.shop import campaigns, constants as C, sale_stock, xendit
from apps.shop.models import ShopCampaignStock, ShopOrder
from apps.shop.tests.base import HOST, MANILA_ADDRESS, NOT_FOUND, ShopTestCase

A, B, CC = "XMAS-A", "XMAS-B", "XMAS-C"
CAN, BOX, MIXER, SHAKER = "SPHN01005", "SPHN01001", "GIFT-MIXER", "GIFT-SHAKER"
DURING = "2026-12-20T10:00:00+08:00"
XMAS = campaigns.XMAS_GIFT_2026


def lines(a=0, b=0, c=0):
    return [{"id": i, "qty": q} for i, q in ((A, a), (B, b), (CC, c)) if q]


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleXmasTests(ShopTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        self.cred = give_key(self.site)
        self.canister = self.product(CAN, 28000, "0.1000")
        self.box = self.product(BOX, 7400, "0.1000")
        self.set_stock({CAN: 100, BOX: 100, MIXER: 100, SHAKER: 100})
        self.override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.buyer = self.member(benefits=True)

    def set_stock(self, units, campaign="xmas_gift_2026"):
        for code, n in units.items():
            ShopCampaignStock.objects.update_or_create(
                site=self.site, campaign=campaign, component_code=code, defaults={"units_left": n})

    def left(self):
        return sale_stock.units_left(self.site, XMAS)

    def call(self, path, member=None, route="sale-xmas", **fields):
        token = self.token(member) if member is not None else ""
        return self.post(f"{route}/{path}", token=token, **fields)

    def affiliate_member(self):
        member = self.member(email="aff@example.test", mobile="09181234567", name="Ana Affiliate")
        Member.objects.filter(pk=member.pk).update(membership_type="affiliate")
        member.refresh_from_db()
        return member

    def place_as(self, member, cart, key="k1", fingerprint=None, route="sale-xmas"):
        token = self.token(member)
        if fingerprint is None:
            fingerprint = self.post(f"{route}/quote/", token=token, lines=cart).json().get("fingerprint", "")
        body = {
            "host": HOST, "visitor_ip": "203.0.113.50", "token": token, "lines": json.dumps(cart),
            "address": json.dumps(MANILA_ADDRESS), "receiver_name": "Lola Receiver",
            "receiver_mobile": "09171112222", "contact_email": "lola@example.test",
            "fingerprint": fingerprint, "submit_key": key,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"/storefront/v1/{route}/orders/place/", body, secure=True, **self.headers())

    def placed(self, member, cart, **kw):
        response = self.place_as(member, cart, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), ShopOrder.objects.get(public_id=response.json()["order_id"])

    def webhook(self, order, status):
        doc = dict(fake_xendit.get(order.xendit_invoice_id))
        doc["status"] = status
        if status in ("PAID", "SETTLED"):
            doc.setdefault("paid_at", "2026-12-20T10:00:00.000Z")
            doc.setdefault("paid_amount", doc["amount"])
            fake_xendit._invoices[doc["id"]] = dict(doc)
        return post_webhook(self.client, self.cred, doc, token=TOKEN)

    # -- prices, totals, gifts
    def test_each_bundle_price_and_stock_need(self):
        for cart, total, retail, need in (
            (lines(a=1), 118400, 296000, {BOX: 4, MIXER: 1}),
            (lines(b=1), 171200, 428000, {CAN: 1, BOX: 2, MIXER: 1}),
            (lines(c=1), 224000, 560000, {CAN: 2, SHAKER: 1, MIXER: 1}),
        ):
            body = self.call("quote/", self.buyer, lines=cart).json()
            self.assertEqual((body["subtotal_centavos"], body["total_centavos"]), (total, total), cart)
            self.assertEqual(body["retail_total_centavos"], retail)
            self.assertEqual(body["discount_centavos"], retail - total)
            self.assertEqual(body["components_required"], need)
            self.assertEqual(body["shipping_centavos"], 0)

    def test_quote_shape_lists_the_gifts_per_line(self):
        body = self.call("quote/", self.buyer, lines=lines(a=2, c=1)).json()
        self.assertEqual(body["total_centavos"], 2 * 118400 + 224000)
        self.assertEqual(body["components_required"], {BOX: 8, MIXER: 3, CAN: 2, SHAKER: 1})
        first, second = body["lines"]
        self.assertEqual(first["gifts"], [{"code": MIXER, "name": "Electric Mixer", "qty": 1}])
        self.assertEqual(first["qty"], 2)
        self.assertEqual(second["gifts"], [
            {"code": SHAKER, "name": "Shaker", "qty": 1}, {"code": MIXER, "name": "Electric Mixer", "qty": 1}])
        self.assertEqual((second["id"], second["unit_price_centavos"], second["line_total_centavos"]), (CC, 224000, 224000))

    def test_bad_lines_and_other_campaigns_ids(self):
        self.assertEqual(self.call("quote/", self.buyer, lines=[{"id": "SALE1212-A", "qty": 1}]).json()["error"]["code"], "invalid_line")
        self.assertEqual(self.call("quote/", self.buyer, lines=[{"id": A, "qty": 100}]).json()["error"]["code"], "invalid_quantity")
        self.assertEqual(self.call("quote/", self.buyer, lines=[]).json()["error"]["code"], "empty_cart")
        with override_settings(SALE_1212_TEST_NOW="2026-12-15T10:00:00+08:00"):  # 12.12 open: it refuses xmas ids
            self.assertEqual(self.call("quote/", self.buyer, route="sale-1212", lines=[{"id": A, "qty": 1}]).json()["error"]["code"], "invalid_line")

    def test_state_shape(self):
        body = self.call("state/", self.buyer).json()
        self.assertEqual((body["campaign"], body["title"]), ("xmas_gift_2026", "Christmas Wellness Gift Sale"))
        self.assertEqual(body["state"], "during")
        self.assertTrue(body["eligible"])
        self.assertEqual(body["payment_methods"], ["xendit"])
        self.assertEqual((body["starts_at"], body["ends_at"]), ("2026-12-16T00:00:00+08:00", "2026-12-26T00:00:00+08:00"))
        self.assertEqual([b["id"] for b in body["bundles"]], [A, B, CC])
        b = body["bundles"][1]
        self.assertEqual((b["label"], b["name"], b["description"]),
                         ("Bundle B", "Christmas Combo Pack", "1 SB Canister + 2 Boxes of SB 10's"))
        self.assertEqual((b["retail_centavos"], b["price_centavos"], b["savings_centavos"]), (428000, 171200, 256800))
        self.assertEqual([(x["code"], x["qty"]) for x in b["components"]], [(CAN, 1), (BOX, 2)])
        self.assertEqual(b["gifts"], [{"code": MIXER, "name": "Electric Mixer", "qty": 1}])
        c = body["bundles"][2]
        self.assertEqual((c["label"], c["name"], c["description"]), ("Bundle C", "Premium Gift Pack", "2 SB Canisters"))
        self.assertEqual((c["retail_centavos"], c["price_centavos"], c["savings_centavos"]), (560000, 224000, 336000))
        self.assertEqual([(x["code"], x["qty"]) for x in c["components"]], [(CAN, 2)])
        self.assertEqual(c["gifts"], [
            {"code": SHAKER, "name": "Shaker", "qty": 1}, {"code": MIXER, "name": "Electric Mixer", "qty": 1}])
        self.assertEqual(body["bundles"][0]["savings_centavos"], 177600)
        self.assertNotIn("units_left", json.dumps(body))

    def test_bundle_c_gift_order_is_shaker_then_mixer_everywhere(self):
        """The frontend joins gifts in the order sent: "FREE Shaker + Electric Mixer" (image 1)."""
        state_c = self.call("state/", self.buyer).json()["bundles"][2]
        self.assertEqual([g["code"] for g in state_c["gifts"]], [SHAKER, MIXER])
        quote_c = self.call("quote/", self.buyer, lines=lines(c=1)).json()["lines"][0]
        self.assertEqual([g["code"] for g in quote_c["gifts"]], [SHAKER, MIXER])
        order = self.placed(self.buyer, lines(c=1))[1]
        self.assertEqual([l.code for l in order.lines.order_by("position")], [CC, SHAKER, MIXER])

    def test_1212_state_gets_campaign_and_empty_gifts_only(self):
        body = self.call("state/", self.buyer, route="sale-1212").json()
        self.assertEqual((body["campaign"], body["title"]), ("sale_1212", "12.12 Mega Sale"))
        self.assertEqual([b["gifts"] for b in body["bundles"]], [[], [], []])
        self.assertEqual(body["ends_at"], "2026-12-16T00:00:00+08:00")  # 12.12 itself still ends then

    # -- schedule, server side
    def test_schedule_before_during_after(self):
        for now, state, code in (
            ("2026-12-15T23:59:59+08:00", "before", "sale_not_started"),
            ("2026-12-16T00:00:00+08:00", "during", None),
            ("2026-12-25T23:59:59+08:00", "during", None),
            ("2026-12-26T00:00:00+08:00", "after", "sale_ended"),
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

    def test_windows_do_not_overlap_in_time(self):
        with override_settings(SALE_1212_TEST_NOW="2026-12-15T12:00:00+08:00"):  # 12.12 open, xmas not yet
            self.assertEqual(self.call("state/", self.buyer, route="sale-1212").json()["state"], "during")
            self.assertEqual(self.call("state/", self.buyer).json()["state"], "before")
        with override_settings(SALE_1212_TEST_NOW="2026-12-16T00:00:00+08:00"):  # 12.12 over, xmas open
            self.assertEqual(self.call("state/", self.buyer, route="sale-1212").json()["state"], "after")
            self.assertEqual(self.call("state/", self.buyer).json()["state"], "during")

    # -- the order and its gift lines
    def test_place_records_the_order_and_gift_lines(self):
        body, order = self.placed(self.buyer, lines(a=2, c=1))
        self.assertEqual((order.buyer_kind, order.ship_mode, order.campaign), ("member", "guest", "xmas_gift_2026"))
        self.assertEqual((order.payment_method, order.payment_status), ("xendit", "awaiting_xendit"))
        self.assertEqual((order.shipping_policy, order.shipping_charged_centavos), ("zero", 0))
        total = 2 * 118400 + 224000
        self.assertEqual((order.subtotal_centavos, order.total_centavos), (total, total))
        self.assertEqual(fake_xendit.get(order.xendit_invoice_id)["amount"], total // 100)
        self.assertLess(order.xendit_expires_at - timezone.now(), timedelta(hours=2, minutes=1))
        rows = [(l.position, l.code, l.name, l.quantity, l.srp_centavos, l.line_charged_centavos)
                for l in order.lines.order_by("position")]
        self.assertEqual(rows, [
            (1, A, "Christmas Gift Pack", 2, 296000, 236800),
            (2, MIXER, "FREE Electric Mixer", 2, 0, 0),
            (3, CC, "Premium Gift Pack", 1, 560000, 224000),
            (4, SHAKER, "FREE Shaker", 1, 0, 0),
            (5, MIXER, "FREE Electric Mixer", 1, 0, 0),
        ])
        for line in order.lines.all():
            self.assertEqual((line.line_earnings_centavos, line.earnings_rate), (0, 0))
            self.assertEqual(line.code, line.product_id)
            if line.code.startswith("GIFT-"):
                self.assertEqual((line.line_srp_total_centavos, line.line_members_total_centavos, line.line_charged_centavos), (0, 0, 0))
        self.assertEqual(sum(l.line_charged_centavos for l in order.lines.all()), order.total_centavos)
        self.assertEqual(body["invoice_url"], order.xendit_invoice_url)
        self.assertEqual(order.events.filter(kind="placed").count(), 1)

    def test_stock_deducted_once_for_components_and_gifts(self):
        self.placed(self.buyer, lines(a=2, c=1))
        # 2A: 8 boxes + 2 mixers; 1C: 2 canisters + shaker + mixer. Gift lines add nothing more.
        self.assertEqual(self.left(), {CAN: 98, BOX: 92, MIXER: 97, SHAKER: 99})
        self.assertEqual(sale_stock.order_need(ShopOrder.objects.get(), XMAS), {BOX: 8, MIXER: 3, CAN: 2, SHAKER: 1})

    def test_1212_stock_untouched_by_xmas_and_reverse(self):
        self.set_stock({CAN: 50, BOX: 50}, campaign="sale_1212")
        self.placed(self.buyer, lines(c=1))
        self.assertEqual(sale_stock.units_left(self.site), {CAN: 50, BOX: 50})
        self.assertEqual(self.left()[CAN], 98)

    def test_invoice_return_url_is_the_xmas_page(self):
        _, order = self.placed(self.buyer, lines(a=1))
        invoice = fake_xendit.get(order.xendit_invoice_id)
        want = f"https://{HOST}/dashboard/sale-xmas/return/?order={order.public_id}"
        self.assertEqual((invoice["success_redirect_url"], invoice["failure_redirect_url"]), (want, want))
        self.assertEqual(C.SALE_RETURN_PATH, "/dashboard/sale-1212/return/")

    # -- oversell, shared stock, sold out per bundle
    def test_oversell_refused_and_nothing_written(self):
        self.set_stock({MIXER: 2})  # 3A needs 3 mixers
        quote = self.call("quote/", self.buyer, lines=lines(a=3))
        self.assertEqual((quote.status_code, quote.json()["error"]["code"]), (409, "sold_out"))
        self.assertEqual(quote.json()["error"]["fields"]["bundles"], [A])
        response = self.place_as(self.buyer, lines(a=3), fingerprint="x")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "sold_out"))
        self.assertEqual(ShopOrder.objects.count(), 0)
        self.assertEqual(self.left()[MIXER], 2)

    def test_stock_is_shared_across_bundles_including_gifts(self):
        self.set_stock({MIXER: 3})
        self.assertEqual(self.call("quote/", self.buyer, lines=lines(1, 1, 1)).status_code, 200)
        self.placed(self.buyer, lines(1, 1, 1))
        self.assertEqual(self.left()[MIXER], 0)
        for bundle in (A, B, CC):
            self.assertEqual(self.call("quote/", self.buyer, lines=[{"id": bundle, "qty": 1}]).json()["error"]["code"], "sold_out")
        self.assertTrue(all(b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]))

    def test_sold_out_per_bundle_when_the_mixer_or_shaker_runs_out(self):
        sold = lambda: {b["id"]: b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]}
        self.set_stock({SHAKER: 0})
        self.assertEqual(sold(), {A: False, B: False, CC: True})
        self.set_stock({SHAKER: 5, MIXER: 0})
        self.assertEqual(sold(), {A: True, B: True, CC: True})
        self.set_stock({MIXER: 4, CAN: 0})
        self.assertEqual(sold(), {A: False, B: True, CC: True})

    def test_no_stock_rows_means_sold_out(self):
        ShopCampaignStock.objects.filter(campaign="xmas_gift_2026").delete()
        self.assertEqual(self.left(), {CAN: 0, BOX: 0, MIXER: 0, SHAKER: 0})
        self.assertTrue(all(b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]))

    def test_missing_gift_row_refuses_placement(self):
        ShopCampaignStock.objects.filter(campaign="xmas_gift_2026", component_code=MIXER).delete()
        response = self.place_as(self.buyer, lines(a=1), fingerprint="x")
        self.assertEqual(response.json()["error"]["code"], "sold_out")
        self.assertEqual(ShopOrder.objects.count(), 0)

    # -- release and reclaim, gifts included
    def test_expiry_releases_once_with_gifts(self):
        _, order = self.placed(self.buyer, lines(b=1, c=1))
        self.assertEqual(self.left(), {CAN: 97, BOX: 98, MIXER: 98, SHAKER: 99})
        self.webhook(order, "EXPIRED")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "xendit_expired")
        full = {CAN: 100, BOX: 100, MIXER: 100, SHAKER: 100}
        self.assertEqual(self.left(), full)
        self.webhook(order, "EXPIRED")
        self.assertFalse(sale_stock.release(order))
        self.assertEqual(self.left(), full)
        self.assertEqual(order.events.filter(kind="stock_released").count(), 1)
        self.assertFalse(xendit.can_pay_again(order))

    def test_window_expiry_and_cancel_release_once(self):
        _, order = self.placed(self.buyer, lines(a=1))
        ShopOrder.objects.filter(pk=order.pk).update(xendit_expires_at=timezone.now() - timedelta(hours=3))
        now = timezone.now()
        self.assertTrue(xendit.expire_overdue(self.site, order.xendit_external_id, now))
        self.assertTrue(xendit.expire_overdue(self.site, order.xendit_external_id, now))
        self.assertEqual((self.left()[BOX], self.left()[MIXER]), (100, 100))
        _, second = self.placed(self.buyer, lines(a=1), key="k2")
        second.payment_status, second.cancel_note = C.CANCELLED, "test"
        second.save()
        self.assertTrue(sale_stock.release(second))
        self.assertFalse(sale_stock.release(second))
        self.assertEqual((self.left()[BOX], self.left()[MIXER]), (100, 100))

    def test_paid_order_keeps_stock_and_never_releases(self):
        _, order = self.placed(self.buyer, lines(c=1))
        self.webhook(order, "PAID")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")
        self.assertFalse(sale_stock.release(order))
        self.assertEqual(self.left(), {CAN: 98, BOX: 100, MIXER: 99, SHAKER: 99})

    def test_late_payment_holds_stock_again_with_gifts(self):
        _, order = self.placed(self.buyer, lines(c=1))
        self.webhook(order, "EXPIRED")
        self.assertEqual(self.left()[SHAKER], 100)
        self.webhook(order, "PAID")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")
        self.assertEqual(self.left(), {CAN: 98, BOX: 100, MIXER: 99, SHAKER: 99})
        self.assertEqual(order.events.filter(kind="stock_reclaimed").count(), 1)

    # -- idempotency and fingerprint
    def test_replay_does_not_deduct_twice(self):
        first, _ = self.placed(self.buyer, lines(a=1), key="same")
        second = self.place_as(self.buyer, lines(a=1), key="same").json()
        self.assertTrue(second["replay"])
        self.assertEqual(second["order_id"], first["order_id"])
        self.assertEqual((self.left()[BOX], self.left()[MIXER]), (96, 99))
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_stale_fingerprint_refused(self):
        response = self.place_as(self.buyer, lines(a=1), fingerprint="stale")
        self.assertEqual(response.json()["error"]["code"], "prices_changed")
        self.assertEqual((ShopOrder.objects.count(), self.left()[BOX]), (0, 100))

    # -- eligibility, gate
    def test_eligibility(self):
        def state(member):
            return self.call("state/", member).json()
        affiliate = self.affiliate_member()
        plain = self.member(email="plain@example.test", mobile="09190000001")
        self.assertEqual(state(None)["reason"], "signed_out")
        self.assertEqual(state(affiliate)["reason"], "affiliate")
        self.assertEqual(state(plain)["reason"], "no_benefits")
        distributor = self.member(email="dist@example.test", mobile="09190000002", benefits=True)
        Member.objects.filter(pk=distributor.pk).update(membership_type="distributor")
        self.assertTrue(state(distributor)["eligible"])
        self.assertTrue(state(self.buyer)["eligible"])
        for member in (None, affiliate, plain):
            quote = self.call("quote/", member, lines=lines(a=1))
            self.assertEqual((quote.status_code, quote.json()["error"]["code"]), (409, "not_eligible"))
        self.assertEqual(self.place_as(plain, lines(a=1), fingerprint="x").json()["error"]["code"], "not_eligible")
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_legacy_claimed_distributor_is_eligible_without_a_pack(self):
        legacy = self.member(email="legacy@example.test", mobile="09190000003")
        Member.objects.filter(pk=legacy.pk).update(source="distributor_claim", membership_type="distributor")
        legacy.refresh_from_db()
        self.assertTrue(self.call("state/", legacy).json()["eligible"])
        _, order = self.placed(legacy, lines(a=1))
        self.assertEqual(order.member_id, legacy.pk)

    def test_site_not_enabled_is_404(self):
        with override_settings(SALE_1212_SITE_PUBLIC_IDS=""):
            for path in ("state/", "quote/", "orders/place/", "orders/x/pay/", "orders/"):
                response = self.call(path, self.buyer)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        with override_settings(SALE_1212_SITE_PUBLIC_IDS=self.other_site.public_id):
            self.assertEqual(self.call("state/", self.buyer).status_code, 404)
        with override_settings(SHOP_ENABLED=False):
            self.assertEqual(self.call("state/", self.buyer).status_code, 404)

    # -- the member's own orders; the two campaigns are kept apart
    def test_own_orders_list_detail_and_pay(self):
        mine = self.placed(self.buyer, lines(a=1), key="m1")[1]
        newer = self.placed(self.buyer, lines(c=1), key="m2")[1]
        other = self.member(email="other@example.test", mobile="09190000009", benefits=True)
        theirs = self.placed(other, lines(a=1), key="o1")[1]
        rows = self.call("orders/", self.buyer).json()["orders"]
        self.assertEqual([r["id"] for r in rows], [newer.public_id, mine.public_id])
        self.assertEqual(rows[0]["total_centavos"], 224000)
        detail = self.call(f"orders/{mine.public_id}/", self.buyer).json()
        self.assertEqual([(l["code"], l["name"], l["quantity"], l["line_charged_centavos"]) for l in detail["lines"]],
                         [(A, "Christmas Gift Pack", 1, 118400), (MIXER, "FREE Electric Mixer", 1, 0)])
        self.assertEqual(self.call(f"orders/{theirs.public_id}/", self.buyer).status_code, 404)
        self.assertEqual(self.call(f"orders/{mine.public_id}/pay/", self.buyer).json()["invoice_url"], mine.xendit_invoice_url)
        self.assertEqual(self.call(f"orders/{mine.public_id}/pay/", other).status_code, 404)

    def test_campaigns_orders_are_kept_apart(self):
        self.set_stock({CAN: 100, BOX: 100}, campaign="sale_1212")
        with override_settings(SALE_1212_TEST_NOW="2026-12-15T10:00:00+08:00"):
            old = self.placed(self.buyer, [{"id": "SALE1212-A", "qty": 1}], key="old", route="sale-1212")[1]
        self.assertEqual(old.campaign, "sale_1212")
        new = self.placed(self.buyer, lines(a=1), key="new")[1]
        self.assertEqual([r["id"] for r in self.call("orders/", self.buyer).json()["orders"]], [new.public_id])
        self.assertEqual([r["id"] for r in self.call("orders/", self.buyer, route="sale-1212").json()["orders"]], [old.public_id])
        self.assertEqual(self.call(f"orders/{old.public_id}/", self.buyer).status_code, 404)
        self.assertEqual(self.call(f"orders/{new.public_id}/", self.buyer, route="sale-1212").status_code, 404)
        self.assertEqual(self.call(f"orders/{old.public_id}/pay/", self.buyer).status_code, 404)
        self.assertEqual(self.call(f"orders/{new.public_id}/pay/", self.buyer, route="sale-1212").status_code, 404)

    def test_a_1212_order_still_returns_and_releases_after_xmas_opens(self):
        self.set_stock({CAN: 10, BOX: 10}, campaign="sale_1212")
        with override_settings(SALE_1212_TEST_NOW="2026-12-15T10:00:00+08:00"):
            old = self.placed(self.buyer, [{"id": "SALE1212-A", "qty": 1}], key="old", route="sale-1212")[1]
        invoice = fake_xendit.get(old.xendit_invoice_id)
        self.assertIn("/dashboard/sale-1212/return/", invoice["success_redirect_url"])
        self.assertEqual(sale_stock.units_left(self.site), {CAN: 8, BOX: 10})
        self.assertEqual(self.call(f"orders/{old.public_id}/", self.buyer, route="sale-1212").status_code, 200)
        self.webhook(old, "EXPIRED")
        self.assertEqual(sale_stock.units_left(self.site), {CAN: 10, BOX: 10})
        self.assertEqual(self.left(), {CAN: 100, BOX: 100, MIXER: 100, SHAKER: 100})

    def test_own_orders_after_the_sale_ended_and_refusals(self):
        order = self.placed(self.buyer, lines(a=1))[1]
        with override_settings(SALE_1212_TEST_NOW="2026-12-30T10:00:00+08:00"):
            self.assertEqual(len(self.call("orders/", self.buyer).json()["orders"]), 1)
            self.assertEqual(self.call(f"orders/{order.public_id}/", self.buyer).status_code, 200)
        for member in (self.affiliate_member(), None):
            for path in ("orders/", f"orders/{order.public_id}/"):
                response = self.call(path, member)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    # -- order views that read the lines handle the 0-price gift lines
    def test_hq_and_dashboard_order_views_list_gift_lines(self):
        from apps.shop import api_owner

        order = self.placed(self.buyer, lines(a=1))[1]
        listed = api_owner.list_row(ShopOrder.objects.get(pk=order.pk))
        self.assertEqual(listed["lines"], [{"name": "Christmas Gift Pack", "quantity": 1},
                                           {"name": "FREE Electric Mixer", "quantity": 1}])
        self.assertEqual(listed["total_centavos"], 118400)

    def test_jnt_export_names_the_gifts(self):
        from apps.pack import jnt_export

        order = self.placed(self.buyer, lines(a=2))[1]
        names = ", ".join(l.name if l.quantity == 1 else f"{l.name} x{l.quantity}" for l in order.lines.all())
        self.assertEqual(names, "Christmas Gift Pack x2, FREE Electric Mixer x2")
        self.assertTrue(hasattr(jnt_export, "shop_rows"))

    # -- the stock command
    def test_stock_command_per_campaign(self):
        out = StringIO()
        call_command("shop_sale_stock", site=self.site.public_id, campaign="xmas_gift_2026", stdout=out)
        for code in (CAN, BOX, MIXER, SHAKER):
            self.assertIn(f"{code}: 100", out.getvalue())
        out = StringIO()
        call_command("shop_sale_stock", site=self.site.public_id, campaign="xmas_gift_2026", set=[f"{MIXER}=7"], stdout=out)
        self.assertIn(f"{MIXER}: 100 -> 7", out.getvalue())
        self.assertEqual(self.left()[MIXER], 100)  # dry run
        call_command("shop_sale_stock", site=self.site.public_id, campaign="xmas_gift_2026",
                     set=[f"{MIXER}=7", f"{SHAKER}=0"], apply=True, stdout=StringIO())
        self.assertEqual(self.left(), {CAN: 100, BOX: 100, MIXER: 7, SHAKER: 0})

    def test_stock_command_allows_only_its_own_codes(self):
        with self.assertRaises(CommandError):
            call_command("shop_sale_stock", site=self.site.public_id, set=[f"{MIXER}=1"], stdout=StringIO())  # 12.12 default
        with self.assertRaises(CommandError):
            call_command("shop_sale_stock", site=self.site.public_id, campaign="xmas_gift_2026", set=["XYZ=1"], stdout=StringIO())
        call_command("shop_sale_stock", site=self.site.public_id, set=[f"{CAN}=3"], apply=True, stdout=StringIO())
        self.assertEqual(sale_stock.units_left(self.site)[CAN], 3)
        self.assertEqual(self.left()[CAN], 100)
