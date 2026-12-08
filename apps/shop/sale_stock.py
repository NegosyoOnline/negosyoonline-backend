"""12.12 sale component stock: lock, deduct at placement, give back once for an unpaid order.

Callers hold the order row lock (`select_for_update`) when they release or reclaim, so the event guard
cannot race. The guard is the order's own events: the latest of `stock_released` / `stock_reclaimed`
says whether its units are held. A paid order never releases."""
from django.db import transaction

from apps.shop import constants as C, sale_1212
from apps.shop.models import ShopCampaignStock


def lock_rows(site, codes=sale_1212.COMPONENT_CODES):
    """{code: locked stock row}; a code without a row counts as 0 units left."""
    rows = ShopCampaignStock.objects.select_for_update().filter(
        site=site, campaign=sale_1212.CAMPAIGN, component_code__in=list(codes)
    ).order_by("pk")
    return {row.component_code: row for row in rows}


def units_left(site):
    """{code: units} without locking (state and quote)."""
    left = {code: 0 for code in sale_1212.COMPONENT_CODES}
    for code, units in ShopCampaignStock.objects.filter(
        site=site, campaign=sale_1212.CAMPAIGN
    ).values_list("component_code", "units_left"):
        left[code] = units
    return left


def short_codes(left, need):
    return [code for code, units in need.items() if left.get(code, 0) < units]


def deduct(rows, need):
    """Inside the placing transaction, after `lock_rows` and a passed check."""
    for code, units in need.items():
        row = rows[code]
        row.units_left -= units
        row.save(update_fields=["units_left", "updated_at"])


def order_need(order):
    need = {}
    for line in order.lines.all():
        bundle = sale_1212.BY_ID.get(line.code)
        if bundle is None:
            continue
        for code, units in sale_1212.required_components([(bundle, line.quantity)]).items():
            need[code] = need.get(code, 0) + units
    return need


def holds_stock(order):
    last = order.events.filter(kind__in=[C.EVENT_STOCK_RELEASED, C.EVENT_STOCK_RECLAIMED]).order_by("-pk").first()
    return last is None or last.kind == C.EVENT_STOCK_RECLAIMED


def release(order):
    """Give an unpaid sale order's units back, once. Call under the order's row lock, inside a transaction."""
    if order.campaign != sale_1212.CAMPAIGN or order.payment_status == C.VERIFIED or not holds_stock(order):
        return False
    need = order_need(order)
    with transaction.atomic():
        rows = lock_rows(order.site, need)
        for code, units in need.items():
            row = rows.get(code)
            if row is None:
                row = ShopCampaignStock.objects.create(
                    site=order.site, campaign=sale_1212.CAMPAIGN, component_code=code, units_left=0
                )
            row.units_left += units
            row.save(update_fields=["units_left", "updated_at"])
        order.add_event(C.EVENT_STOCK_RELEASED, note="sale stock returned")
    return True


def reclaim(order):
    """A payment that arrives after the units were given back: hold them again (as far as stock allows;
    the buyer has paid, so the order stands either way). Under the order's row lock."""
    if order.campaign != sale_1212.CAMPAIGN or holds_stock(order):
        return False
    need = order_need(order)
    with transaction.atomic():
        rows = lock_rows(order.site, need)
        for code, units in need.items():
            row = rows.get(code)
            if row is not None:
                row.units_left = max(0, row.units_left - units)
                row.save(update_fields=["units_left", "updated_at"])
        order.add_event(C.EVENT_STOCK_RECLAIMED, note="paid after release")
    return True
