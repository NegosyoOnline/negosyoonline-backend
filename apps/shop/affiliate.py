"""The Affiliate Shop's identity and price rule (Coach Ed, 2026-12-07, LEGACY-AFFILIATES-AND-AFFILIATE-SHOP).

An affiliate is a legacy TWCinc affiliate who is not a Santé member. Their orders are charged SRP
less SHOP_AFFILIATE_DISCOUNT_PCT (integer 0 to 50, default 0 = plain SRP), worked out per unit in
whole centavos, round half up. The server is the only source of the price.
TWCinc source: app/commerce/services/catalog.py (customer_price = SRP for the order builder)."""
from django.conf import settings

from apps.members.types import AFFILIATE, is_affiliate  # noqa: F401 (re-exported: other shop modules call affiliate.is_affiliate)


def discount_pct() -> int:
    try:
        return max(0, min(50, int(settings.SHOP_AFFILIATE_DISCOUNT_PCT)))
    except (AttributeError, TypeError, ValueError):
        return 0


def unit_centavos(srp_centavos: int) -> int:
    """round(SRP x (100 - pct) / 100), half up, in integer centavos."""
    return (srp_centavos * (100 - discount_pct()) * 2 + 100) // 200
