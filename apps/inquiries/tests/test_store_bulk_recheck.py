"""A template's re-check before each text (store_bulk.register_recheck): a Santé batch takes the
path it took before it existed."""
from unittest import mock

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.inquiries import store_bulk
from apps.inquiries.models import InquirySmsOptOut
from apps.inquiries.tests.test_store_bulk import NUMBERS, BulkCase


class SanteRecheckTests(BulkCase):
    def run_batch(self):
        """A whole batch with one STOP after the confirm: (texts, recipients, number of queries)."""
        point = transaction.savepoint()
        self.start()
        InquirySmsOptOut.objects.create(site=self.site, mobile=NUMBERS[1])
        with CaptureQueriesContext(connection) as queries:
            self.pump(len(NUMBERS))
        texts = list(self.records().values_list("recipient", flat=True))
        batch = self.site.store_bulk_batches.get()
        rows = list(batch.recipients.order_by("position").values_list("state", "reason"))
        transaction.savepoint_rollback(point)
        return texts, rows, len(queries)

    def test_a_sante_batch_has_the_same_texts_reasons_and_queries_as_without_any_rule(self):
        with mock.patch.dict(store_bulk._RECHECKS, clear=True):
            self.run_batch()  # the first run fills the caches
            before = self.run_batch()
        spy = mock.Mock(return_value="")
        with mock.patch.dict(store_bulk._RECHECKS, {"fraternity": spy}):
            after = self.run_batch()
        self.assertEqual(after, before)
        self.assertEqual(after[0], [NUMBERS[0], NUMBERS[2]])
        self.assertEqual(after[1], [("sent", ""), ("not_sent", "opted_out"), ("sent", "")])
        spy.assert_not_called()
