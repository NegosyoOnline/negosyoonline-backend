"""The Year-End Mega Clearance Sale (apps/shop/campaigns.py YEAR_END_2026, route sale-year-end/): the same rules as
12.12, 75% off, no gifts. All Xendit traffic is the fake."""
import json
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from unittest import skipUnless

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.billing.tests.base import make_live_subscription
from apps.members import services as members, sessions
from apps.members.models import Member
from apps.members.tests.test_concurrency import run_together
from apps.pack import jnt_export
from apps.pack.tests.xendit_base import FERNET_KEY, TOKEN, give_key, post_webhook
from apps.payments import fake_xendit
from apps.shop import api_owner, campaigns, constants as C, placement, sale_order, sale_stock, xendit
from apps.shop.models import ShopCampaignStock, ShopOrder
from apps.shop.tests.base import HOST, MANILA_ADDRESS, NOT_FOUND, ShopTestCase
from apps.sites.models import Site

A, B, CC = "YE-A6", "YE-B3", "YE-C"
OLD_A, OLD_B = "YE-A", "YE-B"  # sold until 2026-12-28; only existing orders hold them
CAN, BOX = "SPHN01005", "SPHN01001"
DURING = "2026-12-28T10:00:00+08:00"
AFTER = "2027-01-01T00:00:00+08:00"
YE = campaigns.YEAR_END_2026
# The campaign as it sold before the change: places an order exactly as the old code did.
OLD_YE = replace(YE, bundles=YE.retired, retired=())
A_NAME = "Barley 10's Stock-Up Pack (6 Boxes of SB 10's)"
B_NAME = "Barley Combo Pack (1 SB Canister + 3 Boxes of SB 10's)"


