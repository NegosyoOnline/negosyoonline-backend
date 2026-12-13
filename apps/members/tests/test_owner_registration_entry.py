"""OWNER-REG-ENTRY (ClickUp z8uq9mtbpw): the store owner types in the Santé registration details a member sent
them, from the Needs attention modal. Dash route and Santé Dashboard route; FAKE data only."""
from django.utils import timezone

from apps.members.models import Member
from apps.members.tests.test_owner_orders import BASE, LABEL, OwnerOrdersCase
from apps.pack import constants as C, records, registration
from apps.pack.models import PackAgreementAcceptance, PackOrder, SanteRegistration, SanteRegistrationEvent
from apps.pack.tests.owner_base import make_order
from apps.sante.tests.agreement_helpers import make_master, make_operator, published

NO_TERMS_NOTE = (
    "The store owner entered the registration details for the member. The member has not accepted the "
    "Membership Agreement yet; they accept it in Account settings."
)
FORM = {"date_of_birth": "1990-05-17", "desired_username": "mariasantos1", "alternate_username": "mariasantos2"}
ADDRESS = {
    "receiver_name": "Maria Santos", "receiver_mobile": "09171234567", "line": "12 Rizal St",
    "province": "Camarines Sur", "city": "Naga City", "barangay": "Triangulo", "landmark": "Barangay hall",
}


class EntryCase(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        operator = make_operator()
        make_master(operator)
        self.version = published(operator)

    def order(self, terms=True, **kw):
        order, _ = make_order(self.site, status=kw.pop("status", C.VERIFIED), **kw)
        if terms:
            records.write_acceptance(order, self.version, timezone.now())
        return order

    def detail(self, order):
        return self.dash_get(f"pack/orders/{order.public_id}/").json()

    def enter(self, order, **fields):
        return self.dash_post(f"pack/orders/{order.public_id}/registration-entry/", {**FORM, **fields})


class DetailTests(EntryCase):
    def test_a_shipped_order_with_no_row_is_eligible_and_prefilled(self):
        order = self.order(shipped=True)
        Member.objects.filter(pk=order.member_id).update(birth_date="1985-02-03")
        entry = self.detail(order)["registration_entry"]
        self.assertEqual(entry, {
            "terms_on_record": True, "needs_address": False, "state_version": None,
            "prefill": {"date_of_birth": "1985-02-03", "delivery_address": None},
        })

    def test_an_order_without_an_address_asks_for_it_with_the_prefill(self):
        order = self.order(address=False)
        entry = self.detail(order)["registration_entry"]
        self.assertTrue(entry["needs_address"])
        self.assertEqual(entry["prefill"]["delivery_address"]["receiver_name"], order.buyer_name)
        self.assertEqual(entry["prefill"]["date_of_birth"], "")

    def test_an_open_row_carries_its_state_version_and_terms_flag(self):
        order = self.order(terms=False)
        reg = SanteRegistration.objects.create(
            site=self.site, member=order.member, pack_order=order, status="needs_buyer_action", state_version=4)
        entry = self.detail(order)["registration_entry"]
        self.assertEqual((entry["state_version"], entry["terms_on_record"]), (reg.state_version, False))

    def test_not_eligible_gives_null(self):
        unpaid = self.order(status=C.PENDING_REVIEW)
        returned = self.order(shipped=True)
        PackOrder.objects.filter(pk=returned.pk).update(returned_at=timezone.now())
        ready = self.order()
        SanteRegistration.objects.create(site=self.site, member=ready.member, pack_order=ready, status="ready_to_register")
        done = self.order(form=True)
        for order in (unpaid, returned, ready, done):
            self.assertIsNone(self.detail(order)["registration_entry"], order.order_number)

    def test_the_santé_dashboard_detail_has_it_too(self):
        order = self.order(shipped=True)
        entry = self.o(f"pack/orders/{order.public_id}/").json()["registration_entry"]
        self.assertTrue(entry["terms_on_record"])


class SaveTests(EntryCase):
    def test_a_shipped_order_with_no_row_is_saved_and_leaves_the_member_form_closed(self):
        order = self.order(shipped=True)
        before = PackOrder.objects.get(pk=order.pk)
        res = self.enter(order)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIsNone(res.json()["registration_entry"])
        self.assertEqual(res.json()["registration"]["status"], "ready_to_register")
        reg = SanteRegistration.objects.get()
        self.assertEqual((reg.desired_username, reg.alternate_username), ("mariasantos1", "mariasantos2"))
        self.assertEqual(str(reg.date_of_birth), "1990-05-17")
        self.assertEqual(PackOrder.objects.get(pk=order.pk).delivery_address, before.delivery_address)
        self.assertFalse(registration.registration_required(order.member))  # the member gets no form
        self.assertEqual(
            list(SanteRegistrationEvent.objects.values_list("edge", flat=True).order_by("pk")), ["T1", "T4"])

    def test_the_registration_label_switches_after_the_owner_saves(self):
        order = self.order(shipped=True)
        label = lambda: self.detail(order)["attention_reasons"][0]
        self.assertEqual(label(), {"code": "registration", "label": "No User Details"})
        self.assertEqual(self.enter(order).status_code, 200)
        self.assertEqual(label(), {"code": "registration", "label": "For user registration"})

    def test_the_audit_event_names_the_owner(self):
        order = self.order(shipped=True)
        self.assertEqual(self.enter(order).status_code, 200)
        event = SanteRegistrationEvent.objects.get(edge="T4")
        self.assertEqual((event.actor_type, event.reason_code), ("subscriber", "owner_entry"))
        self.assertIn("@", event.actor_label)  # the dash Account's email
        self.assertIn("store owner entered", event.note)
        self.assertIn("Santé Membership Terms", event.note)

    def test_an_open_row_is_saved_with_state_version_and_needs_buyer_action_uses_t13(self):
        order = self.order(shipped=True)
        reg = SanteRegistration.objects.create(
            site=self.site, member=order.member, pack_order=order, status="needs_buyer_action")
        res = self.enter(order, state_version=reg.state_version)
        self.assertEqual(res.status_code, 200, res.content)
        reg.refresh_from_db()
        self.assertEqual(reg.status, "ready_to_register")
        self.assertEqual(SanteRegistrationEvent.objects.get().edge, "T13")

    def test_a_stale_version_is_409(self):
        order = self.order(shipped=True)
        reg = SanteRegistration.objects.create(
            site=self.site, member=order.member, pack_order=order, status="awaiting_buyer_details")
        res = self.enter(order, state_version=reg.state_version + 5)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "stale"))
        reg.refresh_from_db()
        self.assertEqual(reg.status, "awaiting_buyer_details")

    def test_an_unshipped_order_without_an_address_saves_the_address_on_the_order(self):
        order = self.order(address=False)
        self.assertEqual(self.enter(order).status_code, 422)  # the address is required
        res = self.enter(order, delivery_address=ADDRESS)
        self.assertEqual(res.status_code, 200, res.content)
        saved = PackOrder.objects.get(pk=order.pk).delivery_address
        self.assertEqual((saved["line"], saved["zip"] != ""), ("12 Rizal St", True))

    def test_field_errors_are_422_and_nothing_moves(self):
        order = self.order(shipped=True)
        res = self.enter(order, date_of_birth="nope", desired_username="x")
        self.assertEqual(res.status_code, 422)
        fields = res.json()["error"]["fields"]
        self.assertIn("date_of_birth", fields)
        self.assertIn("desired_username", fields)
        self.assertFalse(SanteRegistrationEvent.objects.exists())

    def test_the_santé_dashboard_route_saves_with_the_owner_label(self):
        order = self.order(shipped=True)
        res = self.o(f"pack/orders/{order.public_id}/registration-entry/", **FORM)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(SanteRegistrationEvent.objects.get(edge="T4").actor_label, LABEL)


