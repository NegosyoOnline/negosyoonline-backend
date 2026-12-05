"""ORDERS-ONLY-PAID (Coach Ed, 2026-12-03): the Subscriber's order surfaces list a Xendit order only once
it is paid. An unpaid Xendit order (awaiting_xendit, xendit_expired, xendit_mismatch) is absent from
every list and 404 on every by-id route, yet its row stays. A paid Xendit order and a bank order are listed."""
from django.test import override_settings

from apps.pack import constants as C
from apps.pack.models import PackOrder
from apps.pack.tests.owner_base import OwnerTestCase, make_order

FILTERS = ["", "?filter=all", "?filter=to_review", "?filter=rejected", "?filter=ready_to_ship",
           "?filter=shipped", "?filter=delivered"]


def xendit(site, status, **kw):
    order, _ = make_order(site, status=status, **kw)
    PackOrder.objects.filter(pk=order.pk).update(payment_method=C.XENDIT, xendit_external_id=f"ext-{order.pk}")
    order.refresh_from_db()
    return order


class OnlyPaidTests(OwnerTestCase):
    def ids(self, tail=""):
        return [o["id"] for o in self.get(self.url(tail)).json()["orders"]]

    def test_unpaid_xendit_is_absent_from_every_filter_and_404_on_every_route(self):
        for status in C.XENDIT_UNPAID:
            order = xendit(self.site, status)
            for tail in FILTERS:
                self.assertNotIn(order.public_id, self.ids(tail), (status, tail))
            self.assertEqual(self.get(self.url(f"{order.public_id}/")).status_code, 404, status)
            proof = order.submissions.first()
            self.assertEqual(self.get(self.url(f"{order.public_id}/proofs/{proof.public_id}/")).status_code, 404)
            for action in ("approve", "reject", "shipment", "shipment/correct", "delivery", "return"):
                res = self.send("post", self.url(f"{order.public_id}/{action}/"), {"state_version": order.state_version})
                self.assertEqual(res.status_code, 404, (status, action))
            order.refresh_from_db()
            self.assertEqual(order.payment_status, status)  # the row stays, untouched

    def test_paid_xendit_is_listed_and_opens(self):
        order = xendit(self.site, C.VERIFIED)
        self.assertIn(order.public_id, self.ids())
        self.assertIn(order.public_id, self.ids("?filter=ready_to_ship"))
        self.assertEqual(self.get(self.url(f"{order.public_id}/")).status_code, 200)

    def test_a_bank_order_is_listed_on_submit(self):
        bank = make_order(self.site)[0]
        hidden = [xendit(self.site, s) for s in C.XENDIT_UNPAID]
        self.assertEqual(self.ids(), [bank.public_id])
        self.assertEqual(self.ids("?filter=to_review"), [bank.public_id])
        self.assertEqual(self.get(self.url(f"{bank.public_id}/")).status_code, 200)
        self.assertEqual(PackOrder.objects.filter(pk__in=[o.pk for o in hidden]).count(), 3)

    @override_settings(MEMBERS_ENABLED=True)
    def test_by_order_leaves_out_an_unpaid_xendit_order(self):
        paid, bank = xendit(self.site, C.VERIFIED), make_order(self.site)[0]
        hidden = [xendit(self.site, s) for s in C.XENDIT_UNPAID]
        ids = ",".join(o.public_id for o in [paid, bank, *hidden])
        body = self.get(f"/v1/sites/{self.site_id}/members/by-order/?ids={ids}").json()["members"]
        self.assertEqual(sorted(body), sorted([paid.public_id, bank.public_id]))

    def test_journey_recent_leaves_out_unpaid_xendit_but_the_funnel_counts_stay(self):
        bank = make_order(self.site)[0]
        paid = xendit(self.site, C.VERIFIED)
        hidden = [xendit(self.site, s) for s in C.XENDIT_UNPAID]
        body = self.get(f"/v1/sites/{self.site_id}/pack/journey/?period=all").json()
        self.assertEqual(sorted(r["order_id"] for r in body["recent"]), sorted([bank.public_id, paid.public_id]))
        placed = next(s for s in body["stages"] if s["key"] == "order_placed")
        self.assertEqual(placed["count"], 2 + len(hidden))  # funnel analytics keep counting them
