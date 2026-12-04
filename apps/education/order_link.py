"""The official order link of a product (PIC). Orders happen on the official Santé website
(partner.mysante.com, ruling PIC-ORDER-DOMAIN, Coach Ed 2026-12-04), never in our checkout.
A link is shown only when it is https on an allowed host, with no userinfo and no port, and
carries no referral or cart parameter (`ref`, `cart`: the base URL is member-neutral, a cart is never
filled). The member's own Santé referral code (ruling SANTE-REF-PER-MEMBER, Coach Ed 2026-12-04) is
added server-side by `order_out`: base params minus country, then `ref=<code>`, then `country=PH`. A variant's own URL that fails falls back to ORDER_URL_GLOBAL, so the button is enabled
by default. Staff validation (BE-2) uses `is_valid_order_url`."""
import re
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

ORDER_URL_ALLOWED_HOSTS: frozenset[str] = frozenset({"partner.mysante.com"})
ORDER_URL_GLOBAL = "https://partner.mysante.com/?country=PH"
REFUSED_PARAMS = frozenset({"ref", "cart"})
STOREFRONT_URL = "https://partner.mysante.com/p/storefront-{code}?country=PH"

REF_RE = re.compile(r"[A-Za-z0-9_=-]{1,64}")
COUNTRY = "PH"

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


def has_ref_param(value):
    """True when the URL carries a `ref` parameter in any case, even with an empty value."""
    try:
        return any(k.lower() == "ref" for k, _ in parse_qsl(urlsplit(value).query, keep_blank_values=True))
    except ValueError:
        return False


def is_valid_order_url(value):
    return safe_url(value) is not None


def member_ref_code(member):
    """The signed-in member's own Santé referral code, "" when there is none.
    The code is `Member.sante_ref_code` (SANTE members.0013, branch feat/sante-ref-code-be). It is read
    defensively, so merge order does not matter: "" until that field exists. Same charset as SANTE's
    clean_sante_ref, re-checked by valid_ref_code."""
    return getattr(member, "sante_ref_code", "") or ""


def valid_ref_code(code):
    """The code when it is 1-64 characters of [A-Za-z0-9_=-], else ""."""
    return code if isinstance(code, str) and REF_RE.fullmatch(code) else ""


def with_ref(url, code):
    """`url` with its own params minus country, then ref=<url-encoded code>, then country=PH."""
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "country"]
    if code:
        pairs.append(("ref", code))
    pairs.append(("country", COUNTRY))
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in pairs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def order_out(variant_url, ref_code=""):
    """{url, enabled, note, ref_applied}: the variant's own URL, else the global one, each validated,
    with the member's code added when it is valid."""
    base = safe_url(variant_url) or safe_url(ORDER_URL_GLOBAL)
    if base is None:
        return {"url": None, "enabled": False, "note": NOTE_DISABLED, "ref_applied": False}
    code = valid_ref_code(ref_code)
    return {"url": with_ref(base, code), "enabled": True, "note": NOTE_ENABLED, "ref_applied": bool(code)}
