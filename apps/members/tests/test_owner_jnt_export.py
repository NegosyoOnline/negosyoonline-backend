"""ClickUp z8uq9mrmka: the J&T bulk .xls of every Ready-to-ship order (apps/pack/jnt_export.py), served by
/storefront/v1/member/owner/jnt-export/ behind the S0 owner gate."""

import xlrd
from django.utils import timezone

from apps.catalog.tests.base import make_product
from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.members.tests.test_owner_routes import new_member
from apps.members.tests.test_owner_link import link
from apps.pack import constants as PC, jnt_export
from apps.pack.models import PackOrder
from apps.pack.tests.owner_base import make_order as pack_order
from apps.shop import constants as SC
from apps.shop.models import ShopOrder, ShopOrderLine
from apps.shop.tests.owner_base import make_order as shop_order

WRAP = ("+639171234567", "639171234567", "9171234567", "09171234567")


def rows_of(response):
    book = xlrd.open_workbook(file_contents=response.content, formatting_info=True)
    sheet = book.sheet_by_name("List")
    return book, sheet, [sheet.row_values(r)[:13] for r in range(jnt_export.FIRST_DATA_ROW, sheet.nrows)
                         if sheet.cell_value(r, 0) != ""]


class PhoneTests(OwnerOrdersCase):
    def test_09_rule(self):
        for raw in WRAP:
            self.assertEqual(jnt_export.format_phone(raw), "09171234567", raw)
        self.assertEqual(jnt_export.format_phone("+1 (415) 555-0100"), "14155550100")
        self.assertEqual(jnt_export.format_phone(""), "")


