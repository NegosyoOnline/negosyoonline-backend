"""The official order link of a product (PIC). Orders happen on the official Santé website, never
in our checkout. A link is shown only when its host is on ORDER_URL_ALLOWED_HOSTS, a code
constant that stays EMPTY until Coach Ed names the domain (Manager, 2026-12-04: do not guess
one). Empty set = every link is refused = the order button is disabled with the note below."""
from urllib.parse import urlsplit

ORDER_URL_ALLOWED_HOSTS: frozenset[str] = frozenset()
GLOBAL_ORDER_URL = ""  # the approved global official ordering URL; empty until named

NOTE_ENABLED = "Orders are processed through the official Santé website."
NOTE_DISABLED = "Ordering link coming soon. Orders are processed through the official Santé website."


def safe_url(value):
    """The value when it is an https URL on an allowed host (no credentials), else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = urlsplit(value.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme != "https" or not host or parts.username or parts.password:
        return None
    if host not in {h.lower() for h in ORDER_URL_ALLOWED_HOSTS}:
        return None
    return value.strip()


def order_out(variant_url):
    """{url, enabled, note}: the variant's own URL, else the global one, each validated."""
    url = safe_url(variant_url) or safe_url(GLOBAL_ORDER_URL)
    return {"url": url, "enabled": url is not None, "note": NOTE_ENABLED if url else NOTE_DISABLED}
