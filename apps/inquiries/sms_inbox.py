"""A store's text (SMS) conversations with its own members, in the dash Inbox (SMS-OWNER, task
z8uq9mhbf4; plan hq-plan-sms-owner-z8uq9mh4f7).

A conversation is a stored one (`provider="sms"`, refs `sm_`), one per store and mobile number. The
store writes only to a verified member of the store, one member at a time; a text goes through the
SMS gateway as the purposes `store_compose` and `store_reply` and is paced and capped per store
(apps/notifications/sms.py). An incoming text on the shared phone goes to the store that texted
that number last (route_incoming), else to HQ as before. Every incoming text on a store's own phone
from a sender that can be replied to (a mobile number) is kept in that store's Inbox, of any age and
whether or not the store texted it; the latest store text from that phone decides a distributor's own
inbox, else the store's (apps/inbox/storing.py `_store_site`, SITE-PHONE-REPLIES, SITE-INCOMING-NO-LIMIT).
The 7-day window below (`ROUTE_WITHIN`) is the shared phone's only; `store_bulk` is left out of ROUTED_PURPOSES; route_incoming adds
it only for a bulk text the platform phone sent (a store with no phone of its own, ONE-PHONE,
Coach Ed 2026-11-26), so its replies and STOP reach that store.

Nothing here logs or audits a number or a text. A number is held only in the conversation's
`contact_mobile`, which the retention rules blank with the rest of the personal fields, and in
InquirySmsOptOut. The owner's thread shows the full number (CONTACT-PANEL-EDIT); a distributor's stays masked.

Everything is dark behind INQUIRY_SMS_ENABLED (apps/inquiries/switch.py): off, or before
inquiries.0010 is applied, no function here reads or writes a text table except the disposal ones
in retention.py, which only delete."""
import hashlib
import logging
import re
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.ids import is_public_id
from apps.common.masking import mask_mobile
from apps.inbox.switch import inbox_on
from apps.members import promo
from apps.inquiries import live, outcomes
from apps.inquiries.models import (
    InquiryConversation, InquiryMessage, InquiryReply, InquirySmsOptOut, InquirySmsSettings,
)
from apps.inquiries.switch import sms_ready
from apps.members.models import Member
from apps.notifications import services, sms
from apps.notifications.models import SmsMessage

logger = logging.getLogger(__name__)

GONE = "gone"  # `route_incoming_to`'s answer for a distributor who is no longer one: the body is dropped, a STOP still counts

ROUTE_WITHIN = timedelta(days=7)  # the shared (HQ) phone only: an incoming text goes to the store that texted that number in the last 7 days
ROUTED_PURPOSES = (
    "store_reply", "store_compose", "inbox_reply", "inbox_compose", "inbox_bulk",
    "distributor_compose", "distributor_reply",  # DISTRIBUTOR-SMS: the reply goes to that distributor's own inbox
)
LIVE_STATUSES = (SmsMessage.Status.QUEUED, SmsMessage.Status.DISPATCHED, SmsMessage.Status.SENT)
MAX_BODY = 2000
PROSPECT_MOBILE_RE = re.compile(r"^\+639\d{9}$")
CUSTOMER = "Customer"

