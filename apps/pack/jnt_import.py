"""The J&T tracking import (ClickUp z8uq9mrmrc, JNT-TRACKING-IMPORT; Coach Ed, 2026-12-10).

Coach Ed uploads the file he got from `jnt_export` after adding a tracking-number column. Each row is matched
by the order number that starts Remarks ("SMP00001 - ..."; any number the export wrote) with an exact lookup in this
site's pack orders, then its shop orders (found in both: skipped), and recorded through the same services as the single Add tracking / ship flow
(apps/pack/fulfillment.record_shipment, courier "jnt"; apps/shop/review.ship, courier "J&T Express"), so the
rules, the order event, state_version and notices are the single flow's. The shipped date is today in
Asia/Manila. One bad row never blocks the others: it is listed with its reason.

Accepts .xls (xlrd) and .xlsx (openpyxl), told apart by their first bytes. The tracking column is the one whose
header (row 7, 0-based) contains "tracking", else the first non-empty column after Remarks (index 12).
"""
import io
import re
from decimal import Decimal, InvalidOperation

import xlrd
from django.conf import settings

from apps.common.errors import ApiError
from apps.pack import fulfillment, order_state
from apps.pack.models import PackOrder
from apps.pack.owner_visible import owner_visible as pack_visible
from apps.shop import constants as S, review as shop_review
from apps.shop.models import ShopOrder
from apps.shop.owner_visible import owner_visible as shop_visible

FILE_MAX_BYTES = 8_000_000
HEADER_ROW, FIRST_DATA_ROW, REMARKS_COL = 7, 8, 12
SHEET = "List"
PACK_COURIER = "jnt"  # a code of the shared courier list (apps/pack/constants.py COURIERS)
SHOP_COURIER = "J&T Express"  # the shared courier list's label (apps/pack/constants.py COURIERS, code "jnt")
ORDER_NUMBER = re.compile(r"[A-Z0-9]+")
PLAIN_NUMBER = re.compile(r"^\d+(\.0+)?$")
EXPONENT_NUMBER = re.compile(r"^\d+(\.\d+)?[eE]\+?\d+$")


def _bad(message, code="invalid_file"):
    return ApiError(code, message, status=422)


def _grid_xls(data):
    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True)
        sheet = book.sheet_by_name(SHEET) if SHEET in book.sheet_names() else book.sheet_by_index(0)
        return [sheet.row_values(r) for r in range(sheet.nrows)]
    except Exception:  # xlrd raises several kinds on a damaged file
        raise _bad("We could not read that file. Upload the J&T file you downloaded, with the tracking column added.")


def _grid_xlsx(data):
    from openpyxl import load_workbook

    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = book[SHEET] if SHEET in book.sheetnames else book.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    except Exception:
        raise _bad("We could not read that file. Upload the J&T file you downloaded, with the tracking column added.")


def read_grid(data):
    if not data or len(data) > FILE_MAX_BYTES:
        raise _bad("That file is empty or too large.", "invalid_file")
    if data[:4] == b"\xd0\xcf\x11\xe0":
        return _grid_xls(data)
    if data[:2] == b"PK":
        return _grid_xlsx(data)
    raise _bad("That is not an Excel file. Upload the .xls you downloaded (or .xlsx).")


def _blank(value):
    return value is None or str(value).strip() == ""


def tracking_column(grid):
    """The column of the tracking numbers, or a 422."""
    header = grid[HEADER_ROW] if len(grid) > HEADER_ROW else []
    for i, cell in enumerate(header):
        if "tracking" in str(cell or "").lower():
            return i
    width = max((len(r) for r in grid[HEADER_ROW:]), default=0)
    for i in range(REMARKS_COL + 1, width):
        if any(i < len(r) and not _blank(r[i]) for r in grid[HEADER_ROW:]):
            return i
    raise _bad("We could not find a tracking number column. Add one after Remarks and upload the file again.", "no_tracking_column")


