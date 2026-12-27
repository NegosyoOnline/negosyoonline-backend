"""ClickUp z8uq9myrw8 (DELIVERY-STATUS-UPLOAD-UX): a 60-row status file applies without waiting for any email; each
"delivered" notice is queued for the worker once, on commit."""
from unittest import mock

from django.core import mail
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.members.tests.test_owner_jnt_status import make_file, pack_row, shop_row
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.notifications import services, tasks
from apps.pack import constants as PC, fulfillment, jnt_status, notices as pack_notices
from apps.pack.tests.owner_base import make_order as pack_order
from apps.shop import constants as SC, notices as shop_notices, review as shop_review
from apps.shop.tests.owner_base import make_order as shop_order

PAIRS = 30  # 30 pack and 30 shop rows: 45 to deliver, 15 returned (RTS sends no notice)


@override_settings(PACK_SHIPPING_ENABLED=True)
class ApplyNoticeTests(OwnerOrdersCase):
    def shipped_pack(self):
        return pack_order(self.site, status=PC.VERIFIED, shipped=True)[0]

    def shipped_shop(self):
        return shop_order(self.site, status=SC.VERIFIED, shipped=True)[0]

    def mixed_file(self):
        rows, delivered = [], []
        for i in range(PAIRS):
            p, s = self.shipped_pack(), self.shipped_shop()
            rows.append(pack_row(p, "Delivered"))
            delivered.append(("pack", p.pk))
            rows.append(shop_row(s, "Delivered" if i % 2 else "RTS"))
            if i % 2:
                delivered.append(("shop", s.pk))
        return make_file(rows), delivered

    def apply(self, data):
        return jnt_status.process(self.site, self.site.account, "owner", data, apply=True)

    def queued(self):
        return mock.patch.object(tasks.order_delivered_notice, "delay")

    def test_60_row_apply_queues_each_notice_once_and_sends_nothing_in_the_request(self):
        data, delivered = self.mixed_file()
        mail.outbox.clear()
        with self.queued() as delay, mock.patch.object(services, "_deliver") as send:
            with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
                result = self.apply(data)
        self.assertEqual(result["counts"], {"delivered": 45, "returned": 15, "unchanged": 0, "skipped": 0, "blank": 0})
        self.assertEqual(sorted(c.args for c in delay.call_args_list), sorted(delivered))
        send.assert_not_called()
        self.assertEqual(mail.outbox, [])
        # two bulk lookups plus lock, save and event for each row (and the test transaction's savepoints)
        self.assertLessEqual(len(queries), 6 * 2 * PAIRS)

        with self.queued() as delay, CaptureQueriesContext(connection) as queries:
            with self.captureOnCommitCallbacks(execute=True):
                again = self.apply(data)
        self.assertEqual(again["counts"], {"delivered": 0, "returned": 0, "unchanged": 60, "skipped": 0, "blank": 0})
        delay.assert_not_called()
        self.assertEqual(len(queries), 2)

    def test_nothing_is_queued_when_the_delivery_rolls_back(self):
        p, s = self.shipped_pack(), self.shipped_shop()
        with self.queued() as delay, self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    fulfillment.confirm_delivery(self.site.account, self.site, p.pk, state_version=p.state_version)
                    shop_review.deliver(
                        self.site.account, self.site, s.pk, state_version=s.state_version,
                        delivered_on=shop_review.today(),
                    )
                    raise RuntimeError("roll back")
            except RuntimeError:
                pass
        delay.assert_not_called()

    def test_worker_task_sends_the_same_email_as_the_notice(self):
        p, s = self.shipped_pack(), self.shipped_shop()
        with self.queued(), self.captureOnCommitCallbacks(execute=True):
            self.apply(make_file([pack_row(p, "Delivered"), shop_row(s, "Delivered")]))
        for kind, order, direct in (("pack", p, pack_notices.order_delivered), ("shop", s, shop_notices.order_delivered)):
            mail.outbox.clear()
            direct(order.pk)
            tasks.order_delivered_notice(kind, order.pk)
            first, second = mail.outbox
            for field in ("subject", "body", "from_email", "to", "reply_to"):
                self.assertEqual(getattr(second, field), getattr(first, field), f"{kind} {field}")

    def test_a_failed_send_in_the_worker_is_logged_not_raised(self):
        p = self.shipped_pack()
        with self.queued(), self.captureOnCommitCallbacks(execute=True):
            self.apply(make_file([pack_row(p, "Delivered")]))
        with mock.patch.object(services, "_deliver", side_effect=OSError("down")), self.assertLogs(level="ERROR"):
            tasks.order_delivered_notice("pack", p.pk)

    def test_sends_inline_when_the_queue_is_down(self):
        p, s = self.shipped_pack(), self.shipped_shop()
        mail.outbox.clear()
        with mock.patch.object(tasks.order_delivered_notice, "delay", side_effect=OSError("broker down")):
            with self.assertLogs(level="ERROR"), self.captureOnCommitCallbacks(execute=True):
                self.apply(make_file([pack_row(p, "Delivered"), shop_row(s, "Delivered")]))
        self.assertEqual(len(mail.outbox), 2)