class ExportTests(OwnerOrdersCase):
    def export(self, **kw):
        return self.o("jnt-export/", **kw)

    def ready_pack(self, **fields):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        PackOrder.objects.filter(pk=order.pk).update(**fields)
        return PackOrder.objects.get(pk=order.pk)

    def test_no_ready_orders_is_a_clear_422(self):
        pack_order(self.site, status=PC.PENDING_REVIEW)
        r = self.export()
        self.assertEqual(r.status_code, 422)
        self.assertIn("no_ready_orders", r.content.decode())

    def test_selection_pack_and_shop(self):
        ready = self.ready_pack(package=PC.SALE_A, price_centavos=PC.price_of(PC.SALE_A))
        pack_order(self.site, status=PC.PENDING_REVIEW)
        pack_order(self.site, status=PC.VERIFIED, shipped=True)
        pack_order(self.site, status=PC.REJECTED)
        pack_order(self.site, status=PC.VERIFIED, address=False)
        sready, _ = shop_order(self.site, status=SC.VERIFIED)
        shop_order(self.site, status=SC.PENDING_REVIEW)
        shop_order(self.site, status=SC.VERIFIED, shipped=True)
        shop_order(self.site, status=SC.CANCELLED)
        shop_order(self.site, status=SC.AWAITING_XENDIT, method=SC.XENDIT)
        other, *_ = self.ben()
        pack_order(other, status=PC.VERIFIED)
        shop_order(other, status=SC.VERIFIED)
        r = self.export()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Disposition"], 'attachment; filename="jnt-bulk-orders.xls"')
        self.assertEqual(r["X-Order-Count"], "2")
        book, sheet, rows = rows_of(r)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], ready.delivery_address["receiver_name"])
        self.assertEqual(rows[1][0], sready.receiver_name)
        self.assertEqual(book.sheet_names()[:2], ["List", "Addressing guide"])

    def test_columns_and_constants(self):
        order = self.ready_pack(package=PC.SALE_B, price_centavos=PC.price_of(PC.SALE_B), delivery_address={
            "receiver_name": "Maria Santos", "receiver_mobile": "+639171234567", "line": "12 Rizal St",
            "barangay": "Poblacion", "city": "Naga City", "province": "Camarines Sur", "landmark": "Barangay hall"})
        r = self.export()
        book, sheet, rows = rows_of(r)
        self.assertEqual(rows[0], [
            "Maria Santos", "09171234567", "12 Rizal St, Barangay hall", "Camarines Sur", "Naga City", "Poblacion",
            "EZ", "TWC-Sante Order", "", 1.0, 500.0, 0.0, f"{order.order_number} - Sante Membership Package Offer B"])
        # Ed's header block and column titles survive.
        self.assertIn("PH GLOBAL JET EXPRESS INC.", [c for row in range(8) for c in sheet.row_values(row)])
        self.assertEqual(sheet.cell_value(7, 5), "Receiver Region (*)")
        # the phone cell stays text, so the leading 0 is kept
        self.assertEqual(sheet.cell_type(jnt_export.FIRST_DATA_ROW, 1), xlrd.XL_CELL_TEXT)
        self.assertEqual(order.package, PC.SALE_B)

    def test_receiver_falls_back_to_buyer_and_mobile_to_contact(self):
        order = self.ready_pack(delivery_address={
            "receiver_name": " ", "line": "1 St", "barangay": "B", "city": "C", "province": "P", "landmark": "L"})
        self.assertEqual(order.delivery_address["receiver_name"], " ")
        # a blank receiver_name is not "ready" (has_delivery_details), so the order is not exported
        self.assertEqual(self.export().status_code, 422)
        rows = jnt_export.pack_rows(self.site)
        self.assertEqual(rows, [])

    def test_remarks_lead_with_the_order_number_for_each_package(self):
        for package, label in ((PC.REGULAR, "Regular"), (PC.SALE_A, "Offer A"), (PC.SALE_B, "Offer B")):
            order = self.ready_pack(package=package, price_centavos=PC.price_of(package))
            _, _, rows = rows_of(self.export())
            mine = [r for r in rows if r[12].startswith(order.order_number)]
            self.assertEqual(mine[0][12], f"{order.order_number} - Sante Membership Package {label}")
            self.assertEqual(mine[0][8], "")  # weight stays blank

    def test_remarks_cut_keeps_the_order_number(self):
        self.assertEqual(jnt_export._remarks("SO00012", "x" * 500)[:10], "SO00012 - ")
        self.assertEqual(len(jnt_export._remarks("SO00012", "x" * 500)), jnt_export.REMARKS_MAX)

    def test_shop_remarks_weight_blank(self):
        product = make_product(code="WT-1", name="Heavy Thing")
        order, _ = shop_order(self.site, status=SC.VERIFIED)
        ShopOrderLine.objects.create(
            order=order, position=2, product_id=product.public_id, code="WT-1", name="Heavy Thing", revision=1,
            srp_centavos=100, earnings_rate="0.3500", quantity=2, line_srp_total_centavos=200,
            line_earnings_centavos=70, line_members_total_centavos=130, line_charged_centavos=200)
        ShopOrder.objects.filter(pk=order.pk).update(
            receiver_mobile="09181234567",
            delivery_address={"line": "1 St", "city": "Makati", "province": "Metro Manila", "barangay": "Bel-Air", "landmark": ""})
        r = self.export()
        _, _, rows = rows_of(r)
        self.assertEqual(rows[0][8], "")
        self.assertEqual(rows[0][12], f"{order.order_number} - Fixture A, Heavy Thing x2")
        self.assertEqual(rows[0][2], "1 St")
        self.assertEqual(rows[0][5], "Bel-Air")
        self.assertEqual(rows[0][1], "09181234567")

    def test_is_read_only(self):
        order = self.ready_pack()
        before = PackOrder.objects.filter(pk=order.pk).values().get()
        self.assertEqual(self.export().status_code, 200)
        self.assertEqual(PackOrder.objects.filter(pk=order.pk).values().get(), before)

    def test_owner_only_and_site_scoped(self):
        self.ready_pack()
        ben_site, *_ = self.ben()
        ben_member = Member.objects.get(site=ben_site, full_name="Ben Owner")
        ben_token = sessions.create_session(ben_site, ben_member)[1]
        for kwargs in ({"token": ""}, {"token": "nope"}, {"token": self.buyer_token}, {"token": ben_token},
                       {"host": "nowhere.negosyotest.com"}):
            r = self.export(**kwargs)
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), kwargs)
        # Ben's owner on Ben's own host gets only Ben's (empty) set, never this site's order.
        r = self.export(token=ben_token, host="bens-store.negosyotest.com")
        self.assertEqual(r.status_code, 422)