# What the owner is told when a text did not go, fixed text per code. Never a provider's words.
OPTED_OUT, SMS_OFF, REPLIES_OFF = "opted_out", "sms_off", "replies_off"
SITE_HELD = "site_held"  # HQ has suspended the store (Site.operator_hold)
TEXT_INVALID, NOT_SENT = "text_invalid", "not_sent"
REASON_TEXTS = {
    "gateway_offline": "The store's phone is offline right now. Try again shortly.",
    "site_phone_offline": "Your phone is offline right now. Nothing was sent. Open the app on your phone and try again.",
    "gateway_off": "Texting is not available right now.",
    "paused": "Texting is paused right now. Try again later.",
    "site_limit": "This store has reached today's text limit. Try again tomorrow.",
    "bulk_limit": "This store has reached today's text limit. Try again tomorrow.",
    "distributor_limit": "You have reached today's text limit. Try again tomorrow.",
    "no_line": "Texting is not available right now.",
    "site_hour_limit": "This store has reached this hour's text limit. Try again in the next hour.",
    "stores_limit": "Stores have reached today's text limit. Try again tomorrow.",
    "staff_limit": "Texting has reached today's limit. Try again tomorrow.",
    "expired": "The text was not sent in time.",
    sms.APP_UPDATE_NEEDED: sms.APP_UPDATE_WORDS,
    TEXT_INVALID: "That text cannot be sent.",
    NOT_SENT: "The text could not be sent.",
}
# The audit row's code (InquiryReply.error_code has a fixed list of choices).
AUDIT_CODE = {
    "gateway_offline": outcomes.PROVIDER_DOWN, "site_phone_offline": outcomes.PROVIDER_DOWN, "gateway_off": outcomes.PROVIDER_DOWN, "paused": outcomes.PROVIDER_DOWN,
    "site_limit": outcomes.RATE_LIMITED, "site_hour_limit": outcomes.RATE_LIMITED,
    "bulk_limit": outcomes.RATE_LIMITED, "distributor_limit": outcomes.RATE_LIMITED, "no_line": outcomes.PROVIDER_DOWN,
    "stores_limit": outcomes.RATE_LIMITED, "staff_limit": outcomes.RATE_LIMITED,
    "expired": outcomes.PROVIDER_DOWN, sms.APP_UPDATE_NEEDED: outcomes.PROVIDER_DOWN, TEXT_INVALID: outcomes.BAD_RESPONSE, NOT_SENT: outcomes.PROVIDER_DOWN,
}
CONFLICT = {OPTED_OUT: "That number has asked for no more texts from this store.",
            SMS_OFF: "Text conversations are switched off for this store.",
            REPLIES_OFF: "Texting is not available right now.",
            SITE_HELD: "Texting is stopped while your store is paused by NegosyoOnline."}


# -- availability ---------------------------------------------------------------------------

def enabled(site):
    row = InquirySmsSettings.objects.filter(site=site).first()
    return bool(row and row.enabled)


def incoming_ready():
    """True when the shared phone passes on the texts it receives, so a customer's answer can arrive."""
    return bool(inbox_on() and services.sms_phone_forwards())


def unavailable(site, member=None):
    """Why the store cannot write now: `site_held`, `sms_off`, `replies_off`, or "" when it can. A distributor
    (`member`) writes through their own phone, so the shared phone's forwarding is not theirs to wait for."""
    if site.operator_hold:
        return SITE_HELD
    if not enabled(site):
        return SMS_OFF
    if member is None and not incoming_ready():
        return REPLIES_OFF
    return ""


def opted_out(site, mobile):
    return bool(mobile) and InquirySmsOptOut.objects.filter(site=site, mobile=mobile).exists()


def max_length(site):
    """The room for a store's text: up to two SMS (INBOX-SMS-306-APP-UPDATE). Nothing is added to what the owner types."""
    return sms.LONG_MAX_LENGTH


def status(site):
    """The composer's status for a store: the gateway's numbers and the room (the full SMS).
    `prefix` stays as an empty string for the clients that still read it."""
    return {
        **services.sms_store_status(site), "enabled": enabled(site), "prefix": "",
        "max_length": sms.LONG_MAX_LENGTH, "incoming_ready": incoming_ready(),
    }


# -- conversations --------------------------------------------------------------------------

def _member_of(site, mobile):
    return Member.objects.filter(site=site, mobile=mobile).first()


def _contact_of(site, mobile):
    """The store's OWN saved contact for this exact number (never an HQ or another store's)."""
    from apps.inbox.models import Contact
    return Contact.objects.filter(owner_kind="site", site=site, mobile=mobile).first()


