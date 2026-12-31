"""A second Place Order from the same page (same submit_key), January only (FIX-A-CONTRACT): an exact retry is the
first order again; a changed one closes the unpaid first order at Xendit and places one new order."""
import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from apps.pack.tests.xendit_base import FERNET_KEY
from apps.payments import fake_xendit, xendit_client
from apps.shop import campaigns, sale_order, sale_stock, xendit
from apps.shop.models import ShopOrder
from apps.shop.tests.base import MANILA_ADDRESS
from apps.shop.tests.test_sale_january import (
    AFTER, BOX, CAN, DURING, JAN, LAST_FIRST, SHAKER, SWITCH, A, JanuaryCase, at, lines,
)

FULL = {BOX: 100, CAN: 100, SHAKER: 50}
ONE_A = {BOX: 94, CAN: 100, SHAKER: 49}  # one bundle A held
ONE_C = {BOX: 100, CAN: 98, SHAKER: 49}  # one bundle C held
OTHER_ADDRESS = {**MANILA_ADDRESS, "line": "9 Other Street"}


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
)
class SaleJanuaryRetryTests(JanuaryCase):
    def send(self, cart, key="k1", **kw):
        response = self.place_as(self.buyer, cart, key=key, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def order(self, body):
        return ShopOrder.objects.get(public_id=body["order_id"])

    def first(self, cart=None, **kw):
        body = self.send(cart or lines(a=1), **kw)
        return body, self.order(body)

    def statuses(self):
        return [d["status"] for d in fake_xendit._invoices.values()]

    def expires(self):
        return [p for m, p in fake_xendit.calls if p.endswith("/expire!")]

    def assert_replaced(self, old, new, left):
        """The first order closed with its stock back once; the new one holds the page's key."""
        old.refresh_from_db()
        self.assertNotEqual(old.pk, new.pk)
        self.assertEqual((old.payment_status, new.payment_status), ("xendit_expired", "awaiting_xendit"))
        self.assertEqual(old.events.filter(kind="stock_released").count(), 1)
        self.assertNotEqual(old.idempotency_key, new.idempotency_key)
        self.assertEqual(self.left(), left)

    def assert_untouched(self, order, orders=1, left=ONE_A):
        before = (order.idempotency_key, order.state_version)
        order.refresh_from_db()
        self.assertEqual((order.idempotency_key, order.state_version, order.payment_status),
                         (*before, "awaiting_xendit"))
        self.assertEqual((ShopOrder.objects.count(), self.left(), self.expires()), (orders, left, []))

    def assert_earlier(self, body, order, word):
        self.assertEqual(body, {"order_id": order.public_id, "order_number": order.order_number, "replay": True,
                                "invoice_url": None, "earlier": word})
        self.assertEqual(ShopOrder.objects.count(), 1)

    # -- the exact retry
    def test_a_dropped_answer_then_exact_retries_give_one_order_and_one_invoice(self):
        first, order = self.first()
        for _ in range(3):
            again = self.send(lines(a=1))
            self.assertEqual(again, {**first, "replay": True})
        self.assertEqual((ShopOrder.objects.count(), self.statuses(), self.left()), (1, ["PENDING"], ONE_A))
        self.assertNotIn("earlier", first)

    def test_an_exact_retry_after_the_switch_and_the_end_with_the_old_fingerprint(self):
        with at(LAST_FIRST):
            first, order = self.first()
        for moment in (SWITCH, AFTER):
            with at(moment):
                again = self.send(lines(a=1), fingerprint=order.quote_fingerprint)
            self.assertEqual(again, {**first, "replay": True})
        self.assert_untouched(order)

    def test_a_fresh_quote_after_the_switch_closes_the_first_and_takes_the_new_price(self):
        with at(LAST_FIRST):
            _, old = self.first()
        with at(SWITCH):
            body, new = self.first()
        self.assertFalse(body["replay"])
        self.assertEqual((old.total_centavos, new.total_centavos), (177600, 133200))
        self.assert_replaced(old, new, {BOX: 94, CAN: 100, SHAKER: 50})

    # -- the changed request
    def test_a_changed_cart_closes_the_first_and_places_one_new_order(self):
        _, old = self.first()
        body, new = self.first(lines(c=1))
        self.assertEqual((body["replay"], new.total_centavos), (False, 224000))
        self.assertNotIn("earlier", body)
        self.assertEqual(body["invoice_url"], new.xendit_invoice_url)
        self.assertEqual(self.statuses(), ["EXPIRED", "PENDING"])
        self.assertEqual(len(self.expires()), 1)
        self.assertEqual(fake_xendit.get(new.xendit_invoice_id)["amount"], 2240)
        self.assert_replaced(old, new, ONE_C)
        self.assertEqual(self.send(lines(c=1))["order_id"], body["order_id"])
        self.assertEqual((ShopOrder.objects.count(), len(self.expires())), (2, 1))

    def test_a_changed_address_or_receiver_is_a_new_order(self):
        cart = lines(a=1)
        _, old = self.first()
        for fields in (
            {"address": json.dumps(OTHER_ADDRESS)}, {"receiver_name": "Another Person"},
            {"receiver_mobile": "09189998888"},
        ):
            body = self.send(cart, **fields)
            self.assertFalse(body["replay"], fields)
            new = self.order(body)
            self.assert_replaced(old, new, ONE_A)
            self.assertTrue(self.send(cart, **fields)["replay"])
            old = new
        self.assertEqual(ShopOrder.objects.count(), 4)

    def test_a_then_b_then_back_to_a(self):
        _, one = self.first()
        _, two = self.first(lines(c=1))
        body, three = self.first()
        self.assertFalse(body["replay"])
        self.assertEqual(ShopOrder.objects.count(), 3)
        self.assert_replaced(two, three, ONE_A)
        one.refresh_from_db()
        self.assertEqual(one.events.filter(kind="stock_released").count(), 1)
        self.assertEqual(self.statuses(), ["EXPIRED", "EXPIRED", "PENDING"])

    def test_the_last_units_held_by_the_first_order_count_as_available(self):
        self.set_stock({BOX: 9, CAN: 1})
        _, old = self.first(lines(a=1))  # 6 of 9 boxes
        _, new = self.first(lines(b=1))  # 3 boxes and the canister
        self.assert_replaced(old, new, {BOX: 6, CAN: 0, SHAKER: 49})
        _, last = self.first(lines(1, 0, 0))
        self.assert_replaced(new, last, {BOX: 3, CAN: 1, SHAKER: 49})

    def test_a_refused_change_leaves_the_first_order_untouched(self):
        _, order = self.first()
        with at(LAST_FIRST):
            stale = self.quote(lines(c=1)).json()["fingerprint"]
        with at(SWITCH):
            self.assertEqual(self.error(self.place_as(self.buyer, lines(c=1), fingerprint=stale)),
                             (409, "prices_changed"))
        for response, code in (
            (self.place_as(self.buyer, lines(c=1), fingerprint="x"), "prices_changed"),
            (self.place_as(self.buyer, lines(c=60), fingerprint="x"), "sold_out"),
            (self.place_as(self.buyer, lines(c=1), address="{}"), "invalid_address"),
            (self.place_as(None, lines(c=1), fingerprint="x"), "not_eligible"),
        ):
            self.assertEqual(response.json()["error"]["code"], code)
        with at(AFTER):
            self.assertEqual(self.error(self.place_as(self.buyer, lines(c=1), fingerprint="x")), (409, "sale_ended"))
        self.assert_untouched(order)

    def test_another_member_with_the_same_key_closes_nothing(self):
        _, order = self.first()
        other = self.member(email="other@example.test", mobile="09190000002", benefits=True)
        body = self.place_as(other, lines(c=1)).json()
        self.assert_earlier(body, order, "open")
        self.assert_untouched(order)

    def test_the_first_fails_to_be_replaced_when_stock_goes_away_but_stays_closed(self):
        _, old = self.first()
        real = xendit.close_invoices

        def close_then_lose_stock(order):
            outcome = real(order)
            self.set_stock({CAN: 0})
            return outcome

        with mock.patch.object(xendit, "close_invoices", close_then_lose_stock):
            self.assertEqual(self.error(self.place_as(self.buyer, lines(c=1))), (409, "sold_out"))
        old.refresh_from_db()
        self.assertEqual((old.payment_status, ShopOrder.objects.count()), ("xendit_expired", 1))
        self.assertEqual(self.left(), {BOX: 100, CAN: 0, SHAKER: 50})

    # -- paid, unreachable, busy
    def test_first_paid_here(self):
        _, order = self.first()
        self.webhook(order, "PAID")
        calls = len(fake_xendit.calls)
        self.assert_earlier(self.send(lines(c=1)), order, "paid")
        self.assertEqual((len(fake_xendit.calls), self.left()), (calls, ONE_A))
        exact = self.send(lines(a=1))
        self.assertEqual((exact["replay"], "earlier" in exact), (True, False))

    def test_first_paid_at_xendit_but_not_known_here(self):
        _, order = self.first()
        fake_xendit.pay(order.xendit_invoice_id)
        self.assert_earlier(self.send(lines(c=1)), order, "paid")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, self.left(), self.expires()), ("verified", ONE_A, []))

    def test_a_payment_landing_between_the_lookup_and_the_expire(self):
        _, order = self.first()
        real = xendit_client.expire_invoice

        def pay_first(key, invoice_id):
            fake_xendit.pay(invoice_id)
            return real(key, invoice_id)

        with mock.patch.object(xendit_client, "expire_invoice", pay_first):
            self.assert_earlier(self.send(lines(c=1)), order, "paid")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, self.left()), ("verified", ONE_A))

    def test_xendit_unreachable_on_lookup_or_expire_or_unclear(self):
        _, order = self.first()
        down = xendit_client.XenditError("unavailable")
        for patch in (
            mock.patch.object(xendit_client, "find_invoices", side_effect=down),
            mock.patch.object(xendit_client, "expire_invoice", side_effect=down),
            mock.patch.object(xendit_client, "expire_invoice", return_value={"status": "EXPIRED"}),  # not so
            mock.patch.object(xendit_client, "find_invoices", return_value=[]),  # our stored invoice is missing
        ):
            with patch:
                self.assert_earlier(self.send(lines(c=1)), order, "open")
            self.assert_untouched(order)
            self.assertEqual(self.statuses(), ["PENDING"])
        self.assertFalse(self.send(lines(c=1))["replay"])  # the claim was given back

    def test_a_busy_claim(self):
        _, order = self.first()
        cache.add(xendit.claim_key(order.pk), 1, 60)
        calls = len(fake_xendit.calls)
        self.assert_earlier(self.send(lines(c=1)), order, "open")
        self.assertEqual(len(fake_xendit.calls), calls)
        self.assert_untouched(order)

    def test_no_invoice_can_be_made_for_the_first_while_it_is_closed(self):
        with mock.patch.object(xendit_client, "create_invoice", side_effect=xendit_client.XenditError("unavailable")):
            _, order = self.first()
        real = xendit_client.find_invoices
        tried = []

        def try_an_invoice(*args, **kwargs):
            if not tried:
                tried.append(True)
                with mock.patch.object(xendit, "WAIT_SECONDS", 0):
                    self.assertEqual(self.error(self.call(f"orders/{order.public_id}/pay/", self.buyer)),
                                     (409, "invoice_busy"))
            return real(*args, **kwargs)

        with mock.patch.object(xendit_client, "find_invoices", try_an_invoice):
            _, new = self.first(lines(c=1))
        self.assertEqual((tried, self.statuses()), ([True], ["PENDING"]))
        self.assert_replaced(order, new, ONE_C)

    def test_an_invoice_step_that_starts_after_the_close_makes_nothing(self):
        with mock.patch.object(xendit_client, "create_invoice", side_effect=xendit_client.XenditError("unavailable")):
            _, order = self.first()
        real_add = cache.add

        def closed_meanwhile(key, *args, **kwargs):
            ShopOrder.objects.filter(pk=order.pk).update(payment_status="xendit_expired")
            return real_add(key, *args, **kwargs)

        with mock.patch.object(cache, "add", closed_meanwhile):
            xendit.ensure_invoice(order.pk)
        self.assertEqual(self.statuses(), [])

    # -- expired, no invoice
    def test_first_already_expired(self):
        _, old = self.first()
        self.webhook(old, "EXPIRED")
        calls = len([c for c in fake_xendit.calls if c[0] == "GET"])
        _, new = self.first(lines(c=1))
        self.assertEqual(len([c for c in fake_xendit.calls if c[0] == "GET"]), calls + 1)  # the new invoice's lookup
        self.assert_replaced(old, new, ONE_C)

    def test_no_invoice_made_yet(self):
        with mock.patch.object(xendit_client, "create_invoice", side_effect=xendit_client.XenditError("unavailable")):
            first, old = self.first()
            self.assertEqual(self.send(lines(a=1)), {**first, "replay": True})
        self.assertIsNone(first["invoice_url"])
        _, new = self.first(lines(c=1))
        self.assertEqual(self.statuses(), ["PENDING"])
        self.assert_replaced(old, new, ONE_C)

    def test_an_invoice_made_although_our_create_call_timed_out_is_expired(self):
        real = xendit_client.create_invoice

        def made_then_lost(*args, **kwargs):
            real(*args, **kwargs)
            raise xendit_client.XenditError("unavailable")

        with mock.patch.object(xendit_client, "create_invoice", made_then_lost):
            _, old = self.first()
        self.assertEqual(old.xendit_invoice_id, "")
        _, new = self.first(lines(c=1))
        self.assertEqual(self.statuses(), ["EXPIRED", "PENDING"])
        self.assert_replaced(old, new, ONE_C)

    def test_a_late_payment_on_the_closed_order(self):
        _, old = self.first()
        _, new = self.first(lines(c=1))
        self.webhook(old, "PAID")
        self.assertEqual(old.payment_status, "verified")
        self.assertEqual(old.events.filter(kind="stock_reclaimed").count(), 1)
        self.assertEqual(self.left(), {BOX: 94, CAN: 98, SHAKER: 48})

    def test_the_expired_callback_arriving_during_the_close_returns_stock_once(self):
        _, old = self.first()
        real = xendit.close_invoices

        def close_then_callback(order):
            outcome = real(order)
            self.webhook(old, "EXPIRED")
            return outcome

        with mock.patch.object(xendit, "close_invoices", close_then_callback):
            _, new = self.first(lines(c=1))
        self.assert_replaced(old, new, ONE_C)

    # -- the other campaigns
    def test_only_january_replaces(self):
        self.assertEqual([c.key for c in campaigns.ALL if c.replaces_changed_retry], ["january_2027"])

    def test_year_end_still_answers_the_first_order(self):
        cp = campaigns.YEAR_END_2026
        for code in cp.stock_codes:
            cp_stock = dict(site=self.site, campaign=cp.key, component_code=code, units_left=100)
            from apps.shop.models import ShopCampaignStock
            ShopCampaignStock.objects.create(**cp_stock)
        token = self.token(self.buyer)
        with at("2026-12-28T10:00:00+08:00"):
            def send(cart, **fields):
                quote = self.post("sale-year-end/quote/", token=token, lines=cart).json()["fingerprint"]
                body = {**self.place_body(token, cart, quote, "ye"), **fields}
                return self.client.post("/storefront/v1/sale-year-end/orders/place/", body, secure=True, **self.headers())

            first = send([{"id": "YE-C", "qty": 1}]).json()
            calls = len(fake_xendit.calls)
            again = send([{"id": "YE-A6", "qty": 1}], receiver_name="Someone Else")
        self.assertEqual(again.content, json.dumps({**first, "replay": True}).encode())
        self.assertEqual((ShopOrder.objects.count(), len(fake_xendit.calls)), (1, calls))
