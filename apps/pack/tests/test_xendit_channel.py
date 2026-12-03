"""XENDIT-CHANNEL-SHOWN (Coach Ed, 2026-12-03): a paid Xendit order keeps what Xendit reported (payment_method,
payment_channel) and the Subscriber's order row shows it as `payment_channel_label`."""
from unittest import mock

from django.core.cache import cache

from apps.pack import constants as C, xendit
from apps.pack.api_owner import row
from apps.pack.models import PackOrder
from apps.pack.tests.xendit_base import XenditPackCase
from apps.payments import xendit_client


class ChannelTests(XenditPackCase):
    def paid_doc(self, order, **extra):
        doc = dict(self.invoice_of(order))
        doc.update(extra)
        return doc

    def label(self, order):
        order.refresh_from_db()
        return row(order)["payment_channel_label"]

    def test_webhook_card_payment_is_stored_and_labelled(self):
        _, _, order = self.placed_xendit()
        self.assertEqual(self.webhook(self.paid_doc(order, payment_method=" credit_card ", payment_channel="visa")).status_code, 200)
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.xendit_paid_method, order.xendit_paid_channel), (C.VERIFIED, "CREDIT_CARD", "VISA"))
        self.assertEqual(self.label(order), "Credit / Debit Card")

    def test_webhook_ewallet_gcash(self):
        _, _, order = self.placed_xendit()
        self.webhook(self.paid_doc(order, payment_method="EWALLET", payment_channel="GCASH"))
        self.assertEqual(self.label(order), "E-Wallet · GCash")

    def test_ewallet_names(self):
        order = PackOrder(payment_method=C.XENDIT, payment_status=C.VERIFIED, xendit_paid_method="EWALLET")
        for channel, text in (("PAYMAYA", "Maya"), ("MAYA", "Maya"), ("GRABPAY", "GrabPay"), ("SHOPEEPAY", "ShopeePay"),
                              ("COINS_PH", "Coins Ph"), ("", "")):
            order.xendit_paid_channel = channel
            self.assertEqual(C.payment_channel_label(order), f"E-Wallet · {text}" if text else "E-Wallet", channel)
        order.xendit_paid_method = "QR_CODE"
        self.assertEqual(C.payment_channel_label(order), "Qr Code")

    def test_a_paid_order_with_nothing_stored_and_a_junk_value(self):
        _, _, order = self.placed_xendit()
        self.webhook(self.paid_doc(order, payment_method=5, payment_channel=None))
        order.refresh_from_db()
        self.assertEqual((order.xendit_paid_method, order.xendit_paid_channel), ("", ""))
        self.assertEqual(self.label(order), "Card / E-wallet (not recorded)")

    def test_a_value_is_capped_at_32_characters(self):
        _, _, order = self.placed_xendit()
        self.webhook(self.paid_doc(order, payment_method="x" * 80, payment_channel="y"))
        order.refresh_from_db()
        self.assertEqual(order.xendit_paid_method, "X" * 32)

    def test_a_direct_order_has_no_label(self):
        order = PackOrder(payment_method=C.PAYMENT_METHOD, payment_status=C.VERIFIED)
        self.assertEqual(row(order)["payment_channel_label"], "")

    def test_the_server_side_read_stores_the_values(self):
        _, _, order = self.placed_xendit()
        doc = self.paid_doc(order, status="PAID", paid_at="2026-11-18T10:00:00.000Z", payment_method="EWALLET",
                            payment_channel="GCASH")
        doc.setdefault("paid_amount", doc["amount"])
        cache.clear()
        with mock.patch.object(xendit_client, "get_invoice", return_value=doc):
            xendit.read_once(order)
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.xendit_paid_method, order.xendit_paid_channel), (C.VERIFIED, "EWALLET", "GCASH"))

    def test_a_later_event_fills_only_empty_values_and_never_overwrites(self):
        _, _, order = self.placed_xendit()
        self.webhook(self.paid_doc(order))  # paid with nothing reported
        order.refresh_from_db()
        self.assertEqual(order.xendit_paid_method, "")
        self.webhook(self.paid_doc(order, payment_method="EWALLET", payment_channel="PAYMAYA"), status="SETTLED")
        order.refresh_from_db()
        self.assertEqual((order.xendit_paid_method, order.xendit_paid_channel), ("EWALLET", "PAYMAYA"))
        self.webhook(self.paid_doc(order, payment_method="CREDIT_CARD", payment_channel="VISA"), status="SETTLED", webhook_id="again")
        order.refresh_from_db()
        self.assertEqual((order.xendit_paid_method, order.xendit_paid_channel), ("EWALLET", "PAYMAYA"))
