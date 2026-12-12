"""ORDERS-ADD-SHIPPING-DETAILS / ORDERS-ADD-SHIPPING-WHO (Coach Ed, 2026-12-05): the owner (dashboard route) and the
member the order is credited to (sales route) add the shipping details for a buyer who gave none."""
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.pack import constants as PC, order_state
from apps.pack.models import PackOrder, PackOrderEvent
from apps.pack.tests.owner_base import ADD_ADDRESS, registered_order as make_order


class OwnerAddressRouteTests(OwnerOrdersCase):
    def test_owner_adds_through_the_dashboard_route_with_the_owner_label(self):
        order, _ = make_order(self.site, status=PC.VERIFIED, address=False)
        res = self.o(f"pack/orders/{order.public_id}/address/", state_version=order.state_version, **ADD_ADDRESS)
        self.assertEqual(res.status_code, 200, res.content)
        order.refresh_from_db()
        self.assertTrue(order_state.can_book(order))
        event = PackOrderEvent.objects.get(order=order, kind=PC.EVENT_ADDRESS_ADDED)
        self.assertEqual(event.actor_label, "Olive Owner (Santé Dashboard)")

    def test_a_non_owner_member_is_refused_with_the_plain_404(self):
        order, _ = make_order(self.site, status=PC.VERIFIED, address=False)
        PackOrder.objects.filter(pk=order.pk).update(referred_by=self.buyer)
        res = self.o(f"pack/orders/{order.public_id}/address/", token=self.buyer_token,
                     state_version=order.state_version, **ADD_ADDRESS)
        self.assertEqual(res.status_code, 404)
        order.refresh_from_db()
        self.assertFalse(order.delivery_address)
