"""The J&T daily status file (ClickUp z8uq9mt6n0, JNT-DAILY-STATUS-FILE; Coach Ed, 2026-12-12).

Download: one .xlsx of every order on the owner's Shipped card (pack and shop: verified, shipped, not delivered, not
returned), oldest shipped first, with blank "New status" and "Delivered on" columns. Upload: Coach Ed fills them in
(Delivered / RTS) and returns the file; `process` checks every row and, when `apply` is true, applies each row on its
own through the single flow's services (apps/pack/fulfillment.confirm_delivery / mark_returned, apps/shop/review.deliver
/ mark_returned), so the rules, the order event, state_version and notices are the single flow's. One bad row never
blocks the others. A preview (`apply` false) writes nothing. The export and import of the J&T booking file
(jnt_export.py, jnt_import.py) are unchanged; this module only borrows their helpers.
"""
import io
from datetime import date, datetime

from django.conf import settings

from apps.common.errors import ApiError
from apps.pack import constants as P, fulfillment, jnt_export, jnt_import
from apps.pack.models import PackOrder
from apps.pack.owner_visible import owner_visible as pack_visible
from apps.shop import constants as S, review as shop_review
from apps.shop.models import ShopOrder
from apps.shop.owner_visible import owner_visible as shop_visible

SHEET = "Shipped"
COLUMNS = (
    "Order #", "Buyer", "Receiver", "Receiver mobile", "Courier", "Tracking #", "Shipped on", "Current status",
    "New status", "Delivered on",
)
ORDER_COL, TRACKING_COL, NEW_STATUS_COL, DELIVERED_COL = 0, 5, 8, 9
CURRENT_STATUS = "Shipped"
SOURCE = "status_file"
CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DELIVERED, RTS = "delivered", "rts"
STATUS_WORDS = {"delivered": DELIVERED, "rts": RTS, "returned": RTS, "return to sender": RTS}
MSG_STATUS = "New status must be Delivered or RTS."
MSG_TRACKING = "Tracking number changed since the download."
MSG_DATE = "Delivered on must be a date (YYYY-MM-DD)."
MSG_BAD_FILE = "We could not read that file. Upload the shipped orders file you downloaded."
MSG_COLUMNS = "The file needs the columns Order #, Tracking # and New status. Upload the shipped orders file you downloaded."


def file_name():
    return f"shipped-orders-{fulfillment.manila_today().isoformat()}.xlsx"


# --- download -------------------------------------------------------------------------------------------------------

def _dict(value):
    return value if isinstance(value, dict) else {}


def shipped_pack(site):
    """The pack orders the owner list calls shipped (apps/pack/api_owner.py FILTERS["shipped"]), verified."""
    return list(
        pack_visible(PackOrder.objects.select_related("member")).filter(
            site=site, payment_status=P.VERIFIED, shipment_recorded_at__isnull=False,
            delivery_confirmed_at__isnull=True, returned_at__isnull=True,
        )
    )


def shipped_shop(site):
    """The shop orders whose owner-list status is "shipped" (apps/shop/api_owner.py fulfilment_status)."""
    return list(
        shop_visible(ShopOrder.objects.select_related("member")).filter(
            site=site, payment_status=S.VERIFIED, shipped_on__isnull=False, delivered_on__isnull=True,
            returned_at__isnull=True,
        )
    )


def _pack_row(o):
    a = _dict(o.delivery_address)
    return [
        o.order_number, o.buyer_name, jnt_export._text(a.get("receiver_name") or o.buyer_name),
        jnt_export.format_phone(a.get("receiver_mobile") or o.contact_mobile), o.courier_name, o.tracking_number,
        o.shipped_on, CURRENT_STATUS, None, None,
    ]


def _shop_row(o):
    buyer = o.member.full_name if o.member_id else o.receiver_name
    return [
        o.order_number, buyer, o.receiver_name, jnt_export.format_phone(o.receiver_mobile), o.courier, o.tracking_no,
        o.shipped_on, CURRENT_STATUS, None, None,
    ]


def rows_for(site):
    """Pack and shop rows together, oldest shipped first."""
    keyed = [(o, _pack_row(o)) for o in shipped_pack(site)] + [(o, _shop_row(o)) for o in shipped_shop(site)]
    keyed.sort(key=lambda pair: (pair[0].shipped_on, pair[0].shipment_recorded_at.timestamp() if pair[0].shipment_recorded_at else 0, pair[0].order_number))
    return [row for _o, row in keyed]


