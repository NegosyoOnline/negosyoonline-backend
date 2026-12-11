"""Email Marketing inbox, incoming side (z8uq9mrxeg): provider-agnostic `receive`, plus the Resend adapter.

The store's sender address (StoreEmailSettings.from_address, e.g. support@inbox.<its domain>) is also its
receiving address: one Resend domain for sending and receiving. `receive` routes one parsed mail:
  1. the store is the one whose inbound_domain (the domain of its from_address) is the domain of a recipient
     address (none: dropped);
  2. in that store, a conversation whose thread token appears in In-Reply-To / References (our outgoing
     Message-ID is `<token.random@sender-domain>`);
  3. else the sender's open email conversation of that store;
  4. else a new `em_` conversation.
Loop guard: mail From the store's own from_address, or whose Message-ID is one we sent, is dropped (this
covers a BCC copy forwarded back). Dropped mail is counted (`dropped_count`), never logged. The body is stored
as plain text only, capped to the InquiryMessage limit; attachments are kept as filenames only. The
conversation becomes unread and a closed one reopens. Addresses and bodies are never logged.

Resend: the `email.received` webhook carries metadata only; the body and headers are fetched from
GET /emails/receiving/{id}. Webhooks are Svix-signed (HMAC-SHA256 over "id.timestamp.body")."""
import base64
import hashlib
import hmac
import html
import re
import time
from datetime import timedelta, timezone as dt_timezone
from email.utils import getaddresses, parseaddr

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import strip_tags

from apps.domains.providers.base import ProviderError, default_transport
from apps.inquiries import live
from apps.inquiries.models import InquiryConversation, InquiryMessage

STORED, DUPLICATE, DROPPED = "stored", "duplicate", "dropped"
MAX_BODY = 4000
DROP_KEY = "email-inbound-dropped"
SVIX_TOLERANCE = 300
EMAIL_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ATTACHMENTS_MAX = 10


def dropped_count():
    return cache.get(DROP_KEY) or 0


def _drop():
    cache.add(DROP_KEY, 0, None)
    try:
        cache.incr(DROP_KEY)
    except ValueError:
        cache.set(DROP_KEY, 1, None)
    return DROPPED