class NoTermsTests(EntryCase):
    def test_owner_save_with_no_acceptance_succeeds_with_the_agreement_note(self):
        order = self.order(terms=False, shipped=True)
        res = self.enter(order)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(PackAgreementAcceptance.objects.exists())  # the owner records no consent
        event = SanteRegistrationEvent.objects.get(edge="T4")
        self.assertEqual((event.reason_code, event.note), ("owner_entry", NO_TERMS_NOTE))

    def test_owner_save_with_an_acceptance_keeps_the_terms_note(self):
        order = self.order(terms=True, shipped=True)
        self.assertEqual(self.enter(order).status_code, 200)
        event = SanteRegistrationEvent.objects.get(edge="T4")
        self.assertEqual(event.reason_code, "owner_entry")
        self.assertTrue(event.note.startswith("The store owner entered the registration details for the member. "
                                              "Santé Membership Terms"))


class RefusalTests(EntryCase):
    def refused(self, res, status, code):
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (status, code), res.content)
        self.assertFalse(SanteRegistrationEvent.objects.filter(edge__in=("T3", "T4", "T13")).exists())

    def test_a_registered_or_ready_member(self):
        done = self.order(form=True)
        self.refused(self.enter(done), 409, "wrong_status")
        ready = self.order()
        SanteRegistration.objects.create(site=self.site, member=ready.member, pack_order=ready, status="ready_to_register")
        self.refused(self.enter(ready), 409, "wrong_status")

    def test_an_unpaid_order(self):
        self.refused(self.enter(self.order(status=C.PENDING_REVIEW)), 409, "wrong_status")

    def test_a_returned_order(self):
        order = self.order(shipped=True)
        PackOrder.objects.filter(pk=order.pk).update(returned_at=timezone.now())
        self.refused(self.enter(order), 409, "wrong_status")

    def test_another_site(self):
        _, _, order, _ = self.other_site()
        res = self.enter(order)
        self.assertEqual(res.status_code, 404)

    def test_a_non_owner_on_the_santé_dashboard(self):
        order = self.order(shipped=True)
        res = self.o(f"pack/orders/{order.public_id}/registration-entry/", token=self.buyer_token, **FORM)
        self.assertEqual(res.status_code, 404)
        self.assertFalse(SanteRegistration.objects.exists())

    def test_the_other_owners_order_on_the_santé_dashboard(self):
        _, order, _, token, _ = self.ben()
        res = self.o(f"pack/orders/{order.public_id}/registration-entry/", token=self.token, **FORM)
        self.assertEqual(res.status_code, 404)

    def test_an_unknown_body_key_is_refused(self):
        order = self.order(shipped=True)
        self.assertEqual(self.enter(order, extra="x").status_code, 400)  # dash schema: forbid


class MemberPathTests(EntryCase):
    def test_the_member_form_still_works_on_the_same_order(self):
        order = self.order(shipped=True)
        reg = registration.submit_details(
            self.site, order.member, date_of_birth="1990-05-17", desired_username="mariasantos1",
            alternate_username="mariasantos2")
        self.assertEqual(reg.status, "ready_to_register")
        event = SanteRegistrationEvent.objects.get(edge="T4")
        self.assertEqual((event.actor_type, event.reason_code), ("member", "buyer"))
