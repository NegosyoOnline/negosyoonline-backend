"""The January Stock-Up Sale and the January canister pack on one site, side by side (ClickUp z8uq9mywgt). Each
has its own ShopCampaignStock row: the sale's shaker is january_2027 / GIFT-SHAKER, the pack's canister with its
shaker is pack_2027 / PACK-CANISTER. Both are sold through their storefront routes; Xendit is the fake."""
from datetime import datetime
from unittest import mock, skipUnless

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TransactionTestCase, override_settings

from apps.billing.tests.base import make_live_subscription
from apps.members import services as members, sessions
from apps.members.models import Member
from apps.members.tests.test_concurrency import run_together
from apps.pack import constants as PC, offer, placement as pack_placement
from apps.pack.models import PackOrder
from apps.pack.tests import test_concurrency
from apps.pack.tests.base import PNG, PackTestCase
from apps.pack.tests.test_january_offer import BOXES_ITEM, CANISTER, CANISTER_ITEM, OfferMixin
from apps.pack.tests.xendit_base import FERNET_KEY, XenditPackCase, give_key
from apps.payments import fake_xendit
from apps.sante.tests.agreement_helpers import make_master, make_operator, published
from apps.shop import placement, sale_order, sale_stock
from apps.shop.models import ShopCampaignStock, ShopOrder
from apps.shop.tests.base import MANILA_ADDRESS
from apps.shop.tests.test_sale_january import (
    A_NAME, BOX, CAN, DURING, JAN, SHAKER, A, JanuaryCase, lines,
)
from apps.sites.models import Site

PRICE_A = 177600
START = {BOX: 100, CAN: 100, SHAKER: 50}


def pack_clock():
    return mock.patch("apps.pack.constants.sale_clock", return_value=datetime.fromisoformat(DURING))


