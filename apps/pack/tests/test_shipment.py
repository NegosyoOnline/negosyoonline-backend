"""Shipment by hand (PK-SHIP): record, correct, deliver, the derived status, the switch, the
emails, the member reads and the database constraints."""
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone

from apps.accounts.tests.base import ORIGIN
from apps.common.testing import eager_tasks
from apps.pack import constants as C, dashboard, fulfillment
from apps.pack.models import PackOrder, PackOrderEvent
from apps.pack.tests.owner_base import OwnerTestCase, registered_order as make_order

SHIP = {"courier": "lbc", "tracking_number": "LBC123456"}


class ShipCase(OwnerTestCase):
    def ship_url(self, order, tail="shipment/"):
        return self.url(f"{order.public_id}/{tail}")

    def ship(self, order, **body):
        return self.post(self.ship_url(order), {"state_version": order.state_version, **SHIP, **body})

    def reload(self, order):
        order.refresh_from_db()
        return order


class RecordTests(ShipCase):
    def test_ship_a_verified_order_writes_fields_event_and_emails_once(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        with self.captureOnCommitCallbacks(execute=True):
            body = self.ship(order, shipped_on=str(timezone.localdate())).json()
        self.assertEqual(body["shipment_status"], "shipped")
        self.assertEqual(body["state_version"], order.state_version + 1)
        self.assertEqual(body["shipment"]["courier_label"], "LBC")
        self.assertEqual(body["shipment"]["tracking_number"], "LBC123456")
        self.assertEqual(body["shipment"]["recorded_by"], self.account.email)
        event = PackOrderEvent.objects.get(kind=C.EVENT_SHIPMENT_RECORDED)
        self.assertEqual((event.actor_type, event.actor_ref), ("subscriber", self.account.pk))
        self.assertEqual(body["events"][-1]["kind"], C.EVENT_SHIPMENT_RECORDED)
        self.assertEqual([m.to for m in mail.outbox], [[order.member.email]])
        self.assertIn("Tracking number: LBC123456", mail.outbox[0].body)
        self.assertIn("Courier: LBC", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].subject, f"Your order {order.order_number} has shipped")

    def test_shipped_date_defaults_to_today_in_manila(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        body = self.ship(order).json()
        self.assertEqual(body["shipment"]["shipped_on"], fulfillment.manila_today().isoformat())

    def test_other_courier_needs_a_name_and_keeps_it(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        r = self.ship(order, courier="other")
        self.assertEqual(self.error(r, 422, "invalid_shipment")["fields"], {"courier_other_name": ["Enter the courier name."]})
        body = self.ship(order, courier="other", courier_other_name="Hand delivery").json()
        self.assertEqual(body["shipment"]["courier_label"], "Hand delivery")

    def test_a_courier_name_is_dropped_for_a_listed_courier(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        body = self.ship(order, courier_other_name="ignored").json()
        self.assertEqual(body["shipment"]["courier_other_name"], "")

    def test_only_a_verified_order_ships(self):
        for status in (C.PENDING_REVIEW, C.REJECTED):
            order, _ = make_order(self.site, status=status, lock=status == C.REJECTED)
            self.error(self.ship(order), 409, "wrong_status")
            self.assertIsNone(self.reload(order).shipment_recorded_at)

    def test_a_second_shipment_is_409(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.ship(order)
        self.reload(order)
        self.error(self.ship(order), 409, "already_shipped")

    def test_required_fields_and_dates(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        fields = self.error(self.ship(order, courier="", tracking_number=" "), 422, "invalid_shipment")["fields"]
        self.assertEqual(sorted(fields), ["courier", "tracking_number"])
        future = str(timezone.localdate() + timedelta(days=2))
        self.assertIn("shipped_on", self.error(self.ship(order, shipped_on=future), 422, "invalid_shipment")["fields"])
        self.assertIn("shipped_on", self.error(self.ship(order, shipped_on="soon"), 422, "invalid_shipment")["fields"])
        self.assertIn("tracking_number", self.error(self.ship(order, tracking_number="x" * 65), 422, "invalid_shipment")["fields"])
        self.assertIsNone(self.reload(order).shipment_recorded_at)

    def test_a_stale_version_changes_nothing(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.error(self.post(self.ship_url(order), {"state_version": 99, **SHIP}), 409, "stale")
        order = self.reload(order)
        self.assertIsNone(order.shipment_recorded_at)
        self.assertFalse(PackOrderEvent.objects.filter(kind=C.EVENT_SHIPMENT_RECORDED).exists())

    def test_an_unknown_body_key_is_refused(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.assertEqual(self.ship(order, payment_status="verified").status_code, 400)

    def test_a_mail_failure_does_not_undo_the_write(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        with mock.patch("apps.pack.notices.send_email", side_effect=RuntimeError("down")):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.ship(order).status_code, 200)
        self.assertIsNotNone(self.reload(order).shipment_recorded_at)

    def test_no_email_when_the_buyer_has_none(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        order.member.email = ""
        order.member.save()
        with self.captureOnCommitCallbacks(execute=True):
            self.ship(order)
        self.assertEqual(mail.outbox, [])


class CorrectTests(ShipCase):
    def test_correct_updates_logs_old_and_new_and_sends_no_email(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        with self.captureOnCommitCallbacks(execute=True):
            body = self.post(
                self.ship_url(order, "shipment/correct/"),
                {"state_version": order.state_version, "courier": "jnt", "tracking_number": "JT9"},
            ).json()
        self.assertEqual(body["shipment"]["courier_label"], "J&T Express")
        event = PackOrderEvent.objects.get(kind=C.EVENT_SHIPMENT_CORRECTED)
        self.assertEqual((event.old["courier"], event.new["courier"]), ("lbc", "jnt"))
        self.assertEqual(mail.outbox, [])
        self.assertEqual(body["state_version"], order.state_version + 1)

    def test_correct_before_ship_is_409(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        r = self.post(self.ship_url(order, "shipment/correct/"), {"state_version": order.state_version, **SHIP})
        self.error(r, 409, "not_shipped")

    def test_delivery_is_final(self):
        order, _ = make_order(self.site, status=C.VERIFIED, delivered=True)
        r = self.post(self.ship_url(order, "shipment/correct/"), {"state_version": order.state_version, **SHIP})
        self.error(r, 409, "delivered_final")


@eager_tasks
class DeliveryTests(ShipCase):
    def deliver(self, order, **body):
        return self.post(self.ship_url(order, "delivery/"), {"state_version": order.state_version, **body})

    def test_deliver_marks_logs_and_emails(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        with self.captureOnCommitCallbacks(execute=True):
            body = self.deliver(order).json()
        self.assertEqual(body["shipment_status"], "delivered")
        self.assertEqual(body["shipment"]["delivery_confirmed_by"], self.account.email)
        event = PackOrderEvent.objects.get(kind=C.EVENT_DELIVERED)
        self.assertEqual(event.new["source"], "manual")
        self.assertEqual(mail.outbox[0].subject, f"Your order {order.order_number} was delivered")
        self.assertIn("reply to this email", mail.outbox[0].body)

    def test_deliver_before_ship_is_409(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.error(self.deliver(order), 409, "not_shipped")

    def test_delivered_twice_is_409(self):
        order, _ = make_order(self.site, status=C.VERIFIED, delivered=True)
        self.error(self.deliver(order), 409, "delivered_final")

    def test_the_date_is_between_shipped_and_today(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        before = str(timezone.localdate() - timedelta(days=1))
        after = str(timezone.localdate() + timedelta(days=1))
        for bad in (before, after, "nope"):
            fields = self.error(self.deliver(order, delivered_on=bad), 422, "invalid_delivery")["fields"]
            self.assertEqual(list(fields), ["delivered_on"])
        self.assertIsNone(self.reload(order).delivery_confirmed_at)


class SwitchAndAccessTests(ShipCase):
    def test_switch_off_answers_404_and_sends_nothing(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        with override_settings(PACK_SHIPPING_ENABLED=False):
            for tail, body in (
                ("shipment/", SHIP), ("shipment/correct/", SHIP), ("delivery/", {}),
            ):
                r = self.post(self.ship_url(order, tail), {"state_version": order.state_version, **body})
                self.error(r, 404, "not_found")
            self.assertFalse(self.get(self.url(f"{order.public_id}/")).json()["shipping_enabled"])
            with self.captureOnCommitCallbacks(execute=True):
                from apps.pack import notices
                self.assertIsNone(notices.order_shipped(order.pk))
        self.assertEqual(mail.outbox, [])

    def test_signed_out_is_401(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.client.cookies.clear()
        r = self.client.post(
            self.ship_url(order), {"state_version": 1, **SHIP}, content_type="application/json", secure=True,
            HTTP_ORIGIN=ORIGIN,
        )
        self.assertEqual(r.status_code, 401, r.content)

    def test_another_subscribers_order_and_site_are_404(self):
        ben, site, order, _ = self.other_site()
        order.payment_status = C.VERIFIED
        order.save()
        r = self.post(self.url(f"{order.public_id}/shipment/"), {"state_version": order.state_version, **SHIP})
        self.error(r, 404, "not_found")  # Ana's site, Ben's order
        r = self.post(self.url(f"{order.public_id}/shipment/", site_id=site.public_id), {"state_version": 1, **SHIP})
        self.error(r, 404, "not_found")
        self.assertIsNone(self.reload(order).shipment_recorded_at)


class ListAndDetailTests(ShipCase):
    def test_filters_and_row_fields(self):
        review, _ = make_order(self.site)
        ready, _ = make_order(self.site, status=C.VERIFIED)
        shipped, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        done, _ = make_order(self.site, status=C.VERIFIED, delivered=True)

        def ids(name):
            return {o["id"] for o in self.get(self.url(f"?filter={name}")).json()["orders"]}

        self.assertEqual(ids("ready_to_ship"), {ready.public_id})
        self.assertEqual(ids("shipped"), {shipped.public_id})
        self.assertEqual(ids("delivered"), {done.public_id})
        self.assertEqual(ids("to_review"), {review.public_id})
        rows = {o["id"]: o for o in self.get(self.url()).json()["orders"]}
        self.assertEqual(
            [rows[o.public_id]["shipment_status"] for o in (ready, shipped, done)],
            ["not_shipped", "shipped", "delivered"],
        )
        self.assertTrue(all(r["shipping_enabled"] for r in rows.values()))
        self.assertEqual(rows[shipped.public_id]["courier"], "LBC")

    def test_list_row_carries_tracking_number_empty_before_and_set_after_shipping(self):
        order, _ = make_order(self.site, status=C.VERIFIED)

        def row():
            return {o["id"]: o for o in self.get(self.url()).json()["orders"]}[order.public_id]

        self.assertEqual(row()["tracking_number"], "")
        self.ship(order)
        self.assertEqual(row()["tracking_number"], "LBC123456")

    def test_detail_has_no_shipment_before_shipping_and_no_buyer_contact(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        body = self.get(self.url(f"{order.public_id}/")).json()
        self.assertIsNone(body["shipment"])
        self.assertEqual(body["member_contact"]["email"], order.member.email)  # ORDERS-LOCAL-FEEDBACK-5: the store side sees the member's email to help them sign in
        self.assertNotIn("buyer_email", body)


class ConstraintTests(OwnerTestCase):
    def test_the_database_refuses_a_shipped_unverified_row_and_a_delivered_unshipped_one(self):
        order, _ = make_order(self.site)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.filter(pk=order.pk).update(shipment_recorded_at=timezone.now())
        verified, _ = make_order(self.site, status=C.VERIFIED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackOrder.objects.filter(pk=verified.pk).update(delivery_confirmed_at=timezone.now())


class MemberReadTests(OwnerTestCase):
    def cards(self, order):
        return dashboard.cards(order.member, dashboard.orders_for(order.member))

    def test_each_state_reads_through(self):
        ready, _ = make_order(self.site, status=C.VERIFIED)
        card = self.cards(ready)[0]
        self.assertEqual((card["chip_label"], card["courier"], card["tracking"]), ("Preparing your order", "", ""))
        self.assertEqual([s["state"] for s in card["steps"]], ["done", "done", "current", "todo"])
        summary = dashboard.order_monitor(dashboard.orders_for(ready.member))
        self.assertEqual((summary["for_booking"], summary["for_shipping"], summary["delivered"]), (1, 0, 0))

        shipped, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        card = self.cards(shipped)[0]
        self.assertEqual((card["chip_label"], card["courier"], card["tracking"]), ("Shipped", "LBC", "LBC123456"))
        self.assertEqual([s["state"] for s in card["steps"]], ["done", "done", "done", "current"])
        self.assertEqual(card["steps"][2]["date"], timezone.localdate().isoformat())
        orders = dashboard.orders_for(shipped.member)
        self.assertEqual(dashboard.order_monitor(orders)["for_shipping"], 1)
        self.assertEqual(dashboard.summary(orders)["delivered"], 0)

        done, _ = make_order(self.site, status=C.VERIFIED, delivered=True)
        card = self.cards(done)[0]
        self.assertEqual(card["chip_label"], "Delivered")
        self.assertEqual([s["state"] for s in card["steps"]], ["done"] * 4)
        orders = dashboard.orders_for(done.member)
        self.assertEqual(dashboard.summary(orders)["delivered"], 1)
        self.assertEqual(dashboard.order_monitor(orders)["delivered"], 1)

    def test_an_order_under_review_shows_no_shipment(self):
        order, _ = make_order(self.site)
        card = self.cards(order)[0]
        self.assertEqual((card["courier"], card["tracking"]), ("", ""))

    def test_a_courier_name_for_other_shows_the_typed_name(self):
        order, _ = make_order(self.site, status=C.VERIFIED, shipped=True)
        order.courier, order.courier_other_name = "other", "Hand delivery"
        order.save()
        self.assertEqual(self.cards(order)[0]["courier"], "Hand delivery")


class AttentionAndBookingTests(ShipCase):
    """ORDERS-LOCAL-FEEDBACK-4: Needs attention / Ready to ship by registration and delivery details; booking refused."""

    def ids(self, name):
        return {o["id"] for o in self.get(self.url(f"?filter={name}")).json()["orders"]}

    def pending(self, order, status="ready_to_register"):
        from apps.pack.models import SanteRegistration
        SanteRegistration.objects.update_or_create(
            site=self.site, member=order.member, defaults={"pack_order": order, "status": status})

    def test_cards_by_registration_and_address(self):
        ready, _ = make_order(self.site, status=C.VERIFIED)
        no_address, _ = make_order(self.site, status=C.VERIFIED, address=False)
        blank, _ = make_order(self.site, status=C.VERIFIED)
        PackOrder.objects.filter(pk=blank.pk).update(
            delivery_address={"receiver_name": "A", "line": "  ", "city": "Naga", "province": "Cebu", "landmark": "x"})
        pend, _ = make_order(self.site, status=C.VERIFIED)
        self.pending(pend, "in_registration")
        done_reg, _ = make_order(self.site, status=C.VERIFIED)
        self.pending(done_reg, "registered")
        shipped_no_address, _ = make_order(self.site, status=C.VERIFIED, shipped=True, address=False)
        review_no_address, _ = make_order(self.site, address=False)
        self.assertEqual(self.ids("ready_to_ship"), {ready.public_id, done_reg.public_id})
        self.assertEqual(self.ids("needs_attention"), {no_address.public_id, blank.public_id, pend.public_id})
        self.assertNotIn(shipped_no_address.public_id, self.ids("needs_attention") | self.ids("ready_to_ship"))
        self.assertEqual(self.ids("shipped"), {shipped_no_address.public_id})
        self.assertEqual(self.ids("to_review"), {review_no_address.public_id})
        rows = {o["id"]: o for o in self.get(self.url()).json()["orders"]}
        flags = lambda o: (rows[o.public_id]["needs_attention"], rows[o.public_id]["missing_address"],
                           rows[o.public_id]["registration_pending"], rows[o.public_id]["can_book"])
        self.assertEqual(flags(ready), (False, False, False, True))
        self.assertEqual(flags(no_address), (True, True, False, False))
        self.assertEqual(flags(pend), (True, False, True, False))
        self.assertEqual(flags(shipped_no_address), (False, True, False, False))
        detail = self.get(self.url(f"{no_address.public_id}/")).json()
        self.assertEqual((detail["needs_attention"], detail["can_book"]), (True, False))

    def test_needs_attention_reasons_and_ready_to_ship(self):
        from apps.pack.models import SanteRegistration
        reg_only, _ = make_order(self.site, status=C.VERIFIED, form=False)
        awaiting, _ = make_order(self.site, status=C.VERIFIED, form=False)
        SanteRegistration.objects.create(
            site=self.site, member=awaiting.member, pack_order=awaiting, status="awaiting_buyer_details")
        shipped_unreg, _ = make_order(self.site, status=C.VERIFIED, shipped=True, form=False)
        addr_only, _ = make_order(self.site, status=C.VERIFIED, address=False)
        both, _ = make_order(self.site, status=C.VERIFIED, address=False, form=False)
        ready, _ = make_order(self.site, status=C.VERIFIED)
        returned_unreg, _ = make_order(self.site, status=C.VERIFIED, shipped=True, form=False)
        PackOrder.objects.filter(pk=returned_unreg.pk).update(returned_at=timezone.now())
        attention = {reg_only, awaiting, shipped_unreg, addr_only, both}
        self.assertEqual(self.ids("needs_attention"), {o.public_id for o in attention})
        self.assertEqual(self.ids("ready_to_ship"), {ready.public_id})
        rows = {o["id"]: o for o in self.get(self.url()).json()["orders"]}
        reg, addr = ({"code": "registration", "label": "No User Details"},
                     {"code": "address", "label": "No delivery address"})
        self.assertEqual(rows[reg_only.public_id]["attention_reasons"], [reg])
        self.assertEqual(rows[awaiting.public_id]["attention_reasons"], [reg])
        self.assertEqual(rows[shipped_unreg.public_id]["attention_reasons"], [reg])
        self.assertEqual(rows[addr_only.public_id]["attention_reasons"], [addr])
        self.assertEqual(rows[both.public_id]["attention_reasons"], [reg, addr])
        self.assertEqual(rows[ready.public_id]["attention_reasons"], [])
        self.assertEqual(rows[returned_unreg.public_id]["attention_reasons"], [])
        for o in attention:
            self.assertFalse(rows[o.public_id]["can_book"])
        self.assertTrue(rows[ready.public_id]["can_book"])
        for o in (reg_only, awaiting, addr_only, both):
            res = self.ship(o)
            self.assertEqual(res.status_code, 409)
            self.assertIsNone(self.reload(o).shipment_recorded_at)
        self.assertEqual(self.ship(ready).status_code, 200)

    def test_registration_label_follows_the_details_on_record(self):
        """STATUS-NO-USER-DETAILS: same code, "No User Details" until the details are on record."""
        from apps.pack import order_state, registration
        self.assertEqual(order_state.OPEN_STATUSES, registration.OPEN_STATUSES)
        expected = {None: "No User Details", "awaiting_buyer_details": "No User Details",
                    "needs_buyer_action": "No User Details", "ready_to_register": "For user registration",
                    "in_registration": "For user registration"}
        orders = {}
        for status in expected:
            order, _ = make_order(self.site, status=C.VERIFIED, form=False)
            if status:
                self.pending(order, status)
            orders[status] = order
        rows = {o["id"]: o for o in self.get(self.url()).json()["orders"]}
        for status, label in expected.items():
            order = orders[status]
            reasons = [{"code": "registration", "label": label}]
            self.assertEqual(rows[order.public_id]["attention_reasons"], reasons, status)
            detail = self.get(self.url(f"{order.public_id}/")).json()  # single-order path (one query fallback)
            self.assertEqual(detail["attention_reasons"], reasons, status)
            self.assertIn(order.public_id, self.ids("needs_attention"))

    def test_the_list_has_no_per_row_query_for_the_label(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.get(self.url()).status_code, 200)
            return len(ctx)
        make_order(self.site, status=C.VERIFIED, form=False)
        one = count()
        for status in (None, "awaiting_buyer_details", "ready_to_register", "needs_buyer_action"):
            order, _ = make_order(self.site, status=C.VERIFIED, form=False)
            if status:
                self.pending(order, status)
        self.assertEqual(count(), one)

    def test_registering_moves_the_order_to_ready_to_ship(self):
        from apps.pack.models import SanteRegistration
        order, _ = make_order(self.site, status=C.VERIFIED, form=False)
        self.assertIn(order.public_id, self.ids("needs_attention"))
        SanteRegistration.objects.create(site=self.site, member=order.member, pack_order=order, status="registered")
        self.assertIn(order.public_id, self.ids("ready_to_ship"))
        self.assertNotIn(order.public_id, self.ids("needs_attention"))

    def test_booking_is_refused_while_registration_is_pending(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.pending(order)
        res = self.ship(order)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["error"]["code"], "registration_pending")
        self.assertEqual(res.json()["error"]["message"], C.MSG_REGISTRATION_PENDING)
        self.assertIsNone(self.reload(order).shipment_recorded_at)

    def test_booking_is_refused_without_a_delivery_address(self):
        order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        res = self.ship(order)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["error"]["code"], "missing_address")
        self.assertEqual(res.json()["error"]["message"], C.MSG_MISSING_ADDRESS)
        self.assertIsNone(self.reload(order).shipment_recorded_at)

    def test_booking_works_once_registered_and_addressed(self):
        order, _ = make_order(self.site, status=C.VERIFIED)
        self.pending(order, "registered")
        self.assertEqual(self.ship(order).status_code, 200)
