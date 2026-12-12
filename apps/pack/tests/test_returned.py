"""Returned to sender (RTS-ADDITIVE-GO): one-way, shipped and not delivered only; owner filters
(needs_attention, rejected_rts) and the order row; the database constraint."""
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone

from apps.pack import constants as C
from apps.pack.models import PackOrder, PackOrderEvent, SanteRegistration
from apps.pack.tests.owner_base import OwnerTestCase, make_order


@override_settings(PACK_SHIPPING_ENABLED=True)
class ReturnedTests(OwnerTestCase):
    def ret(self, order):
        return self.post(self.url(f"{order.public_id}/return/"), {"state_version": order.state_version})

    def reload(self, order):
        order.refresh_from_db()
        return order

    def test_shipped_to_returned_is_one_way_and_audited(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        before = order.payment_status
        res = self.ret(order)
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual((body["shipment_status"], body["shipment"]["status"]), ("returned", "returned"))
        self.assertEqual(body["shipment"]["returned_by"], self.account.email)
        self.reload(order)
        self.assertEqual((order.payment_status, order.shipment_status), (before, "returned"))
        event = PackOrderEvent.objects.get(kind=C.EVENT_RETURNED)
        self.assertEqual((event.actor_type, event.actor_ref), ("subscriber", self.account.pk))
        # already returned: refused (stale first, then final)
        again = self.ret(self.reload(order))
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "returned_final"))

    def test_refusals(self):
        notship, _ = make_order(self.site, status=C.VERIFIED)
        self.assertEqual(self.ret(notship).json()["error"]["code"], "not_shipped")
        delivered, _ = make_order(self.site, status=C.VERIFIED, delivered=True)
        self.assertEqual(self.ret(delivered).json()["error"]["code"], "delivered_final")
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        stale = {"state_version": order.state_version + 5}
        self.assertEqual(self.post(self.url(f"{order.public_id}/return/"), stale).json()["error"]["code"], "stale")

    def test_returned_cannot_be_delivered_or_corrected(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        self.ret(order)
        self.reload(order)
        res = self.post(self.url(f"{order.public_id}/delivery/"), {"state_version": order.state_version})
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "returned_final"))
        res = self.post(self.url(f"{order.public_id}/shipment/correct/"),
                        {"state_version": order.state_version, "courier": "lbc", "tracking_number": "X1"})
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "returned_final"))

    @override_settings(PACK_SHIPPING_ENABLED=False)
    def test_switch_off_is_404(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        self.assertEqual(self.ret(order).status_code, 404)

    def test_filters_and_row_flags(self):
        ready, _ = make_order(self.site, status=C.VERIFIED)
        shipped, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        returned, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        PackOrder.objects.filter(pk=returned.pk).update(returned_at=timezone.now())
        rejected, _ = make_order(self.site, status=C.REJECTED)
        review, _ = make_order(self.site)
        for order, st in ((ready, "ready_to_register"), (shipped, "registered"), (returned, "ready_to_register"),
                          (rejected, "ready_to_register")):
            SanteRegistration.objects.update_or_create(
                site=self.site, member=order.member, defaults={"pack_order": order, "status": st})

        def ids(name):
            res = self.get(self.url(f"?filter={name}"))
            self.assertEqual(res.status_code, 200)
            return {o["id"] for o in res.json()["orders"]}

        self.assertEqual(ids("needs_attention"), {ready.public_id})
        self.assertEqual(ids("rejected_rts"), {rejected.public_id, returned.public_id})
        self.assertEqual(ids("ready_to_ship"), set())  # registration still pending: not ready to ship
        self.assertEqual(ids("shipped"), {shipped.public_id})
        self.assertEqual(ids("to_review"), {review.public_id})
        rows = {o["id"]: o for o in self.get(self.url("?filter=all")).json()["orders"]}
        self.assertEqual(rows[returned.public_id]["shipment_status"], "returned")
        self.assertTrue(rows[ready.public_id]["needs_attention"])
        self.assertFalse(rows[shipped.public_id]["needs_attention"])
        self.assertFalse(rows[rejected.public_id]["needs_attention"])
        self.assertFalse(rows[returned.public_id]["needs_attention"])

    def test_constraint_returned_needs_shipped_and_not_delivered(self):
        notship, _ = make_order(self.site, status=C.VERIFIED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.filter(pk=notship.pk).update(returned_at=timezone.now())
        delivered, _ = make_order(self.site, status=C.VERIFIED, delivered=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.filter(pk=delivered.pk).update(returned_at=timezone.now())