def build_file(site):
    """(bytes, row count) of the shipped orders workbook; (None, 0) when nothing is shipped."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.worksheet.datavalidation import DataValidation

    rows = rows_for(site)
    if not rows:
        return None, 0
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET
    sheet.append(list(COLUMNS))
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        sheet.append(row)
    for r in range(2, len(rows) + 2):
        for c in (4, 6):  # Receiver mobile, Tracking #: text, so Excel keeps the leading zero and the digits
            sheet.cell(row=r, column=c).number_format = "@"
        sheet.cell(row=r, column=7).number_format = "yyyy-mm-dd"
        sheet.cell(row=r, column=10).number_format = "yyyy-mm-dd"
    last = len(rows) + 1
    validation = DataValidation(type="list", formula1='"Delivered,RTS"', allow_blank=True)
    sheet.add_data_validation(validation)
    validation.add(f"I2:I{max(last, 500)}")
    for letter, width in zip("ABCDEFGHIJ", (14, 24, 24, 16, 16, 20, 13, 15, 12, 14)):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue(), len(rows)


# --- upload ---------------------------------------------------------------------------------------------------------

def _bad(message, code="invalid_file"):
    return ApiError(code, message, status=422)


def _grid(data):
    from openpyxl import load_workbook

    if not data or len(data) > jnt_import.FILE_MAX_BYTES:
        raise _bad("That file is empty or too large.")
    if data[:2] != b"PK":
        raise _bad("That is not an Excel file. Upload the .xlsx you downloaded.")
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = book[SHEET] if SHEET in book.sheetnames else book.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    except Exception:  # openpyxl raises several kinds on a damaged file
        raise _bad(MSG_BAD_FILE)


def _columns(grid):
    """{name: index} of the header row's columns, matched by title (case-insensitive); the 3 needed ones or a 422."""
    header = [str(c or "").strip().lower() for c in (grid[0] if grid else [])]
    found = {}
    for key, title in (("order", "order #"), ("tracking", "tracking #"), ("status", "new status"), ("delivered", "delivered on")):
        found[key] = header.index(title) if title in header else None
    if None in (found["order"], found["tracking"], found["status"]):
        raise _bad(MSG_COLUMNS, "missing_columns")
    return found


def _cell(row, index):
    return row[index] if index is not None and index < len(row) else None


def _blank(value):
    return value is None or str(value).strip() == ""


