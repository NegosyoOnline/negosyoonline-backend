"""The official order link of a product (PIC). Orders happen on the official Santé website
(partner.mysante.com, ruling PIC-ORDER-DOMAIN, Coach Ed 2026-12-04), never in our checkout.
A link is shown only when it is https on an allowed host, with no userinfo and no port, and
carries no referral or cart parameter (`ref`, `cart`: no referral id is invented, a cart is never
filled). A variant's own URL that fails falls back to ORDER_URL_GLOBAL, so the button is enabled
by default. Staff validation (BE-2) uses `is_valid_order_url`."""
from urllib.parse import parse_qsl, urlsplit

ORDER_URL_ALLOWED_HOSTS: frozenset[str] = frozenset({"partner.mysante.com"})
ORDER_URL_GLOBAL = "https://partner.mysante.com/?country=PH"
REFUSED_PARAMS = frozenset({"ref", "cart"})
STOREFRONT_URL = "https://partner.mysante.com/p/storefront-{code}?country=PH"

NOTE_ENABLED = "Orders are processed through the official Santé website."
NOTE_DISABLED = "Ordering link coming soon. Orders are processed through the official Santé website."


def storefront_url(code):
    """The variant URL for a catalog code that exists on Santé's site (code lower-cased)."""
    return STOREFRONT_URL.format(code=code.lower())


def safe_url(value):
    """The value when it is a valid official order URL, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        parts = urlsplit(value)
        host, port = (parts.hostname or "").lower(), parts.port
        params = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    except ValueError:
        return None
    if parts.scheme != "https" or not host or parts.username is not None or parts.password is not None or port:
        return None
    if host not in {h.lower() for h in ORDER_URL_ALLOWED_HOSTS} or params & REFUSED_PARAMS:
        return None
    return value


def is_valid_order_url(value):
    return safe_url(value) is not None


def order_out(variant_url):
    """{url, enabled, note}: the variant's own URL, else the global one, each validated."""
    url = safe_url(variant_url) or safe_url(ORDER_URL_GLOBAL)
    return {"url": url, "enabled": url is not None, "note": NOTE_ENABLED if url else NOTE_DISABLED}
