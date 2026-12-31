"""The January 2027 Stock-Up Sale (apps/shop/campaigns.py JANUARY_2027, route sale-january/): 60% off with a free shaker
until 2027-01-14 00:00 Manila, then 70% off without one, to 2027-02-01. All Xendit traffic is the fake."""
import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest import mock, skipUnless

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TransactionTestCase, override_settings

from apps.billing.tests.base import make_live_subscription
from apps.common.errors import ApiError
from apps.members import services as members, sessions
from apps.members.models import Member
from apps.members.tests.test_concurrency import run_together
from apps.pack import jnt_export
from apps.pack.tests.xendit_base import FERNET_KEY, TOKEN, give_key, post_webhook
from apps.payments import fake_xendit, xendit_client
from apps.shop import api_owner, campaigns, constants as C, placement, sale_order, sale_stock, xendit
from apps.shop.models import ShopCampaignStock, ShopOrder
from apps.shop.tests.base import HOST, MANILA_ADDRESS, NOT_FOUND, ShopTestCase
from apps.sites.models import Site

A, B, CC = "JAN-A", "JAN-B", "JAN-C"
CAN, BOX, SHAKER = "SPHN01005", "SPHN01001", "GIFT-SHAKER"
JAN = campaigns.JANUARY_2027
EARLY = "2026-12-31T23:59:59+08:00"
DURING = "2027-01-05T10:00:00+08:00"
LAST_FIRST = "2027-01-13T23:59:59+08:00"
SWITCH = "2027-01-14T00:00:00+08:00"
LAST = "2027-01-31T23:59:59+08:00"
AFTER = "2027-02-01T00:00:00+08:00"
PRICES_FIRST = {A: 177600, B: 200800, CC: 224000}
PRICES_SECOND = {A: 133200, B: 150600, CC: 168000}
RETAIL = {A: 444000, B: 502000, CC: 560000}
GIFT = [{"code": SHAKER, "name": "Shaker", "qty": 1}]
A_NAME = "Barley 10's Stock-Up Pack (6 Boxes of SB 10's)"
B_NAME = "Barley Combo Pack (1 SB Canister + 3 Boxes of SB 10's)"
C_NAME = "Canister Duo Pack (2 SB Canisters)"
# Nothing answered before the switch may hold any of these: the later prices and savings, the date, the stored codes.
SECRETS = (
    "133200", "150600", "168000", "310800", "351400", "392000", "1,332", "1,506", "1,680", "70%",
    "2027-01-14", "January 14", "Jan 14", "JAN-A-S", "JAN-B-S", "JAN-C-S", "step",
)


def lines(a=0, b=0, c=0):
    return [{"id": i, "qty": q} for i, q in ((A, a), (B, b), (CC, c)) if q]


def at(value):
    return override_settings(SALE_1212_TEST_NOW=value)