def lines(a=0, b=0, c=0):
    return [{"id": i, "qty": q} for i, q in ((A, a), (B, b), (CC, c)) if q]


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleYearEndTests(ShopTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        self.cred = give_key(self.site)
        self.canister = self.product(CAN, 28000, "0.1000")
        self.box = self.product(BOX, 7400, "0.1000")
        self.set_stock({CAN: 100, BOX: 100})
        self.override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.buyer = self.member(benefits=True)

    def set_stock(self, units, campaign="year_end_2026"):
        for code, n in units.items():
            ShopCampaignStock.objects.update_or_create(
                site=self.site, campaign=campaign, component_code=code, defaults={"units_left": n})

    def left(self):
        return sale_stock.units_left(self.site, YE)

    def call(self, path, member=None, route="sale-year-end", **fields):
        token = self.token(member) if member is not None else ""
        return self.post(f"{route}/{path}", token=token, **fields)

    def affiliate_member(self):
        member = self.member(email="aff@example.test", mobile="09181234567", name="Ana Affiliate")
        Member.objects.filter(pk=member.pk).update(membership_type="affiliate")
        member.refresh_from_db()
        return member

    def place_as(self, member, cart, key="k1", fingerprint=None, route="sale-year-end", **extra):
        token = self.token(member)
        if fingerprint is None:
            fingerprint = self.post(f"{route}/quote/", token=token, lines=cart).json().get("fingerprint", "")
        body = {
            "host": HOST, "visitor_ip": "203.0.113.50", "token": token, "lines": json.dumps(cart),
            "address": json.dumps(MANILA_ADDRESS), "receiver_name": "Lola Receiver",
            "receiver_mobile": "09171112222", "contact_email": "lola@example.test",
            "fingerprint": fingerprint, "submit_key": key, **extra,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"/storefront/v1/{route}/orders/place/", body, secure=True, **self.headers())

    def placed(self, member, cart, **kw):
        response = self.place_as(member, cart, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), ShopOrder.objects.get(public_id=response.json()["order_id"])

    def placed_old(self, member, cart, key="old"):
        """An order for the retired bundles, as the code before the change wrote it."""
        token = self.token(member)
        with self.captureOnCommitCallbacks(execute=True):
            result = sale_order.place(
                OLD_YE, self.site, lines=cart, token=token, address=MANILA_ADDRESS,
                receiver={"receiver_name": "Lola Receiver", "receiver_mobile": "09171112222",
                          "contact_email": "lola@example.test"},
                fingerprint=sale_order.quote_cart(OLD_YE, self.site, cart, token)["fingerprint"], submit_key=key)
        return ShopOrder.objects.get(pk=result.order.pk)

    def webhook(self, order, status):
        doc = dict(fake_xendit.get(order.xendit_invoice_id))
        doc["status"] = status
        if status in ("PAID", "SETTLED"):
            doc.setdefault("paid_at", "2026-12-28T10:00:00.000Z")
            doc.setdefault("paid_amount", doc["amount"])
            fake_xendit._invoices[doc["id"]] = dict(doc)
        return post_webhook(self.client, self.cred, doc, token=TOKEN)

    # -- prices and totals
    def test_campaign_prices_are_a_quarter_of_srp(self):
        self.assertEqual([(b.id, b.retail_centavos, b.price_centavos) for b in YE.bundles],
                         [(A, 444000, 111000), (B, 502000, 125500), (CC, 560000, 140000)])
        for b in YE.bundles:
            self.assertEqual(b.price_centavos * 4, b.retail_centavos, b.id)
            self.assertEqual(b.gifts, ())
        self.assertEqual(YE.stock_codes, (BOX, CAN))

    def test_each_bundle_price_stock_need_and_free_shipping(self):
        for cart, total, retail, need in (
            (lines(a=1), 111000, 444000, {BOX: 6}),
            (lines(b=1), 125500, 502000, {CAN: 1, BOX: 3}),
            (lines(c=1), 140000, 560000, {CAN: 2}),
            (lines(2, 3, 4), 2 * 111000 + 3 * 125500 + 4 * 140000, 2 * 444000 + 3 * 502000 + 4 * 560000,
             {BOX: 21, CAN: 11}),
        ):
            body = self.call("quote/", self.buyer, lines=cart).json()
            self.assertEqual((body["subtotal_centavos"], body["total_centavos"]), (total, total), cart)
            self.assertEqual(body["retail_total_centavos"], retail)
            self.assertEqual(body["discount_centavos"], retail - total)
            self.assertEqual(body["components_required"], need)
            self.assertEqual(body["shipping_centavos"], 0)
            self.assertEqual([l["gifts"] for l in body["lines"]], [[]] * len(cart))

    def test_state_shape(self):
        body = self.call("state/", self.buyer).json()
        self.assertEqual((body["campaign"], body["title"]), ("year_end_2026", "Year-End Mega Clearance Sale"))
        self.assertEqual((body["state"], body["eligible"]), ("during", True))
        self.assertEqual(body["payment_methods"], ["xendit"])
        self.assertEqual((body["starts_at"], body["ends_at"]), ("2026-12-26T00:00:00+08:00", AFTER))
        self.assertEqual([(b["id"], b["label"], b["name"], b["description"], b["savings_centavos"], b["gifts"])
                          for b in body["bundles"]], [
            (A, "Bundle A", "Barley 10's Stock-Up Pack", "6 Boxes of SB 10's", 333000, []),
            (B, "Bundle B", "Barley Combo Pack", "1 SB Canister + 3 Boxes of SB 10's", 376500, []),
            (CC, "Bundle C", "Canister Duo Pack", "2 SB Canisters", 420000, []),
        ])
        self.assertEqual([(x["code"], x["qty"]) for x in body["bundles"][1]["components"]], [(CAN, 1), (BOX, 3)])
        self.assertNotIn("units_left", json.dumps(body))

    def test_only_its_own_bundle_ids(self):
        for bundle_id in ("SALE1212-A", "XMAS-A", BOX):
            response = self.call("quote/", self.buyer, lines=[{"id": bundle_id, "qty": 1}])
            self.assertEqual(response.json()["error"]["code"], "invalid_line", bundle_id)

    # -- no COD, no stacking
    def test_cod_and_discounts_from_the_browser_are_ignored(self):
        _, order = self.placed(self.buyer, lines(a=1), payment_method="cod", discount_centavos="50000",
                               total_centavos="1")
        self.assertEqual((order.payment_method, order.payment_status), ("xendit", "awaiting_xendit"))
        self.assertEqual(order.total_centavos, 111000)

    # -- schedule, server side
    def test_schedule_before_during_after(self):
        for now, state, code, message in (
            ("2026-12-25T23:59:59+08:00", "before", "sale_not_started",
             "The Year-End Mega Clearance Sale starts on December 26."),
            ("2026-12-26T00:00:00+08:00", "during", None, None),
            ("2026-12-31T23:59:59+08:00", "during", None, None),
            (AFTER, "after", "sale_ended", "Year-End Clearance Sale Has Ended."),
        ):
            with override_settings(SALE_1212_TEST_NOW=now):
                self.assertEqual(self.call("state/", self.buyer).json()["state"], state)
                quote = self.call("quote/", self.buyer, lines=lines(a=1))
                if not code:
                    self.assertEqual(quote.status_code, 200)
                    continue
                placed = self.place_as(self.buyer, lines(a=1), fingerprint="x")
                for response in (quote, placed):
                    error = response.json()["error"]
                    self.assertEqual((response.status_code, error["code"], error["message"]), (409, code, message))
        self.assertEqual(ShopOrder.objects.count(), 0)
        self.assertEqual(self.left(), {BOX: 100, CAN: 100})

    def test_direct_place_after_the_end_with_a_good_fingerprint_is_refused(self):
        fingerprint = self.call("quote/", self.buyer, lines=lines(a=1)).json()["fingerprint"]
        with override_settings(SALE_1212_TEST_NOW=AFTER):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=fingerprint)
        self.assertEqual(response.json()["error"]["code"], "sale_ended")
        self.assertEqual((ShopOrder.objects.count(), self.left()[BOX]), (0, 100))

    def test_pending_payment_reconciles_after_the_end(self):
        _, order = self.placed(self.buyer, lines(b=1))
        with override_settings(SALE_1212_TEST_NOW="2027-01-02T10:00:00+08:00"):
            self.assertEqual(self.call(f"orders/{order.public_id}/", self.buyer).status_code, 200)
            self.assertEqual([r["id"] for r in self.call("orders/", self.buyer).json()["orders"]], [order.public_id])
            self.webhook(order, "PAID")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")
        self.assertEqual(self.left(), {BOX: 97, CAN: 99})

    def test_earlier_campaigns_refuse_purchases_now(self):
        self.set_stock({CAN: 10, BOX: 10}, campaign="sale_1212")
        self.set_stock({CAN: 10, BOX: 10, "GIFT-MIXER": 10, "GIFT-SHAKER": 10}, campaign="xmas_gift_2026")
        for route, bundle in (("sale-1212", "SALE1212-A"), ("sale-xmas", "XMAS-A")):
            for now in ("2026-12-26T00:00:00+08:00", DURING):
                with override_settings(SALE_1212_TEST_NOW=now):
                    cart = [{"id": bundle, "qty": 1}]
                    self.assertEqual(self.call("state/", self.buyer, route=route).json()["state"], "after")
                    quote = self.call("quote/", self.buyer, route=route, lines=cart)
                    self.assertEqual(quote.json()["error"]["code"], "sale_ended")
                    placed = self.place_as(self.buyer, cart, route=route, fingerprint="x")
                    self.assertEqual((placed.status_code, placed.json()["error"]["code"]), (409, "sale_ended"))
        self.assertEqual(ShopOrder.objects.count(), 0)

    # -- the order
    def test_place_records_the_campaign_and_bundles(self):
        body, order = self.placed(self.buyer, lines(a=2, c=1))
        self.assertEqual((order.buyer_kind, order.ship_mode, order.campaign), ("member", "guest", "year_end_2026"))
        self.assertEqual((order.payment_method, order.payment_status), ("xendit", "awaiting_xendit"))
        self.assertEqual((order.shipping_policy, order.shipping_charged_centavos), ("zero", 0))
        total = 2 * 111000 + 140000
        self.assertEqual((order.subtotal_centavos, order.total_centavos), (total, total))
        self.assertEqual(fake_xendit.get(order.xendit_invoice_id)["amount"], total // 100)
        self.assertLess(order.xendit_expires_at - timezone.now(), timedelta(hours=2, minutes=1))
        rows = [(l.position, l.code, l.name, l.quantity, l.srp_centavos, l.line_charged_centavos,
                 l.line_earnings_centavos, l.earnings_rate) for l in order.lines.order_by("position")]
        self.assertEqual(rows, [
            (1, A, A_NAME, 2, 444000, 222000, 0, 0),
            (2, CC, "Canister Duo Pack", 1, 560000, 140000, 0, 0),
        ])
        self.assertEqual(body["invoice_url"], order.xendit_invoice_url)
        self.assertEqual(order.events.filter(kind="placed").count(), 1)

    def test_invoice_return_url_is_the_year_end_page(self):
        _, order = self.placed(self.buyer, lines(a=1))
        invoice = fake_xendit.get(order.xendit_invoice_id)
        want = f"https://{HOST}/dashboard/sale-year-end/return/?order={order.public_id}"
        self.assertEqual((invoice["success_redirect_url"], invoice["failure_redirect_url"]), (want, want))
        self.assertEqual(C.XMAS_RETURN_PATH, "/dashboard/sale-xmas/return/")

    # -- stock
    def test_stock_deducted_once_and_apart_from_other_campaigns(self):
        self.set_stock({CAN: 50, BOX: 50}, campaign="sale_1212")
        self.set_stock({CAN: 60, BOX: 60}, campaign="xmas_gift_2026")
        self.placed(self.buyer, lines(a=2, b=1, c=1), key="same")
        second = self.place_as(self.buyer, lines(a=2, b=1, c=1), key="same").json()
        self.assertTrue(second["replay"])
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(self.left(), {BOX: 85, CAN: 97})
        self.assertEqual(sale_stock.order_need(ShopOrder.objects.get(), YE), {BOX: 15, CAN: 3})
        self.assertEqual(sale_stock.units_left(self.site), {CAN: 50, BOX: 50})
        xmas = sale_stock.units_left(self.site, campaigns.XMAS_GIFT_2026)
        self.assertEqual((xmas[CAN], xmas[BOX]), (60, 60))

    def test_oversell_refused_and_nothing_written(self):
        self.set_stock({CAN: 3})
        for path in ("quote", "place"):
            response = (self.call("quote/", self.buyer, lines=lines(b=2, c=1)) if path == "quote"
                        else self.place_as(self.buyer, lines(b=2, c=1), fingerprint="x"))
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "sold_out"), path)
        self.assertEqual(ShopOrder.objects.count(), 0)
        self.assertEqual(self.left(), {BOX: 100, CAN: 3})

    def test_last_units_go_to_one_order_only(self):
        self.set_stock({CAN: 2})
        fingerprint = self.call("quote/", self.buyer, lines=lines(c=1)).json()["fingerprint"]
        self.placed(self.buyer, lines(c=1), key="first", fingerprint=fingerprint)
        response = self.place_as(self.buyer, lines(c=1), key="second", fingerprint=fingerprint)
        self.assertEqual(response.json()["error"]["code"], "sold_out")
        self.assertEqual((ShopOrder.objects.count(), self.left()[CAN]), (1, 0))
        sold = {b["id"]: b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]}
        self.assertEqual(sold, {A: False, B: True, CC: True})

    def test_no_stock_rows_means_sold_out(self):
        ShopCampaignStock.objects.filter(campaign="year_end_2026").delete()
        self.assertEqual(self.left(), {BOX: 0, CAN: 0})
        self.assertTrue(all(b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]))

    def test_expiry_releases_once_and_late_payment_holds_again(self):
        _, order = self.placed(self.buyer, lines(b=1, c=1))
        self.assertEqual(self.left(), {BOX: 97, CAN: 97})
        self.webhook(order, "EXPIRED")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "xendit_expired")
        self.assertFalse(sale_stock.release(order))
        self.assertFalse(xendit.can_pay_again(order))
        self.assertEqual(self.left(), {BOX: 100, CAN: 100})
        self.webhook(order, "PAID")
        self.webhook(order, "PAID")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "verified")
        self.assertEqual(self.left(), {BOX: 97, CAN: 97})
        self.assertEqual(order.events.filter(kind="stock_reclaimed").count(), 1)

    # -- eligibility, gate, own orders
    def test_eligibility(self):
        affiliate = self.affiliate_member()
        plain = self.member(email="plain@example.test", mobile="09190000001")
        for member, reason in ((None, "signed_out"), (affiliate, "affiliate"), (plain, "no_benefits")):
            self.assertEqual(self.call("state/", member).json()["reason"], reason)
            quote = self.call("quote/", member, lines=lines(a=1))
            self.assertEqual((quote.status_code, quote.json()["error"]["code"]), (409, "not_eligible"))
        self.assertEqual(self.place_as(plain, lines(a=1), fingerprint="x").json()["error"]["code"], "not_eligible")
        distributor = self.member(email="dist@example.test", mobile="09190000002", benefits=True)
        Member.objects.filter(pk=distributor.pk).update(membership_type="distributor")
        self.assertTrue(self.call("state/", distributor).json()["eligible"])
        self.assertTrue(self.call("state/", self.buyer).json()["eligible"])
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_legacy_claimed_distributor_is_eligible_without_a_pack(self):
        legacy = self.member(email="legacy@example.test", mobile="09190000003")
        Member.objects.filter(pk=legacy.pk).update(source="distributor_claim", membership_type="distributor")
        legacy.refresh_from_db()
        self.assertTrue(self.call("state/", legacy).json()["eligible"])
        _, order = self.placed(legacy, lines(a=1))
        self.assertEqual(order.member_id, legacy.pk)

    def test_site_not_enabled_is_404(self):
        for switches in ({"SALE_1212_SITE_PUBLIC_IDS": ""},
                         {"SALE_1212_SITE_PUBLIC_IDS": self.other_site.public_id}, {"SHOP_ENABLED": False}):
            with override_settings(**switches):
                for path in ("state/", "quote/", "orders/place/", "orders/x/pay/", "orders/"):
                    response = self.call(path, self.buyer)
                    self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    def test_own_orders_are_only_this_members_and_this_campaign(self):
        mine = self.placed(self.buyer, lines(a=1), key="m1")[1]
        other = self.member(email="other@example.test", mobile="09190000009", benefits=True)
        theirs = self.placed(other, lines(a=1), key="o1")[1]
        self.assertEqual([r["id"] for r in self.call("orders/", self.buyer).json()["orders"]], [mine.public_id])
        detail = self.call(f"orders/{mine.public_id}/", self.buyer).json()
        self.assertEqual([(l["code"], l["quantity"], l["line_charged_centavos"]) for l in detail["lines"]],
                         [(A, 1, 111000)])
        self.assertEqual(self.call(f"orders/{theirs.public_id}/", self.buyer).status_code, 404)
        self.assertEqual(self.call(f"orders/{mine.public_id}/pay/", self.buyer).json()["invoice_url"],
                         mine.xendit_invoice_url)
        self.assertEqual(self.call(f"orders/{mine.public_id}/pay/", other).status_code, 404)
        for route in ("sale-1212", "sale-xmas"):
            self.assertEqual(self.call("orders/", self.buyer, route=route).json()["orders"], [])
            self.assertEqual(self.call(f"orders/{mine.public_id}/", self.buyer, route=route).status_code, 404)

    # -- the retired bundles (YEAR-END-BUNDLES-AB-UPDATE, Coach Ed, 2026-12-28)
    def test_retired_bundles_keep_their_old_definitions_and_are_not_listed(self):
        self.assertEqual([(b.id, b.components, b.retail_centavos, b.price_centavos) for b in YE.retired],
                         [(OLD_A, ((BOX, 4),), 296000, 74000), (OLD_B, ((CAN, 1), (BOX, 2)), 428000, 107000)])
        self.assertEqual([b.id for b in YE.bundles], [A, B, CC])
        self.assertEqual(set(YE.by_id), {A, B, CC})
        self.assertEqual([b["id"] for b in self.call("state/", self.buyer).json()["bundles"]], [A, B, CC])

    def test_retired_ids_are_refused_at_quote_and_place_and_nothing_is_written(self):
        for cart, retired in (
            ([{"id": OLD_A, "qty": 1}], [OLD_A]),
            ([{"id": OLD_B, "qty": 2}], [OLD_B]),
            ([{"id": CC, "qty": 1}, {"id": OLD_B, "qty": 1}, {"id": OLD_A, "qty": 1}], [OLD_B, OLD_A]),
        ):
            for response in (self.call("quote/", self.buyer, lines=cart),
                             self.place_as(self.buyer, cart, fingerprint="x")):
                error = response.json()["error"]
                self.assertEqual((response.status_code, error["code"]), (409, "bundle_updated"), cart)
                self.assertEqual(error["message"],
                                 "This bundle has been updated. Refresh the page to see the new bundle.")
                self.assertEqual(error["fields"], {"bundles": retired})
        self.assertEqual(ShopOrder.objects.count(), 0)
        self.assertEqual(self.left(), {BOX: 100, CAN: 100})

    def test_after_the_end_a_retired_id_answers_sale_ended(self):
        with override_settings(SALE_1212_TEST_NOW=AFTER):
            response = self.call("quote/", self.buyer, lines=[{"id": OLD_A, "qty": 1}])
        self.assertEqual(response.json()["error"]["code"], "sale_ended")

    def test_unknown_id_stays_invalid_line(self):
        response = self.call("quote/", self.buyer, lines=[{"id": "YE-Z", "qty": 1}])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid_line"))

    def test_replay_of_an_old_order_still_answers(self):
        order = self.placed_old(self.buyer, [{"id": OLD_A, "qty": 1}], key="same")
        response = self.place_as(self.buyer, [{"id": OLD_A, "qty": 1}], key="same", fingerprint="x")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["replay"], response.json()["order_id"]), (True, order.public_id))
        self.assertEqual((ShopOrder.objects.count(), self.left()[BOX]), (1, 96))

    def test_unpaid_old_orders_release_and_reclaim_the_old_quantities_once(self):
        for bundle_id, need, held in (
            (OLD_A, {BOX: 4}, {BOX: 96, CAN: 100}),
            (OLD_B, {CAN: 1, BOX: 2}, {BOX: 98, CAN: 99}),
        ):
            self.set_stock({CAN: 100, BOX: 100})
            order = self.placed_old(self.buyer, [{"id": bundle_id, "qty": 1}], key=bundle_id)
            self.assertEqual(self.left(), held)
            self.assertEqual(sale_stock.order_need(order, YE), need)
            self.webhook(order, "EXPIRED")
            order.refresh_from_db()
            self.assertFalse(sale_stock.release(order))
            self.assertEqual(self.left(), {BOX: 100, CAN: 100})
            self.webhook(order, "PAID")
            self.webhook(order, "PAID")
            order.refresh_from_db()
            self.assertEqual(order.payment_status, "verified")
            self.assertEqual(self.left(), held)
            self.assertEqual(order.events.filter(kind="stock_released").count(), 1)
            self.assertEqual(order.events.filter(kind="stock_reclaimed").count(), 1)

    def test_old_and_new_orders_are_told_apart_and_each_holds_its_own_stock(self):
        old = self.placed_old(self.buyer, [{"id": OLD_A, "qty": 1}, {"id": OLD_B, "qty": 1}])
        _, new = self.placed(self.buyer, lines(a=1, b=1), key="new")
        self.assertEqual(self.left(), {BOX: 85, CAN: 98})
        self.assertEqual(sale_stock.order_need(old, YE), {BOX: 6, CAN: 1})
        self.assertEqual(sale_stock.order_need(new, YE), {BOX: 9, CAN: 1})
        for order in (old, new):
            self.webhook(order, "PAID")
        old, new = (ShopOrder.objects.get(pk=o.pk) for o in (old, new))
        old_names = ["Barley 10's Stock-Up Pack", "Barley Combo Pack"]
        for order, names in ((old, old_names), (new, [A_NAME, B_NAME])):
            self.assertEqual([l["name"] for l in api_owner.list_row(order)["lines"]], names)
            self.assertEqual([l["name"] for l in api_owner.detail(order)["lines"]], names)
        remarks = [cell for row in jnt_export.shop_rows(self.site) for cell in row
                   if str(cell).startswith((old.order_number, new.order_number))]
        self.assertEqual(remarks, [f"{old.order_number} - {', '.join(old_names)}",
                                   f"{new.order_number} - {A_NAME}, {B_NAME}"])
        detail = self.call(f"orders/{new.public_id}/", self.buyer).json()
        self.assertEqual([l["name"] for l in detail["lines"]], [A_NAME, B_NAME])

    def test_only_the_changed_bundles_have_their_own_line_name(self):
        self.assertEqual([b.order_line_name for b in YE.bundles], [A_NAME, B_NAME, "Canister Duo Pack"])
        for campaign in (campaigns.SALE_1212, campaigns.XMAS_GIFT_2026):
            self.assertEqual(campaign.retired, ())
            for b in campaign.bundles:
                self.assertEqual(b.order_line_name, b.name, b.id)
        for b in YE.retired:
            self.assertEqual(b.order_line_name, b.name, b.id)
        quote = self.call("quote/", self.buyer, lines=lines(a=1)).json()["lines"][0]
        self.assertEqual((quote["name"], quote["description"]),
                         ("Barley 10's Stock-Up Pack", "6 Boxes of SB 10's"))

    # -- the stock command
    def test_stock_command(self):
        out = StringIO()
        call_command("shop_sale_stock", site=self.site.public_id, campaign="year_end_2026", set=[f"{CAN}=7"], stdout=out)
        self.assertIn(f"{CAN}: 100 -> 7", out.getvalue())
        self.assertEqual(self.left()[CAN], 100)  # dry run
        call_command("shop_sale_stock", site=self.site.public_id, campaign="year_end_2026",
                     set=[f"{CAN}=7", f"{BOX}=0"], apply=True, stdout=StringIO())
        self.assertEqual(self.left(), {BOX: 0, CAN: 7})
        with self.assertRaises(CommandError):
            call_command("shop_sale_stock", site=self.site.public_id, campaign="year_end_2026",
                         set=["GIFT-MIXER=1"], stdout=StringIO())


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(
    SHOP_ENABLED=True, SANTE_SETTINGS_ENABLED=True, SANTE_CATALOG_ENABLED=True, PAYMENT_METHODS_ENABLED=True,
    MEMBERS_ENABLED=True, BILLING_ENABLED=True, XENDIT_ENABLED=True, XENDIT_FAKE=True,
    PAYMENT_CREDENTIALS_KEY=FERNET_KEY, SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleYearEndConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        fake_xendit.reset()
        self.site = make_live_subscription().site
        give_key(self.site)
        override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        override.enable()
        self.addCleanup(override.disable)
        for code, units in ((CAN, 2), (BOX, 100)):
            ShopCampaignStock.objects.create(site=self.site, campaign=YE.key, component_code=code, units_left=units)

    def buyer(self, email, mobile):
        """A legacy claimed distributor: eligible without a pack order."""
        member = members.create_member(
            self.site, full_name="Maria Santos", mobile=mobile, email=email, email_state="pending",
            delivery_address=None)
        Member.objects.filter(pk=member.pk).update(source="distributor_claim", membership_type="distributor")
        return sessions.create_session(self.site, member)[1]

    def test_two_buyers_race_for_the_last_canisters(self):
        tokens = [self.buyer("a@example.test", "09171234567"), self.buyer("b@example.test", "09181234567")]
        fingerprint = sale_order.quote_cart(YE, self.site, lines(c=1), tokens[0])["fingerprint"]

        def place(token, key):
            return sale_order.place(
                YE, Site.objects.get(pk=self.site.pk), lines=lines(c=1), token=token, address=MANILA_ADDRESS,
                receiver={"receiver_name": "Maria Santos", "receiver_mobile": "09171234567",
                          "contact_email": "maria@example.test"},
                fingerprint=fingerprint, submit_key=key)

        results = run_together(lambda: place(tokens[0], "a"), lambda: place(tokens[1], "b"))
        self.assertEqual(sum(isinstance(r, placement.Placed) for r in results), 1, results)
        self.assertEqual([getattr(r, "code", None) for r in results if not isinstance(r, placement.Placed)],
                         ["sold_out"])
        self.assertEqual(ShopOrder.objects.count(), 1)
        self.assertEqual(sale_stock.units_left(self.site, YE)[CAN], 0)
