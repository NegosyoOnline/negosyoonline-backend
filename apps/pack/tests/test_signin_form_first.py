"""SIGNIN-FORM-BEFORE-EMAIL (ClickUp z8uq9mt9yx): `registration_required` on /me/, the on-demand T1 for a paid
order with no registration row (SMP00020 and SMP00007), and the details form on a shipped order. FAKE data only."""
from unittest import mock

from django.core.cache import cache
from django.utils import timezone

from apps.members import sessions
from apps.pack import constants as C, registration
from apps.pack.models import PackAgreementAcceptance, PackOrder, SanteRegistration, SanteRegistrationEvent
from apps.pack.tests.base import HOST, PackTestCase
from apps.pack.tests.owner_base import make_order
from apps.storefront.tests.base import SECRET

ADDRESS = {
    "receiver_name": "Maria Santos", "receiver_mobile": "09171234567", "line": "1 Rizal St", "barangay": "Poblacion",
    "city": "Makati City", "province": "Metro Manila", "landmark": "Barangay hall", "zip": "1210",
}


class FormFirstCase(PackTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def order(self, **kw):
        order, _ = make_order(self.site, status=kw.pop("status", C.VERIFIED), **kw)
        return order

    def call(self, order, path, **fields):
        _, token = sessions.create_session(self.site, order.member)
        return self.client.post(
            "/storefront/v1/member/" + path, {"host": HOST, "token": token, **fields},
            content_type="application/json", secure=True,
            HTTP_X_REAL_IP="198.51.100.200", HTTP_AUTHORIZATION=f"Bearer {SECRET}",
        )

    def required(self, order):
        return self.call(order, "me/").json()["member"]["registration_required"]

    def details(self, order, **fields):
        base = {"date_of_birth": "1990-05-17", "desired_username": "mariasantos1", "alternate_username": "mariasantos2",
                "terms": True, "agreement_version_id": str(self.version.pk)}
        return self.call(order, "registration/details/", **{**base, **fields})


class RequiredRuleTests(FormFirstCase):
    def test_shipped_with_no_row_is_required(self):
        self.assertTrue(self.required(self.order(shipped=True)))

    def test_paid_unshipped_with_no_row_is_required(self):
        self.assertTrue(self.required(self.order()))

    def test_open_details_are_required(self):
        for status in ("awaiting_buyer_details", "needs_buyer_action"):
            order = self.order(shipped=True)
            SanteRegistration.objects.create(site=self.site, member=order.member, pack_order=order, status=status)
            self.assertTrue(self.required(order), status)

    def test_done_details_are_not_required(self):
        for status in ("waiting_for_accept", "ready_to_register", "in_registration", "registered"):
            order = self.order(shipped=True)
            SanteRegistration.objects.create(site=self.site, member=order.member, pack_order=order, status=status)
            self.assertFalse(self.required(order), status)

    def test_registered_via_the_helper_is_not_required(self):
        self.assertFalse(self.required(self.order(shipped=True, form=True)))

    def test_unpaid_rejected_and_returned_are_not_required(self):
        self.assertFalse(self.required(self.order(status=C.PENDING_REVIEW)))
        self.assertFalse(self.required(self.order(status=C.REJECTED)))
        order = self.order(shipped=True)
        PackOrder.objects.filter(pk=order.pk).update(returned_at=timezone.now())
        self.assertFalse(self.required(order))

    def test_past_the_deletion_point_is_not_required(self):
        order = self.order(shipped=True)
        with mock.patch("apps.pack.registration.billing.deletion_reached", return_value=True):
            self.assertFalse(self.required(order))

    def test_an_affiliate_is_not_required(self):
        order = self.order()
        order.member.membership_type = "affiliate"
        order.member.save(update_fields=["membership_type"])
        self.assertFalse(self.required(order))

    def test_a_member_with_no_order_is_not_required(self):
        order = self.order()
        from apps.members import services
        other = services.create_member(self.site, full_name="No Order", mobile="09179998877", email="n@o.test")
        self.assertFalse(registration.registration_required(other))

    def test_the_rule_is_two_queries_at_most(self):
        member, done = self.order(shipped=True).member, self.order(shipped=True, form=True).member
        with self.assertNumQueries(2):  # the orders check, then the site's deletion point
            self.assertTrue(registration.registration_required(member))
        with self.assertNumQueries(1):  # a member with nothing to register stops at the first
            self.assertFalse(registration.registration_required(done))


class OnDemandActivationTests(FormFirstCase):
    def test_member_pack_read_creates_exactly_one_row_and_event(self):
        order = self.order(shipped=True)
        self.assertFalse(SanteRegistration.objects.exists())
        for _ in range(2):
            card = self.call(order, "pack/").json()["registration"]
        self.assertEqual(SanteRegistration.objects.count(), 1)
        reg = SanteRegistration.objects.get()
        self.assertEqual((reg.status, reg.pack_order_id), ("awaiting_buyer_details", order.pk))
        events = SanteRegistrationEvent.objects.filter(registration=reg)
        self.assertEqual([(e.edge, e.to_status) for e in events], [("T1", "awaiting_buyer_details")])
        self.assertTrue(card["details_form"])
        self.assertFalse(card["needs_address"])  # shipped: no address is asked

    def test_unshipped_card_still_asks_for_the_address_when_there_is_none(self):
        order = self.order(address=False)
        card = self.call(order, "pack/").json()["registration"]
        self.assertTrue(card["details_form"])
        self.assertTrue(card["needs_address"])

    def test_submit_details_creates_the_row_when_missing(self):
        order = self.order(shipped=True)
        self.assertEqual(self.details(order).status_code, 200)
        self.assertEqual(SanteRegistration.objects.count(), 1)
        self.assertEqual(SanteRegistrationEvent.objects.filter(edge="T1").count(), 1)
        self.assertEqual(SanteRegistration.objects.get().status, "ready_to_register")  # paid: T4

    def test_not_required_reads_make_no_row(self):
        for status in (C.PENDING_REVIEW, C.REJECTED):
            self.call(self.order(status=status), "pack/")
        self.assertFalse(SanteRegistration.objects.exists())

    def test_a_member_session_me_never_writes(self):
        order = self.order(shipped=True)
        self.required(order)
        self.assertFalse(SanteRegistration.objects.exists())


class ShippedSubmitTests(FormFirstCase):
    def test_shipped_with_details_keeps_them_and_ignores_a_posted_address(self):
        order = self.order(shipped=True)
        before = PackOrder.objects.get(pk=order.pk)
        response = self.details(order, delivery_address={**ADDRESS, "line": "99 Other St"})
        self.assertEqual(response.status_code, 200, response.content)
        after = PackOrder.objects.get(pk=order.pk)
        self.assertEqual(after.delivery_address, before.delivery_address)
        self.assertEqual(after.state_version, before.state_version)  # nothing about the order was rewritten
        self.assertEqual(SanteRegistration.objects.get().status, "ready_to_register")

    def test_shipped_without_an_address_does_not_demand_one(self):
        order = self.order(shipped=True, address=False)
        response = self.details(order)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PackOrder.objects.get(pk=order.pk).delivery_address, {})
        self.assertEqual(SanteRegistration.objects.get().status, "ready_to_register")

    def test_shipped_without_an_address_still_needs_the_details_and_the_terms_tick(self):
        order = self.order(shipped=True, address=False)
        bad = self.details(order, date_of_birth="nope")
        self.assertEqual(bad.status_code, 422)
        self.assertNotIn("receiver_name", bad.json()["error"]["fields"])
        no_tick = self.details(order, terms=None)
        self.assertEqual(no_tick.status_code, 422)
        self.assertIn("terms", no_tick.json()["error"]["fields"])
        self.assertEqual(PackAgreementAcceptance.objects.count(), 0)

    def test_an_unshipped_order_without_an_address_still_demands_one(self):
        order = self.order(address=False)
        response = self.details(order)
        self.assertEqual(response.status_code, 422)
        self.assertIn("receiver_name", response.json()["error"]["fields"])

    def test_an_unshipped_order_with_details_is_unchanged(self):
        order = self.order()
        PackOrder.objects.filter(pk=order.pk).update(delivery_address=ADDRESS)
        self.assertEqual(self.details(order).status_code, 200)
        self.assertEqual(PackOrder.objects.get(pk=order.pk).delivery_address["zip"], "1210")


class EmailGateUnaffectedTests(FormFirstCase):
    def test_the_email_card_does_not_depend_on_the_form(self):
        order = self.order(shipped=True)
        order.member.email_state = "pending"
        order.member.save(update_fields=["email_state"])
        body = self.call(order, "email/").json()
        self.assertTrue(body["required"])
        self.assertFalse(SanteRegistration.objects.exists())
        order.member.email_state = "verified"
        order.member.save(update_fields=["email_state"])
        self.assertFalse(self.call(order, "email/").json()["required"])