def _contact_full_name(contact):
    return f"{contact.first_name} {contact.last_name}".strip()


def names_for(site, mobiles):
    """{mobile: name} for these numbers of one store, in two queries: the member's name first, else
    the store's own saved contact (first + last, trimmed). Read-only; a number with neither is
    absent. Used at read time for text conversations that have no stored name."""
    from apps.inbox.models import Contact
    mobiles = {m for m in mobiles if m}
    if not mobiles:
        return {}
    out = {}
    for contact in Contact.objects.filter(owner_kind="site", site=site, mobile__in=mobiles).order_by("-pk"):
        name = _contact_full_name(contact)
        if name:
            out[contact.mobile] = name
    for member in Member.objects.filter(site=site, mobile__in=mobiles).order_by("-pk"):
        if member.full_name:
            out[member.mobile] = member.full_name  # a member's name wins over a contact's
    return out


def _conversation(site, mobile, member=None, now=None):
    """(conversation, created): the store's text conversation with this number. A race for the
    one row the unique constraint allows is settled by reading the winner's."""
    found = InquiryConversation.objects.filter(
        site=site, provider=InquiryConversation.SMS, contact_mobile=mobile, member__isnull=True).first()
    if found:
        return found, False
    member = member or _member_of(site, mobile)
    name = member.full_name if member else ""
    if not name:
        contact = _contact_of(site, mobile)
        name = _contact_full_name(contact) if contact else ""
    try:
        with transaction.atomic():
            return InquiryConversation.objects.create(
                site=site, provider=InquiryConversation.SMS, external_id=_new_ref(), stores_history=True,
                display_name=name, contact_name=name, contact_mobile=mobile,
                status=InquiryConversation.OPEN, last_message_at=now,
            ), True
    except IntegrityError:
        return InquiryConversation.objects.get(
            site=site, provider=InquiryConversation.SMS, contact_mobile=mobile, member__isnull=True), False


def _new_ref():
    from apps.inquiries import stored
    return stored.new_ref(InquiryConversation.SMS)


def _sendable_member(site, member_id):
    """The verified member this store may write to, or None (404 for anything else)."""
    member = Member.objects.filter(site=site, public_id=member_id or "").first()
    if member is None or member.mobile_state != "verified" or member.mobile.startswith("+63900"):
        return None
    return member


# -- sending --------------------------------------------------------------------------------

def _invalid(message):
    return ApiError("invalid", message, status=422, fields={"text": [message]})


def _full_text(site, text, purpose="store_reply"):
    """The text as sent: exactly what the owner typed (trimmed), within the limit of its purpose (an
    owner's Inbox text up to two SMS, a distributor's one). Raises the 422 a person can act on."""
    text = text.strip()
    if not text:
        raise _invalid("Write a text first.")
    limit = sms.max_length_for(purpose)
    if len(text) > limit:
        raise _invalid(f"A text is at most {limit} characters.")
    problem = sms.text_problem(text, purpose)
    if problem:
        raise _invalid(problem)
    return text


def _reply_out(reply, message=None):
    message = message or reply.message
    code = message.error_code if message else ""
    state = "failed" if reply.state == InquiryReply.FAILED else "sending"
    out = {"state": state, "error_code": code, "created_at": reply.created_at.isoformat()}
    if code:
        out["message"] = REASON_TEXTS.get(code, REASON_TEXTS[NOT_SENT])
    return out


def _earlier(existing, mobile):
    if existing.conversation.contact_mobile != mobile:
        return "idempotency_conflict", None
    return outcomes.OK, existing


def scoped_key(distributor, key):
    """The idempotency key as kept for a distributor's text: scoped to the distributor, so two
    distributors' keys can never meet and a key never reaches the store owner's rows."""
    return "d" + hashlib.sha256(f"{distributor.pk}:{key}".encode()).hexdigest()[:62]


