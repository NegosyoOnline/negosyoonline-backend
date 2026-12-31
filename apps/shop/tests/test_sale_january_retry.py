"""A second Place Order from the same page (same submit_key), January only (FIX-A-CONTRACT): an exact retry is the
first order again; a changed one closes the unpaid first order at Xendit and places one new order."""
import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.common.errors import ApiError
from apps.pack.tests.xendit_base import FERNET_KEY
from apps.payments import fake_xendit, services as payments, xendit_client
from apps.payments.models import SiteXenditCredential
from apps.shop import campaigns, placement, sale_order, sale_stock, xendit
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
        self.assert_earlier(self.send(lines(a=1)), order, "paid")  # the exact retry too
        self.assertEqual((len(fake_xendit.calls), self.left()), (calls, ONE_A))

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

    # -- the key is the member's own
    def other_member(self):
        return self.member(email="other@example.test", mobile="09190000002", benefits=True)

    def test_the_same_key_from_another_member_places_their_own_order(self):
        first, order = self.first()
        for n, cart in enumerate((lines(a=1), lines(c=1)), start=1):
            member = self.other_member() if n == 1 else self.member(
                email="third@example.test", mobile="09190000003", benefits=True)
            body = self.place_as(member, cart).json()
            new = self.order(body)
            self.assertEqual((body["replay"], "earlier" in body, new.member_id), (False, False, member.pk))
            self.assertNotIn(order.public_id, json.dumps(body))
            self.assertNotEqual(body["invoice_url"], first["invoice_url"])
            self.assertEqual(self.place_as(member, cart).json()["order_id"], body["order_id"])
        self.assertEqual((ShopOrder.objects.count(), self.expires()), (3, []))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "awaiting_xendit")
        self.assertEqual(self.send(lines(a=1)), {**first, "replay": True})

    def test_no_signed_in_member_is_refused_also_for_the_exact_retry(self):
        _, order = self.first()
        for _ in range(2):
            response = self.place_as(None, lines(a=1), fingerprint=order.quote_fingerprint)
            self.assertEqual(self.error(response), (409, "not_eligible"))
            self.assertNotIn(order.public_id, response.content.decode())
            self.webhook(order, "PAID")
        with at(AFTER):
            response = self.place_as(None, lines(a=1), fingerprint=order.quote_fingerprint)
        self.assertEqual(self.error(response), (409, "sale_ended"))
        self.assertEqual(ShopOrder.objects.count(), 1)

    def test_a_member_whose_benefits_ended_still_gets_the_exact_retry(self):
        first, order = self.first()
        with mock.patch("apps.pack.interfaces.benefits_active", return_value=False):
            self.assertEqual(self.send(lines(a=1), fingerprint=order.quote_fingerprint), {**first, "replay": True})

    def test_the_other_campaigns_derive_the_key_and_replay_as_before(self):
        sentinel = ShopOrder()
        for cp in campaigns.ALL:
            if cp is JAN:
                continue
            with mock.patch.object(placement, "_replay", return_value=sentinel) as seen:
                placed = sale_order.place(
                    cp, self.site, lines=[], token="", address={}, receiver={}, fingerprint="", submit_key="k1")
            self.assertEqual((placed.order, placed.replay, placed.earlier), (sentinel, True, ""), cp.key)
            seen.assert_called_once_with(self.site, placement.idempotency_key("k1"))

    def test_a_missing_submit_key_is_still_refused(self):
        response = self.place_as(self.buyer, lines(a=1), key=" ")
        self.assertEqual(self.error(response), (409, "no_submit_key"))

    # -- the exact retry of an order that can no longer be paid
    def expired_first(self, cart=None):
        first, order = self.first(cart)
        self.webhook(order, "EXPIRED")
        return first, order

    def test_the_exact_retry_of_an_expired_order_places_one_new_order(self):
        _, old = self.expired_first()
        key = old.idempotency_key
        body = self.send(lines(a=1))
        new = self.order(body)
        self.assertEqual((body["replay"], "earlier" in body, new.idempotency_key), (False, False, key))
        self.assertEqual(body["invoice_url"], new.xendit_invoice_url)
        self.assert_replaced(old, new, ONE_A)
        self.assertEqual(self.send(lines(a=1)), {**body, "replay": True})
        self.assertEqual((ShopOrder.objects.count(), self.left()), (2, ONE_A))

    def assert_expired_and_unchanged(self, order, response, code, left=FULL):
        before = (order.idempotency_key, order.state_version, order.payment_status)
        self.assertEqual(self.error(response), (409, code))
        order.refresh_from_db()
        self.assertEqual((order.idempotency_key, order.state_version, order.payment_status), before)
        self.assertEqual((ShopOrder.objects.count(), self.left()), (1, left))

    def test_a_refused_exact_retry_of_an_expired_order_changes_nothing(self):
        _, order = self.expired_first()
        order.refresh_from_db()
        fingerprint = order.quote_fingerprint
        with at(AFTER):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=fingerprint)
        self.assert_expired_and_unchanged(order, response, "sale_ended")
        with at(SWITCH):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=fingerprint)
        self.assert_expired_and_unchanged(order, response, "prices_changed")
        with mock.patch("apps.pack.interfaces.benefits_active", return_value=False):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=fingerprint)
        self.assert_expired_and_unchanged(order, response, "not_eligible")
        self.set_stock({BOX: 5})
        response = self.place_as(self.buyer, lines(a=1), fingerprint=fingerprint)
        self.assert_expired_and_unchanged(order, response, "sold_out", {**FULL, BOX: 5})

    def test_a_refusal_under_the_locks_leaves_the_expired_order_and_its_key(self):
        _, order = self.expired_first()
        order.refresh_from_db()
        with mock.patch.object(sale_order, "_create", side_effect=ApiError("sold_out", "x", status=409)):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=order.quote_fingerprint)
        self.assert_expired_and_unchanged(order, response, "sold_out")

    def test_a_twin_taking_the_last_stock_first_still_answers_its_order(self):
        self.set_stock({BOX: 6})
        _, old = self.expired_first()
        real = sale_stock.units_left
        twin = []

        def twin_first(*args, **kwargs):
            if not twin:
                twin.append(None)
                twin[0] = self.send(lines(a=1), fingerprint=old.quote_fingerprint)
            return real(*args, **kwargs)

        with mock.patch.object(sale_stock, "units_left", twin_first):
            body = self.send(lines(a=1), fingerprint=old.quote_fingerprint)
        self.assertEqual(body, {**twin[0], "replay": True})
        self.assertEqual((ShopOrder.objects.count(), self.left()[BOX]), (2, 0))

    def test_an_exact_retry_of_an_unpaid_order_makes_no_xendit_call(self):
        first, order = self.first()
        calls = len(fake_xendit.calls)
        self.assertEqual(self.send(lines(a=1)), {**first, "replay": True})
        self.assertEqual(len(fake_xendit.calls), calls)
        self.assert_untouched(order)

    def test_the_exact_retry_of_a_paid_order_with_another_amount_says_paid(self):
        _, order = self.first()
        ShopOrder.objects.filter(pk=order.pk).update(payment_status="xendit_mismatch")
        self.assert_earlier(self.send(lines(a=1)), order, "paid")

    def test_a_paid_buyer_orders_again_with_a_new_submit_key(self):
        _, order = self.first()
        self.webhook(order, "PAID")
        body = self.send(lines(a=1), key="k2")
        self.assertEqual((body["replay"], "earlier" in body, ShopOrder.objects.count()), (False, False, 2))

    # -- half closed: a close was started and never confirmed
    def half_close(self, *, expire=None):
        """A changed cart whose second lookup fails (and, with `expire`, its expire call too)."""
        first, order = self.first()
        real = xendit_client.find_invoices
        lookups = []

        def second_fails(*args, **kwargs):
            lookups.append(True)
            if len(lookups) == 2:
                raise xendit_client.XenditError("unavailable")
            return real(*args, **kwargs)

        patches = [mock.patch.object(xendit_client, "find_invoices", second_fails)]
        if expire:
            patches.append(mock.patch.object(xendit_client, "expire_invoice", side_effect=expire))
        for patch in patches:
            patch.start()
        try:
            self.assert_earlier(self.send(lines(c=1)), order, "open")
        finally:
            for patch in patches:
                patch.stop()
        return first, order

    def test_half_closed_then_the_original_cart_never_gets_the_dead_link(self):
        first, old = self.half_close()
        self.assertEqual((self.statuses(), self.left()), (["EXPIRED"], ONE_A))
        with mock.patch.object(xendit_client, "find_invoices", side_effect=xendit_client.XenditError("unavailable")):
            self.assert_earlier(self.send(lines(a=1)), old, "open")
        body = self.send(lines(a=1))
        new = self.order(body)
        self.assertEqual((body["replay"], "earlier" in body), (False, False))
        self.assertNotEqual(body["invoice_url"], first["invoice_url"])
        self.assertEqual(body["invoice_url"], new.xendit_invoice_url)
        self.assert_replaced(old, new, ONE_A)
        self.assertEqual((ShopOrder.objects.count(), self.statuses()), (2, ["EXPIRED", "PENDING"]))

    def test_half_closed_but_still_payable_is_the_same_order_with_its_link(self):
        first, order = self.half_close(expire=xendit_client.XenditError("unavailable"))
        self.assertEqual(self.send(lines(a=1)), {**first, "replay": True})
        calls = len(fake_xendit.calls)
        self.assertEqual(self.send(lines(a=1)), {**first, "replay": True})  # the note is gone
        self.assertEqual((len(fake_xendit.calls), self.statuses(), self.left()), (calls, ["PENDING"], ONE_A))

    def test_half_closed_and_paid_meanwhile_says_paid(self):
        _, order = self.half_close(expire=xendit_client.XenditError("unavailable"))
        fake_xendit.pay(order.xendit_invoice_id)
        self.assert_earlier(self.send(lines(a=1)), order, "paid")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, self.left()), ("verified", ONE_A))

    def test_half_closed_with_the_claim_busy_is_open(self):
        _, order = self.half_close()
        cache.add(xendit.claim_key(order.pk), 1, 60)
        calls = len(fake_xendit.calls)
        self.assert_earlier(self.send(lines(a=1)), order, "open")
        self.assertEqual(len(fake_xendit.calls), calls)

    def test_half_closed_after_the_sale_ended_closes_it_and_refuses(self):
        _, order = self.half_close()
        with at(AFTER):
            response = self.place_as(self.buyer, lines(a=1), fingerprint=order.quote_fingerprint)
        self.assertEqual(self.error(response), (409, "sale_ended"))
        order.refresh_from_db()
        self.assertEqual((order.payment_status, ShopOrder.objects.count(), self.left()), ("xendit_expired", 1, FULL))
        self.assertEqual(order.events.filter(kind="stock_released").count(), 1)

    # -- a refused close
    def watched_owner(self):
        """The mail the site's owner would get when the key is marked as failed."""
        account = self.site.account
        account.email_verified_at = timezone.now()
        account.save(update_fields=["email_verified_at"])
        patch = mock.patch("apps.notifications.services.send_email")
        send = patch.start()
        self.addCleanup(patch.stop)
        return send

    def key_failed_at(self):
        return SiteXenditCredential.objects.get(site=self.site).key_failed_at

    def test_a_refused_expire_call_does_not_mark_the_key(self):
        send = self.watched_owner()
        first, order = self.first()
        for status in (403, 401):
            refused = xendit_client.XenditError("unauthorized", status=status)
            with mock.patch.object(xendit_client, "expire_invoice", side_effect=refused) as expire:
                self.assert_earlier(self.send(lines(c=1)), order, "open")
            expire.assert_called_once()
            self.assertIsNone(self.key_failed_at(), status)
            self.assertTrue(payments.xendit_working(self.site), status)  # other checkouts still offer Xendit
            self.assert_untouched(order)
        send.assert_not_called()
        self.assertEqual((self.statuses(), self.send(lines(a=1))), (["PENDING"], {**first, "replay": True}))

    def test_a_lookup_answering_unauthorized_still_marks_the_key(self):
        send = self.watched_owner()
        _, order = self.first()
        refused = xendit_client.XenditError("unauthorized", status=401)
        with mock.patch.object(xendit_client, "find_invoices", side_effect=refused):
            self.assert_earlier(self.send(lines(c=1)), order, "open")
        self.assertIsNotNone(self.key_failed_at())
        self.assertFalse(payments.xendit_working(self.site))
        send.assert_called_once()
        self.assert_untouched(order)

    def test_the_lookup_after_a_refused_expire_call_decides(self):
        _, order = self.first()
        refused = xendit_client.XenditError("unauthorized", status=403)
        with mock.patch.object(xendit_client, "find_invoices",
                               side_effect=[[fake_xendit.get(order.xendit_invoice_id)], refused]), \
                mock.patch.object(xendit_client, "expire_invoice", side_effect=refused):
            self.assert_earlier(self.send(lines(c=1)), order, "open")
        self.assertIsNotNone(self.key_failed_at())
        self.assert_untouched(order)

    def test_the_lookup_of_a_half_closed_order_answering_unauthorized_marks_the_key(self):
        _, order = self.half_close()
        refused = xendit_client.XenditError("unauthorized", status=401)
        with mock.patch.object(xendit_client, "find_invoices", side_effect=refused):
            self.assert_earlier(self.send(lines(a=1)), order, "open")
        self.assertIsNotNone(self.key_failed_at())

    def test_an_unauthorized_invoice_create_still_marks_the_key(self):
        refused = xendit_client.XenditError("unauthorized", status=401)
        with mock.patch.object(xendit_client, "create_invoice", side_effect=refused):
            self.first()
        self.assertIsNotNone(self.key_failed_at())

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
