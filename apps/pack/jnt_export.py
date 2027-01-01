"""The J&T bulk order file (ClickUp z8uq9mrmka, JNT-BULK-EXPORT; Coach Ed, 2026-12-10).

One .xls of every Ready-to-ship order of a site, filled into Coach Ed's J&T template
(data/jnt-bulk-template.xls: sheet "List" header block rows 1-8, data from 0-based row 8). The output keeps
"List" and "Dich vu" only: the "Addressing guide" sheet is dropped (Coach Ed, 2026-12-11, JNT-NO-ADDRESS-SHEET,
z8uq9mt0p1: J&T accepted a file without it). The template itself is unchanged and apps/pack/jnt_areas.py still
reads the guide from it. Read-only: no order is changed. The owner routes call
`build_file(site)`; the site is the one the owner-only gate already found.

Rows: SMP pack orders (apps/pack/order_state.py ready_to_ship_q, the Ready to ship card) first, then
Shop orders (apps/shop/api_owner.py FILTERS["to_ship"]), each oldest first.

Weight (kg) is left blank on every row (Coach Ed, 2026-12-10: he fills it in himself). Remarks start with
our order number ("SMP00001 - Sante Membership Package Offer A", "SO00012 - <products>"); the tracking import
(apps/pack/jnt_import.py) reads that number back.

Known limit, accepted by Coach Ed (xlutils copy, reported on the task): the template's cell data-validation rules (length,
number ranges, "+63" hint) and its one drawing object are not carried into the output. Cell values,
styles, column widths, row heights and merges of the two remaining sheets are kept.
"""
import io
import re
from pathlib import Path

import xlrd
from xlutils.filter import XLRDReader, XLWTWriter, process

from apps.pack import constants as P, jnt_areas, order_state
from apps.pack.models import PackOrder
from apps.pack.owner_visible import owner_visible as pack_visible
from apps.shop import campaigns, constants as S
from apps.shop.models import ShopOrder
from apps.shop.owner_visible import owner_visible as shop_visible

TEMPLATE = Path(__file__).resolve().parent / "data" / "jnt-bulk-template.xls"
FIRST_DATA_ROW = 8  # 0-based; the column titles are on row 7
COLUMNS = 13
DROPPED_SHEETS = ("Addressing guide",)

# Same value on every row (Coach Ed, 2026-12-10).
EXPRESS_TYPE = "EZ"
PARCEL_NAME = "TWC-Sante Order"
TOTAL_PARCELS = 1
PARCEL_VALUE = 500
COD_PHP = 0

# The Remarks label of each package (Coach Ed, JNT-BULK-ANSWERS, 2026-12-10); the order number goes in front.
SMP_REMARKS_CANISTER = "Sante Membership Package 1 Canister + 1 Shaker"  # an order's `contents`, over its package
SMP_REMARKS = {
    P.SALE_A: "Sante Membership Package Offer A",
    P.SALE_B: "Sante Membership Package Offer B",
    P.REGULAR: "Sante Membership Package Regular",
}
REMARKS_MAX = 200  # the template's own length rule for the text columns


