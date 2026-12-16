"""Write-side validation of the HQ Product Information editor (BE-2, decision D3).

Every check is `check(value, field) -> cleaned value` or raises ApiError 400 with `fields`
{field: [message]} (the answer also carries `field` when exactly one field failed). Rules:
plain text only (no HTML anywhere), long text as blocks, icons from the fixed set, media as keys
(never URLs), external links http(s), and the official order URL through order_link.
"""
import re
from datetime import date
from urllib.parse import urlsplit

from apps.common.errors import ApiError

from . import editorial, order_link, restricted
from .models import PIC_ICONS

SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MEDIA_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
DOI = re.compile(r"^10\.\d{4,9}/\S+$")
SCOPES = ("finished_product", "ingredient", "nutrient", "plant_source", "different_formulation", "general")
HIDDEN = "$hidden"


def bad(message, field="request", code="invalid_request", status=400):
    return ApiError(code, message, status=status, fields={field: [message]})


def _plain(value, field):
    try:
        editorial.assert_plain(value, field)
    except ApiError:
        raise bad("HTML is not allowed, use plain text.", field) from None


def text(maxlen, *, required=False, number=False):
    def check(value, field):
        if value is None:
            value = ""
        if number and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise bad("Use text.", field)
        value = value.strip()
        if required and not value:
            raise bad("This is required.", field)
        if len(value) > maxlen:
            raise bad(f"Use at most {maxlen} characters.", field)
        _plain(value, field)
        return value
    return check


def slug(maxlen=80):
    def check(value, field):
        value = text(maxlen, required=True)(value, field)
        if not SLUG.fullmatch(value):
            raise bad("Use lower-case letters, numbers and single hyphens.", field)
        return value
    return check


def integer(low=0, high=1_000_000, *, null=False):
    def check(value, field):
        if value is None and null:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise bad(f"Use a whole number from {low} to {high}.", field)
        return value
    return check


def boolean(value, field):
    if not isinstance(value, bool):
        raise bad("Use true or false.", field)
    return value


def choice(options, *, blank=False):
    def check(value, field):
        if blank and value in (None, ""):
            return ""
        if value not in options:
            raise bad("Choose one of: " + ", ".join(options) + ".", field)
        return value
    return check


icon = choice(PIC_ICONS)


def blocks(value, field):
    if not isinstance(value, list) or len(value) > 60:
        raise bad("Use a list of blocks (at most 60).", field)
    try:
        editorial.check_blocks(value, field)
    except ApiError as refusal:
        raise bad(refusal.message, field) from None
    for index, block in enumerate(value):
        extra = set(block) - {"type", "text", "items"}
        if extra:
            raise bad(f"Unknown block key: {min(extra)}.", f"{field}[{index}]")
        _plain(block, field)
        if len(block.get("text", "")) > 5000 or sum(len(i) for i in block.get("items", [])) > 5000:
            raise bad("A block is too long (5000 characters).", f"{field}[{index}]")
    return value


def strings(maxitems, maxlen):
    def check(value, field):
        if not isinstance(value, list) or len(value) > maxitems:
            raise bad(f"Use a list of at most {maxitems} texts.", field)
        return [text(maxlen, required=True)(item, f"{field}[{i}]") for i, item in enumerate(value)]
    return check


def tokens(options, maxitems):
    """A list of tokens, each one of `options`."""
    one = choice(options)

    def check(value, field):
        if not isinstance(value, list) or len(value) > maxitems:
            raise bad(f"Use a list of at most {maxitems} tokens.", field)
        return [one(item, f"{field}[{i}]") for i, item in enumerate(value)]
    return check


def media_key(value, field):
    """A media key (public store), never a URL or path trick. Empty clears it."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or len(value) > 200 or not MEDIA_KEY.fullmatch(value) \
            or ".." in value or "//" in value or restricted.is_private(value):
        raise bad("Use a media key from the library, not a link.", field)
    return value


def external_url(value, field):
    if value in (None, ""):
        return ""
    value = text(500)(value, field)
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        raise bad("Use a full http or https link.", field) from None
    if parts.scheme not in ("http", "https") or not host or "." not in host or parts.username or parts.password:
        raise bad("Use a full http or https link.", field)
    return value


def bunny_video_url(value, field):
    """A PIC video is a Bunny Stream video only (ruling BUNNY-ONLY-VIDEO): the same link the Academy
    accepts, https://iframe.mediadelivery.net/embed/<library id>/<video guid>. Stored in the
    Academy's canonical embed form. Anything else (YouTube, Vimeo, other hosts, http) is a 400."""
    from apps.training import video

    if value in (None, ""):
        return ""
    url = video.bunny_embed_url(value) if isinstance(value, str) else None
    if url is None:
        raise bad("Use a Bunny Stream link: https://iframe.mediadelivery.net/embed/<library id>/<video id>.", field)
    return url


def order_url(value, field):
    if value in (None, ""):
        return ""
    value = text(500)(value, field)
    if order_link.has_ref_param(value):
        raise bad("Leave out ref=. Each member's own referral code is added automatically.", field)
    if not order_link.is_valid_order_url(value):
        raise bad("Use the official https://partner.mysante.com link, with no cart parameter other than cart=premium.", field)
    return value


def iso_date(value, field):
    if value in (None, ""):
        return None
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise bad("Use a date as YYYY-MM-DD.", field) from None


def obj(schema):
    """An object with known keys only (a missing key stays missing)."""
    def check(value, field):
        if not isinstance(value, dict):
            raise bad("Use an object.", field)
        extra = set(value) - set(schema)
        if extra:
            raise bad(f"Unknown key: {min(extra)}.", f"{field}.{min(extra)}")
        return {key: schema[key](item, f"{field}.{key}") for key, item in value.items()}
    return check


