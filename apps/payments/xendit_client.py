"""Per-site Xendit calls with the site owner's own key (spec v1.12 7.1: never a platform key).
Adapted from TWCinc negosyoonline_orders/xendit_client.py onto stdlib urllib.request (no new
dependency). One request, a timeout, no retry. An HTTP error is logged as method, path, status,
Xendit's error_code and kind. Never logs a key, a header, a body, a query or an external_id."""
import base64
import http.client
import json
import logging
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

BASE_URL = "https://api.xendit.co"
CONNECT_TIMEOUT = 5  # seconds, to open the connection (TCP and TLS)
READ_TIMEOUT = 20  # seconds, each wait for Xendit's answer once connected
ERROR_BODY_MAX = 4096  # bytes of an error answer read for its error_code


class XenditError(Exception):
    def __init__(self, kind, *, status=None, error_code=None):
        super().__init__(kind)
        self.kind = kind  # unauthorized | unavailable | invalid
        self.status = status  # the HTTP status of Xendit's error answer, when there was one
        self.error_code = error_code  # Xendit's error_code from that answer, when it was readable


@dataclass(frozen=True)
class InvoiceState:
    external_id: str
    invoice_id: str
    status: str  # upper case: PAID | SETTLED | EXPIRED | PENDING ...
    amount: Decimal | None
    currency: str
    paid_at: datetime | None = None  # Xendit's own payment time (UTC, aware); None when absent
    payment_method: str = ""  # Xendit's payment_method, stripped, upper case, 32 characters at most
    payment_channel: str = ""  # Xendit's payment_channel, the same


class _Connection(http.client.HTTPSConnection):
    """Connects within CONNECT_TIMEOUT (the connection's timeout), then waits up to READ_TIMEOUT
    for each read: requests-style (connect, read) timeouts."""

    def connect(self):
        super().connect()
        self.sock.settimeout(READ_TIMEOUT)


class _Handler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_Connection, req)


_opener = urllib.request.build_opener(_Handler)


def _open(request):
    """The only network call in this module (replaced in tests and by the local fake)."""
    return _opener.open(request, timeout=CONNECT_TIMEOUT)


def _error_code(error):
    """Xendit's error_code from an HTTP error answer, only if it is a short [A-Z_] token, else None."""
    try:
        code = json.loads(error.read(ERROR_BODY_MAX))["error_code"]
        return code if re.fullmatch(r"[A-Z_]{1,64}", code) else None
    except Exception:  # noqa: BLE001 - an empty, cut, odd or unreadable body must not change the outcome
        return None


def _http_error(error, method, path):
    """The XenditError for an HTTP error answer, logged. `path` has no query string."""
    status, error_code = error.code, _error_code(error)
    # KEY_NOT_LIVE (HTTP 400): Xendit will not serve this key, the same as a 401 or 403.
    if status in (401, 403) or (400 <= status < 500 and error_code == "KEY_NOT_LIVE"):
        kind = "unauthorized"
    elif status == 429 or status >= 500:
        kind = "unavailable"
    else:
        kind = "invalid"
    logger.warning(
        "xendit http error method=%s path=%s status=%s error_code=%s kind=%s", method, path, status, error_code, kind,
    )
    return XenditError(kind, status=status, error_code=error_code)


def _call(api_key, method, path, *, payload=None, params=None):
    if settings.XENDIT_FAKE:  # tests and the local preview only; settings.py allows it with DJANGO_DEBUG only
        from apps.payments import fake_xendit
        return fake_xendit.call(api_key, method, path, payload=payload, params=params)
    url = BASE_URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    token = base64.b64encode(f"{api_key}:".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _open(request) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, method, path) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
        raise XenditError("unavailable") from None
    try:
        return json.loads(body)
    except ValueError:
        raise XenditError("unavailable") from None


def check_key(api_key):
    """One server-side read that proves the key works."""
    _call(api_key, "GET", "/balance")


def create_invoice(api_key, *, external_id, amount, description, duration_seconds, success_url, failure_url):
    return _call(api_key, "POST", "/v2/invoices", payload={
        "external_id": external_id, "amount": float(amount), "currency": "PHP",
        "description": description, "invoice_duration": int(duration_seconds),
        "success_redirect_url": success_url, "failure_redirect_url": failure_url,
    })


def get_invoice(api_key, invoice_id):
    return _call(api_key, "GET", f"/v2/invoices/{urllib.parse.quote(str(invoice_id), safe='')}")


def expire_invoice(api_key, invoice_id):
    """Close an unpaid invoice now, so it can no longer be paid (Xendit's `expire!` route, which has no /v2)."""
    return _call(api_key, "POST", f"/invoices/{urllib.parse.quote(str(invoice_id), safe='')}/expire!")


def find_invoices(api_key, external_id, *, strict=False):
    """Every invoice whose external_id equals ours (never a blind docs[0]), newest first. `strict`: an
    answer that is not a list is no answer, never "none"."""
    docs = _call(api_key, "GET", "/v2/invoices", params={"external_id": external_id})
    if strict and not isinstance(docs, list):
        raise XenditError("unavailable")
    mine = [d for d in (docs if isinstance(docs, list) else [])
            if isinstance(d, dict) and str(d.get("external_id") or "") == external_id]
    return sorted(mine, key=lambda d: str(d.get("created") or ""), reverse=True)


def newest_unexpired(docs):
    """The newest unexpired invoice, or None: when only expired ones exist a new one is created."""
    live = [d for d in docs if str(d.get("status") or "").upper() != "EXPIRED"]
    return live[0] if live else None


def find_invoice(api_key, external_id):
    """For reconcile: the newest unexpired invoice, else the newest (an EXPIRED or PAID document
    is still the order's state to apply), else None."""
    docs = find_invoices(api_key, external_id)
    return newest_unexpired(docs) or (docs[0] if docs else None)


def _money(value):
    try:
        return Decimal(str(value)) if value is not None else None
    except InvalidOperation:
        return None


def parse_paid_at(value):
    """An aware ISO-8601 string in UTC, else None. Never raises: a verified payment must always
    parse."""
    try:
        if not isinstance(value, str):
            return None
        parsed = parse_datetime(value.strip())
        if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(dt_timezone.utc)
    except Exception:  # noqa: BLE001 - ValueError (2026-02-30), OverflowError (extreme aware date)
        return None


def _label(value):
    return value.strip().upper()[:32] if isinstance(value, str) else ""


def parse_invoice(doc):
    amount = doc.get("paid_amount") if doc.get("paid_amount") is not None else doc.get("amount")
    return InvoiceState(
        external_id=str(doc.get("external_id") or "")[:64], invoice_id=str(doc.get("id") or "")[:64],
        status=str(doc.get("status") or "").upper()[:16], amount=_money(amount),
        currency=str(doc.get("currency") or "").upper()[:3], paid_at=parse_paid_at(doc.get("paid_at")),
        payment_method=_label(doc.get("payment_method")), payment_channel=_label(doc.get("payment_channel")),
    )
