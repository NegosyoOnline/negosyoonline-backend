"""When free shakers run out, the January bundles keep selling at the same price without one (SHAKER-CONTRACT,
JANUARY-PROMO-SHAKER-OUT-AND-256): a cart gets all its shakers or none, and is told before paying."""
from unittest import mock

from django.test import override_settings

from apps.pack import jnt_export
from apps.pack.tests.xendit_base import FERNET_KEY
from apps.payments import fake_xendit, xendit_client
from apps.shop import api_owner, campaigns, sale_order, sale_stock, xendit
from apps.shop.models import ShopCampaignStock, ShopOrder
from apps.shop.tests.test_sale_january import (
    A_NAME, AFTER, B, B_NAME, BOX, C_NAME, CAN, CC, DURING, GIFT, JAN, SHAKER, SWITCH, A, JanuaryCase, at, lines,
)

OUT = [{"code": SHAKER, "name": "Shaker"}]


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleJanuaryShakerTests(JanuaryCase):
    def shakers(self, n):
        self.set_stock({SHAKER: n})

    def quoted(self, cart):
        response = self.quote(cart)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def offers(self, cart):
        """(the with-shakers quote, the without-shakers quote) of one cart."""
        self.shakers(50)
        full = self.quoted(cart)
        self.shakers(0)
        return full, self.quoted(cart)

    def send(self, cart, **kw):
        response = self.place_as(self.buyer, cart, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        return body, ShopOrder.objects.get(public_id=body["order_id"])

    def state_bundles(self):
        return self.call("state/", self.buyer).json()["bundles"]

    # -- state
    def test_state_sells_on_without_shakers(self):
        for n, gifts in ((1, GIFT), (0, [])):
            self.shakers(n)
            self.assertEqual([(b["gifts"], b["sold_out"]) for b in self.state_bundles()], [(gifts, False)] * 3, n)
        ShopCampaignStock.objects.filter(component_code=SHAKER).delete()
        self.assertEqual([(b["gifts"], b["sold_out"]) for b in self.state_bundles()], [([], False)] * 3)

    def test_canisters_and_boxes_still_sell_out(self):
        for n in (50, 0):
            self.set_stock({CAN: 0, SHAKER: n})
            self.assertEqual([b["sold_out"] for b in self.state_bundles()], [False, True, True], n)
            response = self.quote(lines(1, 1))
            self.assertEqual(self.error(response), (409, "sold_out"))
            self.assertEqual(response.json()["error"]["fields"], {"bundles": [B]})
            for fingerprint in ("x", ""):
                self.assertEqual(self.error(self.place_as(self.buyer, lines(c=1), fingerprint=fingerprint)),
                                 (409, "sold_out"))
        self.assertEqual(ShopOrder.objects.count(), 0)

    # -- quote
    def test_quote_with_enough_too_few_and_no_shakers(self):
        cart = lines(2, 1, 1)
        self.shakers(4)
        full = self.quoted(cart)
        self.assertNotIn("gifts_out", full)
        self.assertEqual([l["gifts"][0]["qty"] for l in full["lines"]], [1, 1, 1])
        self.assertEqual(full["components_required"], {BOX: 15, CAN: 3, SHAKER: 4})
        bare = None
        for n in (3, 1, 0):
            self.shakers(n)
            body = self.quoted(cart)
            self.assertEqual(body["gifts_out"], OUT, n)
            self.assertEqual([l["gifts"] for l in body["lines"]], [[], [], []], n)  # none, never some
            self.assertEqual(body["components_required"], {BOX: 15, CAN: 3}, n)
            bare = bare or body
            self.assertEqual(body, bare)
        # only the gifts differ: every price is the same
        strip = {"gifts_out", "lines", "components_required", "fingerprint"}
        self.assertEqual({k: v for k, v in bare.items() if k not in strip},
                         {k: v for k, v in full.items() if k not in strip})
        self.assertEqual([{**l, "gifts": []} for l in full["lines"]], bare["lines"])
        picked = [(b.without_gifts(), q) for b, q in zip(JAN.bundles, (2, 1, 1))]
        self.assertEqual(bare["fingerprint"], sale_order._fingerprint(JAN, picked, bare["total_centavos"]))
        self.assertNotEqual(bare["fingerprint"], full["fingerprint"])

    def test_after_the_switch_there_is_no_gifts_out(self):
        self.shakers(0)
        with at(SWITCH):
            body = self.quoted(lines(1, 1, 1))
        self.assertNotIn("gifts_out", body)

    # -- placement by the posted fingerprint
    def test_the_with_shakers_offer_needs_all_its_shakers(self):
        full, _ = self.offers(lines(a=2))
        for n in (1, 0):
            self.shakers(n)
            response = self.place_as(self.buyer, lines(a=2), fingerprint=full["fingerprint"])
            self.assertEqual(self.error(response), (409, "prices_changed"), n)
            self.assertEqual((ShopOrder.objects.count(), self.left()), (0, {BOX: 100, CAN: 100, SHAKER: n}))
        self.shakers(2)
        _, order = self.send(lines(a=2), fingerprint=full["fingerprint"])
        self.assertEqual(self.rows(order), [("JAN-A-S", A_NAME, 2, 355200), (SHAKER, "FREE Shaker", 2, 0)])
        self.assertEqual(self.left(), {BOX: 88, CAN: 100, SHAKER: 0})

    def test_the_without_shakers_offer_is_placed_without_even_when_shakers_came_back(self):
        _, bare = self.offers(lines(1, 1, 1))
        for n, key in ((0, "none"), (50, "back")):
            self.set_stock({BOX: 100, CAN: 100, SHAKER: n})
            _, order = self.send(lines(1, 1, 1), key=key, fingerprint=bare["fingerprint"])
            self.assertEqual(self.rows(order), [
                (A, A_NAME, 1, 177600), (B, B_NAME, 1, 200800), (CC, C_NAME, 1, 224000)])
            self.assertEqual((order.total_centavos, order.quote_fingerprint), (602400, bare["fingerprint"]))
            self.assertEqual(self.left(), {BOX: 91, CAN: 97, SHAKER: n})
            self.assertEqual(sale_stock.order_need(order, JAN), {BOX: 9, CAN: 3})

    def test_the_check_under_the_locks_decides(self):
        full, _ = self.offers(lines(a=1))
        self.shakers(1)
        real = sale_stock.lock_rows

        def taken_meanwhile(*args, **kwargs):
            self.shakers(0)
            return real(*args, **kwargs)

        with mock.patch.object(sale_stock, "lock_rows", taken_meanwhile):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=full["fingerprint"])
        self.assertEqual(self.error(response), (409, "prices_changed"))
        self.assertEqual(ShopOrder.objects.count(), 0)

    def test_any_other_fingerprint_is_prices_changed(self):
        with at(SWITCH):
            later = self.quoted(lines(a=1))["fingerprint"]
        for n in (0, 50):
            self.shakers(n)
            for fingerprint in ("x", "", "é", later):
                response = self.place_as(self.buyer, lines(a=1), fingerprint=fingerprint)
                self.assertEqual(self.error(response), (409, "prices_changed"), (n, fingerprint))
        self.assertEqual(ShopOrder.objects.count(), 0)

    # -- an order without a shaker
    def bare_order(self, cart=None, **kw):
        self.shakers(0)
        body, order = self.send(cart or lines(c=1), **kw)
        self.shakers(5)
        return body, order

    def test_an_order_without_a_shaker_returns_and_reclaims_none(self):
        _, order = self.bare_order()
        self.webhook(order, "EXPIRED")
        self.assertEqual(self.left(), {BOX: 100, CAN: 100, SHAKER: 5})
        self.webhook(order, "PAID")
        self.assertEqual((order.payment_status, self.left()), ("verified", {BOX: 100, CAN: 98, SHAKER: 5}))

    def test_cancelling_an_order_without_a_shaker_returns_none(self):
        _, order = self.bare_order()
        self.assertTrue(sale_stock.release(order))
        self.assertEqual(self.left(), {BOX: 100, CAN: 100, SHAKER: 5})

    def test_order_details_and_the_jnt_file_follow_the_lines(self):
        _, order = self.bare_order(lines(2, 1, 1))
        detail = self.call(f"orders/{order.public_id}/", self.buyer).json()
        for answer in (detail, api_owner.detail(order)):
            self.assertEqual([(l["code"], l["name"]) for l in answer["lines"]],
                             [(A, A_NAME), (B, B_NAME), (CC, C_NAME)])
        self.webhook(order, "PAID")
        (remarks,) = [row[-1] for row in jnt_export.shop_rows(self.site) if row[-1].startswith(order.order_number)]
        self.assertEqual(remarks, f"{order.order_number} - {A_NAME} x2, {B_NAME}, {C_NAME}")

    # -- the buyer's own unpaid order holds the last shaker
    def holding_the_last_shaker(self):
        self.shakers(1)
        body, order = self.send(lines(a=1))
        self.assertEqual(self.left()[SHAKER], 0)
        return body, order

    def assert_replaced_without_shaker(self, old, new, rows, left):
        old.refresh_from_db()
        self.assertEqual((old.payment_status, new.payment_status), ("xendit_expired", "awaiting_xendit"))
        self.assertEqual(self.rows(new), rows)
        self.assertEqual(self.left(), left)

    def test_the_same_cart_again_is_never_stuck(self):
        _, old = self.holding_the_last_shaker()
        quote = self.quoted(lines(a=1))
        self.assertEqual(quote["gifts_out"], OUT)
        body, new = self.send(lines(a=1), fingerprint=quote["fingerprint"])
        self.assertEqual((body["replay"], "earlier" in body), (False, False))
        self.assert_replaced_without_shaker(old, new, [(A, A_NAME, 1, 177600)], {BOX: 94, CAN: 100, SHAKER: 1})
        # its own shaker came back with the close; the page still posts what it was shown
        again, _ = self.send(lines(a=1), fingerprint=quote["fingerprint"])
        self.assertEqual(again, {**body, "replay": True})

    def test_a_changed_cart_is_never_stuck(self):
        _, old = self.holding_the_last_shaker()
        quote = self.quoted(lines(c=1))
        self.assertEqual(quote["gifts_out"], OUT)
        _, new = self.send(lines(c=1), fingerprint=quote["fingerprint"])
        self.assert_replaced_without_shaker(old, new, [(CC, C_NAME, 1, 224000)], {BOX: 100, CAN: 98, SHAKER: 1})

    def test_the_exact_retry_of_the_order_holding_the_last_shaker_keeps_it(self):
        body, order = self.holding_the_last_shaker()
        again, _ = self.send(lines(a=1), fingerprint=order.quote_fingerprint)
        self.assertEqual(again, {**body, "replay": True})
        self.assertEqual((ShopOrder.objects.count(), self.left()[SHAKER]), (1, 0))

    def test_a_changed_cart_posting_the_shaker_offer_counts_its_own_shaker(self):
        self.shakers(50)
        full = self.quoted(lines(c=1))["fingerprint"]
        _, old = self.holding_the_last_shaker()
        _, new = self.send(lines(c=1), fingerprint=full)
        self.assert_replaced_without_shaker(
            old, new, [("JAN-C-S", C_NAME, 1, 224000), (SHAKER, "FREE Shaker", 1, 0)],
            {BOX: 100, CAN: 98, SHAKER: 0})

    def test_a_refused_change_to_a_shaker_offer_leaves_the_first_untouched(self):
        self.shakers(50)
        full = self.quoted(lines(c=2))["fingerprint"]
        _, old = self.holding_the_last_shaker()
        response = self.place_as(self.buyer, lines(c=2), fingerprint=full)  # two shakers, only one to be had
        self.assertEqual(self.error(response), (409, "prices_changed"))
        old.refresh_from_db()
        self.assertEqual((old.payment_status, ShopOrder.objects.count(), self.left()[SHAKER]),
                         ("awaiting_xendit", 1, 0))
        self.assertEqual([c for c in fake_xendit.calls if c[1].endswith("/expire!")], [])

    # -- retries of an order without a shaker
    def test_the_exact_retry_of_a_bare_order(self):
        body, order = self.bare_order()
        again, _ = self.send(lines(c=1), fingerprint=order.quote_fingerprint)
        self.assertEqual(again, {**body, "replay": True})
        self.assertEqual((ShopOrder.objects.count(), self.left()[SHAKER]), (1, 5))

    def test_the_exact_retry_of_an_expired_bare_order_stays_bare(self):
        _, old = self.bare_order()
        self.webhook(old, "EXPIRED")
        _, new = self.send(lines(c=1), fingerprint=old.quote_fingerprint)
        self.assertNotEqual(new.pk, old.pk)
        self.assertEqual(self.rows(new), [(CC, C_NAME, 1, 224000)])
        self.assertEqual(self.left(), {BOX: 100, CAN: 98, SHAKER: 5})

    def test_an_expired_shaker_order_without_shakers_left(self):
        self.shakers(1)
        _, old = self.send(lines(a=1))
        self.webhook(old, "EXPIRED")
        self.shakers(0)
        response = self.place_as(self.buyer, lines(a=1), fingerprint=old.quote_fingerprint)
        self.assertEqual(self.error(response), (409, "prices_changed"))
        self.assertEqual(ShopOrder.objects.count(), 1)
        _, new = self.send(lines(a=1), fingerprint=self.quoted(lines(a=1))["fingerprint"])
        self.assertEqual(self.rows(new), [(A, A_NAME, 1, 177600)])
        self.assertEqual(self.left(), {BOX: 94, CAN: 100, SHAKER: 0})

    def test_a_half_closed_bare_order(self):
        body, old = self.bare_order()
        real = xendit_client.find_invoices
        lookups = []

        def second_fails(*args, **kwargs):
            lookups.append(True)
            if len(lookups) == 2:
                raise xendit_client.XenditError("unavailable")
            return real(*args, **kwargs)

        with mock.patch.object(xendit_client, "find_invoices", second_fails):
            answer, _ = self.send(lines(a=1))
        self.assertEqual(answer["earlier"], "open")
        self.assertIsNotNone(xendit.cache.get(xendit.close_note_key(old.pk)))
        again, new = self.send(lines(c=1), fingerprint=old.quote_fingerprint)
        self.assertNotEqual(again["invoice_url"], body["invoice_url"])
        self.assertEqual(self.rows(new), [(CC, C_NAME, 1, 224000)])
        self.assertEqual(self.left(), {BOX: 100, CAN: 98, SHAKER: 5})

    # -- the rest of the sales
    def test_only_january_makes_gifts_optional(self):
        self.assertEqual([c.key for c in campaigns.ALL if c.gifts_optional], ["january_2027"])

    def test_christmas_still_sells_out_with_its_gifts(self):
        cp = campaigns.XMAS_GIFT_2026
        for code in cp.stock_codes:
            ShopCampaignStock.objects.create(
                site=self.site, campaign=cp.key, component_code=code,
                units_left=0 if code.startswith("GIFT-") else 100)
        with at("2026-12-20T10:00:00+08:00"):
            state = self.call("state/", self.buyer, route="sale-xmas").json()
            response = self.call("quote/", self.buyer, route="sale-xmas", lines=[{"id": "XMAS-A", "qty": 1}])
        self.assertEqual([b["sold_out"] for b in state["bundles"]], [True] * 3)
        self.assertTrue(all(b["gifts"] for b in state["bundles"]))
        self.assertEqual(self.error(response), (409, "sold_out"))

    def test_an_order_before_the_end_with_the_bare_fingerprint_is_not_accepted_after_it(self):
        _, bare = self.offers(lines(a=1))
        with at(AFTER):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=bare["fingerprint"])
        self.assertEqual(self.error(response), (409, "sale_ended"))
