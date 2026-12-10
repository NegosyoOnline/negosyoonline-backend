"""ORDERS-ONLY-PAID for the Shop (ClickUp z8uq9mrmax; mirrors the pack rule): the Subscriber never lists, counts or
opens a Xendit order that is not paid. The buyer's own orders are untouched."""
from datetime import timedelta

from django.utils import timezone

from apps.billing import meters
from apps.common.errors import ApiError
from apps.members.models import Member
from apps.shop import api_owner as shop, constants as C
from apps.shop.tests.base import ShopTestCase
from apps.shop.tests.owner_base import OwnerTestCase, make_order

UNPAID = (C.AWAITING_XENDIT, C.XENDIT_EXPIRED, C.XENDIT_MISMATCH, C.XENDIT_CLOSED)


class OwnerOnlyPaidTests(OwnerTestCase):
    def setUp(self):
        super().setUp()
        self.hidden = [make_order(self.site, status=s, method=C.XENDIT)[0] for s in UNPAID]
        self.paid_xendit = make_order(self.site, status=C.VERIFIED, method=C.XENDIT)[0]
        self.bank = make_order(self.site, status=C.PENDING_REVIEW)[0]

    def ids(self, filter="all"):
        return {r["id"] for r in shop.list_orders(self.site, filter)["orders"]}

    def test_list_hides_unpaid_xendit_and_shows_the_rest(self):
        ids = self.ids()
        for order in self.hidden:
            self.assertNotIn(order.public_id, ids)
        self.assertEqual(ids, {self.paid_xendit.public_id, self.bank.public_id})

    def test_filters_agree_with_the_list(self):
        self.assertEqual(self.ids("to_review"), {self.bank.public_id})
        self.assertEqual(self.ids("to_ship"), {self.paid_xendit.public_id})
        self.assertEqual(self.ids("shipped"), set())
        self.assertEqual(self.ids("cancelled"), set())

    def test_detail_of_a_hidden_order_is_404_and_visible_ones_open(self):
        for order in self.hidden:
            with self.assertRaises(ApiError) as caught:
                shop.order_out(self.site, order.public_id)
            self.assertEqual(caught.exception.status, 404)
        for order in (self.paid_xendit, self.bank):
            self.assertEqual(shop.order_out(self.site, order.public_id)["id"], order.public_id)

    def test_writes_on_a_hidden_order_are_404(self):
        order = self.hidden[0]
        with self.assertRaises(ApiError):
            shop.cancel_order(self.site.account, self.site, order.public_id, order.state_version, "x")

    def test_billing_order_meter_counts_only_visible(self):
        now = timezone.now()
        self.assertEqual(meters.orders_in(self.site, now - timedelta(days=1), now + timedelta(days=1)), 2)


class BuyerKeepsOwnAwaitingOrderTests(ShopTestCase):
    def test_buyer_list_still_shows_the_awaiting_order(self):
        member = self.member(email="aff@example.test", mobile="09181234567", name="Ana Affiliate")
        Member.objects.filter(pk=member.pk).update(membership_type="affiliate")
        order, _ = make_order(self.site, status=C.AWAITING_XENDIT, method=C.XENDIT, member=member)
        response = self.post("member/shop/orders/", token=self.token(member))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([o["id"] for o in response.json()["orders"]], [order.public_id])
