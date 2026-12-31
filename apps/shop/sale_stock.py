"""Sale campaign component and gift stock (12.12, Christmas Gift, Year-End, January 2027): lock, deduct at placement, give back once for an unpaid order.

Callers hold the order row lock (`select_for_update`) when they release or reclaim, so the event guard
cannot race. The guard is the order's own events: the latest of `stock_released` / `stock_reclaimed`
says whether its units are held. A paid order never releases."""
from django.db import transaction

from apps.shop import campaigns, constants as C
from apps.shop.models import ShopCampaignStock


def _campaign(campaign):
    return campaign or campaigns.SALE_1212


def lock_rows(site, codes=None, campaign=None):
    """{code: locked stock row}; a code without a row counts as 0 units left."""
    campaign = _campaign(campaign)
    codes = campaign.stock_codes if codes is None else codes
    rows = ShopCampaignStock.objects.select_for_update().filter(
        site=site, campaign=campaign.key, component_code__in=list(codes)
    ).order_by("pk")
    return {row.component_code: row for row in rows}


def units_left(site, campaign=None):
    """{code: units} without locking (state and quote)."""
    campaign = _campaign(campaign)
    left = {code: 0 for code in campaign.stock_codes}
    for code, units in ShopCampaignStock.objects.filter(
        site=site, campaign=campaign.key, component_code__in=campaign.stock_codes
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


def order_need(order, campaign):
    """Units an order holds: counted from its bundle lines only; its 0-price gift lines are not counted again."""
    need = {}
    held = campaign.held_by_line_code  # an order keeps the contents and gifts it was placed with
    for line in order.lines.all():
        bundle = held.get(line.code)
        if bundle is None:
            continue
        for code, units in campaign.required_components([(bundle, line.quantity)]).items():
            need[code] = need.get(code, 0) + units
    return need


def holds_stock(order):
    last = order.events.filter(kind__in=[C.EVENT_STOCK_RELEASED, C.EVENT_STOCK_RECLAIMED]).order_by("-pk").first()
    return last is None or last.kind == C.EVENT_STOCK_RECLAIMED


def release(order):
    """Give an unpaid sale order's units back, once. Call under the order's row lock, inside a transaction."""
    campaign = campaigns.get(order.campaign)
    if campaign is None or order.payment_status == C.VERIFIED or not holds_stock(order):
        return False
    need = order_need(order, campaign)
    with transaction.atomic():
        rows = lock_rows(order.site, need, campaign)
        for code, units in need.items():
            row = rows.get(code)
            if row is None:
                row = ShopCampaignStock.objects.create(
                    site=order.site, campaign=campaign.key, component_code=code, units_left=0
                )
            row.units_left += units
            row.save(update_fields=["units_left", "updated_at"])
        order.add_event(C.EVENT_STOCK_RELEASED, note="sale stock returned")
    return True


def reclaim(order):
    """A payment that arrives after the units were given back: hold them again (as far as stock allows;
    the buyer has paid, so the order stands either way). Under the order's row lock."""
    campaign = campaigns.get(order.campaign)
    if campaign is None or holds_stock(order):
        return False
    need = order_need(order, campaign)
    with transaction.atomic():
        rows = lock_rows(order.site, need, campaign)
        for code, units in need.items():
            row = rows.get(code)
            if row is not None:
                row.units_left = max(0, row.units_left - units)
                row.save(update_fields=["units_left", "updated_at"])
        order.add_event(C.EVENT_STOCK_RECLAIMED, note="paid after release")
    return True
