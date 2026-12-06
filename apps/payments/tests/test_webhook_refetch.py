"""The Xendit webhook re-reads a PAID or SETTLED invoice at Xendit with the site's own key and applies
only Xendit's own answer (task z8uq9mqbcu, runbook docs/runbooks/xendit-pack-checkout.md gap 2)."""
from unittest import mock

from apps.pack import constants as C
from apps.pack.tests.xendit_base import API_KEY, XenditPackCase, give_key, post_webhook
from apps.payments import fake_xendit, reconcile, xendit_client
from apps.payments.models import SiteXenditCredential, XenditEvent

PAID_AT = "2026-11-18T10:00:00.000Z"


def posted(order_doc, status="PAID", **changes):
    doc = dict(order_doc, status=status, **changes)
    if status in ("PAID", "SETTLED"):
        doc.setdefault("paid_at", PAID_AT)
        doc.setdefault("paid_amount", doc["amount"])
    return doc


class RefetchCase(XenditPackCase):
    def setUp(self):
        super().setUp()
        _, _, self.order = self.placed_xendit()
        self.invoice_id = self.order.xendit_invoice_id
        self.doc = dict(fake_xendit.get(self.invoice_id))

    def send(self, doc, cred=None, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return post_webhook(self.client, cred or self.cred, doc, **kw)

    def status_of(self):
        self.order.refresh_from_db()
        return self.order.payment_status

    def reads(self):
        return [c for c in fake_xendit.calls if c[0] == "GET" and c[1].startswith("/v2/invoices/")]


class ConfirmedTests(RefetchCase):
    def test_paid_confirmed_by_the_reread_is_verified_from_xendits_answer(self):
        fake_xendit.pay(self.invoice_id)
        response = self.send(posted(self.doc))
        self.assertEqual((response.status_code, response.json()), (200, {"received": True}))
        self.assertEqual(self.status_of(), C.VERIFIED)
        self.assertEqual(len(self.reads()), 1)
        event = XenditEvent.objects.get()
        self.assertEqual((event.outcome, event.source, event.order_ref), ("applied", "webhook", self.order.pk))

    def test_settled_is_reread_too(self):
        fake_xendit.pay(self.invoice_id)
        fake_xendit._invoices[self.invoice_id]["status"] = "SETTLED"
        self.send(posted(self.doc, "SETTLED"))
        self.assertEqual(self.status_of(), C.VERIFIED)
        self.assertEqual(len(self.reads()), 1)

    def test_the_posted_amount_differs_and_xendit_says_correct_applies_the_fetched_state(self):
        fake_xendit.pay(self.invoice_id)
        self.send(posted(self.doc, paid_amount=1))
        self.assertEqual(self.status_of(), C.VERIFIED)
        self.assertEqual(XenditEvent.objects.get().outcome, "applied")

    def test_the_posted_amount_is_right_but_xendit_says_wrong_is_a_mismatch_from_the_fetched_state(self):
        fake_xendit.pay(self.invoice_id, amount=1000)
        self.send(posted(self.doc))  # the body claims the full price
        self.assertEqual(self.status_of(), C.XENDIT_MISMATCH)
        self.assertEqual(XenditEvent.objects.get().outcome, "amount_mismatch")

    def test_the_paid_time_comes_from_xendits_answer_not_the_posted_body(self):
        fake_xendit.pay(self.invoice_id)
        fetched = fake_xendit.get(self.invoice_id)["paid_at"]
        self.send(posted(self.doc, paid_at="2020-01-01T00:00:00.000Z"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.paid_at, xendit_client.parse_paid_at(fetched))

    def test_a_redelivery_is_idempotent(self):
        fake_xendit.pay(self.invoice_id)
        self.send(posted(self.doc), webhook_id="evt-1")
        again = self.send(posted(self.doc), webhook_id="evt-1")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(XenditEvent.objects.count(), 1)
        self.assertEqual(self.status_of(), C.VERIFIED)
        self.assertEqual(self.order.events.filter(kind="xendit_paid").count(), 1)
        self.assertEqual(len(self.reads()), 1)  # the duplicate is answered before any Xendit call


class UnverifiedTests(RefetchCase):
    def assert_unverified(self, response):
        self.assertEqual((response.status_code, response.json()), (200, {"received": True}))
        self.assertEqual(self.status_of(), C.AWAITING_XENDIT)
        event = XenditEvent.objects.get()
        self.assertEqual((event.outcome, event.order_ref), ("unverified", None))

    def test_paid_but_xendit_does_not_know_the_invoice_is_not_applied(self):
        fake_xendit._invoices.pop(self.invoice_id)
        with self.assertLogs("apps.payments.webhooks", "WARNING") as logs:
            self.assert_unverified(self.send(posted(self.doc)))
        text = "".join(logs.output)
        self.assertIn(f"site={self.site.pk}", text)
        self.assertNotIn(self.order.xendit_external_id, text)
        self.assertNotIn(self.invoice_id, text)

    def test_a_test_mode_invoice_id_under_a_live_key_is_not_found_and_not_applied(self):
        give_key(self.site, api_key="xnd_production_livekeyfortests")
        self.assert_unverified(self.send(posted(self.doc, id="test-mode-inv-1")))

    def test_pending_at_xendit_is_not_applied_even_when_the_body_says_paid(self):
        self.assert_unverified(self.send(posted(self.doc)))

    def test_a_different_external_id_at_xendit_is_not_applied(self):
        fake_xendit.pay(self.invoice_id)
        fake_xendit._invoices[self.invoice_id]["external_id"] = "np-0-other"
        self.assert_unverified(self.send(posted(self.doc)))

    def test_no_key_is_not_applied_and_makes_no_xendit_call(self):
        fake_xendit.pay(self.invoice_id)
        SiteXenditCredential.objects.filter(site=self.site).update(api_key_ciphertext="")
        self.assert_unverified(self.send(posted(self.doc)))
        self.assertEqual(self.reads(), [])

    def test_a_rejected_key_401_is_not_applied(self):
        fake_xendit.pay(self.invoice_id)
        give_key(self.site, api_key="xnd_development_rejected")
        self.assert_unverified(self.send(posted(self.doc)))

    def test_a_body_with_no_invoice_id_is_not_applied(self):
        doc = posted(self.doc)
        doc.pop("id")
        self.assert_unverified(self.send(doc))
        self.assertEqual(self.reads(), [])

    def test_an_unverified_event_does_not_block_the_real_one_later(self):
        self.assert_unverified(self.send(posted(self.doc), webhook_id="evt-1"))
        self.send(posted(self.doc), webhook_id="evt-1")  # still unverified: a duplicate, no new row
        self.assertEqual(XenditEvent.objects.count(), 1)
        fake_xendit.pay(self.invoice_id)
        self.send(posted(self.doc), webhook_id="evt-1")  # Xendit now confirms: applied under the real id
        self.assertEqual(self.status_of(), C.VERIFIED)
        self.assertEqual(XenditEvent.objects.filter(outcome="applied").count(), 1)

    def test_an_unverified_event_does_not_stop_reconcile_applying_the_real_payment(self):
        self.send(posted(self.doc))  # no webhook-id: falls back to invoice:status
        fake_xendit.pay(self.invoice_id)
        with self.captureOnCommitCallbacks(execute=True):
            outcome = reconcile.verify_invoice(self.site, self.invoice_id, self.order.xendit_external_id)
        self.assertEqual(outcome, "applied")
        self.assertEqual(self.status_of(), C.VERIFIED)


class UnreachableTests(RefetchCase):
    def test_xendit_down_is_500_with_no_event_row_and_the_redelivery_applies_once(self):
        fake_xendit.pay(self.invoice_id)
        give_key(self.site, api_key="xnd_development_down")
        response = self.send(posted(self.doc), webhook_id="evt-1")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(XenditEvent.objects.count(), 0)
        self.assertEqual(self.status_of(), C.AWAITING_XENDIT)
        give_key(self.site, api_key=API_KEY)  # Xendit is back
        self.assertEqual(self.send(posted(self.doc), webhook_id="evt-1").status_code, 200)
        self.assertEqual(self.status_of(), C.VERIFIED)
        self.assertEqual(XenditEvent.objects.count(), 1)
        self.assertEqual(self.order.events.filter(kind="xendit_paid").count(), 1)

    def test_an_unexpected_error_in_the_read_is_500_too(self):
        with mock.patch.object(xendit_client, "get_invoice", side_effect=RuntimeError("boom")):
            self.assertEqual(self.send(posted(self.doc)).status_code, 500)
        self.assertEqual(XenditEvent.objects.count(), 0)

    def test_the_read_happens_before_the_event_is_recorded_and_the_order_locked(self):
        fake_xendit.pay(self.invoice_id)
        seen = []
        real = xendit_client.get_invoice

        def spy(*a, **kw):
            seen.append(XenditEvent.objects.count())
            return real(*a, **kw)
        with mock.patch.object(xendit_client, "get_invoice", spy):
            self.send(posted(self.doc))
        self.assertEqual(seen, [0])
        self.assertEqual(XenditEvent.objects.count(), 1)


class CrossSiteRefetchTests(RefetchCase):
    def setUp(self):
        super().setUp()
        self.other_cred = give_key(self.other_site, token="other-site-token")

    def test_the_other_sites_url_and_token_with_our_paid_invoice_changes_nothing(self):
        fake_xendit.pay(self.invoice_id)
        response = self.send(posted(self.doc), cred=self.other_cred, token="other-site-token")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status_of(), C.AWAITING_XENDIT)
        self.assertEqual(XenditEvent.objects.get().site_id, self.other_site.pk)

    def test_the_other_sites_token_on_our_url_is_401_and_nothing_is_read(self):
        fake_xendit.pay(self.invoice_id)
        response = self.send(posted(self.doc), token="other-site-token")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.reads(), [])
        self.assertEqual(self.status_of(), C.AWAITING_XENDIT)


class ExpiredUnchangedTests(RefetchCase):
    def test_expired_is_applied_from_the_body_with_no_reread(self):
        response = self.send(posted(self.doc, "EXPIRED"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status_of(), C.XENDIT_EXPIRED)
        self.assertEqual(self.reads(), [])
        self.assertEqual(XenditEvent.objects.get().outcome, "applied")

    def test_pending_is_recorded_with_no_reread(self):
        self.send(posted(self.doc, "PENDING"))
        self.assertEqual(self.reads(), [])
        self.assertEqual(XenditEvent.objects.get().outcome, "ignored")
