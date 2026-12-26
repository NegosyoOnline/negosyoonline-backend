"""Xendit answers KEY_NOT_LIVE at the invoice step of a Membership Pack order (z8uq9mymue)."""
from django.core import mail

from apps.common.errors import ApiError
from apps.pack import xendit
from apps.pack.tests.xendit_base import XenditPackCase, give_key
from apps.payments.models import SiteXenditCredential
from apps.payments.tests.xendit_http import xendit_answers

SUBJECT = "Your Xendit key no longer works"


class KeyNotLiveTests(XenditPackCase):
    def waiting_order(self):
        """An order awaiting Xendit with no invoice, then a key that is saved again."""
        give_key(self.site, api_key="xnd_development_down")
        _, _, order = self.placed_xendit()
        self.cred = give_key(self.site)
        mail.outbox.clear()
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
        self.assertFalse(self.get_pack()["methods"]["xendit"])

    def test_another_400_does_not_mark_the_key_failed(self):
        self.refused(self.waiting_order(), "API_VALIDATION_ERROR")
        self.assertIsNone(self.key_failed_at())
        self.assertEqual(self.emails(), [])
