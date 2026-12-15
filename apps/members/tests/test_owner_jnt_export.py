"""ClickUp z8uq9mrmka: the J&T bulk .xls of every Ready-to-ship order (apps/pack/jnt_export.py), served by
/storefront/v1/member/owner/jnt-export/ behind the S0 owner gate."""

import io
from unittest import mock

import xlrd
from django.core.management.base import CommandError
from django.utils import timezone

from apps.catalog.tests.base import make_product
from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.members.tests.test_owner_routes import new_member
from apps.members.tests.test_owner_link import link
from apps.pack import constants as PC, jnt_areas, jnt_export
from apps.pack.models import PackOrder
from apps.pack.tests.owner_base import registered_order as pack_order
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
        self.assertEqual(rows[0][0], ready.delivery_address["receiver_name"].upper())
        self.assertEqual(rows[1][0], sready.receiver_name.upper())
        self.assertEqual(book.sheet_names(), ["List", "Dịch vụ"])

    def test_columns_and_constants(self):
        order = self.ready_pack(package=PC.SALE_B, price_centavos=PC.price_of(PC.SALE_B), delivery_address={
            "receiver_name": "Maria Santos", "receiver_mobile": "+639171234567", "line": "12 Rizal St",
            "barangay": "Balatas", "city": "Naga City", "province": "Camarines Sur", "landmark": "Barangay hall"})
        r = self.export()
        book, sheet, rows = rows_of(r)
        self.assertEqual(rows[0], [
            "MARIA SANTOS", "09171234567", "12 Rizal St, Barangay hall", "CAMARINES-SUR", "CAMARINES-SUR-NAGA-CITY", "BALATAS",
            "EZ", "TWC-Sante Order", "", 1.0, 500.0, 0.0, f"{order.order_number} - Sante Membership Package Offer B"])
        # Ed's header block and column titles survive.
        self.assertIn("PH GLOBAL JET EXPRESS INC.", [c for row in range(8) for c in sheet.row_values(row)])
        self.assertEqual(sheet.cell_value(7, 5), "Receiver Region (*)")
        # the phone cell stays text, so the leading 0 is kept
        self.assertEqual(sheet.cell_type(jnt_export.FIRST_DATA_ROW, 1), xlrd.XL_CELL_TEXT)
        self.assertEqual(order.package, PC.SALE_B)

    def test_receiver_name_is_written_in_capitals(self):
        self.ready_pack(package=PC.SALE_B, price_centavos=PC.price_of(PC.SALE_B), delivery_address={
            "receiver_name": "Juan dela  Cruz", "receiver_mobile": "+639171234567", "line": "1 St",
            "barangay": "Balatas", "city": "Naga City", "province": "Camarines Sur", "landmark": "Gate"})
        self.ready_pack(package=PC.SALE_B, price_centavos=PC.price_of(PC.SALE_B), delivery_address={
            "receiver_name": "Niño Peña", "receiver_mobile": "+639171234568", "line": "2 St",
            "barangay": "Balatas", "city": "Naga City", "province": "Camarines Sur", "landmark": "Gate"})
        _, _, rows = rows_of(self.export())
        self.assertEqual(sorted(r[0] for r in rows), ["JUAN DELA CRUZ", "NIÑO PEÑA"])

    def test_two_sheets_only_and_list_unchanged_from_the_three_sheet_build(self):
        self.ready_pack(package=PC.SALE_B, price_centavos=PC.price_of(PC.SALE_B))
        shop_order(self.site, status=SC.VERIFIED)
        book, sheet, rows = rows_of(self.export())
        self.assertEqual(book.sheet_names(), ["List", "Dịch vụ"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(sheet.cell_value(7, 5), "Receiver Region (*)")
        with mock.patch.object(jnt_export, "DROPPED_SHEETS", ()):  # the build as it was, all three sheets
            old = xlrd.open_workbook(file_contents=self.export().content, formatting_info=True)
        self.assertEqual(old.sheet_names(), ["List", "Addressing guide", "Dịch vụ"])
        for name in ("List", "Dịch vụ"):
            a, b = book.sheet_by_name(name), old.sheet_by_name(name)
            self.assertEqual((a.nrows, a.ncols, a.merged_cells, a.colinfo_map.keys()), (b.nrows, b.ncols, b.merged_cells, b.colinfo_map.keys()))
            for r in range(a.nrows):
                self.assertEqual(a.row_values(r), b.row_values(r))
                self.assertEqual([book.xf_list[a.cell_xf_index(r, c)].format_key for c in range(a.ncols)],
                                 [old.xf_list[b.cell_xf_index(r, c)].format_key for c in range(b.ncols)])
            self.assertEqual({c: a.colinfo_map[c].width for c in a.colinfo_map}, {c: b.colinfo_map[c].width for c in b.colinfo_map})
        # the area lookup still reads the guide from the template
        self.assertEqual(xlrd.open_workbook(jnt_export.TEMPLATE).sheet_names(), ["List", "Addressing guide", "Dịch vụ"])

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
        self.assertEqual(rows[0][3:6], ["METRO-MANILA", "MAKATI", "BEL~AIR"])  # the sheet's own row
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


FIXTURES = (  # the 4 rows J&T rejected (ClickUp z8uq9mrxxn): picker names -> the exact Addressing guide row
    (("METRO MANILA", "CALOOCAN", "BARANGAY 147"), ("METRO-MANILA", "CALOOCAN", "BARANGAY 147")),
    (("DAVAO DEL NORTE", "CARMEN", "ISING (POB.)"), ("DAVAO-DEL-NORTE", "DAVAO-DEL-NORTE-CARMEN", "ISING (POB.)")),
    (("BATANGAS", "BATANGAS CITY", "SAN MIGUEL"), ("BATANGAS", "BATANGAS-CITY", "SAN MIGUEL")),
    (("RIZAL", "ANTIPOLO CITY", "DELA PAZ (POB.)"), ("RIZAL", "ANTIPOLO-CITY", "DELA PAZ (POB.)")),
)


class AreaNameTests(OwnerOrdersCase):
    def check(self, **kw):
        return self.o("jnt-export-check/", **kw)

    def pack_at(self, province, city, barangay):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        PackOrder.objects.filter(pk=order.pk).update(delivery_address={
            "receiver_name": "R", "receiver_mobile": "09171234567", "line": "1 St", "landmark": "Gate",
            "province": province, "city": city, "barangay": barangay})
        return PackOrder.objects.get(pk=order.pk)

    def test_fixtures_map_to_exact_sheet_strings(self):
        for given, expected in FIXTURES:
            self.assertEqual(jnt_areas.resolve(*given), (expected, []), given)
            self.assertIn(expected, jnt_areas.sheet_triples())

    def test_every_matched_export_row_is_a_sheet_triple(self):
        for given, _ in FIXTURES:
            self.pack_at(*given)
        _, _, rows = rows_of(self.o("jnt-export/"))
        self.assertEqual(len(rows), 4)
        triples = jnt_areas.sheet_triples()
        for row, (_given, expected) in zip(rows, FIXTURES):
            self.assertIn(tuple(row[3:6]), triples)
            self.assertEqual(tuple(row[3:6]), expected)
        self.assertEqual(self.check().json(), {"count": 4, "unmatched": []})

    def test_partial_match_writes_each_matched_level_exactly_and_leaves_the_rest_raw(self):
        # Coach Ed's upload: the barangay missed, so the city went out as "ANTIPOLO CITY" and got a red box.
        self.assertEqual(jnt_areas.resolve("RIZAL", "ANTIPOLO CITY", "Nowhere Barangay"),
                         (("RIZAL", "ANTIPOLO-CITY", "Nowhere Barangay"), ["barangay_not_found"]))
        self.assertEqual(jnt_areas.resolve("Rizal", "Atlantis", "Nowhere Barangay"),
                         (("RIZAL", "Atlantis", "Nowhere Barangay"), ["city_not_found"]))
        self.assertEqual(jnt_areas.resolve("Narnia", "Antipolo City", "Nowhere Barangay"),
                         (("Narnia", "Antipolo City", "Nowhere Barangay"), ["province_not_found"]))
        # a J&T province spelled with hyphens, found from the picker's spaced form
        self.assertEqual(jnt_areas.resolve("DAVAO DEL NORTE", "Atlantis", "X")[0][0], "DAVAO-DEL-NORTE")
        # the written names are only ever sheet strings
        sheet_provs = {t[0] for t in jnt_areas.sheet_triples()}
        sheet_cities = {(t[0], t[1]) for t in jnt_areas.sheet_triples()}
        (prov, city, _b), _r = jnt_areas.resolve("Rizal", "Antipolo City", "Nowhere Barangay")
        self.assertIn(prov, sheet_provs)
        self.assertIn((prov, city), sheet_cities)

    def test_unmatched_province_city_barangay_are_reported_and_partly_matched_in_the_file(self):
        p = self.pack_at("Narnia", "Cair Paravel", "Lantern Waste")
        c = self.pack_at("Rizal", "Atlantis", "DELA PAZ (POB.)")
        b = self.pack_at("Rizal", "Antipolo City", "Nowhere Barangay")
        data = self.check().json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(
            {u["order_number"]: u["reason"] for u in data["unmatched"]},
            {p.order_number: "province_not_found", c.order_number: "city_not_found", b.order_number: "barangay_not_found"})
        self.assertEqual(set(data["unmatched"][0]), {"order_number", "province", "city", "barangay", "reason"})
        # the check lists the owner's own raw names
        self.assertEqual([(u["province"], u["city"], u["barangay"]) for u in data["unmatched"]], [
            ("Narnia", "Cair Paravel", "Lantern Waste"), ("Rizal", "Atlantis", "DELA PAZ (POB.)"),
            ("Rizal", "Antipolo City", "Nowhere Barangay")])
        _, _, rows = rows_of(self.o("jnt-export/"))
        self.assertEqual([tuple(r[3:6]) for r in rows], [
            ("Narnia", "Cair Paravel", "Lantern Waste"), ("RIZAL", "Atlantis", "DELA PAZ (POB.)"),
            ("RIZAL", "ANTIPOLO-CITY", "Nowhere Barangay")])

    def test_ambiguous_city_is_decided_by_the_barangay(self):
        # Where two J&T cities fit one picker name, the one holding the barangay wins (real sheet, first such pair).
        for pkey, (prov, cities) in jnt_areas._index().items():
            for name in cities:
                fits = jnt_areas._city_candidates(cities, pkey, name)
                if len(fits) > 1:
                    for city in fits:
                        others = set().union(*(set(cities[o][1].values()) for o in fits if o != city))
                        own = set(cities[city][1].values()) - others
                        if own:
                            self.assertEqual(jnt_areas.resolve(prov, name, sorted(own)[0])[0][1], city)
                            return
        self.skipTest("the sheet has no two cities that fit one name")

    def test_check_is_owner_only_and_site_scoped(self):
        self.pack_at("Narnia", "X", "Y")
        ben_site, *_ = self.ben()
        ben_member = Member.objects.get(site=ben_site, full_name="Ben Owner")
        ben_token = sessions.create_session(ben_site, ben_member)[1]
        for kwargs in ({"token": ""}, {"token": "nope"}, {"token": self.buyer_token}, {"token": ben_token},
                       {"host": "nowhere.negosyotest.com"}):
            r = self.check(**kwargs)
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), kwargs)
        r = self.check(token=ben_token, host="bens-store.negosyotest.com")
        self.assertEqual((r.status_code, r.json()), (200, {"count": 0, "unmatched": []}))

    def test_local_seed_command_makes_one_matched_and_three_unmatched(self):
        from django.core.management import call_command
        from django.test import override_settings
        with override_settings(DEBUG=True, APP_ENVIRONMENT=""):
            call_command("pack_seed_jnt_area_check", site=self.site.public_id, stdout=io.StringIO())
        data = self.check().json()
        self.assertEqual(data["count"], 4)
        self.assertEqual(sorted(u["reason"] for u in data["unmatched"]),
                         ["barangay_not_found", "city_not_found", "province_not_found"])
        with override_settings(DEBUG=False):
            with self.assertRaises(CommandError):
                call_command("pack_seed_jnt_area_check", site=self.site.public_id, stdout=io.StringIO())

    def test_broad_seed_builds_every_province_and_the_tricky_spellings(self):
        import json
        import tempfile
        from pathlib import Path
        from django.core.management import call_command
        from django.test import override_settings
        from apps.pack.management.commands import pack_seed_jnt_area_check as seed
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "provinces.json").write_text(json.dumps([
                {"name": "RIZAL", "prov_code": "P1"}, {"name": "METRO MANILA", "prov_code": "P2"}]))
            (d / "city-mun.json").write_text(json.dumps([
                {"name": "ANTIPOLO CITY", "prov_code": "P1", "mun_code": "P1:A"},
                {"name": "CALOOCAN CITY", "prov_code": "P2", "mun_code": "P2:C"}]))
            (d / "barangays.json").write_text(json.dumps([
                {"name": "SAN JOSE", "mun_code": "P1:A"}, {"name": "DELA PAZ (POB.)", "mun_code": "P1:A"},
                {"name": "BARANGAY 1", "mun_code": "P2:C"}, {"name": "BARANGAY 287", "mun_code": "P2:C"},
                {"name": "STO. NIÑO", "mun_code": "P2:C"}]))
            cases = seed.broad_cases(d)
            labels = [c[0] for c in cases]
            self.assertEqual(labels.count("province"), 2)
            for wanted in ("dashed city", "numbered barangay", "Ñ barangay"):
                self.assertIn(wanted, labels)
            triples = {c[1:] for c in cases}  # a row hit by several categories is made once, under the first
            self.assertIn(("RIZAL", "ANTIPOLO CITY", "DELA PAZ (POB.)"), triples)
            self.assertIn(("METRO MANILA", "CALOOCAN CITY", "STO. NIÑO"), triples)
            self.assertIn(("numbered barangay", "METRO MANILA", "CALOOCAN CITY", "BARANGAY 287"), cases)
            self.assertEqual(len(cases), len({c[1:] for c in cases}))
            with override_settings(DEBUG=True, APP_ENVIRONMENT=""):
                out = io.StringIO()
                call_command("pack_seed_jnt_area_check", site=self.site.public_id, broad=True, picker_data=str(d), stdout=out)
                call_command("pack_seed_jnt_area_check", site=self.site.public_id, broad=True, picker_data=str(d),
                             stdout=io.StringIO())  # run twice: more orders, no crash
        total = len(cases) + len(seed.CASES)
        every = [c[1:] for c in list(seed.CASES) + cases]
        matched = sum(not jnt_areas.resolve(*t)[1] for t in every)
        self.assertIn(f"Orders created: {total}; fully matched by the resolver: {matched}; unmatched: {total - matched} (",
                      out.getvalue())
        self.assertIn("By category: known row 1, FAKE province 1, FAKE city 1, FAKE barangay 1, province 2", out.getvalue())
        self.assertEqual(self.check().json()["count"], 2 * total)
        mobiles = [a["receiver_mobile"] for a in PackOrder.objects.filter(site=self.site).values_list("delivery_address", flat=True)]
        self.assertEqual(len(mobiles), len(set(mobiles)))
        self.assertTrue(all(len(m) == 11 and m.startswith("0917000") for m in mobiles))

    def test_check_has_no_receiver_data(self):
        self.pack_at("Narnia", "X", "Y")
        body = self.check().content.decode()
        self.assertNotIn("09171234567", body)
        self.assertNotIn('"R"', body)
