"""z8uq9n2dy1: an overseas mobile never pre-fills the delivery form's receiver number. The forms keep the last ten
digits after +63, so it would become somebody else's Philippine number, and the J&T file would carry it."""
from apps.members.models import Member
from apps.pack import constants as C, panels
from apps.pack.models import PackOrder, SanteRegistration
from apps.pack.tests.owner_base import OwnerTestCase, make_order
from apps.pack.tests.test_onboarding import OnboardingCase

OVERSEAS = "+971501234567"  # made up
HELD = "+639181112222"
PARTIAL = {"line": "12 Rizal St", "city": "Naga City"}  # an address with no receiver number of its own


class OwnerAndPanelPrefillTests(OwnerTestCase):
    def setUp(self):
        super().setUp()
        self.order, _ = make_order(self.site, status=C.VERIFIED, address=False)
        self.member = self.order.member
        self.ph = self.member.mobile

    def set_member(self, **values):
        Member.objects.filter(pk=self.member.pk).update(**values)
        self.member.refresh_from_db()

    def owner_prefills(self):
        """(the Add shipping details prefill, the registration entry's prefill) of the owner order detail."""
        detail = self.get(self.url(f"{self.order.public_id}/")).json()
        return detail["address_prefill"], detail["registration_entry"]["prefill"]["delivery_address"]

    def panel_prefill(self):
        SanteRegistration.objects.update_or_create(
            site=self.site, member=self.member, defaults={"pack_order": self.order, "status": "awaiting_buyer_details"})
        self.member.refresh_from_db()
        return panels.registration_panel(self.member)["address_prefill"]

    def receivers(self):
        add, entry = self.owner_prefills()
        return [add["receiver_mobile"], entry["receiver_mobile"], self.panel_prefill()["receiver_mobile"]]

    def test_an_overseas_member_mobile_leaves_the_receiver_mobile_blank(self):
        self.set_member(mobile=OVERSEAS)
        self.assertEqual(self.receivers(), ["", "", ""])

    def test_a_partial_held_address_does_not_bring_the_overseas_mobile_back(self):
        self.set_member(mobile=OVERSEAS, delivery_address=PARTIAL)
        self.assertEqual(self.receivers(), ["", "", ""])

    def test_an_overseas_number_that_reads_as_philippine_without_its_plus_is_blank(self):
        self.set_member(mobile="+9601234567")  # made up: Maldives, ten digits starting with 9
        self.assertEqual(self.receivers(), ["", "", ""])

    def test_a_held_overseas_receiver_number_is_blank_and_not_replaced(self):
        self.set_member(delivery_address={**PARTIAL, "receiver_mobile": OVERSEAS})
        self.assertEqual(self.receivers(), ["", "", ""])

    def test_a_held_philippine_number_in_another_form_is_kept_as_held(self):
        self.set_member(delivery_address={**PARTIAL, "receiver_mobile": "09181112222"})
        self.assertEqual(self.receivers(), ["09181112222"] * 3)

    def test_a_philippine_mobile_pre_fills_as_before(self):
        self.assertEqual(self.receivers(), [self.ph, self.ph, self.ph])

    def test_a_held_philippine_receiver_number_is_kept_for_an_overseas_member(self):
        self.set_member(mobile=OVERSEAS, delivery_address={**PARTIAL, "receiver_mobile": HELD})
        self.assertEqual(self.receivers(), [HELD, HELD, HELD])


class OnboardingPrefillTests(OnboardingCase):
    """The buyer's address step after payment (onboarding/state/)."""

    def receiver(self, member_mobile=None, **order_address):
        token = self.placed_token()
        order = PackOrder.objects.get()
        PackOrder.objects.filter(pk=order.pk).update(delivery_address=order_address)
        if member_mobile:
            Member.objects.filter(pk=order.member_id).update(mobile=member_mobile)
        return self.state(token)["address"]["receiver_mobile"], Member.objects.get(pk=order.member_id).mobile

    def test_overseas_with_no_order_address_is_blank(self):
        self.assertEqual(self.receiver(OVERSEAS)[0], "")

    def test_overseas_with_an_order_address_lacking_a_receiver_number_is_blank(self):
        self.assertEqual(self.receiver(OVERSEAS, **PARTIAL)[0], "")

    def test_philippine_is_unchanged(self):
        shown, own = self.receiver(**PARTIAL)
        self.assertEqual(shown, own)

    def test_the_order_addresss_own_receiver_number_is_kept(self):
        self.assertEqual(self.receiver(OVERSEAS, **PARTIAL, receiver_mobile=HELD)[0], HELD)