def instant(value):
    return datetime.fromisoformat(value).astimezone(campaigns.TZ)


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class JanuaryCase(ShopTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        self.cred = give_key(self.site)
        self.product(CAN, 28000, "0.1000")
        self.product(BOX, 7400, "0.1000")
        self.set_stock({CAN: 100, BOX: 100, SHAKER: 50})
        override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        override.enable()
        self.addCleanup(override.disable)
        self.buyer = self.member(benefits=True)

    def set_stock(self, units):
        for code, n in units.items():
            ShopCampaignStock.objects.update_or_create(
                site=self.site, campaign=JAN.key, component_code=code, defaults={"units_left": n})

    def left(self):
        return sale_stock.units_left(self.site, JAN)

    def call(self, path, member=None, route="sale-january", **fields):
        token = self.token(member) if member is not None else ""
        return self.post(f"{route}/{path}", token=token, **fields)

    def quote(self, cart, member=None):
        return self.call("quote/", member or self.buyer, lines=cart)

    def place_as(self, member, cart, key="k1", fingerprint=None, **fields):
        token = self.token(member) if member is not None else ""
        if fingerprint is None:
            fingerprint = self.post("sale-january/quote/", token=token, lines=cart).json().get("fingerprint", "")
        body = {**self.place_body(token, cart, fingerprint, key), **fields}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/storefront/v1/sale-january/orders/place/", body, secure=True, **self.headers())

    def place_body(self, token, cart, fingerprint, key):
        return {
            "host": HOST, "visitor_ip": "203.0.113.50", "token": token, "lines": json.dumps(cart),
            "address": json.dumps(MANILA_ADDRESS), "receiver_name": "Lola Receiver",
            "receiver_mobile": "09171112222", "contact_email": "lola@example.test",
            "fingerprint": fingerprint, "submit_key": key,
        }

    def placed(self, cart, key="k1", **kw):
        response = self.place_as(self.buyer, cart, key=key, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), ShopOrder.objects.get(public_id=response.json()["order_id"])

    def rows(self, order):
        return [(l.code, l.name, l.quantity, l.line_charged_centavos) for l in order.lines.order_by("position")]

    def webhook(self, order, status):
        doc = dict(fake_xendit.get(order.xendit_invoice_id))
        doc["status"] = status
        if status == "PAID":
            doc.setdefault("paid_at", "2027-01-14T10:00:00.000Z")
            doc.setdefault("paid_amount", doc["amount"])
            fake_xendit._invoices[doc["id"]] = dict(doc)
        response = post_webhook(self.client, self.cred, doc, token=TOKEN)
        order.refresh_from_db()
        return response

    def error(self, response):
        return response.status_code, response.json()["error"]["code"]


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleJanuaryTests(JanuaryCase):
    # -- the campaign
    def test_prices_are_exactly_40_and_30_percent_of_srp(self):
        for moment, prices, percent, gifts in (
            (LAST_FIRST, PRICES_FIRST, 40, ((SHAKER, 1),)), (SWITCH, PRICES_SECOND, 30, ()),
        ):
            bundles = JAN.bundles_at(instant(moment))
            self.assertEqual({b.id: b.price_centavos for b in bundles}, prices)
            self.assertEqual({b.id: b.retail_centavos for b in bundles}, RETAIL)
            for b in bundles:
                self.assertEqual(b.price_centavos * 100, b.retail_centavos * percent, b.id)
                self.assertEqual(b.gifts, gifts)
        self.assertEqual((JAN.starts_at, JAN.ends_at), (instant("2027-01-01T00:00:00+08:00"), instant(AFTER)))

    def test_the_switch_is_one_instant_in_any_time_zone(self):
        switch = instant(SWITCH)
        for moment, price in ((switch - timedelta(microseconds=1), 177600), (switch, 133200),
                              (datetime(2027, 1, 13, 15, 59, 59, tzinfo=dt_timezone.utc), 177600),
                              (datetime(2027, 1, 13, 16, 0, 0, tzinfo=dt_timezone.utc), 133200)):
            self.assertEqual(JAN.bundles_at(moment)[0].price_centavos, price, moment)

    def test_stock_codes_and_line_codes(self):
        self.assertEqual(JAN.stock_codes, (BOX, CAN, SHAKER))
        self.assertEqual(set(JAN.held_by_line_code), {A, B, CC, "JAN-A-S", "JAN-B-S", "JAN-C-S"})
        self.assertEqual([b.order_line_code for b in JAN.bundles_at(instant(LAST_FIRST))],
                         ["JAN-A-S", "JAN-B-S", "JAN-C-S"])
        self.assertEqual([b.order_line_code for b in JAN.bundles_at(instant(SWITCH))], [A, B, CC])

    def test_year_end_is_the_sale_on_until_january_starts(self):
        year_end = campaigns.YEAR_END_2026
        for moment, states in ((EARLY, ("during", "before")), ("2027-01-01T00:00:00+08:00", ("after", "during"))):
            self.assertEqual((year_end.state(instant(moment)), JAN.state(instant(moment))), states, moment)
            with at(moment):
                answers = [self.call("state/", self.buyer, route=r).json() for r in ("sale-year-end", "sale-january")]
            self.assertEqual(tuple(a["state"] for a in answers), states, moment)

    def test_other_campaigns_are_unchanged(self):
        for cp in (campaigns.SALE_1212, campaigns.XMAS_GIFT_2026, campaigns.YEAR_END_2026):
            self.assertEqual(cp.steps, ())
            self.assertIs(cp.bundles_at(instant(SWITCH)), cp.bundles)
            for code, bundle in cp.held_by_line_code.items():
                self.assertEqual((code, bundle.line_code), (bundle.id, ""))
                self.assertEqual(cp.public_code(code), code)
            picked = [(b, 2) for b in cp.bundles]
            old = [[[b.id, b.price_centavos, 2] for b, _ in picked], 5]
            self.assertEqual(sale_order._fingerprint(cp, picked, 5),
                             __import__("hashlib").sha256(json.dumps(old, separators=(",", ":")).encode()).hexdigest())

    def test_fingerprint_changes_when_only_the_gifts_change(self):
        bundle = JAN.bundles[0]
        self.assertNotEqual(sale_order._fingerprint(JAN, [(bundle, 1)], bundle.price_centavos),
                            sale_order._fingerprint(JAN, [(replace(bundle, gifts=()), 1)], bundle.price_centavos))

    # -- state, quote and place at the four instants
    def test_state_at_each_instant(self):
        for moment, state, prices, gifts in (
            (EARLY, "before", PRICES_FIRST, GIFT), (LAST_FIRST, "during", PRICES_FIRST, GIFT),
            (SWITCH, "during", PRICES_SECOND, []), (LAST, "during", PRICES_SECOND, []),
            (AFTER, "after", PRICES_SECOND, []),
        ):
            with at(moment):
                body = self.call("state/", self.buyer).json()
            self.assertEqual((body["campaign"], body["title"], body["state"], body["server_now"]),
                             ("january_2027", "January Stock-Up Sale", state, moment))
            self.assertEqual((body["starts_at"], body["ends_at"]), ("2027-01-01T00:00:00+08:00", AFTER))
            self.assertEqual({b["id"]: b["price_centavos"] for b in body["bundles"]}, prices, moment)
            for bundle in body["bundles"]:
                self.assertEqual(bundle["gifts"], gifts, moment)
                self.assertEqual(bundle["savings_centavos"], RETAIL[bundle["id"]] - prices[bundle["id"]])

    def test_quote_and_place_at_each_instant(self):
        for n, (moment, prices, gifts, suffix) in enumerate((
            (LAST_FIRST, PRICES_FIRST, GIFT, "-S"), (SWITCH, PRICES_SECOND, [], ""), (LAST, PRICES_SECOND, [], ""),
        )):
            self.set_stock({CAN: 100, BOX: 100, SHAKER: 50})
            total = sum(prices.values())
            need = {BOX: 9, CAN: 3, **({SHAKER: 3} if gifts else {})}
            with at(moment):
                body = self.quote(lines(1, 1, 1)).json()
                _, order = self.placed(lines(1, 1, 1), key=f"k{n}")
            self.assertEqual((body["subtotal_centavos"], body["total_centavos"], body["retail_total_centavos"],
                              body["discount_centavos"], body["shipping_centavos"]),
                             (total, total, 1506000, 1506000 - total, 0), moment)
            self.assertEqual([l["gifts"] for l in body["lines"]], [gifts] * 3)
            self.assertEqual(body["components_required"], need)
            self.assertEqual((order.total_centavos, order.campaign, order.payment_method),
                             (total, "january_2027", "xendit"))
            self.assertEqual(fake_xendit.get(order.xendit_invoice_id)["amount"], total // 100)
            expected = []
            for bundle_id, name in ((A, A_NAME), (B, B_NAME), (CC, C_NAME)):
                expected.append((bundle_id + suffix, name, 1, prices[bundle_id]))
                if gifts:
                    expected.append((SHAKER, "FREE Shaker", 1, 0))
            self.assertEqual(self.rows(order), expected)
            self.assertEqual(self.left(), {BOX: 91, CAN: 97, SHAKER: 47 if gifts else 50})

    def test_outside_the_dates_quote_and_place_are_refused(self):
        for moment, code, message in (
            (EARLY, "sale_not_started", "The January Stock-Up Sale starts on January 1."),
            (AFTER, "sale_ended", "The January Stock-Up Sale has ended."),
        ):
            with at(moment):
                for response in (self.quote(lines(a=1)), self.place_as(self.buyer, lines(a=1), fingerprint="x")):
                    error = response.json()["error"]
                    self.assertEqual((response.status_code, error["code"], error["message"]), (409, code, message))
        self.assertEqual((ShopOrder.objects.count(), self.left()[BOX]), (0, 100))

    # -- across the switch
    def test_quote_before_and_place_after_is_prices_changed_and_nothing_moves(self):
        with at(LAST_FIRST):
            fingerprint = self.quote(lines(2, 1, 1)).json()["fingerprint"]
        with at(SWITCH):
            response = self.place_as(self.buyer, lines(2, 1, 1), fingerprint=fingerprint)
        self.assertEqual(self.error(response), (409, "prices_changed"))
        self.assertEqual((ShopOrder.objects.count(), self.left()), (0, {BOX: 100, CAN: 100, SHAKER: 50}))

    def test_the_reading_after_the_stock_lock_decides(self):
        with at(LAST_FIRST):
            early = self.quote(lines(a=1)).json()["fingerprint"]
        with at(SWITCH):
            late = self.quote(lines(a=1)).json()["fingerprint"]
        real_lock = sale_stock.lock_rows
        for n, (before, after, fingerprint, expected) in enumerate((
            (LAST_FIRST, SWITCH, early, "prices_changed"),
            (LAST_FIRST, SWITCH, late, None),
            (LAST, AFTER, late, "sale_ended"),
        )):
            clock = {"now": instant(before)}

            def lock_then_tick(*args, **kwargs):
                rows = real_lock(*args, **kwargs)
                clock["now"] = instant(after)  # the wait for the lock crossed the instant
                return rows

            with mock.patch.object(campaigns, "now", lambda: clock["now"]), \
                    mock.patch.object(sale_stock, "lock_rows", lock_then_tick):
                response = self.place_as(self.buyer, lines(a=1), key=f"tick{n}", fingerprint=fingerprint)
            if expected:
                self.assertEqual(self.error(response), (409, expected))
            else:
                self.assertEqual(response.status_code, 200, response.content)
                order = ShopOrder.objects.get()
                self.assertEqual((order.total_centavos, order.quote_fingerprint), (133200, late))
                self.assertEqual(self.rows(order), [(A, A_NAME, 1, 133200)])

    def test_an_order_placed_before_keeps_its_price_when_paid_after(self):
        with at(LAST_FIRST):
            _, order = self.placed(lines(a=1))
        with at(SWITCH):
            self.webhook(order, "PAID")
        self.assertEqual((order.payment_status, order.total_centavos), ("verified", 177600))
        self.assertEqual(self.left(), {BOX: 94, CAN: 100, SHAKER: 49})

    def test_replay_after_the_switch_and_the_end_keeps_the_price_and_the_shaker(self):
        with at(LAST_FIRST):
            first, order = self.placed(lines(a=2), key="same")
        kept = self.rows(order)
        for moment in (SWITCH, AFTER):
            with at(moment):
                again = self.place_as(self.buyer, lines(a=2), key="same", fingerprint=order.quote_fingerprint).json()
            self.assertEqual((again["replay"], again["order_id"], again["invoice_url"]),
                             (True, first["order_id"], first["invoice_url"]))
        order.refresh_from_db()
        self.assertEqual((ShopOrder.objects.count(), order.total_centavos, self.rows(order)), (1, 355200, kept))
        self.assertEqual(kept, [("JAN-A-S", A_NAME, 2, 355200), (SHAKER, "FREE Shaker", 2, 0)])
        self.assertEqual(self.left(), {BOX: 88, CAN: 100, SHAKER: 48})

    def test_a_retried_invoice_after_the_switch_asks_the_placed_price(self):
        with at(LAST_FIRST), mock.patch.object(
            xendit_client, "create_invoice", side_effect=xendit_client.XenditError("unavailable")
        ):
            body, order = self.placed(lines(c=1))
        self.assertIsNone(body["invoice_url"])
        with at(SWITCH):
            url = self.call(f"orders/{order.public_id}/pay/", self.buyer).json()["invoice_url"]
        order.refresh_from_db()
        self.assertEqual(url, order.xendit_invoice_url)
        self.assertEqual((order.total_centavos, fake_xendit.get(order.xendit_invoice_id)["amount"]), (224000, 2240))

    # -- shakers and stock
    def test_quantities_count_the_right_number_of_shakers(self):
        self.assertEqual(self.quote(lines(3, 2, 1)).json()["components_required"], {BOX: 24, CAN: 4, SHAKER: 6})
        _, order = self.placed(lines(3, 2, 1))
        self.assertEqual([r[2] for r in self.rows(order) if r[0] == SHAKER], [3, 2, 1])
        self.assertEqual(self.left(), {BOX: 76, CAN: 96, SHAKER: 44})
        self.assertEqual(sale_stock.order_need(order, JAN), {BOX: 24, CAN: 4, SHAKER: 6})

    def test_no_shakers_is_sold_out_before_the_switch_and_on_sale_after(self):
        self.set_stock({SHAKER: 0})
        with at(LAST_FIRST):
            self.assertEqual([b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]], [True] * 3)
            quote = self.quote(lines(a=1))
            self.assertEqual(self.error(quote), (409, "sold_out"))
            self.assertEqual(quote.json()["error"]["fields"], {"bundles": [A]})
            self.assertEqual(self.error(self.place_as(self.buyer, lines(a=1), fingerprint="x")), (409, "sold_out"))
        with at(SWITCH):
            self.assertEqual([b["sold_out"] for b in self.call("state/", self.buyer).json()["bundles"]], [False] * 3)
            self.placed(lines(1, 1, 1))
        self.assertEqual(self.left(), {BOX: 91, CAN: 97, SHAKER: 0})

    def test_after_the_switch_no_shaker_row_is_needed(self):
        ShopCampaignStock.objects.filter(component_code=SHAKER).delete()
        with at(SWITCH):
            _, order = self.placed(lines(a=1))
            self.webhook(order, "EXPIRED")
        self.assertFalse(ShopCampaignStock.objects.filter(component_code=SHAKER).exists())

    def test_one_count_across_the_switch_never_oversells(self):
        self.set_stock({CAN: 3})
        with at(LAST_FIRST):
            self.placed(lines(c=1), key="first")
        with at(SWITCH):
            self.assertEqual(self.error(self.place_as(self.buyer, lines(c=1), key="second", fingerprint="x")),
                             (409, "sold_out"))
            self.placed(lines(b=1), key="third")
        self.assertEqual((ShopOrder.objects.count(), self.left()[CAN]), (2, 0))

    def test_unpaid_shaker_order_gives_it_back_once_after_the_switch(self):
        with at(LAST_FIRST):
            _, order = self.placed(lines(2, 1))
        self.assertEqual(self.left(), {BOX: 85, CAN: 99, SHAKER: 47})
        with at(SWITCH):
            self.webhook(order, "EXPIRED")
            self.assertFalse(sale_stock.release(order))
        self.assertEqual((order.payment_status, self.left()), ("xendit_expired", {BOX: 100, CAN: 100, SHAKER: 50}))

    def test_late_payment_after_the_switch_holds_the_shaker_again_once(self):
        with at(LAST_FIRST):
            _, order = self.placed(lines(c=2))
        with at(SWITCH):
            self.webhook(order, "EXPIRED")
            self.webhook(order, "PAID")
            self.webhook(order, "PAID")
        self.assertEqual((order.payment_status, order.total_centavos), ("verified", 448000))
        self.assertEqual(self.left(), {BOX: 100, CAN: 96, SHAKER: 48})
        self.assertEqual(order.events.filter(kind="stock_reclaimed").count(), 1)

    def test_order_placed_after_the_switch_gives_back_no_shaker(self):
        with at(SWITCH):
            _, order = self.placed(lines(1, 1, 1))
            self.webhook(order, "EXPIRED")
            self.assertEqual(self.left(), {BOX: 100, CAN: 100, SHAKER: 50})
            self.webhook(order, "PAID")
        self.assertEqual(self.left(), {BOX: 91, CAN: 97, SHAKER: 50})

    # -- ids and codes
    def test_stored_codes_are_refused_when_posted(self):
        for moment in (LAST_FIRST, SWITCH):
            with at(moment):
                unknown = self.quote([{"id": "JAN-Z", "qty": 1}])
                for code in ("JAN-A-S", "JAN-B-S", "JAN-C-S", "YE-A6"):
                    cart = [{"id": code, "qty": 1}]
                    for response in (self.quote(cart), self.place_as(self.buyer, cart, fingerprint="x")):
                        self.assertEqual((response.status_code, response.json()), (422, unknown.json()), code)
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_order_answers_show_the_bundle_id_and_the_shaker_line(self):
        _, order = self.placed(lines(a=1))
        detail = self.call(f"orders/{order.public_id}/", self.buyer).json()
        for answer in (detail, api_owner.detail(order)):
            self.assertEqual([(l["code"], l["name"]) for l in answer["lines"]],
                             [(A, A_NAME), (SHAKER, "FREE Shaker")])
        self.assertEqual([l["name"] for l in api_owner.list_row(order)["lines"]], [A_NAME, "FREE Shaker"])
        self.webhook(order, "PAID")
        remarks = [cell for row in jnt_export.shop_rows(self.site) for cell in row
                   if str(cell).startswith(order.order_number)]
        self.assertEqual(remarks, [f"{order.order_number} - {A_NAME}, FREE Shaker"])

    def test_two_of_each_bundle_fits_the_jnt_remarks_with_one_shaker_line(self):
        for key, moment, shakers in (("jnt1", LAST_FIRST, ", FREE Shaker x6"), ("jnt2", SWITCH, "")):
            with at(moment):
                _, order = self.placed(lines(2, 2, 2), key=key)
                self.webhook(order, "PAID")
            (remarks,) = [row[-1] for row in jnt_export.shop_rows(self.site)
                          if row[-1].startswith(order.order_number)]
            self.assertEqual(remarks,
                             f"{order.order_number} - {A_NAME} x2, {B_NAME} x2, {C_NAME} x2{shakers}")
            self.assertLess(len(remarks), 200)

    def test_only_january_sums_the_free_lines(self):
        self.assertEqual([c.key for c in campaigns.ALL if c.sum_free_lines], ["january_2027"])

    def test_invoice_return_url_is_the_january_page(self):
        _, order = self.placed(lines(a=1))
        invoice = fake_xendit.get(order.xendit_invoice_id)
        want = f"https://{HOST}/dashboard/sale-january/return/?order={order.public_id}"
        self.assertEqual((invoice["success_redirect_url"], invoice["failure_redirect_url"]), (want, want))
        self.assertLess(order.xendit_expires_at - datetime.now(dt_timezone.utc), timedelta(hours=2, minutes=1))

    # -- who may buy
    def test_only_eligible_members_quote_and_place(self):
        affiliate = self.member(email="aff@example.test", mobile="09181234567", name="Ana Affiliate")
        Member.objects.filter(pk=affiliate.pk).update(membership_type="affiliate")
        plain = self.member(email="plain@example.test", mobile="09190000001")
        for moment in (LAST_FIRST, SWITCH):
            with at(moment):
                for member, reason in ((None, "signed_out"), (affiliate, "affiliate"), (plain, "no_benefits")):
                    body = self.call("state/", member).json()
                    self.assertEqual((body["eligible"], body["reason"]), (False, reason))
                    quote = self.call("quote/", member, lines=lines(a=1))
                    self.assertEqual(self.error(quote), (409, "not_eligible"))
                    self.assertEqual(self.error(self.place_as(member, lines(a=1), fingerprint="x")),
                                     (409, "not_eligible"))
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_site_not_enabled_is_404(self):
        with override_settings(SALE_1212_SITE_PUBLIC_IDS=""):
            for path in ("state/", "quote/", "orders/place/", "orders/x/pay/", "orders/"):
                response = self.call(path, self.buyer)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    # -- nothing tells of the switch before it
    def test_no_answer_or_log_before_the_switch_tells_of_it(self):
        affiliate = self.member(email="aff@example.test", mobile="09181234567", name="Ana Affiliate")
        Member.objects.filter(pk=affiliate.pk).update(membership_type="affiliate")
        answers, records = [], []
        handler = logging.Handler(level=logging.DEBUG)
        handler.emit = lambda record: records.append(record.getMessage())
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        for moment in (EARLY, DURING, LAST_FIRST):
            with at(moment):
                for member in (None, affiliate, self.buyer):
                    answers.append(self.call("state/", member))
                    answers.append(self.call("quote/", member, lines=lines(a=1)))
                    answers.append(self.place_as(member, lines(a=1), key=f"{moment}-{bool(member)}", fingerprint="x"))
                for cart in (lines(a=1), lines(b=1), lines(c=1), [{"id": "JAN-A-S", "qty": 1}], lines(c=99)):
                    answers.append(self.quote(cart))
                if moment == EARLY:
                    continue
                answers.append(self.place_as(self.buyer, lines(1, 1, 1), key=moment))
                answers.append(self.place_as(self.buyer, lines(1, 1, 1), key=moment, fingerprint="x"))
                order = ShopOrder.objects.order_by("-pk").first()
                answers.append(self.call("orders/", self.buyer))
                answers.append(self.call(f"orders/{order.public_id}/", self.buyer))
                answers.append(self.call(f"orders/{order.public_id}/pay/", self.buyer))
        self.assertEqual(ShopOrder.objects.count(), 2)
        for text in [a.content.decode() for a in answers] + records:
            for secret in SECRETS:
                self.assertNotIn(secret, text)

    def test_stock_command(self):
        call_command("shop_sale_stock", site=self.site.public_id, campaign=JAN.key,
                     set=[f"{SHAKER}=7"], apply=True, stdout=StringIO())
        self.assertEqual(self.left()[SHAKER], 7)
        with self.assertRaises(CommandError):
            call_command("shop_sale_stock", site=self.site.public_id, campaign=JAN.key,
                         set=["GIFT-MIXER=1"], stdout=StringIO())


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(
    SHOP_ENABLED=True, SANTE_SETTINGS_ENABLED=True, SANTE_CATALOG_ENABLED=True, PAYMENT_METHODS_ENABLED=True,
    MEMBERS_ENABLED=True, BILLING_ENABLED=True, XENDIT_ENABLED=True, XENDIT_FAKE=True,
    PAYMENT_CREDENTIALS_KEY=FERNET_KEY, SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleJanuaryConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        fake_xendit.reset()
        self.site = make_live_subscription().site
        self.cred = give_key(self.site)
        override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        override.enable()
        self.addCleanup(override.disable)
        for code, units in ((CAN, 100), (BOX, 100), (SHAKER, 1)):
            ShopCampaignStock.objects.create(site=self.site, campaign=JAN.key, component_code=code, units_left=units)

    def buyer(self, email, mobile):
        """A legacy claimed distributor: eligible without a pack order."""
        member = members.create_member(
            self.site, full_name="Maria Santos", mobile=mobile, email=email, email_state="pending",
            delivery_address=None)
        Member.objects.filter(pk=member.pk).update(source="distributor_claim", membership_type="distributor")
        return sessions.create_session(self.site, member)[1]

    def test_two_buyers_race_for_the_last_shaker(self):
        tokens = [self.buyer("a@example.test", "09171234567"), self.buyer("b@example.test", "09181234567")]
        fingerprint = sale_order.quote_cart(JAN, self.site, lines(a=1), tokens[0])["fingerprint"]

        def place(token, key):
            return sale_order.place(
                JAN, Site.objects.get(pk=self.site.pk), lines=lines(a=1), token=token, address=MANILA_ADDRESS,
                receiver={"receiver_name": "Maria Santos", "receiver_mobile": "09171234567",
                          "contact_email": "maria@example.test"},
                fingerprint=fingerprint, submit_key=key)

        results = run_together(lambda: place(tokens[0], "a"), lambda: place(tokens[1], "b"))
        self.assertEqual(sum(isinstance(r, placement.Placed) for r in results), 1, results)
        self.assertEqual([getattr(r, "code", None) for r in results if not isinstance(r, placement.Placed)],
                         ["sold_out"])
        self.assertEqual(sale_stock.units_left(self.site, JAN), {BOX: 94, CAN: 100, SHAKER: 0})

    def test_two_exact_retries_of_an_expired_order_at_once_place_one_new_order(self):
        ShopCampaignStock.objects.filter(component_code=SHAKER).update(units_left=1)  # stock for one order only
        token = self.buyer("a@example.test", "09171234567")
        url = mock.patch.object(xendit, "return_url", lambda order: "https://shop.example.test/return/")
        url.start()
        self.addCleanup(url.stop)
        fingerprint = sale_order.quote_cart(JAN, self.site, lines(a=1), token)["fingerprint"]

        def place():
            return sale_order.place(
                JAN, Site.objects.get(pk=self.site.pk), lines=lines(a=1), token=token, address=MANILA_ADDRESS,
                receiver={"receiver_name": "Maria Santos", "receiver_mobile": "09171234567",
                          "contact_email": "maria@example.test"},
                fingerprint=fingerprint, submit_key="same")

        first = place().order
        fake_xendit.expire(first.xendit_invoice_id)
        post_webhook(self.client, self.cred, fake_xendit.webhook_body(first.xendit_invoice_id))
        first.refresh_from_db()
        self.assertEqual(first.payment_status, "xendit_expired")
        results = run_together(place, place)
        self.assertTrue(all(isinstance(r, placement.Placed) for r in results), results)
        live = ShopOrder.objects.get(payment_status="awaiting_xendit")
        self.assertEqual({r.order.pk for r in results}, {live.pk})
        self.assertEqual(ShopOrder.objects.count(), 2)
        self.assertEqual(sale_stock.units_left(self.site, JAN), {BOX: 94, CAN: 100, SHAKER: 0})

    def test_two_changed_requests_at_once_place_one_new_order(self):
        ShopCampaignStock.objects.filter(component_code=SHAKER).update(units_left=10)
        token = self.buyer("a@example.test", "09171234567")
        url = mock.patch.object(xendit, "return_url", lambda order: "https://shop.example.test/return/")
        url.start()  # the bare test site has no public host, and without one no invoice is made
        self.addCleanup(url.stop)

        def place(cart):
            return sale_order.place(
                JAN, Site.objects.get(pk=self.site.pk), lines=cart, token=token, address=MANILA_ADDRESS,
                receiver={"receiver_name": "Maria Santos", "receiver_mobile": "09171234567",
                          "contact_email": "maria@example.test"},
                fingerprint=sale_order.quote_cart(JAN, self.site, cart, token)["fingerprint"], submit_key="same")

        first = place(lines(a=1)).order
        results = run_together(lambda: place(lines(b=1)), lambda: place(lines(c=1)))
        self.assertTrue(all(isinstance(r, placement.Placed) for r in results), results)
        first.refresh_from_db()
        self.assertEqual(first.payment_status, "xendit_expired")
        live = ShopOrder.objects.filter(payment_status="awaiting_xendit")
        self.assertEqual(live.count(), 1)
        self.assertLessEqual(ShopOrder.objects.count(), 3)
        need = sale_stock.order_need(live.get(), JAN)
        self.assertEqual(
            sale_stock.units_left(self.site, JAN),
            {code: start - need.get(code, 0) for code, start in ((BOX, 100), (CAN, 100), (SHAKER, 10))})
        self.assertEqual(sum(d["status"] == "PENDING" for d in fake_xendit._invoices.values()), 1)
