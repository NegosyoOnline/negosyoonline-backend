"""Database rules: append-only evidence, no delete, the fixed amount, one live order."""
from django.db import IntegrityError, connection, transaction

from apps.pack import constants as C
from apps.pack.models import (
    ImmutableRecordError, PackAgreementAcceptance, PackEnrollmentAuthorization, PackOrder,
    PackOrderEvent, PackProofSubmission,
)
from apps.pack.tests.base import PackTestCase


class ModelRuleTests(PackTestCase):
    def setUp(self):
        super().setUp()
        self.placed()
        self.order = PackOrder.objects.get()

    def test_orders_are_never_deleted(self):
        with self.assertRaises(ImmutableRecordError):
            self.order.delete()

    def test_evidence_rows_refuse_save_delete_and_queryset_writes(self):
        for model in (PackProofSubmission, PackOrderEvent, PackAgreementAcceptance, PackEnrollmentAuthorization):
            row = model.objects.get()
            with self.assertRaises(ImmutableRecordError, msg=model.__name__):
                row.save()
            with self.assertRaises(ImmutableRecordError, msg=model.__name__):
                row.delete()
            with self.assertRaises(ImmutableRecordError, msg=model.__name__):
                model.objects.all().update(site=self.site)
            with self.assertRaises(ImmutableRecordError, msg=model.__name__):
                model.objects.all().delete()

    def test_the_price_is_fixed_by_the_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.filter(pk=self.order.pk).update(price_centavos=100)

    def test_insert_omitting_the_returned_columns_succeeds(self):
        """Pack 0015 columns have a DB default or are nullable, so code from before the migration can still insert."""
        from apps.members.models import Member
        other = Member.objects.create(
            site=self.site, full_name="Old Code Buyer", mobile="+639171299999", email="old@buyer.test",
            mobile_state="verified", email_state="verified")
        table = PackOrder._meta.db_table
        with connection.cursor() as cursor:
            cols = [c.name for c in connection.introspection.get_table_description(cursor, table)]
            old = [c for c in cols if c not in ("id", "returned_at", "returned_actor_ref", "returned_actor_label")]
            q = connection.ops.quote_name
            select = ", ".join(
                {"public_id": "'old-code-public-id'", "order_number": "'SMP99999'", "idempotency_key": "'old-code-insert'", "member_id": str(other.pk)}.get(c, q(c))
                for c in old)
            cursor.execute(
                f"INSERT INTO {q(table)} ({', '.join(q(c) for c in old)}) SELECT {select} FROM {q(table)} WHERE id = %s",
                [self.order.pk])
        row = PackOrder.objects.get(order_number="SMP99999")
        self.assertEqual(row.returned_actor_label, "")
        self.assertIsNone(row.returned_actor_ref)
        self.assertIsNone(row.returned_at)

    def test_one_live_order_per_member(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.create(
                site=self.site, member=self.order.member, order_number="SMP00002",
                price_centavos=C.PRICE_CENTAVOS, buyer_name="x", payment_status=C.PENDING_REVIEW,
                idempotency_key="other",
            )

    def test_order_number_and_idempotency_key_are_unique_per_site(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.create(
                site=self.site, member=self.order.member, order_number=self.order.order_number,
                price_centavos=C.PRICE_CENTAVOS, buyer_name="x", payment_status=C.REJECTED,
                idempotency_key="other",
            )

    def test_proof_amount_is_range_checked(self):
        sub = PackProofSubmission.objects.get()
        sub.pk = None
        sub._state.adding = True
        sub.public_id, sub.seq, sub.amount_sent_centavos = "pps_x", 2, 0
        with self.assertRaises(IntegrityError), transaction.atomic():
            sub.save()

    def test_an_acceptance_needs_the_orders_site_and_the_versions_checksum(self):
        acceptance = PackAgreementAcceptance.objects.get()
        with self.assertRaises(ImmutableRecordError):
            PackAgreementAcceptance(
                site=self.other_site, order=self.order, agreement=acceptance.agreement,
                version=acceptance.version, sha256=acceptance.sha256, accepted_at=acceptance.accepted_at,
            ).save()
        with self.assertRaises(ImmutableRecordError):
            PackAgreementAcceptance(
                site=self.site, order=self.order, agreement=acceptance.agreement,
                version=acceptance.version, sha256="0" * 64, accepted_at=acceptance.accepted_at,
            ).save()