def _send(site, account, conversation, text, key, purpose, distributor=None):
    """Write the outgoing message and audit row, then hand the text to the gateway. Returns
    (OK, reply row) or ("idempotency_conflict", None). A text the gateway refuses is a failed
    message, not an error: the owner sees the fixed reason. With `distributor` (a Member) the text is
    theirs: `key` is already scoped to them, the audit row names the member, the text is counted against
    their daily share and nothing is published to the store owner's live feed."""
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        return _earlier(existing, conversation.contact_mobile)
    now = timezone.now()
    try:
        with transaction.atomic():
            message = InquiryMessage.objects.create(
                site=site, conversation=conversation, direction=InquiryMessage.OUT,
                sender_kind=InquiryMessage.OWNER, body=text, created_at=now,
            )
            row = InquiryReply.objects.create(
                site=site, conversation=conversation, author=account, member=distributor, idempotency_key=key,
                body_length=len(text), message=message,
            )
    except IntegrityError:  # the same key arrived twice at once: the first one wins
        existing = InquiryReply.objects.select_related("conversation", "message").get(site=site, idempotency_key=key)
        return _earlier(existing, conversation.contact_mobile)
    reason = ""
    queued = None
    try:
        result = services.send_sms(
            to=conversation.contact_mobile, purpose=purpose, text=text, site=site, ttl=services.SMS_STAFF_TEXT_LIFETIME,
            member=distributor,
        )
        if result.outcome == sms.QUEUED and result.message is not None:
            queued = result.message
        else:
            reason = result.reason or NOT_SENT
    except ValueError:
        reason = TEXT_INVALID
    except Exception as error:  # noqa: BLE001 - only the class name is kept
        logger.error("Store text not queued (%s).", type(error).__name__)
        reason = NOT_SENT
    if queued is not None:
        InquiryMessage.objects.filter(pk=message.pk).update(external_id=queued.public_id)
        InquiryConversation.objects.filter(pk=conversation.pk).update(
            last_message_at=now, unread=False, status=InquiryConversation.OPEN,
        )
        row.state = InquiryReply.SENT
        row.save(update_fields=["state"])
        if distributor is None:
            live.publish(site, conversation.external_id, live.KIND_MESSAGE, now)
    else:
        InquiryMessage.objects.filter(pk=message.pk).update(delivery_state="failed", error_code=reason)
        row.state, row.error_code = InquiryReply.FAILED, AUDIT_CODE.get(reason, outcomes.PROVIDER_DOWN)
        row.save(update_fields=["state", "error_code"])
        message.error_code, message.delivery_state = reason, "failed"
        if distributor is None:
            live.publish(site, conversation.external_id, None, event=live.MESSAGE_STATUS)
    row.message = message
    message.error_code = reason
    return outcomes.OK, row


def _refuse_if_blocked(site, mobile):
    code = unavailable(site)
    if code:
        raise ApiError(code, CONFLICT[code], status=409)
    if opted_out(site, mobile):
        raise ApiError(OPTED_OUT, CONFLICT[OPTED_OUT], status=409)


def compose(site, account, member_id, text, key):
    """Start, or continue, the text conversation with one verified member of the store. Returns
    (code, dict): NOT_FOUND for a member that is not the store's or cannot be texted; otherwise
    {ref, new_conversation, state, error_code, message?, created_at}."""
    member = _sendable_member(site, member_id)
    if member is None:
        return outcomes.NOT_FOUND, None
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        code, row = _earlier(existing, member.mobile)
        if row is None:
            return code, None
        return outcomes.OK, {"ref": existing.conversation.external_id, "new_conversation": False, **_reply_out(row)}
    _refuse_if_blocked(site, member.mobile)
    body = _full_text(site, text)
    conversation, created = _conversation(site, member.mobile, member)
    code, row = _send(site, account, conversation, body, key, "store_compose" if created or not _has_inbound(conversation) else "store_reply")
    if row is None:
        return code, None
    return outcomes.OK, {"ref": conversation.external_id, "new_conversation": created, **_reply_out(row)}


