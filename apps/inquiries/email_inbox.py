"""Email Marketing inbox, outgoing side (z8uq9mrxeg): replies on an `em_` conversation and a new email
to a member, both sent through apps/notifications/email_transport.py.

The recipient is the conversation's own address (a reply) or a member of this store (a compose); the
sender is the reply identity from settings; Reply-To carries the conversation's thread token. Addresses
and bodies are never logged. The failures are the audit row's fixed codes, never the provider's words."""
import logging
import re
import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.common.errors import ApiError
from apps.inquiries import live, outcomes
from apps.inquiries.models import InquiryConversation, InquiryMessage, InquiryReply
from apps.notifications import email_transport
from apps.notifications.email_transport import OutEmail

logger = logging.getLogger(__name__)

SUBJECT_MAX = 150
MAX_TEXT = 2000
SUBJECT_PREFIX = "Subject: "
DEFAULT_SUBJECT = "A message from {store}"


def new_token():
    """A lower-case token (mail systems may change the case of an address)."""
    return secrets.token_hex(10)


def ensure_token(conversation):
    """The conversation's thread token, generated and saved when it is missing."""
    if conversation.thread_token:
        return conversation.thread_token
    for _ in range(5):
        token = new_token()
        try:
            with transaction.atomic():
                updated = InquiryConversation.objects.filter(pk=conversation.pk, thread_token="").update(
                    thread_token=token)
        except IntegrityError:
            continue
        if updated:
            conversation.thread_token = token
        else:
            conversation.refresh_from_db(fields=["thread_token"])
        return conversation.thread_token
    return ""


def subject_of(conversation, store):
    """The thread's subject: the first message's subject (or, for a contact-form message, its `Subject:`
    line), else a neutral one."""
    first = conversation.messages.order_by("created_at", "pk").values("subject", "body").first() or {}
    if first.get("subject"):
        return first["subject"][:SUBJECT_MAX]
    body = first.get("body") or ""
    if body.startswith(SUBJECT_PREFIX):
        line = body[len(SUBJECT_PREFIX):].split("\n", 1)[0].strip()
        if line:
            return line[:SUBJECT_MAX]
    return DEFAULT_SUBJECT.format(store=store)


def _re(subject):
    return subject if re.match(r"(?i)^re:", subject) else f"Re: {subject}"


def settings_row(site):
    from apps.inquiries.models import StoreEmailSettings
    return StoreEmailSettings.objects.filter(site=site).first()


def own_domains(site):
    """The domains this store owns: its succeeded registration, its custom-domain claims that hold a name,
    and its active operator-set custom host (a leading "www." is dropped)."""
    from apps.domains.models import HOLDING_STATES, Domain, DomainRegistration, RegistrationState
    from apps.sites import custom_hosts
    from apps.sites.models import SiteCustomHost
    names = set(Domain.objects.filter(site=site, state__in=HOLDING_STATES).values_list("name", flat=True))
    names |= set(DomainRegistration.objects.filter(site=site, state=RegistrationState.SUCCEEDED)
                 .exclude(name__isnull=True).values_list("name", flat=True))
    if custom_hosts._table_ready():
        names |= {h.lower().removeprefix("www.") for h in
                  site.custom_hosts.filter(state=SiteCustomHost.State.ACTIVE).values_list("host", flat=True)}
    return sorted(n.lower() for n in names if n)


def settings_out(site):
    row = settings_row(site)
    return {
        "from_address": row.from_address if row else "", "from_name": row.from_name if row else "",
        "inbound_domain": row.inbound_domain if row else "", "bcc_sender": bool(row and row.bcc_sender),
        "ready": bool(row and row.from_address), "own_domains": own_domains(site),
    }