def format_phone(raw):
    """09XXXXXXXXX for +639 / 639 / 9 / 09 numbers; any other (overseas) number is digits only."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("639") and len(digits) == 12:
        return "0" + digits[2:]
    if digits.startswith("09") and len(digits) == 11:
        return digits
    if digits.startswith("9") and len(digits) == 10:
        return "0" + digits
    return digits


def _text(value):
    return " ".join(str(value or "").split())


def _address_line(address):
    line, landmark = _text(address.get("line")), _text(address.get("landmark"))
    return (f"{line}, {landmark}" if line and landmark else line or landmark)[:REMARKS_MAX]


def _remarks(order_number, text):
    """'<order#> - <text>', cut at 200 characters; the order number always survives."""
    return f"{order_number} - {_text(text)}"[:REMARKS_MAX]


def _area(address):
    """((province, city, barangay) as J&T spells them, reasons): the picker's names mapped through the template's own
    Addressing guide (apps/pack/jnt_areas.py). Each level that matches is written as J&T spells it; the first unmatched level and those below stay as the owner has them."""
    return jnt_areas.resolve(_text(address.get("province")), _text(address.get("city")), _text(address.get("barangay")))


def _row(receiver, mobile, address, remarks):
    # Receiver name in capitals so it stands out in J&T's sheet (Coach Ed, 2026-12-16). The file has no sender column.
    (province, city, barangay), _reasons = _area(address)
    return [
        _text(receiver).upper(), format_phone(mobile), _address_line(address), province, city, barangay,
        EXPRESS_TYPE, PARCEL_NAME, "", TOTAL_PARCELS, PARCEL_VALUE, COD_PHP, remarks,
    ]


def _pack_orders(site):
    return (
        pack_visible(PackOrder.objects.select_related("member"))
        .filter(order_state.ready_to_ship_q(), site=site).order_by("created_at", "pk")
    )


def _shop_orders(site):
    return list(
        shop_visible(ShopOrder.objects.prefetch_related("lines"))
        .filter(site=site, payment_status=S.VERIFIED, shipped_on__isnull=True).order_by("created_at", "pk")
    )


def _dict(value):
    return value if isinstance(value, dict) else {}


def pack_rows(site):
    rows = []
    for o in _pack_orders(site):
        a = _dict(o.delivery_address)
        text = SMP_REMARKS_CANISTER if o.contents == P.CONTENTS_CANISTER else SMP_REMARKS.get(o.package, SMP_REMARKS[P.REGULAR])
        remarks = _remarks(o.order_number, text)
        rows.append(_row(a.get("receiver_name") or o.buyer_name, a.get("receiver_mobile") or o.contact_mobile, a, remarks))
    return rows


def _item_names(order):
    """The order's lines as "<name> x<n>". A campaign with `sum_free_lines` names each free gift once, last, with
    its total."""
    campaign = campaigns.get(order.campaign)
    free = campaign.gift_name if campaign and campaign.sum_free_lines else {}
    paid, gifts = [], {}
    for line in order.lines.all():
        if line.code in free:
            gifts[line.name] = gifts.get(line.name, 0) + line.quantity
        else:
            paid.append((line.name, line.quantity))
    return ", ".join(name if n == 1 else f"{name} x{n}" for name, n in [*paid, *gifts.items()])


def shop_rows(site):
    rows = []
    for o in _shop_orders(site):
        remarks = _remarks(o.order_number, _item_names(o))
        rows.append(_row(o.receiver_name, o.receiver_mobile, _dict(o.delivery_address), remarks))
    return rows


def rows_for(site):
    return pack_rows(site) + shop_rows(site)


def check(site):
    """{count, unmatched}: how many orders the file would hold, and each one whose province, city or barangay J&T will
    not recognise. Same selection as `build_file`; the order number and the address names only, no receiver data."""
    orders = list(_pack_orders(site)) + _shop_orders(site)
    unmatched = []
    for o in orders:
        a = _dict(o.delivery_address)
        _names, reasons = _area(a)
        if reasons:
            unmatched.append({
                "order_number": o.order_number, "province": _text(a.get("province")), "city": _text(a.get("city")),
                "barangay": _text(a.get("barangay")), "reason": reasons[0],
            })
    return {"count": len(orders), "unmatched": unmatched}


class _SkipSheetsReader(XLRDReader):
    """xlutils' copy reader, minus the sheets in DROPPED_SHEETS: they are never parsed (the guide is 43k rows) nor
    written, so the copy is lighter and faster. Same events as `XLRDReader` for every other sheet (one at a time,
    unloaded after use), so their cells, styles, widths and merges are copied exactly as `xlutils.copy.copy` does."""

    def __call__(self, filter):
        filter.start()
        for workbook, filename in self.get_workbooks():
            filter.workbook(workbook, filename)
            for sheet_x in range(workbook.nsheets):
                if workbook.sheet_names()[sheet_x] in DROPPED_SHEETS:
                    continue
                sheet = workbook.sheet_by_index(sheet_x)
                filter.sheet(sheet, sheet.name)
                for row_x in range(sheet.nrows):
                    filter.row(row_x, row_x)
                    for col_x in range(sheet.row_len(row_x)):
                        filter.cell(row_x, col_x, row_x, col_x)
                workbook.unload_sheet(sheet_x)
        filter.finish()


def _copy_template():
    """An xlwt copy of the template without the "Addressing guide" sheet. xlutils' copy carries no defined names or
    sheet references, so nothing else pointed at it; "List" stays the first, active sheet."""
    book = xlrd.open_workbook(TEMPLATE, formatting_info=True, on_demand=True)
    writer = XLWTWriter()
    process(_SkipSheetsReader(book, TEMPLATE.name), writer)
    return writer.output[0][1]


def build_file(site):
    """(bytes, row count) of the filled template; (None, 0) when nothing is ready to ship."""
    rows = rows_for(site)
    if not rows:
        return None, 0
    out = _copy_template()
    sheet = out.get_sheet(0)
    for i, values in enumerate(rows):
        r = FIRST_DATA_ROW + i
        for c, value in enumerate(values):
            before = sheet._Worksheet__rows.get(r, None)
            old = before._Row__cells.get(c) if before is not None else None
            sheet.write(r, c, value)
            if old is not None:  # keep the template's cell format (text phone column, number formats)
                sheet._Worksheet__rows[r]._Row__cells[c].xf_idx = old.xf_idx
    buf = io.BytesIO()
    out.save(buf)
    return buf.getvalue(), len(rows)
