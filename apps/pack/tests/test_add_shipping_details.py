"""ORDERS-ADD-SHIPPING-DETAILS (Coach Ed, 2026-12-05): the store owner adds the shipping details for a buyer who
gave none (dash route POST .../pack/orders/{id}/address/)."""
from django.utils import timezone

from apps.pack import constants as C, order_state
from apps.pack.models import PackOrder, PackOrderEvent, SanteRegistration
from apps.pack.tests.owner_base import ADD_ADDRESS, OwnerTestCase, registered_order as make_order


class AddShippingDetailsTests(OwnerTestCase):
    def add(self, order, site_id=None, **over):
        body = {"state_version": order.state_version, **ADD_ADDRESS, **over}
        return self.post(self.url(f"{order.public_id}/address/", site_id=site_id), body)

    def test_owner_adds_and_the_order_becomes_ready(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        before = order.state_version
        res = self.add(order)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["delivery_address"]["receiver_name"], "Maria Santos")
        order.refresh_from_db()
        self.assertEqual(order.state_version, before + 1)
        self.assertEqual(order.delivery_address["city"], "Naga City")
        self.assertEqual(order.delivery_address["receiver_mobile"], "+639171234567")
        self.assertTrue(order_state.can_book(order))
        self.assertFalse(order_state.needs_attention(order))
        event = PackOrderEvent.objects.get(order=order, kind=C.EVENT_ADDRESS_ADDED)
        self.assertEqual((event.actor_type, event.actor_ref, event.actor_label),
                         ("subscriber", self.account.pk, self.account.email))
        self.assertEqual(self.get(self.url("?filter=ready_to_ship")).json()["orders"][0]["id"], order.public_id)

    def test_registration_pending_stays_needs_attention(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        SanteRegistration.objects.update_or_create(
            site=self.site, member=order.member, defaults={"pack_order": order, "status": "ready_to_register"})
        self.assertEqual(self.add(order).status_code, 200)
        order.refresh_from_db()
        self.assertFalse(order_state.can_book(order))
        self.assertTrue(order_state.needs_attention(order))

    def test_member_account_is_not_written(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        self.assertEqual(self.add(order).status_code, 200)
        order.member.refresh_from_db()
        self.assertFalse(order.member.delivery_address)

    def test_existing_address_is_never_overwritten(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        before = dict(order.delivery_address)
        res = self.add(order)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "address_on_file"))
        order.refresh_from_db()
        self.assertEqual(order.delivery_address, before)
        self.assertFalse(PackOrderEvent.objects.filter(kind=C.EVENT_ADDRESS_ADDED).exists())

    def test_an_incomplete_address_can_be_completed_and_the_event_says_so(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        PackOrder.objects.filter(pk=order.pk).update(delivery_address={
            "line": "12 Rizal St", "barangay": "Triangulo", "city": "Naga City", "province": "Camarines Sur", "zip": "4400"})
        order.refresh_from_db()
        res = self.add(order)
        self.assertEqual(res.status_code, 200, res.content)
        order.refresh_from_db()
        self.assertTrue(order_state.has_delivery_details(order))
        self.assertEqual(order.delivery_address["receiver_name"], "Maria Santos")
        event = PackOrderEvent.objects.get(order=order, kind=C.EVENT_ADDRESS_ADDED)
        self.assertEqual((event.old, event.new), ({"incomplete": True}, {"ready": True}))

    def test_a_first_address_records_no_old_value(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        self.assertEqual(self.add(order).status_code, 200)
        self.assertEqual(PackOrderEvent.objects.get(order=order, kind=C.EVENT_ADDRESS_ADDED).old, {})

    def test_the_detail_of_a_stuck_order_carries_the_account_address_as_prefill(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        order.member.delivery_address = {"line": "9 Mabini St", "barangay": "Triangulo", "city": "Naga City",
                                         "province": "Camarines Sur", "zip": "4400"}
        order.member.save()
        SanteRegistration.objects.update_or_create(
            site=self.site, member=order.member, defaults={"pack_order": order, "status": "waiting_for_accept"})
        detail = self.get(self.url(f"{order.public_id}/")).json()
        self.assertTrue(detail["missing_address"])
        self.assertEqual(detail["address_prefill"], {
            "receiver_name": order.buyer_name, "receiver_mobile": order.contact_mobile, "line": "9 Mabini St",
            "barangay": "Triangulo", "city": "Naga City", "province": "Camarines Sur", "landmark": "", "zip": "4400",
        })
        # saving the pre-filled data (receiver completed) clears Needs attention
        res = self.add(order, line="9 Mabini St", barangay="Triangulo", landmark="Barangay hall")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["address_prefill"], {})
        self.assertFalse(res.json()["missing_address"])

    def test_the_prefill_is_empty_when_the_order_has_complete_details_or_nothing_is_held(self):
        complete, _ = make_order(self.site, status=C.VERIFIED)
        self.assertEqual(self.get(self.url(f"{complete.public_id}/")).json()["address_prefill"], {})
        bare, _ = make_order(self.site, status=C.VERIFIED, address=False)
        prefill = self.get(self.url(f"{bare.public_id}/")).json()["address_prefill"]
        self.assertEqual((prefill["line"], prefill["receiver_name"]), ("", bare.buyer_name))

    def test_shipped_returned_and_rejected_are_refused(self):
        shipped, _ = make_order(self.site, status=C.VERIFIED, shipped=True, address=False)
        returned, _ = make_order(self.site, status=C.VERIFIED, shipped=True, address=False)
        PackOrder.objects.filter(pk=returned.pk).update(returned_at=timezone.now())
        returned.refresh_from_db()
        rejected, _ = make_order(self.site, status=C.REJECTED, address=False)
        review, _ = make_order(self.site, status=C.PENDING_REVIEW, address=False)
        for order in (shipped, returned, rejected, review):
            res = self.add(order)
            self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "wrong_status"), order.pk)
            order.refresh_from_db()
            self.assertFalse(order.delivery_address)

    def test_stale_version(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        res = self.add(order, state_version=order.state_version + 3)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "stale"))
        order.refresh_from_db()
        self.assertFalse(order.delivery_address)

    def test_validation_422_with_fields(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        res = self.add(order, receiver_name="", receiver_mobile="12", line="", landmark="")
        self.assertEqual(res.status_code, 422)
        body = res.json()["error"]
        self.assertEqual(body["code"], "invalid_address")
        self.assertTrue({"receiver_name", "receiver_mobile", "line", "landmark"} <= set(body["fields"]))
        order.refresh_from_db()
        self.assertFalse(order.delivery_address)

    def test_other_site_and_unknown_order_are_404(self):
        _, ben_site, ben_order, _ = self.other_site()
        PackOrder.objects.filter(pk=ben_order.pk).update(delivery_address={})
        res = self.post(self.url(f"{ben_order.public_id}/address/"), {"state_version": 1, **ADD_ADDRESS})
        self.assertEqual(res.status_code, 404)
        res = self.post(self.url("pko_missing/address/"), {"state_version": 1, **ADD_ADDRESS})
        self.assertEqual(res.status_code, 404)

    def test_signed_out_is_refused(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        res = self.other_client().post(self.url(f"{order.public_id}/address/"),
                                       {"state_version": order.state_version, **ADD_ADDRESS},
                                       content_type="application/json", secure=True)
        self.assertIn(res.status_code, (401, 403, 404))
        order.refresh_from_db()
        self.assertFalse(order.delivery_address)