def order_number_of(remarks):
    """The order number leading Remarks: the text before the first " - ", else the first word; upper case, letters and digits only."""
    text = str(remarks or "").strip()
    head = text.split(" - ", 1)[0] if " - " in text else (text.split() or [""])[0]
    head = head.strip().upper()
    return head if ORDER_NUMBER.fullmatch(head) else None


def clean_tracking(value):
    """The tracking text: trimmed; a number Excel made a float is plain digits (no '.0', no exponent)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        d = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
        return format(d.quantize(Decimal(1)), "f") if d == d.to_integral_value() else format(d, "f")
    text = str(value).strip()
    if PLAIN_NUMBER.match(text):
        return text.split(".")[0]
    if EXPONENT_NUMBER.match(text):
        try:
            return format(Decimal(text).quantize(Decimal(1)), "f")
        except InvalidOperation:
            return text
    return text


def _message(error):
    for messages in (error.fields or {}).values():
        if messages:
            return str(messages[0])
    return error.message


def _ship_pack(order, tracking, account, site, label):
    if not settings.PACK_SHIPPING_ENABLED:
        return "Shipping is not turned on yet."
    if order.shipment_recorded_at is not None:
        return "Already shipped."
    if not PackOrder.objects.filter(order_state.ready_to_ship_q(), pk=order.pk).exists():
        return "Not Ready to ship."
    fulfillment.record_shipment(
        account, site, order.pk, state_version=order.state_version, courier=PACK_COURIER,
        tracking_number=tracking, shipped_on=fulfillment.manila_today().isoformat(), actor_label=label,
    )
    return None


def _ship_shop(order, tracking, account, site, label):
    if order.shipped_on is not None:
        return "Already shipped."
    if order.payment_status != S.VERIFIED:
        return "Not Ready to ship."
    shop_review.ship(
        account, site, order.pk, state_version=order.state_version, courier=SHOP_COURIER, tracking_no=tracking,
        shipped_on=None, actor_label=label,  # None is today (Asia/Manila)
    )
    return None


def import_tracking(site, account, label, data, pack_on=True, shop_on=True):
    """{updated: [{order, tracking}], skipped: [{row, order, reason}]} for one uploaded file. `pack_on` and `shop_on` are
    the owner routes' own switches (PACK_ENABLED, SHOP_ENABLED); a row of a kind that is off is skipped, as its single flow answers 404."""
    grid = read_grid(data)
    col = tracking_column(grid)
    updated, skipped, seen = [], [], set()

    def skip(row, order, reason):
        skipped.append({"row": row, "order": order, "reason": reason})

    for index in range(FIRST_DATA_ROW, len(grid)):
        row = grid[index]
        remarks = row[REMARKS_COL] if len(row) > REMARKS_COL else None
        raw = row[col] if col < len(row) else None
        if _blank(remarks) and _blank(raw):
            continue  # an empty template row
        number_row = index + 1  # the row as Excel shows it
        number = order_number_of(remarks)
        if number is None:
            skip(number_row, "", "No order number at the start of Remarks.")
            continue
        tracking = clean_tracking(raw)
        if number in seen:
            skip(number_row, number, "This order appears more than once in the file.")
            continue
        seen.add(number)
        if not tracking:
            skip(number_row, number, "No tracking number.")
            continue
        pack_order = pack_visible(PackOrder.objects.all()).filter(site=site, order_number=number).first()
        shop_order = shop_visible(ShopOrder.objects.all()).filter(site=site, order_number=number).first()
        if pack_order is not None and shop_order is not None:
            skip(number_row, number, "Order number matches more than one order.")
            continue
        order = pack_order or shop_order
        if order is None:
            skip(number_row, number, "Order not found.")
            continue
        is_pack = pack_order is not None
        if not (pack_on if is_pack else shop_on):
            skip(number_row, number, "Package orders are not turned on." if is_pack else "Shop orders are not turned on.")
            continue
        try:
            reason = (_ship_pack if is_pack else _ship_shop)(order, tracking, account, site, label)
        except ApiError as error:
            reason = _message(error)
        if reason:
            skip(number_row, number, reason)
        else:
            updated.append({"order": number, "tracking": tracking})
    return {"updated": updated, "skipped": skipped}