def rows(schema, maxitems):
    """A repeatable list of objects; the order of the list is the display order."""
    one = obj(schema)

    def check(value, field):
        if not isinstance(value, list) or len(value) > maxitems:
            raise bad(f"Use a list of at most {maxitems} rows.", field)
        return [one(item, f"{field}[{i}]") for i, item in enumerate(value)]
    return check


ICON_OR_BLANK = choice(PIC_ICONS, blank=True)

# The long and repeatable sections a family holds in `content` (see apps/education/pic.py).
CONTENT = {
    "about": obj({"blocks": blocks, "image_key": media_key}),
    "highlights": rows({"text": text(200, required=True), "icon": ICON_OR_BLANK, "enabled": boolean}, 12),
    "advantages": rows({"text": text(300, required=True), "enabled": boolean}, 12),
    "quick_facts": rows({"label": text(60, required=True), "value": text(120, required=True),
                         "icon": ICON_OR_BLANK, "enabled": boolean}, 20),
    "nutrition": obj({
        "serving_size": text(80), "servings": text(40, number=True), "label_image_key": media_key,
        "rows": rows({"label": text(80, required=True), "amount": text(40, number=True), "unit": text(20),
                      "dv": text(20, number=True), "enabled": boolean}, 40)}),
    "dietary": strings(12, 60),
    "full_list": text(5000),
    "usage": obj({
        "steps": rows({"title": text(120), "text": text(1000), "image_key": media_key, "video_key": media_key,
                       "enabled": boolean}, 20),
        "recommended": text(1000), "storage": text(500), "precautions": strings(20, 300)}),
    "quality": obj({"blocks": blocks}),
    "health_intro": text(2000),
    "research_summary": text(3000),
    "related": strings(12, 80),
    # BE-3 (spec 19.1, 19.2, 21.2-21.5): inherited and overridable like the sections above.
    "benefits": rows({"title": text(120, required=True), "text": text(500), "icon": ICON_OR_BLANK,
                      "enabled": boolean}, 12),
    "videos": rows({"key": media_key, "title": text(120), "description": text(500), "poster_key": media_key,
                    "transcript": text(5000), "caption": text(1000), "new": boolean, "enabled": boolean}, 10),
    "featured_video": media_key,
    "primary_image": media_key,
    "nutrition_facts_image": media_key,
    "seo": obj({"title": text(70), "description": text(200)}),
    "talking_points": rows({"text": text(500, required=True), "enabled": boolean}, 30),
    "customer_questions": rows({"question": text(300, required=True), "response": text(2000),
                                "enabled": boolean}, 30),
}
SKU_RE = re.compile(r"[A-Z0-9]{3,64}")


def sku_code(value, field):
    """An info-only variant's code, or a shop-SKU override: upper-case letters and digits, 3 to 64."""
    code = text(64, required=True)(value, field).upper()
    if not SKU_RE.fullmatch(code):
        raise bad("Use 3 to 64 upper-case letters and digits.", field)
    return code


TOP = {"tagline": text(200), "short_description": text(2000)}
GALLERY = rows({"key": media_key, "alt": text(120), "kind": choice(("primary", "photo", "video")),
                "caption": text(1000), "new": boolean}, 12)

# What a variant may override (a value) and what it may only hide.
SET_KEYS = {**TOP, **CONTENT, "gallery": GALLERY, "shop_sku": sku_code,
            "hidden_ingredients": strings(20, 80)}  # shop_sku: the Santé shop code when it differs
HIDE_ONLY = ("ingredients", "certifications", "health", "faqs", "research")
OVERRIDE_KEYS = (*SET_KEYS, *HIDE_ONLY)


def content_patch(current, patch):
    """Merge a PATCH of `content`: a key is replaced, null removes it."""
    if not isinstance(patch, dict):
        raise bad("Use an object.", "content")
    out = dict(current or {})
    for key, value in patch.items():
        if key not in CONTENT:
            raise bad("Not a content section.", f"content.{key}")
        if value is None:
            out.pop(key, None)
        else:
            out[key] = CONTENT[key](value, f"content.{key}")
    return out


def overrides_out(internal):
    """BE-1's {"set": {}, "hidden": []} as the wire format: {key: value | {"$hidden": true}}."""
    internal = internal or {}
    out = dict(internal.get("set") or {})
    for key in internal.get("hidden") or []:
        out[key] = {HIDDEN: True}
    return out


def overrides_patch(internal, patch):
    """Merge a wire `overrides` PATCH into the internal form (decision D1): {"$hidden": true}
    hides, null resets (inherits again), any other value sets."""
    if not isinstance(patch, dict):
        raise bad("Use an object.", "overrides")
    internal = internal or {}
    values, hidden = dict(internal.get("set") or {}), list(internal.get("hidden") or [])
    for key, value in patch.items():
        field = f"overrides.{key}"
        if key not in OVERRIDE_KEYS:
            raise bad("This cannot be overridden.", field)
        values.pop(key, None)
        hidden = [k for k in hidden if k != key]
        if value is None:
            continue
        if isinstance(value, dict) and HIDDEN in value:
            if value != {HIDDEN: True}:
                raise bad('Hide with {"$hidden": true}, reset with null.', field)
            hidden.append(key)
        elif key in HIDE_ONLY:
            raise bad("This section can only be hidden or reset.", field)
        else:
            values[key] = SET_KEYS[key](value, field)
    return {"set": values, "hidden": hidden}