def update_settings(site, from_address, from_name, bcc_sender):
    """Save the owner's sender. `from_address` "" clears it. The address must be on one of the store's own
    domains (or a subdomain of one). Raises a 422 ApiError. Returns settings_out."""
    from apps.inquiries.models import StoreEmailSettings
    address = (from_address or "").strip().lower()
    name = " ".join((from_name or "").split())
    if address:
        try:
            validate_email(address)
        except ValidationError:
            raise _invalid("from_address", "Enter a valid email address.") from None
        host = address.rpartition("@")[2]
        if not any(host == d or host.endswith("." + d) for d in own_domains(site)):
            raise _invalid("from_address", "Use an address on one of your store's own domains.")
    if len(name) > 120 or any(c in name for c in '<>"'):
        raise _invalid("from_name", "That name does not look right.")
    row, _ = StoreEmailSettings.objects.get_or_create(site=site)
    row.from_address, row.from_name = address, name
    row.inbound_domain = address.rpartition("@")[2] if address else ""  # the sender address is the receiving address
    if bcc_sender is not None:
        row.bcc_sender = bool(bcc_sender)
    try:
        with transaction.atomic():
            row.save()
    except IntegrityError:  # another store already receives on that domain
        raise _invalid("from_address", "That address is already used by another store.") from None
    return settings_out(site)


def status(site):
    row = settings_row(site)
    return {"available": True, "reply_ready": bool(row and row.from_address), "max_length": MAX_TEXT}


def _send(site, account, conversation, subject, text, key, stored_subject=""):
    """Write the outgoing message and audit row, then send. Returns (OK, reply row, message)."""
    from apps.inquiries import stored
    from apps.members import messaging

    token = ensure_token(conversation)
    row_settings = settings_row(site)
    from_addr, from_name = email_transport.store_identity(site)
    to = conversation.contact_email
    code = ""
    if not to:
        code = outcomes.NO_RECIPIENT
    elif not from_addr:
        code = outcomes.SENDER_NOT_READY
    message_id = f"<{token}.{secrets.token_hex(8)}@{from_addr.rpartition('@')[2]}>" if from_addr else ""
    limited = not code and stored._email_limited(site)
    now = timezone.now()
    failed = code or (outcomes.RATE_LIMITED if limited else "")
    try:
        with transaction.atomic():
            message = InquiryMessage.objects.create(
                site=site, conversation=conversation, direction=InquiryMessage.OUT,
                sender_kind=InquiryMessage.OWNER, body=text, subject=stored_subject, created_at=now,
                external_id=f"out:{message_id}"[:128] if message_id and not failed else "",
                delivery_state="failed" if failed else "", error_code=failed,
            )
            row = InquiryReply.objects.create(
                site=site, conversation=conversation, author=account, idempotency_key=key,
                body_length=len(text), message=message,
                state=InquiryReply.BLOCKED_RATE if limited else InquiryReply.FAILED if code else InquiryReply.SENDING,
                error_code=(outcomes.RATE_LIMITED if limited else outcomes.EMAIL_AUDIT_CODE.get(code, "")),
            )
    except IntegrityError:  # the same key arrived twice at once: the first one wins
        existing = InquiryReply.objects.select_related("conversation", "message").get(site=site, idempotency_key=key)
        return "earlier", existing, None
    live.publish(site, conversation.external_id, live.KIND_MESSAGE, conversation.last_message_at if failed else now)
    if failed:
        return outcomes.OK, row, message
    result = email_transport.send(OutEmail(
        from_addr=from_addr, from_name=from_name, to=to, subject=subject, text=text,
        reply_to=email_transport.store_reply_to(site) or from_addr, headers={"Message-ID": message_id},
        tags={"kind": "inbox"}, bcc=from_addr if row_settings is not None and row_settings.bcc_sender else "",
    ))
    if not result.ok:
        logger.error("Inbox email not sent (%s).", result.error_code)
        row.state, row.error_code = InquiryReply.FAILED, outcomes.EMAIL_AUDIT_CODE[outcomes.EMAIL_FAILED]
        row.save(update_fields=["state", "error_code"])
        InquiryMessage.objects.filter(pk=message.pk).update(delivery_state="failed", error_code=outcomes.EMAIL_FAILED)
        row.message.delivery_state, row.message.error_code = "failed", outcomes.EMAIL_FAILED
    else:
        row.state, row.provider_message_ref = InquiryReply.SENT, result.provider_id[:128]
        row.save(update_fields=["state", "provider_message_ref"])
        InquiryMessage.objects.filter(pk=message.pk).update(delivery_state="sent")
        InquiryConversation.objects.filter(pk=conversation.pk).update(last_message_at=now, unread=False)
    live.publish(site, conversation.external_id, None, event=live.MESSAGE_STATUS)
    return outcomes.OK, row, message


