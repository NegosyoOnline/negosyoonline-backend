"""ClickUp z8uq9mrmrc: the J&T tracking import (apps/pack/jnt_import.py), POST /storefront/v1/member/owner/jnt-tracking/."""
import io
from unittest import mock

import xlrd
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from openpyxl import Workbook
from xlutils.copy import copy as copy_workbook

from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import BASE, HOST, SECRET, OwnerOrdersCase
from apps.pack import constants as PC, jnt_export, jnt_import
from apps.pack.models import PackOrder, PackOrderEvent
from apps.pack.tests.owner_base import registered_order as pack_order
from apps.shop import constants as SC
from apps.shop.models import ShopOrder
from apps.shop.tests.owner_base import make_order as shop_order

XLS_TYPE = "application/vnd.ms-excel"


def make_xls(export_bytes, tracking, *, header="Tracking Number", col=13, extra=None):
    """Ed's workflow: the downloaded .xls with one more column. `tracking` maps data-row index -> cell value."""
    book = xlrd.open_workbook(file_contents=export_bytes, formatting_info=True)
    out = copy_workbook(book)
    sheet = out.get_sheet(0)
    if header is not None:
        sheet.write(jnt_export.HEADER_ROW if hasattr(jnt_export, "HEADER_ROW") else 7, col, header)
    for i, value in tracking.items():
        sheet.write(jnt_export.FIRST_DATA_ROW + i, col, value)
    for (r, c), value in (extra or {}).items():
        sheet.write(r, c, value)
    buf = io.BytesIO()
    out.save(buf)
    return buf.getvalue()


def make_xlsx(remarks, tracking, *, header="Tracking No."):
    wb = Workbook()
    ws = wb.active
    ws.title = "List"
    ws.cell(row=8, column=13, value="Remarks")
    if header:
        ws.cell(row=8, column=14, value=header)
    for i, (r, t) in enumerate(zip(remarks, tracking)):
        ws.cell(row=9 + i, column=13, value=r)
        ws.cell(row=9 + i, column=14, value=t)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@override_settings(PACK_SHIPPING_ENABLED=True)