@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True, SANTE_AGREEMENT_ENABLED=True,
)
class JanuaryPackAndSaleTests(JanuaryCase):
    stock = OfferMixin.stock  # the pack's count; `left` stays the sale's, as in JanuaryCase
    contact_fields, place_xendit = PackTestCase.contact_fields, XenditPackCase.place_xendit
    invoice_of, pack_webhook = XenditPackCase.invoice_of, XenditPackCase.webhook

    def setUp(self):
        super().setUp()
        operator = make_operator()
        make_master(operator)
        self.version = published(operator)
        clock = pack_clock()
        clock.start()
        self.addCleanup(clock.stop)
        self.buyers = 0

    # -- the two products
    def buy_pack(self, contents=CANISTER):
        """A new buyer's pack order through the checkout routes: the response."""
        self.buyers += 1
        fields = self.contact_fields(mobile=f"0918000000{self.buyers}", email=f"pack{self.buyers}@buyer.test")
        token = self.post("checkout/contact/", **fields).json()["token"]
        with self.captureOnCommitCallbacks(execute=True):
            return self.place_xendit(token, contents=contents)

    def pack(self, contents=CANISTER):
        response = self.buy_pack(contents)
        self.assertEqual(response.status_code, 200, response.content)
        return PackOrder.objects.get(order_number=response.json()["order_number"])

    def bundle(self, key):
        return self.placed(lines(a=1), key=key)[1]

    def counts(self):
        """(the sale's rows, the pack's count)"""
        return self.left(), offer.packs_left(self.site)

    def with_shaker(self):
        return [("JAN-A-S", A_NAME, 1, PRICE_A), (SHAKER, "FREE Shaker", 1, 0)]

    def send_pack(self, order, status):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.pack_webhook(order, status)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()

    # -- tests
    def test_each_order_lowers_only_its_own_row(self):
        self.stock(5)
        order = self.bundle("b1")
        self.assertEqual(self.rows(order), self.with_shaker())
        self.assertEqual(self.counts(), ({BOX: 94, CAN: 100, SHAKER: 49}, 5))
        pack = self.pack()
        self.assertEqual((pack.contents, pack.price_centavos, PC.item_of(pack.package, pack.contents)),
                         (CANISTER, 148800, CANISTER_ITEM))
        self.assertEqual(self.counts(), ({BOX: 94, CAN: 100, SHAKER: 49}, 4))

    def test_one_running_out_leaves_the_other_as_it_was(self):
        self.stock(2)
        self.set_stock({SHAKER: 0})
        order = self.bundle("no-shaker")
        self.assertEqual((self.rows(order), order.total_centavos), ([(A, A_NAME, 1, PRICE_A)], PRICE_A))
        pack = self.pack()
        self.assertEqual((pack.contents, pack.price_centavos), (CANISTER, 148800))
        self.assertEqual(self.counts(), ({BOX: 94, CAN: 100, SHAKER: 0}, 1))

        self.stock(0)
        self.set_stock({SHAKER: 3})
        boxes = self.pack(contents="boxes")
        self.assertEqual((boxes.contents, PC.item_of(boxes.package, boxes.contents)), ("", BOXES_ITEM))
        self.assertEqual(self.rows(self.bundle("with-shaker")), self.with_shaker())
        self.assertEqual(self.counts(), ({BOX: 88, CAN: 100, SHAKER: 2}, 0))

    def test_mixed_orders_until_both_run_out_never_go_below_zero(self):
        self.stock(1)
        self.set_stock({SHAKER: 2})
        shaker_offer = self.quote(lines(a=1)).json()["fingerprint"]
        late = self.pack()
        self.send_pack(late, "EXPIRED")  # its canister is back; someone else takes it below
        self.assertEqual(self.counts(), ({**START, SHAKER: 2}, 1))
        self.bundle("b1")
        self.pack()
        self.assertEqual(self.counts(), ({BOX: 94, CAN: 100, SHAKER: 1}, 0))
        self.assertEqual(self.buy_pack().status_code, 409)
        self.bundle("b2")
        self.assertEqual(self.counts(), ({BOX: 88, CAN: 100, SHAKER: 0}, 0))
        self.assertEqual(self.error(self.place_as(self.buyer, lines(a=1), key="b3", fingerprint=shaker_offer)),
                         (409, "prices_changed"))
        self.pack(contents="boxes")
        with self.assertLogs("apps.pack.offer", "WARNING"):  # paid late with none left
            self.send_pack(late, "PAID")
        self.assertEqual((late.contents, offer.holds(late)), (CANISTER, False))
        self.assertEqual(self.counts(), ({BOX: 88, CAN: 100, SHAKER: 0}, 0))

    def test_an_expired_order_gives_back_only_to_its_own_row_once(self):
        self.stock(1)
        self.set_stock({SHAKER: 1})
        order, pack = self.bundle("b1"), self.pack()
        self.assertEqual(self.counts(), ({BOX: 94, CAN: 100, SHAKER: 0}, 0))
        for _ in range(2):
            self.send_pack(pack, "EXPIRED")
        self.assertFalse(offer.give_back(pack))
        self.assertEqual(self.counts(), ({BOX: 94, CAN: 100, SHAKER: 0}, 1))
        for _ in range(2):
            self.webhook(order, "EXPIRED")
        self.assertFalse(sale_stock.release(order))
        self.assertEqual(self.counts(), ({**START, SHAKER: 1}, 1))


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(
    XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY,
    SALE_1212_TEST_NOW=DURING, SALE_1212_ALLOW_TEST_NOW=True,
    PACK_ENABLED=True, MEMBERS_ENABLED=True, SANTE_AGREEMENT_ENABLED=True, PAYMENT_METHODS_ENABLED=True,
    BILLING_ENABLED=True,
)
class JanuaryPackAndSaleConcurrencyTests(TransactionTestCase):
    token, data = test_concurrency.PackConcurrencyTests.token, test_concurrency.PackConcurrencyTests.data
    set_up_pack = test_concurrency.PackConcurrencyTests.setUp

    def setUp(self):
        self.set_up_pack()
        fake_xendit.reset()
        give_key(self.site)
        override = override_settings(SALE_1212_SITE_PUBLIC_IDS=self.site.public_id)
        override.enable()
        self.addCleanup(override.disable)
        for code, units in ((CAN, 100), (BOX, 100), (SHAKER, 1)):
            ShopCampaignStock.objects.create(site=self.site, campaign=JAN.key, component_code=code, units_left=units)
        offer.set_packs(self.site, 1)

    def test_one_bundle_and_two_packs_for_the_last_ones_at_once(self):
        member = members.create_member(
            self.site, full_name="Lola", mobile="09181234567", email="lola@buyer.test", email_state="pending",
            delivery_address=None)
        Member.objects.filter(pk=member.pk).update(source="distributor_claim", membership_type="distributor")
        session = sessions.create_session(self.site, member)[1]
        fingerprint = sale_order.quote_cart(JAN, self.site, lines(a=1), session)["fingerprint"]
        buyers = [self.token("09171234567", "maria@buyer.test"), self.token("09170000002", "juan@buyer.test")]

        def bundle():
            return sale_order.place(
                JAN, Site.objects.get(pk=self.site.pk), lines=lines(a=1), token=session, address=MANILA_ADDRESS,
                receiver={"receiver_name": "Lola", "receiver_mobile": "09181234567",
                          "contact_email": "lola@buyer.test"},
                fingerprint=fingerprint, submit_key="bundle")

        def pack(token, raw):
            return pack_placement.place_pack_order(
                Site.objects.get(pk=self.site.pk), token, raw, submit_key="k", data=self.data(),
                upload=SimpleUploadedFile("p.png", PNG, content_type="image/png"), contents=CANISTER)

        with pack_clock():
            results = run_together(bundle, *[lambda b=b: pack(*b) for b in buyers])
        self.assertIsInstance(results[0], placement.Placed, results)
        self.assertEqual(sum(isinstance(r, pack_placement.Placed) for r in results[1:]), 1, results)
        self.assertEqual([r.code for r in results[1:] if not isinstance(r, pack_placement.Placed)],
                         ["offer_changed"], results)
        self.assertEqual((ShopOrder.objects.count(), list(PackOrder.objects.values_list("contents", flat=True))),
                         (1, [CANISTER]))
        self.assertEqual((sale_stock.units_left(self.site, JAN), offer.packs_left(self.site)),
                         ({BOX: 94, CAN: 100, SHAKER: 0}, 0))
        cache.clear()