def _sendable_contact(site, account, contact_id):
    """The store's own contact this account may text, or None (404 for anything else, including
    while the store-contacts switch is off)."""
    from apps.inbox import contacts
    scope = contacts.site_scope(account, site)
    if scope is None or not is_public_id(contact_id or "", "cont"):
        return None
    contact = scope.contacts.filter(public_id=contact_id).first()
    if contact is None or contact.mobile.startswith("+63900"):
        return None
    return contact


def compose_contact(site, account, contact_id, text, key):
    """Start, or continue, the text conversation with one of the store's own contacts: the same
    conversation a member of the same number would have (keyed by the number), linked to the
    verified member when the number is one. Returns (code, dict) as `compose` does."""
    contact = _sendable_contact(site, account, contact_id)
    if contact is None:
        return outcomes.NOT_FOUND, None
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        code, row = _earlier(existing, contact.mobile)
        if row is None:
            return code, None
        return outcomes.OK, {"ref": existing.conversation.external_id, "new_conversation": False, **_reply_out(row)}
    _refuse_if_blocked(site, contact.mobile)
    body = _full_text(site, text)
    member = _member_of(site, contact.mobile)
    if member is not None and (member.mobile_state != "verified" or member.mobile.startswith("+63900")):
        member = None
    conversation, created = _conversation(site, contact.mobile, member)
    if created and not conversation.contact_name:
        name = f"{contact.first_name} {contact.last_name}".strip()
        InquiryConversation.objects.filter(pk=conversation.pk).update(display_name=name, contact_name=name)
    code, row = _send(site, account, conversation, body, key, "store_compose" if created or not _has_inbound(conversation) else "store_reply")
    if row is None:
        return code, None
    return outcomes.OK, {"ref": conversation.external_id, "new_conversation": created, **_reply_out(row)}


def _held_prospect_mobile(site, mobile):
    """The number when this store already holds it as a prospect (a Membership Pack order's buyer or
    member mobile, a pack visit's contact mobile, or one of its own stored conversations'), else None.
    Every query is filtered by the site; the number is never matched against another store's rows."""
    from apps.pack.models import PackOrder, PackVisit
    if not PROSPECT_MOBILE_RE.match(mobile or "") or mobile.startswith("+63900"):
        return None
    held = (
        PackOrder.objects.filter(site=site).filter(Q(buyer_mobile=mobile) | Q(member__mobile=mobile)).exists()
        or PackVisit.objects.filter(site=site, contact_mobile=mobile).exists()
        or InquiryConversation.objects.filter(site=site, contact_mobile=mobile).exists())
    return mobile if held else None


def compose_prospect(site, account, mobile, text, key):
    """Start, or continue, the text conversation with a prospect this store already holds by number
    (the Prospects drawer, which has no member or contact id). Same path, gates and conversation as
    `compose_contact`: keyed by the number, linked to the verified member when the number is one.
    Returns (code, dict) as `compose` does."""
    mobile = _held_prospect_mobile(site, mobile)
    if mobile is None:
        return outcomes.NOT_FOUND, None
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        code, row = _earlier(existing, mobile)
        if row is None:
            return code, None
        return outcomes.OK, {"ref": existing.conversation.external_id, "new_conversation": False, **_reply_out(row)}
    _refuse_if_blocked(site, mobile)
    body = _full_text(site, text)
    member = _member_of(site, mobile)
    if member is not None and (member.mobile_state != "verified" or member.mobile.startswith("+63900")):
        member = None
    conversation, created = _conversation(site, mobile, member)
    code, row = _send(site, account, conversation, body, key, "store_compose" if created or not _has_inbound(conversation) else "store_reply")
    if row is None:
        return code, None
    return outcomes.OK, {"ref": conversation.external_id, "new_conversation": created, **_reply_out(row)}


