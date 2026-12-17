"""The official order link of a product (PIC). Orders happen on the official Santé website
(partner.mysante.com, ruling PIC-ORDER-DOMAIN, Coach Ed 2026-12-04), never in our checkout.
A link is shown only when it is https on an allowed host, with no userinfo and no port, and
carries no referral parameter and no cart parameter other than `cart=premium` (the base URL is
member-neutral). The member's own Santé referral code (ruling SANTE-REF-PER-MEMBER, Coach Ed 2026-12-04) is
added server-side by `order_out`: base params, then `ref=<code>`, `country=PH`, `cart=premium`. A variant with no
saved URL gets the link built from its SKU (ruling ORDER-LINK-FROM-SKU, Coach Ed 2026-12-07):
https://partner.mysante.com/p/storefront-<sku lower-cased>?ref=<code>&country=PH&cart=premium. A saved URL stays an
override; with no saved URL and no SKU, or an invalid saved URL, it falls back to ORDER_URL_GLOBAL, so the button is enabled
by default. Staff validation (BE-2) uses `is_valid_order_url`."""
import re
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

ORDER_URL_ALLOWED_HOSTS: frozenset[str] = frozenset({"partner.mysante.com"})
ORDER_URL_GLOBAL = "https://partner.mysante.com/?country=PH"
REFUSED_PARAMS = frozenset({"ref", "cart"})
ALLOWED_CART = "premium"  # the one cart value accepted (and appended to order links)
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
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        # `cart` is refused unless its value is exactly "premium"
        params = {k.lower() for k, v in pairs if not (k.lower() == "cart" and v == ALLOWED_CART)}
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


def with_ref(url, code, cart=False):
    """`url` with its own params minus country (and cart when `cart`), then ref=<url-encoded code>,
    country=PH, and cart=premium when `cart`."""
    parts = urlsplit(url)
    drop = {"country", "cart"} if cart else {"country"}
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in drop]
    if code:
        pairs.append(("ref", code))
    pairs.append(("country", COUNTRY))
    if cart:
        pairs.append(("cart", ALLOWED_CART))
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in pairs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def sku_base_url(sku):
    """The storefront URL for a variant SKU (lower-cased), "" when there is no usable SKU."""
    sku = sku.strip().lower() if isinstance(sku, str) else ""
    return STOREFRONT_URL.format(code=quote(sku, safe="-_")) if sku else ""


def order_out(variant_url, ref_code="", sku=""):
    """{url, enabled, note, ref_applied}: the variant's saved URL (an override), else the link built
    from its SKU, else the global one, each validated, with the member's code added when it is valid.
    Saved and SKU links also carry cart=premium; the global one does not."""
    base, cart = safe_url(variant_url), True
    if base is None:
        base = safe_url(sku_base_url(sku))
    if base is None:
        base, cart = safe_url(ORDER_URL_GLOBAL), False
    if base is None:
        return {"url": None, "enabled": False, "note": NOTE_DISABLED, "ref_applied": False}
    code = valid_ref_code(ref_code)
    return {"url": with_ref(base, code, cart), "enabled": True, "note": NOTE_ENABLED, "ref_applied": bool(code)}


SHOP_URL = "https://partner.mysante.com/shop/premium/product/storefront-{code}"


def shop_url(code):
    """The official Santé shop page of a product code (PIC-INFO-ONLY, 2026-12-16): an info link where
    members see price and stock, never the order button. Code lower-cased, no query parameters;
    None when there is no usable code."""
    code = code.strip().lower() if isinstance(code, str) else ""
    return SHOP_URL.format(code=quote(code, safe="-_")) if code else None
