"""The one way Email Marketing (z8uq9mrxeg) sends mail: `send` and `send_batch`.

The backend is the setting EMAIL_MARKETING_TRANSPORT: `fake` (default; keeps an in-memory outbox that
tests and the local kit read, sends nothing) or `resend` (POST /emails and /emails/batch). Promo
(bulk) mail and inbox replies use different sender identities from settings, never the sign-in /
notify sender. Addresses, subjects and bodies are never logged.
"""
import logging
import time
from dataclasses import dataclass, field

from django.conf import settings

from apps.domains.providers.base import ProviderError, default_transport

logger = logging.getLogger(__name__)

RESEND_BASE = "https://api.resend.com"
BATCH_MAX = 100
MIN_SECONDS_BETWEEN_REQUESTS = 0.1  # 10 requests per second


@dataclass
class OutEmail:
    from_addr: str
    from_name: str
    to: str
    subject: str
    text: str
    reply_to: str = ""
    headers: dict = field(default_factory=dict)
    tags: dict = field(default_factory=dict)
    bcc: str = ""


@dataclass
class SendResult:
    ok: bool
    provider_id: str = ""
    error_code: str = ""


# --- identities ---------------------------------------------------------------------------------


def _formatted(address, name):
    name = (name or "").replace('"', "").replace("\r", " ").replace("\n", " ").strip()
    return f'"{name}" <{address}>' if name else address


def promo_identity():
    """(address, name) from settings: the fallback sender for a store with no StoreEmailSettings; ("", "") when unset."""
    return settings.EMAIL_PROMO_FROM_ADDRESS, settings.EMAIL_PROMO_FROM_NAME


def _store_row(site):
    from apps.inquiries.models import StoreEmailSettings
    from apps.inquiries.switch import stored_tables_exist
    if not stored_tables_exist() or not _email_settings_table():
        return None
    return StoreEmailSettings.objects.filter(site=site).first()


def _email_settings_table():
    from django.db import connection
    return "inquiries_storeemailsettings" in connection.introspection.table_names()


def store_identity(site):
    """(from_address, from_name) a store's mail goes out from: its own StoreEmailSettings sender, else the
    promo fallback from settings. ("", "") means no sender is ready."""
    row = _store_row(site)
    if row is not None and row.from_address:
        from apps.members import messaging
        from apps.notifications.store_email import safe_from_name
        name = row.from_name or " ".join(messaging.store_name(site).split())
        return row.from_address, safe_from_name(name)
    return promo_identity()


def store_reply_to(site):
    """The Reply-To of a store's mail: its own from_address ("" with no store sender)."""
    row = _store_row(site)
    return row.from_address if row is not None else ""


# --- fake ---------------------------------------------------------------------------------------

outbox = []  # OutEmail objects, in send order. Local and tests only.


def clear_outbox():
    outbox.clear()


class FakeBackend:
    def send(self, msg):
        outbox.append(msg)
        return SendResult(True, f"fake_{len(outbox)}")

    def send_batch(self, msgs):
        return [self.send(m) for m in msgs]


# --- resend -------------------------------------------------------------------------------------

_last_request = [0.0]


def _pace():
    wait = MIN_SECONDS_BETWEEN_REQUESTS - (time.monotonic() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.monotonic()


def _payload(msg):
    body = {
        "from": _formatted(msg.from_addr, msg.from_name),
        "to": [msg.to],
        "subject": msg.subject,
        "text": msg.text,
    }
    if msg.reply_to:
        body["reply_to"] = msg.reply_to
    if msg.bcc:
        body["bcc"] = [msg.bcc]
    if msg.headers:
        body["headers"] = dict(msg.headers)
    if msg.tags:
        body["tags"] = [{"name": str(k), "value": str(v)} for k, v in msg.tags.items()]
    return body


class ResendBackend:
    def __init__(self, http=None, key=None):
        self._http = http or default_transport
        self._key = settings.EMAIL_MARKETING_RESEND_API_KEY if key is None else key

    def _call(self, path, body):
        if not self._key:
            return None, "not_configured"
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "negosyoonline-email/1",
        }
        _pace()
        try:
            status, data = self._http("POST", RESEND_BASE + path, headers, body)
        except ProviderError as error:
            return None, error.code or "unavailable"
        except Exception:  # never let a provider failure raise into a request
            return None, "unavailable"
        if status == 429:
            return None, "rate_limited"
        if status >= 500:
            return None, "unavailable"
        if status >= 400:
            return None, "rejected"
        return data if isinstance(data, dict) else {}, ""

    def send(self, msg):
        data, error = self._call("/emails", _payload(msg))
        if error:
            return SendResult(False, "", error)
        provider_id = str(data.get("id", ""))
        return SendResult(bool(provider_id), provider_id, "" if provider_id else "bad_response")

    def send_batch(self, msgs):
        data, error = self._call("/emails/batch", [_payload(m) for m in msgs])
        if error:
            return [SendResult(False, "", error) for _ in msgs]
        items = data.get("data")
        if not isinstance(items, list) or len(items) != len(msgs):
            return [SendResult(False, "", "bad_response") for _ in msgs]
        return [
            SendResult(True, str(i["id"])) if isinstance(i, dict) and i.get("id") else SendResult(False, "", "rejected")
            for i in items
        ]


# --- public -------------------------------------------------------------------------------------


def backend():
    name = settings.EMAIL_MARKETING_TRANSPORT
    if name == "resend":
        return ResendBackend()
    return FakeBackend()  # `fake` and any unknown value: fail safe, send nothing


def _valid(msg):
    return all(isinstance(getattr(msg, f), str) for f in ("from_addr", "to", "subject", "text")) and not any(
        c in value for value in (msg.from_addr, msg.from_name, msg.to, msg.subject, msg.reply_to, msg.bcc) for c in "\r\n"
    ) and bool(msg.to) and bool(msg.from_addr) and not any(
        c in f"{k}{v}" for k, v in msg.headers.items() for c in "\r\n"
    )


def send(msg):
    if not _valid(msg):
        return SendResult(False, "", "invalid")
    return backend().send(msg)


def send_batch(msgs):
    msgs = list(msgs)
    if len(msgs) > BATCH_MAX:
        raise ValueError("send_batch takes at most 100 messages")
    if not msgs:
        return []
    if not all(_valid(m) for m in msgs):
        return [SendResult(False, "", "invalid") for _ in msgs]
    return backend().send_batch(msgs)