def compose_number(site, account, mobile, text, key):
    """Start, or continue, the text conversation with any valid Philippine mobile number the owner types
    (`mobile` is already normalised to +639XXXXXXXXX and is not a +63900 test number). No Contact is created.
    A number that is one of the store's own contacts goes through `compose_contact`, so its name shows;
    otherwise the same path as `compose_prospect` without the "already held" check. Returns (code, dict)."""
    from apps.inbox import contacts
    scope = contacts.site_scope(account, site)
    contact = scope.contacts.filter(mobile=mobile).first() if scope is not None else None
    if contact is not None:
        return compose_contact(site, account, contact.public_id, text, key)
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        code, row = _earlier(existing, mobile)
        if row is None:
            return code, None
        return outcomes.OK, {"ref": existing.conversation.external_id, "new_conversation": False, **_reply_out(row)}
    _refuse_if_blocked(site, mobile)
    body = _full_text(site, text)
    member = _member_of(site, mobile)
    if member is not None and (member.mobile_state != "verified" or member.mobile.startswith("+63900")):
        member = None
    conversation, created = _conversation(site, mobile, member)
    code, row = _send(site, account, conversation, body, key, "store_compose" if created or not _has_inbound(conversation) else "store_reply")
    if row is None:
        return code, None
    return outcomes.OK, {"ref": conversation.external_id, "new_conversation": created, **_reply_out(row)}


def _has_inbound(conversation):
    return InquiryMessage.objects.filter(conversation=conversation, direction=InquiryMessage.IN).exists()


def reply(site, account, conversation, text, key):
    """The owner's reply on an existing text conversation (called from stored.reply). Returns
    (OK, dict) or ("idempotency_conflict", None)."""
    existing = InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()
    if existing:
        code, row = _earlier(existing, conversation.contact_mobile)
        return (code, None) if row is None else (outcomes.OK, _reply_out(row))
    _refuse_if_blocked(site, conversation.contact_mobile)
    body = _full_text(site, text)
    code, row = _send(site, account, conversation, body, key, "store_reply")
    if row is None:
        return code, None
    return outcomes.OK, _reply_out(row)


# -- reading --------------------------------------------------------------------------------

def refresh(conversation, messages):
    """Bring the outgoing texts still waiting for the phone up to date with the gateway's records,
    in one query, and write the result back to the messages. A message not waiting is left alone."""
    waiting = [m for m in messages if m.direction == InquiryMessage.OUT and not m.delivery_state and m.external_id]
    if not waiting:
        return
    found = services.sms_statuses([m.external_id for m in waiting])
    for message in waiting:
        state = found.get(message.external_id)
        if state is None:
            continue
        gateway_status, reason = state
        if gateway_status in LIVE_STATUSES and gateway_status != SmsMessage.Status.SENT:
            continue  # queued or with the phone: still sending
        if gateway_status == SmsMessage.Status.SENT:
            delivery, code = "sent", ""
        else:
            delivery, code = "failed", reason if reason in REASON_TEXTS else NOT_SENT
            if gateway_status == SmsMessage.Status.EXPIRED and not reason:
                code = "expired"
        InquiryMessage.objects.filter(pk=message.pk).update(delivery_state=delivery, error_code=code)
        message.delivery_state, message.error_code = delivery, code
        if delivery == "failed":
            InquiryReply.objects.filter(message=message, state=InquiryReply.SENT).update(
                state=InquiryReply.FAILED, error_code=AUDIT_CODE.get(code, outcomes.PROVIDER_DOWN),
            )


def message_error(message):
    """The owner-facing text for an outgoing message that failed, or ""."""
    return REASON_TEXTS.get(message.error_code, REASON_TEXTS[NOT_SENT]) if message.delivery_state == "failed" else ""


