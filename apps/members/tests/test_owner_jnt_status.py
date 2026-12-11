"""ClickUp z8uq9mt6n0: the J&T daily status file (apps/pack/jnt_status.py),
POST /storefront/v1/member/owner/jnt-status-export/ and jnt-status-upload/."""
import io
from datetime import date, timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import BASE, HOST, SECRET, OwnerOrdersCase
from apps.pack import constants as PC, jnt_status
from apps.pack.models import PackOrder
from apps.pack.tests.owner_base import make_order as pack_order
from apps.shop import constants as SC
from apps.shop.models import ShopOrder
from apps.shop.tests.owner_base import make_order as shop_order

HEADER = list(jnt_status.COLUMNS)


def make_file(rows, header=HEADER, sheet="Shipped"):
    """rows: [order#, tracking, new status, delivered on] -> a workbook shaped like the download."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(header)
    for number, tracking, status, day in rows:
        ws.append([number, "", "", "", "", tracking, None, "Shipped", status, day])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pack_row(o, status=None, day=None):
    return [o.order_number, o.tracking_number, status, day]


def shop_row(o, status=None, day=None):
    return [o.order_number, o.tracking_no, status, day]


@override_settings(PACK_SHIPPING_ENABLED=True)
class StatusFileTests(OwnerOrdersCase):
    def export(self, **kw):
        return self.o("jnt-status-export/", **kw)

    def upload(self, data, apply=False, token=None, host=HOST, name="s.xlsx"):
        body = {"host": host, "token": self.token if token is None else token, "file": SimpleUploadedFile(name, data),
                "apply": "true" if apply else "false"}
        return self.client.post(BASE + "jnt-status-upload/", body, secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def shipped_pack(self):
        return pack_order(self.site, status=PC.VERIFIED, shipped=True)[0]

    def shipped_shop(self):
        return shop_order(self.site, status=SC.VERIFIED, shipped=True)[0]

    # -- download

    def test_download_lists_exactly_the_shipped_card_oldest_first(self):
        p = self.shipped_pack()
        s = self.shipped_shop()  # shipped yesterday: oldest
        pack_order(self.site, status=PC.VERIFIED)  # ready
        pack_order(self.site, status=PC.VERIFIED, delivered=True)
        returned = self.shipped_pack()
        PackOrder.objects.filter(pk=returned.pk).update(returned_at=timezone.now())
        pack_order(self.site, status=PC.REJECTED)
        pack_order(self.site, status=PC.PENDING_REVIEW)
        shop_order(self.site, status=SC.VERIFIED)  # to ship
        shop_order(self.site, status=SC.VERIFIED, shipped=True, delivered=True)
        shop_returned = self.shipped_shop()
        ShopOrder.objects.filter(pk=shop_returned.pk).update(returned_at=timezone.now())
        shop_order(self.site, status=SC.CANCELLED)
        _, other_pack, _, _, other_shop = self.ben()
        r = self.export()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], jnt_status.CONTENT_TYPE)
        self.assertEqual(r["Content-Disposition"], f'attachment; filename="shipped-orders-{jnt_status.fulfillment.manila_today().isoformat()}.xlsx"')
        self.assertEqual(r["X-Order-Count"], "2")
        ws = load_workbook(io.BytesIO(r.content)).active
        self.assertEqual(ws.title, "Shipped")
        rows = list(ws.iter_rows(values_only=True))
        self.assertEqual(list(rows[0]), HEADER)
        self.assertEqual([x[0] for x in rows[1:]], [s.order_number, p.order_number])
        self.assertEqual(rows[1][1:5], (s.receiver_name, s.receiver_name, rows[1][3], "J&T"))
        self.assertEqual(rows[1][5], "T123")
        self.assertEqual(rows[2][5], "LBC123456")
        self.assertEqual(rows[2][4], "LBC")
        self.assertEqual(rows[2][6].date(), p.shipped_on)
        self.assertEqual(rows[1][7], "Shipped")
        self.assertEqual((rows[1][8], rows[1][9], rows[2][8], rows[2][9]), (None, None, None, None))
        self.assertNotIn(other_pack.order_number, [x[0] for x in rows])

    def test_nothing_shipped_is_422(self):
        pack_order(self.site, status=PC.VERIFIED)
        r = self.export()
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["message"], "There are no Shipped orders to download.")

    def test_owner_only_and_site_scoped(self):
        self.shipped_pack()
        ben_site, *_ = self.ben()
        ben_token = sessions.create_session(ben_site, Member.objects.get(site=ben_site, full_name="Ben Owner"))[1]
        for kw in ({"token": ""}, {"token": "nope"}, {"token": self.buyer_token}, {"token": ben_token}, {"host": "nowhere.negosyotest.com"}):
            r = self.export(**kw)
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), kw)
            r = self.upload(make_file([]), **{k: v for k, v in kw.items()})
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), kw)

    # -- upload

    def test_preview_writes_nothing_and_apply_does(self):
        p, s = self.shipped_pack(), self.shipped_shop()
        today = jnt_status.fulfillment.manila_today()
        data = make_file([pack_row(p, "Delivered", today.isoformat()), shop_row(s, "rts")])
        before = (p.state_version, s.state_version)
        r = self.upload(data, apply=False)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertFalse(body["applied"])
        self.assertEqual(body["counts"], {"delivered": 1, "returned": 1, "unchanged": 0, "skipped": 0, "blank": 0})
        self.assertEqual(body["delivered"], [{"row": 2, "order": p.order_number, "delivered_on": today.isoformat()}])
        self.assertEqual(body["returned"], [{"row": 3, "order": s.order_number}])
        p.refresh_from_db(); s.refresh_from_db()
        self.assertEqual((p.state_version, s.state_version), before)
        self.assertIsNone(p.delivery_confirmed_at)
        self.assertIsNone(s.returned_at)
        r = self.upload(data, apply=True)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["applied"])
        self.assertEqual(r.json()["counts"]["delivered"], 1)
        p.refresh_from_db(); s.refresh_from_db()
        self.assertEqual((p.delivered_on, p.state_version), (today, before[0] + 1))
        self.assertIsNotNone(p.delivery_confirmed_at)
        self.assertIsNotNone(s.returned_at)
        self.assertEqual(s.state_version, before[1] + 1)
        ev = p.events.get(kind=PC.EVENT_DELIVERED)
        self.assertEqual(ev.new["source"], "status_file")
        self.assertEqual(ev.actor_label, "Olive Owner (Santé Dashboard)")
        self.assertTrue(s.events.filter(kind=SC.EVENT_RETURNED).exists())
        # Left Shipped: the next download is empty.
        self.assertEqual(self.export().status_code, 422)

    def test_delivered_date_from_cell_or_today_and_shop_delivery(self):
        p, s, p2 = self.shipped_pack(), self.shipped_shop(), self.shipped_pack()
        day = p.shipped_on
        data = make_file([pack_row(p, "DELIVERED", date(day.year, day.month, day.day)), shop_row(s, "Delivered"), pack_row(p2, "delivered", "")])
        r = self.upload(data, apply=True)
        self.assertEqual(r.json()["counts"]["delivered"], 3, r.json())
        p.refresh_from_db(); s.refresh_from_db(); p2.refresh_from_db()
        self.assertEqual(p.delivered_on, day)
        self.assertEqual(s.delivered_on, jnt_status.shop_review.today())
        self.assertEqual(p2.delivered_on, jnt_status.fulfillment.manila_today())

    def test_blank_is_no_change_and_status_aliases(self):
        a, b, c, d = (self.shipped_pack() for _ in range(4))
        data = make_file([pack_row(a, None), pack_row(b, "Returned"), pack_row(c, "Return to sender"), pack_row(d, "  rts ")])
        body = self.upload(data, apply=True).json()
        self.assertEqual(body["counts"], {"delivered": 0, "returned": 3, "unchanged": 0, "skipped": 0, "blank": 1})
        a.refresh_from_db()
        self.assertIsNone(a.returned_at)
        self.assertIsNone(a.delivery_confirmed_at)

    def test_skip_reasons_and_one_bad_row_never_blocks(self):
        ok = self.shipped_pack()
        bad_status = self.shipped_pack()
        changed = self.shipped_pack()
        future = self.shipped_pack()
        early = self.shipped_shop()
        ready, _ = pack_order(self.site, status=PC.VERIFIED)
        _, other_pack, _, _, other_shop = self.ben()
        dup = self.shipped_pack()
        tomorrow = jnt_status.fulfillment.manila_today() + timedelta(days=1)
        rows = [
            pack_row(ok, "Delivered"), pack_row(bad_status, "Lost"), [changed.order_number, "OTHER", "Delivered", None],
            pack_row(future, "Delivered", tomorrow.isoformat()), shop_row(early, "Delivered", (early.shipped_on - timedelta(days=1)).isoformat()),
            [ready.order_number, "", "RTS", None], [other_pack.order_number, "X", "RTS", None], [other_shop.order_number, "X", "RTS", None],
            ["SMP00000", "X", "RTS", None], pack_row(dup, "RTS"), pack_row(dup, "RTS"), ["---", "T", "RTS", None],
            pack_row(self.shipped_pack(), "RTS", "not a date"),
        ]
        rows[-1][3] = "not a date"
        rows[-1][2] = "Delivered"
        body = self.upload(make_file(rows), apply=True).json()
        reasons = {(x["row"], x["order"]): x["reason"] for x in body["skipped"]}
        self.assertEqual([x["order"] for x in body["delivered"]], [ok.order_number])
        self.assertEqual([x["order"] for x in body["returned"]], [dup.order_number])
        self.assertEqual(reasons[(3, bad_status.order_number)], "New status must be Delivered or RTS.")
        self.assertEqual(reasons[(4, changed.order_number)], "Tracking number changed since the download.")
        self.assertIn("not in the future", reasons[(5, future.order_number)])
        self.assertEqual(reasons[(6, early.order_number)], SC.MSG_SHIP_DATE_ORDER)
        self.assertEqual(reasons[(7, ready.order_number)], PC.MSG_NOT_SHIPPED)
        self.assertEqual(reasons[(8, other_pack.order_number)], "Order not found.")
        self.assertEqual(reasons[(9, other_shop.order_number)], "Order not found.")
        self.assertEqual(reasons[(10, "SMP00000")], "Order not found.")
        self.assertEqual(reasons[(12, dup.order_number)], "This order appears more than once in the file.")
        self.assertEqual(reasons[(13, "")], "No order number in Order #.")
        self.assertEqual(reasons[(14, body["skipped"][-1]["order"])], "Delivered on must be a date (YYYY-MM-DD).")
        self.assertIsNone(ShopOrder.objects.get(pk=early.pk).delivered_on)
        self.assertIsNone(PackOrder.objects.get(pk=other_pack.pk).returned_at)

    def test_ready_order_not_shipped_is_refused(self):
        ready, _ = pack_order(self.site, status=PC.VERIFIED)
        PackOrder.objects.filter(pk=ready.pk).update(tracking_number="")
        body = self.upload(make_file([[ready.order_number, "", "Delivered", None]]), apply=True).json()
        self.assertEqual(body["skipped"][0]["reason"], PC.MSG_NOT_SHIPPED)

    def test_idempotent_and_final_moves_refused(self):
        p, s = self.shipped_pack(), self.shipped_shop()
        self.upload(make_file([pack_row(p, "Delivered"), shop_row(s, "RTS")]), apply=True)
        p.refresh_from_db(); s.refresh_from_db()
        versions = (p.state_version, s.state_version)
        body = self.upload(make_file([pack_row(p, "Delivered"), shop_row(s, "RTS")]), apply=True).json()
        self.assertEqual(body["counts"], {"delivered": 0, "returned": 0, "unchanged": 2, "skipped": 0, "blank": 0})
        self.assertEqual([u["status"] for u in body["unchanged"]], ["Delivered", "RTS"])
        body = self.upload(make_file([pack_row(p, "RTS"), shop_row(s, "Delivered")]), apply=True).json()
        self.assertEqual(body["counts"]["skipped"], 2)
        self.assertEqual(body["skipped"][0]["reason"], PC.MSG_ALREADY_DELIVERED)
        self.assertEqual(body["skipped"][1]["reason"], SC.MSG_WRONG_STATUS)
        p.refresh_from_db(); s.refresh_from_db()
        self.assertEqual((p.state_version, s.state_version), versions)

    def test_switched_off_kinds_are_skipped(self):
        p, s = self.shipped_pack(), self.shipped_shop()
        data = make_file([pack_row(p, "RTS"), shop_row(s, "RTS")])
        with override_settings(SHOP_ENABLED=False):
            body = self.upload(data, apply=True).json()
        self.assertEqual([x["reason"] for x in body["skipped"]], ["Shop orders are not turned on."])
        self.assertEqual(body["counts"]["returned"], 1)
        with override_settings(PACK_SHIPPING_ENABLED=False):
            body = self.upload(make_file([pack_row(self.shipped_pack(), "RTS")]), apply=True).json()
        self.assertEqual(body["skipped"][0]["reason"], "Shipping is not turned on yet.")

    def test_round_trip_of_the_download(self):
        ps = [self.shipped_pack() for _ in range(2)]
        s = self.shipped_shop()
        wb = load_workbook(io.BytesIO(self.export().content))
        ws = wb.active
        ws["I2"], ws["I3"], ws["I4"] = "Delivered", "RTS", None
        buf = io.BytesIO()
        wb.save(buf)
        body = self.upload(buf.getvalue(), apply=True).json()
        self.assertEqual(body["counts"], {"delivered": 1, "returned": 1, "unchanged": 0, "skipped": 0, "blank": 1}, body)

    def test_bad_files(self):
        for data in (b"", b"plain text", b"PK" + b"x" * 20):
            r = self.upload(data)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_file"))
        r = self.upload(make_file([], header=["Order #", "Foo"]))
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "missing_columns"))
        r = self.client.post(BASE + "jnt-status-upload/", {"host": HOST, "token": self.token}, secure=True,
                             HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_file"))
        self.assertEqual(self.upload(b"PK" + b"x" * (jnt_status.jnt_import.FILE_MAX_BYTES + 1)).status_code, 422)

    def test_preview_default_when_apply_missing(self):
        p = self.shipped_pack()
        body = {"host": HOST, "token": self.token, "file": SimpleUploadedFile("s.xlsx", make_file([pack_row(p, "RTS")]))}
        r = self.client.post(BASE + "jnt-status-upload/", body, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
        self.assertFalse(r.json()["applied"])
        self.assertIsNone(PackOrder.objects.get(pk=p.pk).returned_at)
