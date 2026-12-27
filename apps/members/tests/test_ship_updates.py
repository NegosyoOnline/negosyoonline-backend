"""ClickUp z8uq9mte73 (SHIP-UPDATES, gap 4): every path that marks a Santé order shipped or delivered sends the buyer's
email exactly once after commit (pack: only while PACK_SHIPPING_ENABLED; shop: as before), none on a correction or a
re-run, none to another site's buyer, and the J&T public tracking link only when the courier is J&T."""
import io

from django.core import mail
from django.test import override_settings
from openpyxl import Workbook

from apps.common.testing import eager_tasks
from apps.members.tests.test_owner_jnt_import import make_xlsx
from apps.members.tests.test_owner_jnt_status import make_file
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.pack import constants as PC, fulfillment, jnt_import, jnt_status
from apps.pack.tests.owner_base import registered_order as pack_order
from apps.shop import constants as SC, review
from apps.shop.tests.owner_base import make_order as shop_order

URL = "https://www.jtexpress.ph/trajectoryQuery?waybillNo="


def sent(category=None):
    return [m for m in mail.outbox if category is None or m.subject.startswith(category)]


@override_settings(PACK_SHIPPING_ENABLED=True)
class ShipUpdateCase(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        mail.outbox.clear()

    def run_commit(self, fn, *a, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return fn(*a, **kw)

    def pack_ship(self, order, courier="jnt", tracking="JT123"):
        return self.run_commit(
            fulfillment.record_shipment, self.account, self.site, order.pk, state_version=order.state_version,
            courier=courier, tracking_number=tracking,
        )

    def shop_ship(self, order, courier="jnt", tracking="JT123"):
        return self.run_commit(
            review.ship, self.account, self.site, order.pk, state_version=order.state_version, courier=courier,
            tracking_no=tracking,
        )


@eager_tasks
class ManualPathTests(ShipUpdateCase):
    def test_pack_ship_once_with_jnt_link_and_correction_sends_nothing(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        order = self.pack_ship(order)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"Tracking number: JT123\nTrack your parcel: {URL}JT123\nShipped on:", mail.outbox[0].body)
        self.run_commit(
            fulfillment.correct_shipment, self.account, self.site, order.pk, state_version=order.state_version,
            courier="jnt", tracking_number="JT999",
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_pack_ship_other_courier_has_no_link(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        self.pack_ship(order, courier="lbc", tracking="LBC1")
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("Track your parcel", mail.outbox[0].body)
        self.assertNotIn("jtexpress", mail.outbox[0].body)

    def test_pack_deliver_once(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        order = self.pack_ship(order)
        mail.outbox.clear()
        self.run_commit(fulfillment.confirm_delivery, self.account, self.site, order.pk, state_version=order.state_version)
        self.assertEqual([m.subject for m in mail.outbox], [f"Your order {order.order_number} was delivered"])

    def test_shop_ship_once_with_jnt_link_and_correction_sends_nothing(self):
        order, _ = shop_order(self.site, status=SC.VERIFIED)
        order = self.shop_ship(order)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"Courier: J&T Express. Tracking number: JT123. Track your parcel: {URL}JT123", mail.outbox[0].body)
        self.run_commit(
            review.correct_shipment, self.account, self.site, order.pk, state_version=order.state_version,
            courier="jnt", tracking_no="JT999",
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_shop_ship_other_courier_has_no_link(self):
        order, _ = shop_order(self.site, status=SC.VERIFIED)
        self.shop_ship(order, courier="lbc", tracking="LBC1")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Courier: LBC. Tracking number: LBC1.", mail.outbox[0].body)
        self.assertNotIn("Track your parcel", mail.outbox[0].body)

    def test_shop_deliver_once(self):
        order, _ = shop_order(self.site, status=SC.VERIFIED)
        order = self.shop_ship(order)
        mail.outbox.clear()
        self.run_commit(review.deliver, self.account, self.site, order.pk, state_version=order.state_version)
        self.assertEqual([m.subject for m in mail.outbox], [f"Your order {order.order_number} was delivered"])

    def test_pack_switch_off_sends_nothing(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        order = self.pack_ship(order)
        mail.outbox.clear()
        with override_settings(PACK_SHIPPING_ENABLED=False):
            self.run_commit(fulfillment.confirm_delivery, self.account, self.site, order.pk, state_version=order.state_version)
            other, _ = pack_order(self.site, status=PC.VERIFIED)
            self.pack_ship(other)
        self.assertEqual(mail.outbox, [])


class JntImportPathTests(ShipUpdateCase):
    def upload(self, remarks, tracking):
        with self.captureOnCommitCallbacks(execute=True):
            return jnt_import.import_tracking(self.site, self.account, "Test", make_xlsx(remarks, tracking))

    def test_import_ships_pack_and_shop_once_with_links_and_a_rerun_sends_nothing(self):
        pack, _ = pack_order(self.site, status=PC.VERIFIED)
        shop, _ = shop_order(self.site, status=SC.VERIFIED)
        remarks = [f"{pack.order_number} - x", f"{shop.order_number} - x"]
        out = self.upload(remarks, ["JT111", "JT222"])
        self.assertEqual(len(out["updated"]), 2, out)
        self.assertEqual(len(mail.outbox), 2)
        bodies = " ".join(m.body for m in mail.outbox)
        self.assertIn(f"{URL}JT111", bodies)
        self.assertIn(f"{URL}JT222", bodies)
        mail.outbox.clear()
        again = self.upload(remarks, ["JT111", "JT222"])
        self.assertEqual(again["updated"], [])
        self.assertEqual(mail.outbox, [])

    def test_import_with_pack_switch_off_ships_nothing_and_sends_nothing(self):
        pack, _ = pack_order(self.site, status=PC.VERIFIED)
        with override_settings(PACK_SHIPPING_ENABLED=False):
            out = self.upload([f"{pack.order_number} - x"], ["JT1"])
        self.assertEqual(out["updated"], [])
        self.assertEqual(mail.outbox, [])

    def test_import_never_ships_or_emails_another_sites_order(self):
        _site, other_pack, _sub, _token, other_shop = self.ben()
        mail.outbox.clear()
        out = self.upload([f"{other_pack.order_number} - x", f"{other_shop.order_number} - x"], ["A1", "A2"])
        self.assertEqual(out["updated"], [])
        self.assertEqual(mail.outbox, [])


@eager_tasks
class JntStatusPathTests(ShipUpdateCase):
    def process(self, rows, apply=True):
        with self.captureOnCommitCallbacks(execute=True):
            return jnt_status.process(self.site, self.account, "Test", make_file(rows), apply=apply)

    def test_status_file_delivered_once_pack_and_shop_and_a_rerun_sends_nothing(self):
        pack, _ = pack_order(self.site, status=PC.VERIFIED)
        pack = self.pack_ship(pack)
        shop, _ = shop_order(self.site, status=SC.VERIFIED)
        shop = self.shop_ship(shop)
        mail.outbox.clear()
        rows = [[pack.order_number, pack.tracking_number, "Delivered", None], [shop.order_number, shop.tracking_no, "Delivered", None]]
        out = self.process(rows, apply=False)
        self.assertEqual(mail.outbox, [])  # a preview writes and sends nothing
        out = self.process(rows)
        self.assertEqual(out["counts"]["delivered"], 2, out)
        self.assertEqual(sorted(m.subject for m in mail.outbox), sorted(
            f"Your order {n} was delivered" for n in (pack.order_number, shop.order_number)))
        mail.outbox.clear()
        again = self.process(rows)
        self.assertEqual(again["counts"]["unchanged"], 2, again)
        self.assertEqual(mail.outbox, [])

    def test_status_file_rts_sends_nothing(self):
        pack, _ = pack_order(self.site, status=PC.VERIFIED)
        pack = self.pack_ship(pack)
        mail.outbox.clear()
        self.process([[pack.order_number, pack.tracking_number, "RTS", None]])
        self.assertEqual(mail.outbox, [])