def contact_link(site, mobile):
    """How the owner's panel links this number to the store's people (CONTACT-PANEL-EDIT, z8uq9mtbwh): `contact_id` of the store's
    own saved contact with this exact number, `member_id` of the store's verified member with it, `name` (the contact's name, else the
    member's), the `first_name` / `last_name` to pre-fill a save, and `contacts_available` (the store-contacts switch). With no
    contact the panel offers "Save as contact" (a number-only conversation, or a member who is not a saved contact yet); a
    Contact made later is found by the number, so the conversation links to it with nothing written here."""
    from apps.inbox import auto_groups
    from apps.inbox import contact_main_group as cmg
    from apps.inbox.switch import store_contacts_on

    available = store_contacts_on()
    contact = _contact_of(site, mobile) if available and mobile else None
    member = _member_of(site, mobile) if mobile else None
    if member is not None and member.mobile_state != "verified":
        member = None
    first = last = ""
    if contact is not None:
        first, last = contact.first_name, contact.last_name
    elif member is not None:
        first, last = auto_groups.split_name(member.full_name)
    # CONTACT-UPDATE-FIXES-1: the same editor data as the Contacts editor, so "Update contact" / "Save as contact" opens the full
    # form from the thread: the full number, the saved groups, and the main-group block (kind with Prospect, rank, username,
    # options, Sponsor and Diamond) of the person (null while the Santé members screen is off).
    block = cmg.block_for_site(site, mobile) if mobile else None
    groups = sorted(contact.groups.all(), key=lambda group: group.name.lower()) if contact is not None else []
    return {
        "contacts_available": available,
        "contact_id": contact.public_id if contact is not None else None,
        "member_id": member.public_id if member is not None else None,
        "first_name": first, "last_name": last,
        "mobile": mobile or "",
        "groups": [{"id": group.public_id, "name": group.name} for group in groups],
        "main_group": block,
        "username": block["username"] if block else "",
        "rank": block["rank"] if block else None,
    }


def thread_extras(site, conversation):
    """What the store owner's thread of a text conversation adds: the number (full: the owner reads his own store's Inbox; a
    distributor's own thread is built elsewhere and stays masked, and `contact_mobile_masked` keeps the masked form), the link to
    the store's contact or member (`contact`), the room, the opt-out flag and whether a reply can be written now."""
    out_of = opted_out(site, conversation.contact_mobile)
    blocked = unavailable(site)
    reason = ""
    if conversation.status != InquiryConversation.OPEN:
        reason = "closed"
    elif out_of:
        reason = OPTED_OUT
    elif blocked:
        reason = blocked
    return {
        "contact_mobile": conversation.contact_mobile, "contact_mobile_masked": mask_mobile(conversation.contact_mobile),
        "contact": contact_link(site, conversation.contact_mobile), "max_length": max_length(site),
        "prefix": "", "opted_out": out_of, "reply": {"open": not reason, "reason": reason},
    }


# -- incoming -------------------------------------------------------------------------------

def route_incoming(number, now=None):
    """The Site whose conversation an incoming text from `number` belongs to, or None (the text
    goes to HQ as before). See `route_incoming_to`, which also names a distributor."""
    return route_incoming_to(number, now)[0]


