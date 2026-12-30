"""The connected Page's latest published post, shown in Inbox Settings (task z8uq9n2e64).

Read only: nothing is saved or cached, the connection's status is never changed (even on a token
error), and no token, post text or id is logged. Facebook's answer is untrusted: anything
unreadable is "unavailable", never an error."""
import re
from datetime import datetime, timezone as dt_timezone
from urllib.parse import urlsplit

from apps.inquiries import crypto, messenger, messenger_inbox
from apps.inquiries.models import InquiryConnection
from apps.inquiries.profile import MAX_URL

MAX_TEXT = 500
HOST_RE = re.compile(r"([a-z0-9-]+\.)*facebook\.com")
URL_RE = re.compile(r"[!-\[\]-~]+")  # printable ASCII without spaces or backslashes


def _answer(status, post=None):
    return {"status": status, "post": post}


def latest(site):
    """{"status": "ok" | "none" | "unavailable", "post": {text, created_at, permalink} | None}."""
    row = messenger_inbox.connection_of(site)
    if row is None or row.status != InquiryConnection.ACTIVE or not row.token_encrypted \
            or not row.external_page_id or not messenger.configured():
        return _answer("unavailable")
    try:
        token = crypto.decrypt(row.token_encrypted)
    except crypto.TokenKeyError:
        return _answer("unavailable")
    result = messenger.published_posts(row.external_page_id, token)
    rows = result.value.get("data") if result.ok else None
    if not isinstance(rows, list):
        return _answer("unavailable")
    newest, unreadable = None, False
    for item in rows:
        published = item.get("is_published", True) if isinstance(item, dict) else None
        if published is False:
            continue
        at = _when(item.get("created_time")) if published is True else None
        if at is None:
            unreadable = True
        elif newest is None or at > newest[0]:
            newest = (at, item)
    if newest is None:
        return _answer("unavailable" if unreadable else "none")
    at, item = newest
    return _answer("ok", {
        "text": _text(item.get("message")), "created_at": at.isoformat(),
        "permalink": _permalink(item.get("permalink_url")),
    })


def _when(value):
    """The time in UTC from "2019-05-17T16:24:04+0000" or UNIX seconds, else None."""
    try:
        if isinstance(value, int) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, tz=dt_timezone.utc)
        if not isinstance(value, str):
            return None
        if value.isascii() and value.isdigit():
            return datetime.fromtimestamp(int(value), tz=dt_timezone.utc)
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").astimezone(dt_timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _text(value):
    if not isinstance(value, str):
        return None
    text = value.encode("utf-8", "replace").decode("utf-8").strip()  # a lone surrogate cannot be sent
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 1].rstrip() + "…"
    return text or None


def _permalink(value):
    """The link when it is https on facebook.com or a subdomain, with no user or port, else None."""
    if not isinstance(value, str) or len(value) > MAX_URL or not URL_RE.fullmatch(value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return value if parts.scheme == "https" and HOST_RE.fullmatch(parts.netloc.lower()) else None