def reply(site, account, conversation, text, key):
    """Reply by email on an `em_` conversation (EMAIL_MARKETING_ENABLED). Same return as stored._reply_email."""
    from apps.inquiries import stored
    from apps.members import messaging
    store = " ".join(messaging.store_name(site).split())
    subject = _re(subject_of(conversation, store))
    code, row, _message = _send(site, account, conversation, subject, text, key)
    if code == "earlier":
        return stored._earlier(row, conversation.external_id)
    return outcomes.OK, stored._reply_out(row)


def _invalid(field, message):
    return ApiError("invalid", message, status=422, fields={field: [message]})


def compose(site, account, email, subject, text, key):
    """A new email to a member of this store. Returns (code, dict): NOT_FOUND when the address is not a
    member of this store; "idempotency_conflict" when the key belonged to another address."""
    from apps.inquiries import stored
    from apps.members.models import Member

    email = (email or "").strip().lower()
    subject = " ".join((subject or "").split())
    text = (text or "").strip()
    try:
        validate_email(email)
    except ValidationError:
        raise _invalid("email", "Enter a valid email address.") from None
    if not subject:
        raise _invalid("subject", "Write a subject first.")
    if len(subject) > SUBJECT_MAX:
        raise _invalid("subject", f"A subject is at most {SUBJECT_MAX} characters.")
    if not text:
        raise _invalid("text", "Write an email first.")
    if len(text) > MAX_TEXT:
        raise _invalid("text", f"An email is at most {MAX_TEXT} characters.")
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        if (existing.conversation.contact_email or "").lower() != email:
            return "idempotency_conflict", None
        return outcomes.OK, {**stored._reply_out(existing), "ref": existing.conversation.external_id,
                             "new_conversation": False}
    member = Member.objects.filter(site=site).filter(Q(email=email) | Q(alt_email=email)).first()
    if member is None:
        return outcomes.NOT_FOUND, None
    now = timezone.now()
    created = False
    conversation = (
        InquiryConversation.objects.filter(
            site=site, provider=InquiryConversation.EMAIL, stores_history=True, member__isnull=True,
            contact_email__iexact=email,
        ).order_by("-status", "-last_message_at", "-pk").first()  # "open" sorts after "closed": descending puts open first
    )
    if conversation is None:
        conversation = InquiryConversation.objects.create(
            site=site, provider=InquiryConversation.EMAIL, external_id=stored.new_ref(InquiryConversation.EMAIL),
            stores_history=True, display_name=member.full_name[:120], contact_name=member.full_name[:120],
            contact_email=email, status=InquiryConversation.OPEN, unread=False, last_message_at=now,
        )
        created = True
    elif conversation.status != InquiryConversation.OPEN:
        InquiryConversation.objects.filter(pk=conversation.pk).update(status=InquiryConversation.OPEN)
        conversation.status = InquiryConversation.OPEN
    code, row, _message = _send(
        site, account, conversation, subject, text, key, stored_subject=subject,
    )
    if code == "earlier":
        if (row.conversation.contact_email or "").lower() != email:
            return "idempotency_conflict", None
        return outcomes.OK, {**stored._reply_out(row), "ref": row.conversation.external_id, "new_conversation": False}
    return outcomes.OK, {**stored._reply_out(row), "ref": conversation.external_id, "new_conversation": created}