def _day(value):
    """None (blank), False (unreadable) or a date: a date cell, or text YYYY-MM-DD."""
    if _blank(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        return False


def _state_reason(order, is_pack, action):
    """(reason, unchanged): the single flow's refusal for `order` and `action`, without writing; unchanged is true when
    the order is already in the final state asked for."""
    if is_pack:
        delivered, returned, shipped = order.delivery_confirmed_at is not None, order.returned_at is not None, order.shipment_recorded_at is not None
        not_shipped, already_delivered, already_returned, returned_final = P.MSG_NOT_SHIPPED, P.MSG_ALREADY_DELIVERED, P.MSG_ALREADY_RETURNED, P.MSG_RETURNED_FINAL
    else:
        delivered, returned, shipped = order.delivered_on is not None, order.returned_at is not None, order.shipped_on is not None
        not_shipped, already_delivered, already_returned, returned_final = S.MSG_NOT_SHIPPED, S.MSG_DELIVERED_FINAL, S.MSG_ALREADY_RETURNED, S.MSG_WRONG_STATUS
    if action == DELIVERED and delivered:
        return None, True
    if action == RTS and returned:
        return None, True
    if not shipped:
        return not_shipped, False
    if action == DELIVERED:
        return (returned_final if returned else None), False
    return (already_delivered if delivered else None), False


def _date_reason(order, is_pack, day):
    """The single flow's delivery-date refusal (not before shipped, not in the future), or None."""
    today = fulfillment.manila_today() if is_pack else shop_review.today()
    if day > today:
        return P.MSG_SHIP["delivered_on"] if is_pack else S.MSG_BAD_DATE
    if day < order.shipped_on:
        return P.MSG_SHIP["delivered_on"] if is_pack else S.MSG_SHIP_DATE_ORDER
    return None


def _orders_by_number(site, grid, cols):
    """({number: PackOrder}, {number: ShopOrder}) for every order number the file's filled-in rows name: two queries in
    chunks instead of two per row. The first order per number by id, as the per-row `.first()` was."""
    numbers = set()
    for row in grid[1:]:
        if not _blank(_cell(row, cols["status"])):
            number = jnt_import.order_number_of(_cell(row, cols["order"]))
            if number is not None:
                numbers.add(number)
    found = ({}, {})
    for chunk in (list(numbers)[i:i + 500] for i in range(0, len(numbers), 500)):
        for table, model, visible in ((found[0], PackOrder, pack_visible), (found[1], ShopOrder, shop_visible)):
            for order in visible(model.objects.all()).filter(site=site, order_number__in=chunk).order_by("pk"):
                table.setdefault(order.order_number, order)
    return found


def process(site, account, label, data, *, apply, pack_on=True, shop_on=True):
    """{applied, delivered, returned, unchanged, skipped, counts} for one uploaded file. With `apply` false nothing is
    written; with it true each row is applied on its own. `pack_on` / `shop_on` are the owner routes' own switches."""
    grid = _grid(data)
    cols = _columns(grid)
    delivered, returned, unchanged, skipped, seen = [], [], [], [], set()
    blank = 0
    packs, shops = _orders_by_number(site, grid, cols)

    def skip(row, order, reason):
        skipped.append({"row": row, "order": order, "reason": reason})

    for index in range(1, len(grid)):
        row = grid[index]
        number_row = index + 1  # the row as Excel shows it
        raw_number, raw_status = _cell(row, cols["order"]), _cell(row, cols["status"])
        if _blank(raw_number) and _blank(raw_status):
            continue  # an empty row
        if _blank(raw_status):
            blank += 1  # no change; not an error
            continue
        number = jnt_import.order_number_of(raw_number)
        if number is None:
            skip(number_row, "", "No order number in Order #.")
            continue
        if number in seen:
            skip(number_row, number, "This order appears more than once in the file.")
            continue
        seen.add(number)
        action = STATUS_WORDS.get(" ".join(str(raw_status).split()).lower())
        if action is None:
            skip(number_row, number, MSG_STATUS)
            continue
        pack_order, shop_order = packs.get(number), shops.get(number)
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
        current = (order.tracking_number if is_pack else order.tracking_no) or ""
        if jnt_import.clean_tracking(_cell(row, cols["tracking"])) != current.strip():
            skip(number_row, number, MSG_TRACKING)
            continue
        if is_pack and not settings.PACK_SHIPPING_ENABLED:
            skip(number_row, number, "Shipping is not turned on yet.")
            continue
        reason, same = _state_reason(order, is_pack, action)
        if same:
            unchanged.append({"row": number_row, "order": number, "status": "Delivered" if action == DELIVERED else "RTS"})
            continue
        if reason:
            skip(number_row, number, reason)
            continue
        day = None
        if action == DELIVERED:
            day = _day(_cell(row, cols["delivered"]))
            if day is False:
                skip(number_row, number, MSG_DATE)
                continue
            day = day or (fulfillment.manila_today() if is_pack else shop_review.today())
            reason = _date_reason(order, is_pack, day)
            if reason:
                skip(number_row, number, reason)
                continue
        if apply:
            try:
                _apply(order, is_pack, action, day, account, site, label)
            except ApiError as error:
                skip(number_row, number, jnt_import._message(error))
                continue
        if action == DELIVERED:
            delivered.append({"row": number_row, "order": number, "delivered_on": day.isoformat()})
        else:
            returned.append({"row": number_row, "order": number})
    return {
        "applied": bool(apply), "delivered": delivered, "returned": returned, "unchanged": unchanged, "skipped": skipped,
        "counts": {
            "delivered": len(delivered), "returned": len(returned), "unchanged": len(unchanged),
            "skipped": len(skipped), "blank": blank,
        },
    }


def _apply(order, is_pack, action, day, account, site, label):
    if is_pack and action == DELIVERED:
        fulfillment.confirm_delivery(
            account, site, order.pk, state_version=order.state_version, delivered_on=day, actor_label=label, source=SOURCE,
        )
    elif is_pack:
        fulfillment.mark_returned(account, site, order.pk, state_version=order.state_version, actor_label=label)
    elif action == DELIVERED:
        shop_review.deliver(account, site, order.pk, state_version=order.state_version, delivered_on=day, actor_label=label)
    else:
        shop_review.mark_returned(account, site, order.pk, state_version=order.state_version, actor_label=label)
