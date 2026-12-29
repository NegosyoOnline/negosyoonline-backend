"""The cleaning of what a person or an admin types."""
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

from apps.fraternity import web
from apps.fraternity.models import FIRST_BATCH, LAST_BATCH

BATCH_ERROR = f"Choose a batch from {FIRST_BATCH} to {LAST_BATCH}."
NAME_LIMITS = {"first_name": 60, "last_name": 59}
TEXT_LIMITS = {"city": 80, "profession": 80, "business": 120}
NAME_LABELS = {"first_name": "Enter the first name.", "last_name": "Enter the last name."}
_url = URLValidator(schemes=["http", "https"])


def one_line(value):
    """One line of text: control characters and runs of spaces become one space."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value or "").split())


def name(field, value):
    value = one_line(value)
    if not value:
        raise web.invalid(field, NAME_LABELS[field])
    if len(value) > NAME_LIMITS[field]:
        raise web.invalid(field, f"Use up to {NAME_LIMITS[field]} characters.")
    return value


def batch(value, field="batch"):
    if not isinstance(value, int) or isinstance(value, bool) or not FIRST_BATCH <= value <= LAST_BATCH:
        raise web.invalid(field, BATCH_ERROR)
    return value


def text(field, value, limit=None):
    value = one_line(value)
    limit = limit or TEXT_LIMITS[field]
    if len(value) > limit:
        raise web.invalid(field, f"Use up to {limit} characters.")
    return value


def link(value):
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"https://{value}"
    try:
        _url(value)
    except ValidationError:
        value = None
    if value is None or len(value) > 200:
        raise web.invalid("link", "Enter a web address, like https://example.com/you.")
    return value


def reason(value):
    value = text("reason", value, 200)
    if not value:
        raise web.invalid("reason", "Give a reason.")
    return value