def _clean(text):
    return (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


REPLY_HEADER_END = re.compile(r"^on\b.*\bwrote:$", re.I)
REPLY_HEADER_START = re.compile(r"^on\b", re.I)
ORIGINAL_MESSAGE = re.compile(r"^-{2,}\s*original message\s*-{2,}$", re.I)
FROM_LINE = re.compile(r"^\*?from:\*?\s*\S", re.I)
SENT_LINE = re.compile(r"^\*?(sent|date):", re.I)
UNDERLINE = re.compile(r"^_{5,}$")
FROM_BLOCK_LINES = 4  # a From: line is a header when Sent:/Date: follows within this many lines
WRAPPED_HEADER_MAX = 300
RECEIVED_SKEW = timedelta(minutes=5)


def _unquoted(line):
    return line.lstrip("> \t").strip()


def _cut_index(lines):
    """Index of the first line of the quoted history (reply header or Outlook separator), or None."""
    for i, line in enumerate(lines):
        plain = _unquoted(line)
        if ORIGINAL_MESSAGE.match(line.strip()):
            return i
        if REPLY_HEADER_END.match(plain):
            return i
        if REPLY_HEADER_START.match(plain) and i + 1 < len(lines):
            joined = f"{plain} {_unquoted(lines[i + 1])}"
            if len(joined) <= WRAPPED_HEADER_MAX and REPLY_HEADER_END.match(joined):
                return i
        if FROM_LINE.match(line.strip()) and any(
                SENT_LINE.match(later.strip()) for later in lines[i + 1:i + 1 + FROM_BLOCK_LINES]):
            j = i
            while j > 0 and not lines[j - 1].strip():
                j -= 1
            return j - 1 if j > 0 and UNDERLINE.match(lines[j - 1].strip()) else i
    return None


def new_text(text):
    """Only what the sender newly wrote: cut at the reply header / Outlook separator, drop ">" lines, trim.

    Blank lines: runs of 3 or more become one blank line (1 or 2 are kept); leading/trailing blanks and
    trailing spaces go. If nothing is left, the cleaned original is returned."""
    original = (text or "").strip()
    lines = (text or "").split("\n")
    cut = _cut_index(lines)
    if cut is not None:
        lines = lines[:cut]
    lines = [line.rstrip() for line in lines if not line.lstrip().startswith(">")]
    out, blanks = [], 0
    for line in lines:
        if line:
            if blanks:
                out.extend([""] * (1 if blanks >= 3 else blanks))
            out.append(line)
            blanks = 0
        else:
            blanks += 1
    result = "\n".join(out).strip()
    return result or original


def received_time(value, now=None):
    """The provider's received time (datetime or ISO 8601 string), or now when missing, unparseable or in the future."""
    now = now or timezone.now()
    when = value
    if isinstance(value, str):
        try:
            when = parse_datetime(value.strip())
        except ValueError:
            when = None
    if when is None or not hasattr(when, "tzinfo"):
        return now
    if timezone.is_naive(when):
        when = when.replace(tzinfo=dt_timezone.utc)
    return now if when > now + RECEIVED_SKEW else when


TOKEN_IN_ID = re.compile(r"<([0-9a-f]{20})\.[0-9a-f]+@", re.I)


def _store_for(addresses):
    """The StoreEmailSettings row whose inbound_domain is the domain of one of the addresses, or None."""
    from apps.inquiries.models import StoreEmailSettings
    domains = {a.strip().lower().rpartition("@")[2] for _n, a in getaddresses(list(addresses)) if "@" in a}
    domains.discard("")
    if not domains:
        return None
    return StoreEmailSettings.objects.filter(inbound_domain__in=domains).select_related("site").first()


def _conversation_by_refs(site, refs):
    tokens = [t.lower() for ref in refs for t in TOKEN_IN_ID.findall(ref or "")]
    for token in tokens:
        conv = InquiryConversation.objects.filter(
            site=site, thread_token=token, provider=InquiryConversation.EMAIL, stores_history=True, member__isnull=True,
        ).first()
        if conv is not None:
            return conv
    return None


def _open_by_sender(site, sender):
    return InquiryConversation.objects.filter(
        site=site, provider=InquiryConversation.EMAIL, stores_history=True, member__isnull=True,
        status=InquiryConversation.OPEN, contact_email__iexact=sender,
    ).order_by("-last_message_at", "-pk").first()


def _names(attachments):
    names = []
    for name in list(attachments or ())[:ATTACHMENTS_MAX]:
        name = " ".join(_clean(str(name)).split())[:80]
        if name:
            names.append(name)
    return "\n".join(names)


def _subject(subject):
    return " ".join(_clean(subject).split())[:150]


NEW_PER_DAY = ("email-in-new", 300, 24 * 60 * 60)  # new inbound conversations per store per day


def receive(*, to, sender, sender_name="", subject="", text="", message_id="", in_reply_to="", references="",
            attachments=(), automated=False, received_at=None):
    """Route and store one mail. `to` is a list of address strings. Returns STORED, DUPLICATE or DROPPED."""
    from apps.common import throttle
    from apps.common.errors import ApiError
    from apps.inquiries import email_inbox, stored
    from apps.inquiries.switch import email_marketing_ready

    if not email_marketing_ready():
        return _drop()
    sender = parseaddr(sender or "")[1].strip().lower()
    try:
        validate_email(sender)
    except ValidationError:
        return _drop()
    row = _store_for(to)
    if row is None:
        return _drop()
    site = row.site
    if automated or sender == (row.from_address or "").strip().lower():
        return _drop()  # auto-replies and the store's own address never open a conversation (no mail loops)
    mid = (message_id or "").strip()
    if mid and InquiryMessage.objects.filter(site=site, external_id=f"out:{mid}"[:128]).exists():
        return _drop()  # a message we sent, coming back (the BCC copy forwarded)
    conversation = _conversation_by_refs(site, [in_reply_to, references]) or _open_by_sender(site, sender)
    ext = f"em:{mid}"[:128] if mid else ""
    if ext and InquiryMessage.objects.filter(site=site, external_id=ext).exists():
        return DUPLICATE
    now = received_time(received_at)
    try:
        with transaction.atomic():
            if conversation is None:
                try:
                    throttle.hit(NEW_PER_DAY[0], site.pk, limit=NEW_PER_DAY[1], window=NEW_PER_DAY[2])
                except ApiError:
                    return _drop()
                name = (sender_name or "").strip()[:120]
                conversation = InquiryConversation.objects.create(
                    site=site, provider=InquiryConversation.EMAIL, external_id=stored.new_ref(InquiryConversation.EMAIL),
                    stores_history=True, display_name=name, contact_name=name, contact_email=sender,
                    auth_flag=InquiryConversation.UNVERIFIED_SENDER, status=InquiryConversation.OPEN,
                    unread=True, last_message_at=now, last_inbound_at=now, thread_token=email_inbox.new_token(),
                )
            InquiryMessage.objects.create(
                site=site, conversation=conversation, direction=InquiryMessage.IN, sender_kind=InquiryMessage.CUSTOMER,
                body=new_text(_clean(text))[:MAX_BODY].strip() or "(no text)", subject=_subject(subject),
                attachment_names=_names(attachments), external_id=ext, created_at=now,
            )
            # never move the conversation's times backwards when a newer message is already there
            newest = max(t for t in (conversation.last_message_at, now) if t)
            newest_in = max(t for t in (conversation.last_inbound_at, now) if t)
            InquiryConversation.objects.filter(pk=conversation.pk).update(
                unread=True, status=InquiryConversation.OPEN, last_message_at=newest, last_inbound_at=newest_in,
            )
            email_inbox.ensure_token(conversation)
            live.publish(site, conversation.external_id, live.KIND_MESSAGE, now)
    except IntegrityError:
        return DUPLICATE  # the same mail arrived twice at once, or the one-open rule held
    return STORED


# --- Resend adapter ---------------------------------------------------------------------------


def svix_valid(body, headers, secret, now=None):
    """True when the Svix headers sign `body` (bytes) with `secret` (`whsec_<base64>`). Fails closed."""
    if not secret:
        return False
    msg_id = headers.get("svix-id", "")
    stamp = headers.get("svix-timestamp", "")
    signatures = headers.get("svix-signature", "")
    try:
        if abs((now if now is not None else time.time()) - int(stamp)) > SVIX_TOLERANCE:
            return False
        key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
    except (ValueError, IndexError):
        return False
    signed = f"{msg_id}.{stamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for part in signatures.split():
        version, _, value = part.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return True
    return False


def fetch_received(email_id, http=None):
    """(text, headers, created_at) of a received mail from GET /emails/receiving/{id}, or None when it cannot be read."""
    if not EMAIL_ID.match(email_id or "") or not settings.EMAIL_MARKETING_RESEND_API_KEY:
        return None
    http = http or default_transport
    headers = {
        "Authorization": f"Bearer {settings.EMAIL_MARKETING_RESEND_API_KEY}", "Accept": "application/json",
        "User-Agent": "negosyoonline-email/1",
    }
    try:
        status, data = http("GET", f"https://api.resend.com/emails/receiving/{email_id}", headers, None)
    except (ProviderError, OSError):
        return None
    if status != 200 or not isinstance(data, dict):
        return None
    text = data.get("text") if isinstance(data.get("text"), str) else ""
    if not text.strip() and isinstance(data.get("html"), str):
        text = html.unescape(strip_tags(re.sub(r"(?is)<(script|style).*?</\1>|<br\s*/?>|</p>", "\n", data["html"])))
    mail_headers = data.get("headers") if isinstance(data.get("headers"), dict) else {}
    created_at = data.get("created_at") if isinstance(data.get("created_at"), str) else ""
    return text, mail_headers, created_at


def _automated(mail_headers):
    lowered = {str(k).lower(): str(v).lower() for k, v in mail_headers.items()}
    auto = lowered.get("auto-submitted", "no")
    return auto != "no" or lowered.get("precedence", "") in ("bulk", "junk", "list")


def handle_resend_event(event, http=None):
    """Handle one verified Resend webhook payload. Returns "ignored", "retry" or a receive() result."""
    if not isinstance(event, dict) or event.get("type") != "email.received":
        return "ignored"
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    email_id = str(data.get("email_id") or "")
    fetched = fetch_received(email_id, http=http)
    if fetched is None:
        return "retry"
    text, mail_headers, fetched_at = fetched
    to = data.get("to") if isinstance(data.get("to"), list) else [str(data.get("to") or "")]
    attachments = [
        a.get("filename", "") for a in (data.get("attachments") or []) if isinstance(a, dict)
    ]
    sender = str(data.get("from") or "")
    lowered = {str(k).lower(): str(v) for k, v in mail_headers.items()}
    return receive(
        in_reply_to=lowered.get("in-reply-to", ""), references=lowered.get("references", ""),
        to=[str(t) for t in to], sender=sender, sender_name=parseaddr(sender)[0], subject=str(data.get("subject") or ""),
        text=text, message_id=str(data.get("message_id") or email_id), attachments=attachments,
        automated=_automated(mail_headers),
        received_at=fetched_at or (data.get("created_at") if isinstance(data.get("created_at"), str) else None),
    )