class ImportTests(OwnerOrdersCase):
    def upload(self, data, name="jnt.xls", token=None, host=HOST, **extra):
        body = {"host": host, "token": self.token if token is None else token, "file": SimpleUploadedFile(name, data), **extra}
        return self.client.post(BASE + "jnt-tracking/", body, secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def ready_pack(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        return order

    def export_bytes(self):
        data, _ = jnt_export.build_file(self.site)
        return data

    def test_xls_with_added_column_ships_pack_and_shop(self):
        pack = self.ready_pack()
        shop, _ = shop_order(self.site, status=SC.VERIFIED)
        rows = jnt_export.rows_for(self.site)
        self.assertEqual([r[12].split(" ")[0] for r in rows], [pack.order_number, shop.order_number])
        r = self.upload(make_xls(self.export_bytes(), {0: "JT0001", 1: 812345678901.0}))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"updated": [{"order": pack.order_number, "tracking": "JT0001"},
                                                 {"order": shop.order_number, "tracking": "812345678901"}], "skipped": []})
        pack.refresh_from_db(); shop.refresh_from_db()
        self.assertEqual((pack.courier, pack.tracking_number), ("jnt", "JT0001"))
        self.assertIsNotNone(pack.shipment_recorded_at)
        self.assertEqual((shop.courier, shop.tracking_no), ("J&T Express", "812345678901"))
        self.assertIsNotNone(shop.shipped_on)
        self.assertEqual(shop.shipped_on, pack.shipped_on)
        self.assertTrue(PackOrderEvent.objects.filter(order=pack, kind=PC.EVENT_SHIPMENT_RECORDED).exists())
        self.assertTrue(shop.events.filter(kind=SC.EVENT_SHIPPED).exists())

    def test_export_is_two_sheets_and_the_old_three_sheet_file_imports_too(self):
        pack = self.ready_pack()
        two = self.export_bytes()
        self.assertEqual(xlrd.open_workbook(file_contents=two).sheet_names(), ["List", "Dịch vụ"])
        with mock.patch.object(jnt_export, "DROPPED_SHEETS", ()):  # the file as it was exported before z8uq9mt0p1
            three = self.export_bytes()
        self.assertEqual(xlrd.open_workbook(file_contents=three).sheet_names(), ["List", "Addressing guide", "Dịch vụ"])
        r = self.upload(make_xls(three, {0: "JT3333"}))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["updated"], [{"order": pack.order_number, "tracking": "JT3333"}])
        pack.refresh_from_db()
        self.assertEqual(pack.tracking_number, "JT3333")

    def test_xlsx_and_header_and_fallback_column(self):
        pack = self.ready_pack()
        r = self.upload(make_xlsx([f"{pack.order_number} - Sante Membership Package Regular"], ["AB 123 "]), "j.xlsx")
        self.assertEqual(r.json()["updated"], [{"order": pack.order_number, "tracking": "AB 123"}])
        # no header: the first non-empty column after Remarks
        pack2 = self.ready_pack()
        r = self.upload(make_xlsx([f"{pack2.order_number} - x"], ["T2"], header=None), "j.xlsx")
        self.assertEqual(r.json()["updated"], [{"order": pack2.order_number, "tracking": "T2"}])

    def test_header_found_in_any_column_and_fallback_in_xls(self):
        a = self.ready_pack()
        r = self.upload(make_xls(self.export_bytes(), {0: "X1"}, header="J&T TRACKING", col=15))
        self.assertEqual(r.json()["updated"], [{"order": a.order_number, "tracking": "X1"}])
        b = self.ready_pack()
        r = self.upload(make_xls(self.export_bytes(), {0: "X2"}, header=None, col=14))
        self.assertEqual(r.json()["updated"], [{"order": b.order_number, "tracking": "X2"}])

    def test_float_and_exponent_tracking_cells(self):
        for raw, want in ((6.1e11, "610000000000"), (812345678901.0, "812345678901"), (" 7 ", "7"),
                          ("812345678901.0", "812345678901"), ("8.12345678901E11", "812345678901"), (None, "")):
            self.assertEqual(jnt_import.clean_tracking(raw), want, raw)

    def test_skip_reasons_and_one_bad_row_never_blocks(self):
        ok = self.ready_pack()
        shipped, _ = pack_order(self.site, status=PC.VERIFIED, shipped=True)
        unpaid, _ = pack_order(self.site, status=PC.PENDING_REVIEW)
        noaddr, _ = pack_order(self.site, status=PC.VERIFIED, address=False)
        other_site, other_order, _, _, other_shop = self.ben()
        cancelled, _ = shop_order(self.site, status=SC.CANCELLED)
        shop_shipped, _ = shop_order(self.site, status=SC.VERIFIED, shipped=True)
        longone = self.ready_pack()
        lines = [
            (ok.order_number, "OK1"), (shipped.order_number, "T"), (unpaid.order_number, "T"), (noaddr.order_number, "T"),
            (other_order.order_number, "T"), (other_shop.order_number, "T"), ("SMP77777", "T"), (cancelled.order_number, "T"),
            (shop_shipped.order_number, "T"), (ok.order_number, "AGAIN"), (self.ready_pack().order_number, ""),
            (longone.order_number, "9" * 70), ("not a number", "T"),
        ]
        data = make_xlsx([f"{n} - thing" for n, _ in lines], [t for _, t in lines])
        r = self.upload(data, "j.xlsx")
        self.assertEqual(r.status_code, 200)
        out = r.json()
        self.assertEqual(out["updated"], [{"order": ok.order_number, "tracking": "OK1"}])
        reasons = {(s["order"], s["reason"]) for s in out["skipped"]}
        self.assertEqual(len(out["skipped"]), 12)
        self.assertIn((shipped.order_number, "Already shipped."), reasons)
        self.assertIn((unpaid.order_number, "Not Ready to ship."), reasons)
        self.assertIn((noaddr.order_number, "Not Ready to ship."), reasons)
        self.assertIn((other_order.order_number, "Order not found."), reasons)
        self.assertIn((other_shop.order_number, "Order not found."), reasons)
        self.assertIn(("SMP77777", "Order not found."), reasons)
        self.assertIn((cancelled.order_number, "Not Ready to ship."), reasons)
        self.assertIn((shop_shipped.order_number, "Already shipped."), reasons)
        self.assertIn((ok.order_number, "This order appears more than once in the file."), reasons)
        self.assertTrue(any(s["reason"] == "No tracking number." for s in out["skipped"]))
        self.assertTrue(any(s["order"] == longone.order_number and "tracking" in s["reason"].lower() for s in out["skipped"]), out["skipped"])
        self.assertTrue(any(s["order"] == "" and s["row"] == 21 for s in out["skipped"]))
        # other site's orders were not touched
        other_order.refresh_from_db(); other_shop.refresh_from_db()
        self.assertIsNone(other_order.shipment_recorded_at)
        self.assertIsNone(other_shop.shipped_on)
        self.assertIsNone(PackOrder.objects.get(pk=unpaid.pk).shipment_recorded_at)
        self.assertIsNone(ShopOrder.objects.get(pk=cancelled.pk).shipped_on)

    @override_settings(PACK_SHIPPING_ENABLED=False)
    def test_pack_switch_off_skips_pack_rows(self):
        a = self.ready_pack()
        r = self.upload(make_xlsx([f"{a.order_number} - x"], ["T"]), "j.xlsx")
        self.assertEqual(r.json()["updated"], [])
        self.assertEqual(r.json()["skipped"][0]["reason"], "Shipping is not turned on yet.")

    @override_settings(SHOP_ENABLED=False)
    def test_shop_switch_off_skips_shop_rows_only(self):
        a, (b, _) = self.ready_pack(), shop_order(self.site, status=SC.VERIFIED)
        data = make_xlsx([f"{a.order_number} - x", f"{b.order_number} - y"], ["T1", "T2"])
        out = self.upload(data, "j.xlsx").json()
        self.assertEqual(out["updated"], [{"order": a.order_number, "tracking": "T1"}])
        self.assertEqual([(s["order"], s["reason"]) for s in out["skipped"]], [(b.order_number, "Shop orders are not turned on.")])
        self.assertIsNone(ShopOrder.objects.get(pk=b.pk).shipped_on)

    @override_settings(PACK_ENABLED=False)
    def test_pack_switch_off_skips_pack_rows_only(self):
        a, (b, _) = self.ready_pack(), shop_order(self.site, status=SC.VERIFIED)
        data = make_xlsx([f"{a.order_number} - x", f"{b.order_number} - y"], ["T1", "T2"])
        out = self.upload(data, "j.xlsx").json()
        self.assertEqual(out["updated"], [{"order": b.order_number, "tracking": "T2"}])
        self.assertEqual([(s["order"], s["reason"]) for s in out["skipped"]], [(a.order_number, "Package orders are not turned on.")])
        self.assertIsNone(PackOrder.objects.get(pk=a.pk).shipment_recorded_at)

    def test_sp_and_seed_style_numbers_round_trip_export_to_import(self):
        a, b = self.ready_pack(), self.ready_pack()
        PackOrder.objects.filter(pk=a.pk).update(order_number="SP90050")
        PackOrder.objects.filter(pk=b.pk).update(order_number="SMPT0001")
        data = make_xls(self.export_bytes(), {0: "T1", 1: "T2"})
        out = self.upload(data).json()
        self.assertEqual(sorted(u["order"] for u in out["updated"]), ["SMPT0001", "SP90050"])
        self.assertEqual(out["skipped"], [])
        self.assertIsNotNone(PackOrder.objects.get(pk=a.pk).shipment_recorded_at)

    def test_number_in_both_kinds_is_skipped_and_unknown_token_is_not_found(self):
        a, (b, _) = self.ready_pack(), shop_order(self.site, status=SC.VERIFIED)
        ShopOrder.objects.filter(pk=b.pk).update(order_number=a.order_number)
        data = make_xlsx([f"{a.order_number} - x", "zz99 - y", "- no number"], ["T1", "T2", "T3"])
        out = self.upload(data, "j.xlsx").json()
        self.assertEqual(out["updated"], [])
        self.assertEqual([s["reason"] for s in out["skipped"]], [
            "Order number matches more than one order.", "Order not found.", "No order number at the start of Remarks."])
        self.assertIsNone(PackOrder.objects.get(pk=a.pk).shipment_recorded_at)

    def test_bad_files_are_422(self):
        for data in (b"", b"not excel at all", b"\xd0\xcf\x11\xe0 broken", b"PK\x03\x04 broken"):
            r = self.upload(data) if data else self.client.post(
                BASE + "jnt-tracking/", {"host": HOST, "token": self.token}, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
            self.assertEqual(r.status_code, 422, data)
            self.assertEqual(r.json()["error"]["code"], "invalid_file")
        self.assertEqual(self.upload(make_xlsx(["SMP1 - x"], [""], header=None), "j.xlsx").json()["error"]["code"], "no_tracking_column")
        self.assertEqual(self.upload(b"PK" + b"x" * (jnt_import.FILE_MAX_BYTES + 1)).status_code, 422)

    def test_owner_only_and_site_scoped(self):
        a = self.ready_pack()
        data = make_xlsx([f"{a.order_number} - x"], ["T"])
        ben_site, *_ = self.ben()
        ben_token = sessions.create_session(ben_site, Member.objects.get(site=ben_site, full_name="Ben Owner"))[1]
        for kwargs in ({"token": ""}, {"token": "nope"}, {"token": self.buyer_token}, {"token": ben_token},
                       {"host": "nowhere.negosyotest.com"}):
            r = self.upload(data, "j.xlsx", **kwargs)
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), kwargs)
        # Ben's own owner session uploading this site's number touches nothing of ours.
        r = self.upload(data, "j.xlsx", token=ben_token, host="bens-store.negosyotest.com")
        self.assertEqual(r.json()["updated"], [])
        self.assertIsNone(PackOrder.objects.get(pk=a.pk).shipment_recorded_at)