def route_incoming_to(number, now=None):
    """(the Site, the distributor Member or None) whose conversation an incoming text from `number`
    belongs to, or (None, None) (the text goes to HQ as before). When the last text to the number was a
    distributor's (DISTRIBUTOR-SMS, Q3) the answer is that distributor's own inbox. Only while the switches are on and the tables are there. The last text
    sent to the number in the last 7 days among the store's and HQ's reply purposes decides: it
    must be a store text, to a store that is not closed and has text conversations on. Codes are
    never looked at, so a code sent after a store text does not take the reply from the store.

    The second value is None (the store owner's inbox), a distributor Member, or `GONE` (BE2-EXDIST-REPLY): the last
    text was a distributor's who is no longer one. The caller then stores no body anywhere (not the owner's inbox,
    not a distributor's, not HQ's) but a STOP is still the site's opt-out (`store_incoming` does that)."""
    if not sms_ready():
        return None, None
    now = now or timezone.now()
    # ONE-PHONE: a store_bulk text counts only when the platform phone (a phone with no Site) sent it.
    bulk = Q(purpose="store_bulk", device__isnull=False)
    if sms.site_column_exists():  # before notifications.0005 no phone has a Site
        bulk &= Q(device__site__isnull=True)
    kind = Q(purpose__in=ROUTED_PURPOSES) | bulk
    last = (
        SmsMessage.objects.filter(
            kind, recipient=number, status__in=LIVE_STATUSES,
            created_at__gte=now - ROUTE_WITHIN,
        )
        .annotate(at=Coalesce("sent_at", "dispatched_at", "created_at"))
        .order_by("-at", "-pk").select_related("site").first()
    )
    if last is None or last.purpose not in sms.STORE_PURPOSES or last.site is None:
        return None, None
    site = last.site
    if getattr(site, "deleted_at", None) is not None or not enabled(site):
        return None, None
    if not last.member_ref:
        return site, None
    # A distributor's text whose distributor is gone never falls to the store owner's or HQ's inbox.
    return site, (distributor_of(site, last) or GONE)


def distributor_of(site, message):
    """The distributor Member that sent this send record on this site, or None when the record names
    no member, or one that is gone or is no longer this site's distributor."""
    if not message.member_ref:
        return None
    from apps.members.types import is_distributor

    member = Member.objects.filter(pk=message.member_ref, site=site).first()
    return member if member is not None and is_distributor(member) else None


def seen_refs(device, refs):
    """The gateway refs of these texts already stored in a store's conversation, for the dedupe."""
    if not sms_ready() or not refs:
        return set()
    wanted = {f"sms:{device.pk}:{ref}": ref for ref in refs}
    found = InquiryMessage.objects.filter(
        direction=InquiryMessage.IN, external_id__in=list(wanted),
    ).values_list("external_id", flat=True)
    return {wanted[key] for key in found}


def store_incoming(site, device, number, ref, text, occurred_at, stop, distributor=None):
    """Store one incoming text in the store's conversation, or (`distributor`, a Member) in that
    distributor's own conversation. Returns False when this text was stored already. A STOP also puts
    the number on the store's own opt-out list (site-wide, never HQ's, whoever was texting).
    With `distributor=GONE` (an ex-distributor's reply) the body is stored nowhere; only a STOP is kept, as the
    site's opt-out and the promo opt-out. Both are idempotent, so a redelivered text does no harm."""
    if distributor == GONE:
        if stop:
            InquirySmsOptOut.objects.get_or_create(site=site, mobile=number)
            promo.opt_out_mobile(site, number)
        return False
    if distributor is not None:
        from apps.inquiries import distributor_sms

        conversation, _ = distributor_sms.conversation(site, distributor, number, now=occurred_at)
    else:
        conversation, _ = _conversation(site, number, now=occurred_at)
    try:
        with transaction.atomic():
            message = InquiryMessage.objects.create(
                site=site, conversation=conversation, direction=InquiryMessage.IN,
                sender_kind=InquiryMessage.CUSTOMER, body=text[:MAX_BODY],
                external_id=f"sms:{device.pk}:{ref}", created_at=occurred_at,
            )
    except IntegrityError:
        return False
    if stop:
        InquirySmsOptOut.objects.get_or_create(site=site, mobile=number, defaults={"message": message})
        promo.opt_out_mobile(site, number)  # PROMO-CONSENT: a STOP also ends the member's promotional yes
    latest = conversation.last_message_at
    InquiryConversation.objects.filter(pk=conversation.pk).update(
        unread=True, status=InquiryConversation.OPEN, last_inbound_at=occurred_at,
        last_message_at=max(latest, occurred_at) if latest else occurred_at,
    )
    if distributor is None:
        live.publish(site, conversation.external_id, live.KIND_MESSAGE, occurred_at)
    return True
