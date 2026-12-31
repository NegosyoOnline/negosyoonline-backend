"""The January canister offer (ClickUp z8uq9mywgt, APPROVED DESIGN 2026-12-31): one canister and a free
shaker while a stocked count lasts, then the 2-box pack again by itself.

One count per site, shared by both funnels: the ShopCampaignStock row campaign `pack_2027`, component
`PACK-CANISTER` (no row is 0). Everything asks `packs_left(site)`, so a later change of where the number
comes from stays in this module. No public answer carries the number.

Writers hold the Site row lock (and the order row lock for an existing order), then lock the count row.
An order's claim on the count is guarded by its own events, as apps/shop/sale_stock.py does: the latest of
`pack_canister_returned` / `pack_canister_retaken` says whether it still holds one. These kinds are not in
ORDER_EVENT_KINDS (adding them changes the field's choices and needs a migration)."""
import logging

from django.db import transaction

from apps.pack import constants as C
from apps.shop.models import ShopCampaignStock

logger = logging.getLogger(__name__)

CAMPAIGN, COMPONENT = "pack_2027", "PACK-CANISTER"
EVENT_RETURNED, EVENT_RETAKEN = "pack_canister_returned", "pack_canister_retaken"


def _rows(site_id):
    return ShopCampaignStock.objects.filter(site_id=site_id, campaign=CAMPAIGN, component_code=COMPONENT)


def packs_left(site):
    """Canister packs still to sell on this site."""
    return _rows(site.pk).values_list("units_left", flat=True).first() or 0


def locked_packs_left(site):
    """packs_left with the count row locked until the caller's transaction ends."""
    row = _rows(site.pk).select_for_update().first()
    return row.units_left if row else 0


def set_packs(site, units):
    """The operator's number (manage.py pack_canister_stock). Under the Site row lock."""
    ShopCampaignStock.objects.update_or_create(
        site=site, campaign=CAMPAIGN, component_code=COMPONENT, defaults={"units_left": units}
    )


def on_offer(site, now):
    return now >= C.JANUARY_STARTS and packs_left(site) > 0


def contents_now(site, now):
    """What the `regular` package is now, in the public word."""
    return C.CONTENTS_CANISTER if on_offer(site, now) else C.CONTENTS_BOXES


def take(site):
    """Take one, inside the caller's transaction. False when none is left (never below 0)."""
    with transaction.atomic():
        row = _rows(site.pk).select_for_update().first()
        if row is None or row.units_left < 1:
            return False
        row.units_left -= 1
        row.save(update_fields=["units_left", "updated_at"])
    return True


def holds(order):
    if order.contents != C.CONTENTS_CANISTER:
        return False
    last = order.events.filter(kind__in=(EVENT_RETURNED, EVENT_RETAKEN)).order_by("-pk").first()
    return last is None or last.kind == EVENT_RETAKEN


def give_back(order):
    """The order's canister returns to the count, once: an unpaid online order that expired or was closed,
    or a test order being deleted. Call under the order's row lock, inside a transaction."""
    if not holds(order):
        return False
    with transaction.atomic():
        row, _ = ShopCampaignStock.objects.select_for_update().get_or_create(
            site_id=order.site_id, campaign=CAMPAIGN, component_code=COMPONENT, defaults={"units_left": 0}
        )
        row.units_left += 1
        row.save(update_fields=["units_left", "updated_at"])
        order.add_event(EVENT_RETURNED)
    return True


def take_again(order):
    """Money arrived for an order whose canister was given back: take one again if one is left. The order
    keeps its contents either way (the buyer was promised them); with none left it is logged and the order
    holds nothing, so a later give-back cannot add a unit that was never taken. Under the order's row lock."""
    if order.contents != C.CONTENTS_CANISTER or holds(order):
        return False
    with transaction.atomic():
        if not take(order.site):
            logger.warning("pack canister paid after give-back, none left site=%s order=%s", order.site_id, order.pk)
            return False
        order.add_event(EVENT_RETAKEN)
    return True
