"""Xendit answers KEY_NOT_LIVE at the invoice step of a shop order (z8uq9mymue)."""
from django.core import mail
from django.test import override_settings

from apps.common.errors import ApiError
from apps.pack.tests.xendit_base import FERNET_KEY, give_key
from apps.payments import fake_xendit
from apps.payments.models import SiteXenditCredential
from apps.payments.tests.xendit_http import xendit_answers
from apps.shop import xendit
from apps.shop.models import ShopOrder
from apps.shop.tests import test_affiliate_shop as affiliate_shop
from apps.shop.tests.base import ShopTestCase

SUBJECT = "Your Xendit key no longer works"


@override_settings(XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY)
class KeyNotLiveTests(ShopTestCase):
    affiliate_member = affiliate_shop.AffiliateShopTests.affiliate_member
    place_as = affiliate_shop.AffiliateShopTests.place_as

    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        give_key(self.site)

    def waiting_order(self):
        """An order awaiting Xendit with no invoice, then a key that is saved again."""
        give_key(self.site, api_key="xnd_development_down")
        response = self.place_as(self.affiliate_member())
        give_key(self.site)
        mail.outbox.clear()
        order = ShopOrder.objects.get()
        self.assertEqual((order.payment_status, order.xendit_invoice_url), ("awaiting_xendit", ""), response.content)
        return order

    def refused(self, order, error_code):
        with xendit_answers(400, error_code), self.assertLogs("apps.payments.xendit_client", "WARNING"):
            with self.captureOnCommitCallbacks(execute=True), self.assertRaises(ApiError) as caught:
                xendit.ensure_invoice(order.pk)
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "xendit_unavailable"))

    def key_failed_at(self):
        return SiteXenditCredential.objects.get(site=self.site).key_failed_at

    def emails(self):
        return [m for m in mail.outbox if m.subject == SUBJECT]

    def test_key_not_live_marks_the_key_failed_and_emails_the_owner_once(self):
        order = self.waiting_order()
        self.refused(order, "KEY_NOT_LIVE")
        failed_at = self.key_failed_at()
        self.assertIsNotNone(failed_at)
        self.refused(order, "KEY_NOT_LIVE")
        self.assertEqual(self.key_failed_at(), failed_at)
        self.assertEqual(len(self.emails()), 1)

    def test_another_400_does_not_mark_the_key_failed(self):
        self.refused(self.waiting_order(), "API_VALIDATION_ERROR")
        self.assertIsNone(self.key_failed_at())
        self.assertEqual(self.emails(), [])
