"""The 12.12 Mega Sale campaign (Coach Ed, 2026-12-08, SALE-1212-BUILD): three fixed bundles of two catalog
products, member and distributor only, free shipping, Xendit only, commission 0. Code, not catalog rows.
Adapted from the Affiliate Shop (apps/shop/api_affiliate.py, quote.py, placement.py)."""
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

CAMPAIGN = "sale_1212"
TZ = ZoneInfo("Asia/Manila")
STARTS_AT = datetime(2026, 12, 10, 0, 0, 0, tzinfo=TZ)  # inclusive
ENDS_AT = datetime(2026, 12, 16, 0, 0, 0, tzinfo=TZ)  # exclusive (shown as Dec 15, 11:59 PM)
INVOICE_SECONDS = 2 * 3600
BEFORE, DURING, AFTER = "before", "during", "after"
CANISTER, BOX = "SPHN01005", "SPHN01001"
COMPONENT_CODES = (CANISTER, BOX)


@dataclass(frozen=True)
class Bundle:
    id: str
    label: str
    name: str
    description: str
    components: tuple  # of (component code, qty)
    retail_centavos: int
    price_centavos: int

    @property
    def savings_centavos(self):
        return self.retail_centavos - self.price_centavos


BUNDLES = (
    Bundle("SALE1212-A", "Bundle A", "Canister Duo Pack", "2 Canisters (200g each)",
           ((CANISTER, 2),), 560000, 168000),
    Bundle("SALE1212-B", "Bundle B", "SB 10's Value Pack", "8 Boxes of SB 10's",
           ((BOX, 8),), 592000, 177600),
    Bundle("SALE1212-C", "Bundle C", "Canister + SB 10's Pack", "1 Canister + 4 Boxes of SB 10's",
           ((CANISTER, 1), (BOX, 4)), 576000, 172800),
)
BY_ID = {b.id: b for b in BUNDLES}


def enabled_site_ids():
    raw = str(getattr(settings, "SALE_1212_SITE_PUBLIC_IDS", "") or "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def site_enabled(site):
    return site.public_id in enabled_site_ids()


def now():
    """The clock: the real one, unless SALE_1212_TEST_NOW is set and DEBUG or SALE_1212_ALLOW_TEST_NOW allows it."""
    raw = str(getattr(settings, "SALE_1212_TEST_NOW", "") or "").strip()
    if raw and (settings.DEBUG or getattr(settings, "SALE_1212_ALLOW_TEST_NOW", False)):
        try:
            value = datetime.fromisoformat(raw)
        except ValueError:
            return timezone.now().astimezone(TZ)
        return (value if value.tzinfo else value.replace(tzinfo=TZ)).astimezone(TZ)
    return timezone.now().astimezone(TZ)


def state(at=None):
    at = at or now()
    if at < STARTS_AT:
        return BEFORE
    return DURING if at < ENDS_AT else AFTER


def required_components(lines):
    """{component code: units} for [(bundle, qty)]."""
    need = {}
    for bundle, qty in lines:
        for code, per in bundle.components:
            need[code] = need.get(code, 0) + per * qty
    return need
