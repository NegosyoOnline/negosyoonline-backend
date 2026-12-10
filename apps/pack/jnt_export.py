"""The J&T bulk order file (ClickUp z8uq9mrmka, JNT-BULK-EXPORT; Coach Ed, 2026-12-10).

One .xls of every Ready-to-ship order of a site, filled into Coach Ed's J&T template
(data/jnt-bulk-template.xls: sheet "List" header block rows 1-8, data from 0-based row 8; the
"Addressing guide" and "Dich vu" sheets stay). Read-only: no order is changed. The owner routes call
`build_file(site)`; the site is the one the owner-only gate already found.

Rows: SMP pack orders (apps/pack/order_state.py ready_to_ship_q, the Ready to ship card) first, then
Shop orders (apps/shop/api_owner.py FILTERS["to_ship"]), each oldest first.

Known loss (xlutils copy, reported on the task): the template's cell data-validation rules (length,
number ranges, "+63" hint) and its one drawing object are not carried into the output. Cell values,
styles, column widths, row heights, merges and all three sheets are kept.
"""
import io
import re
from decimal import Decimal
from pathlib import Path

import xlrd
from xlutils.copy import copy as copy_workbook

from apps.catalog.models import CatalogProductRevision
from apps.pack import constants as P, order_state
from apps.pack.models import PackOrder
from apps.pack.owner_visible import owner_visible as pack_visible
from apps.shop import constants as S
from apps.shop.models import ShopOrder
from apps.shop.owner_visible import owner_visible as shop_visible

TEMPLATE = Path(__file__).resolve().parent / "data" / "jnt-bulk-template.xls"
FIRST_DATA_ROW = 8  # 0-based; the column titles are on row 7
COLUMNS = 13

# Same value on every row (Coach Ed, 2026-12-10).
EXPRESS_TYPE = "EZ"
PARCEL_NAME = "TWC-Sante Order"
TOTAL_PARCELS = 1
PARCEL_VALUE = 500
COD_PHP = 0

# PLACEHOLDER (open question 1, asked of Coach Ed): weight of one Membership Pack parcel, kg. There is
# no SMP weight data yet. Also used for a Shop order whose catalog weights add up to 0.
SMP_WEIGHT_KG = Decimal("1.00")
# PLACEHOLDER (open question 2): the Remarks label of each package. The Regular label is pending.
SMP_REMARKS = {
    P.SALE_A: "Sante Membership Package A",
    P.SALE_B: "Sante Membership Package B",
    P.REGULAR: "Sante Membership Package",
}
# PLACEHOLDER (open question 3): Remarks does not carry our order number (SMP00001 / SO00001).
REMARKS_HAS_ORDER_NUMBER = False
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


def _row(receiver, mobile, address, weight, remarks):
    return [
        _text(receiver), format_phone(mobile), _address_line(address), _text(address.get("province")),
        _text(address.get("city")), _text(address.get("barangay")), EXPRESS_TYPE, PARCEL_NAME,
        float(weight), TOTAL_PARCELS, PARCEL_VALUE, COD_PHP, _text(remarks)[:REMARKS_MAX],
    ]


def pack_rows(site):
    orders = (
        pack_visible(PackOrder.objects.select_related("member"))
        .filter(order_state.ready_to_ship_q(), site=site).order_by("created_at", "pk")
    )
    rows = []
    for o in orders:
        a = o.delivery_address if isinstance(o.delivery_address, dict) else {}
        remarks = SMP_REMARKS.get(o.package, SMP_REMARKS[P.REGULAR])
        if REMARKS_HAS_ORDER_NUMBER:
            remarks = f"{remarks} {o.order_number}"
        rows.append(_row(
            a.get("receiver_name") or o.buyer_name, a.get("receiver_mobile") or o.contact_mobile, a,
            SMP_WEIGHT_KG, remarks,
        ))
    return rows


def _line_weights(lines):
    """{(product_id, revision): kg} from the catalog revision each line was placed on."""
    wanted = {(l.product_id, l.revision) for l in lines}
    found = {}
    for rev in CatalogProductRevision.objects.filter(product__public_id__in={p for p, _ in wanted}):
        if (rev.product.public_id, rev.revision) in wanted:
            found[(rev.product.public_id, rev.revision)] = rev.weight_kg
    return found


def shop_rows(site):
    orders = list(
        shop_visible(ShopOrder.objects.prefetch_related("lines"))
        .filter(site=site, payment_status=S.VERIFIED, shipped_on__isnull=True).order_by("created_at", "pk")
    )
    weights = _line_weights([l for o in orders for l in o.lines.all()])
    rows = []
    for o in orders:
        lines = list(o.lines.all())
        kg = sum((weights.get((l.product_id, l.revision), Decimal("0")) * l.quantity for l in lines), Decimal("0"))
        remarks = ", ".join(l.name if l.quantity == 1 else f"{l.name} x{l.quantity}" for l in lines)
        if REMARKS_HAS_ORDER_NUMBER:
            remarks = f"{remarks} {o.order_number}"
        a = o.delivery_address if isinstance(o.delivery_address, dict) else {}
        rows.append(_row(o.receiver_name, o.receiver_mobile, a, kg or SMP_WEIGHT_KG, remarks))
    return rows


def rows_for(site):
    return pack_rows(site) + shop_rows(site)


def build_file(site):
    """(bytes, row count) of the filled template; (None, 0) when nothing is ready to ship."""
    rows = rows_for(site)
    if not rows:
        return None, 0
    book = xlrd.open_workbook(TEMPLATE, formatting_info=True)
    out = copy_workbook(book)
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
