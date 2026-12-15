"""The 12.12 Mega Sale campaign (Coach Ed, 2026-12-08, SALE-1212-BUILD). Its description now lives in the
campaign registry (apps/shop/campaigns.py); this module keeps the original names importable."""
from apps.shop import campaigns
from apps.shop.campaigns import (  # noqa: F401
    AFTER, BEFORE, BOX, CANISTER, DURING, TZ, Bundle, enabled_site_ids, now, site_enabled,
)

SALE = campaigns.SALE_1212
CAMPAIGN = SALE.key
STARTS_AT = SALE.starts_at  # inclusive
ENDS_AT = SALE.ends_at  # exclusive (shown as Dec 15, 11:59 PM)
INVOICE_SECONDS = SALE.invoice_seconds
COMPONENT_CODES = SALE.stock_codes
BUNDLES = SALE.bundles
BY_ID = SALE.by_id


def state(at=None):
    return SALE.state(at)


def required_components(lines):
    return SALE.required_components(lines)
