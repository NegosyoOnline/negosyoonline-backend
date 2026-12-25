"""A distributor member's own SMS Marketing (DISTRIBUTOR-SMS, ClickUp z8uq9mn1r8): one text to one of
their own contacts, their own inbox of replies (Q3), and the status that says whether and how much they may
send. Bulk and schedule are the store's `store_bulk` and `store_bulk_schedule` run with `member=`.

Everything is the distributor's own: contacts and groups of `apps.inbox` with owner kind "member", conversations
of `InquiryConversation.member`, batches of `StoreBulkBatch.member`. The store owner's Inbox never lists or
counts them (`stored.py` filters `member__isnull=True`).

Texts go ONLY through the distributor's OWN phone (DIST-OWN-PHONE, Coach Ed 2026-12-08, rulings log
DISTRIBUTOR-OWN-PHONE-AND-GROUPS and DIST-OWN-PHONE-YES-ALL-3; `SmsDevice.member`, `notifications.devices.*_member`),
which supersedes the first design ("texts go on the Santé site's own line, the platform pays", which put them on
the store owner's phone). With no active phone of their own the text is refused `no_line` before it queues: it
never falls back to the store's, the platform's or the code phone, and no other phone ever claims it
(`sms.claimable`). Own-phone texts take no daily cap: not the distributor's 200, not the store's bulk day, not the
platform's (as STORE-TEXT-NO-CAP); the 06:00 to 22:00 bulk window, the 18 to 25 s pacing gap and the STOP list
still apply. Replies arrive on the same phone and land in the distributor's own inbox (`storing._store_member`).
A STOP anywhere is the site-wide `InquirySmsOptOut`.

Nothing here logs or audits a number or a text."""
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.ids import is_public_id
from apps.common.masking import mask_mobile
from apps.inbox import storing
from apps.inquiries import outcomes, sms_inbox, store_bulk, stored
from apps.inquiries.models import InquiryConversation, InquiryMessage, InquiryReply
from apps.notifications import sms

NOT_AVAILABLE = "SMS Marketing is not available right now."
BLOCKED_TEXT = {
    store_bulk.SITE_HELD: NOT_AVAILABLE,
    sms_inbox.SMS_OFF: NOT_AVAILABLE,
    sms_inbox.REPLIES_OFF: NOT_AVAILABLE,
    store_bulk.NO_LINE: "Connect your phone in Settings to send.",
}
LIST_LIMIT = 30
THREAD_LIMIT = 200


# -- availability and room ------------------------------------------------------------------

def blocked(member):
    """Why this distributor cannot send now (`site_held`, `sms_off`, `no_line`), else "". `no_line` is the
    distributor having no active phone of their own: nothing else can carry their text."""
    return store_bulk.blocked(member.site, member)


def refuse_if_blocked(member, mobile=None):
    """Refuse (409, before anything queues) when the distributor cannot send: no own phone (`no_line`), a held
    site, texting off, or a number that sent STOP. There is no daily cap on an own phone."""
    code = blocked(member)
    if code:
        raise ApiError(code, BLOCKED_TEXT.get(code, NOT_AVAILABLE), status=409)
    if mobile and sms_inbox.opted_out(member.site, mobile):
        raise ApiError(sms_inbox.OPTED_OUT, "That number has asked for no more texts (STOP).", status=409)


def status(member):
    """The SMS Marketing screen's state for this distributor."""
    site = member.site
    store_bulk.refresh(site, member)
    code = blocked(member)
    phone = sms.member_phone(member.pk)
    on = sms.gateway_on()
    return {
        "available": True,
        "own_phone": phone is not None,
        "line_ready": not code,
        "blocked": code,
        "blocked_message": BLOCKED_TEXT.get(code, NOT_AVAILABLE) if code else "",
        "incoming_ready": bool(phone is not None and sms_inbox.inbox_on() and storing.wanted(phone)),
        "phone_online": bool(on and sms.gateway_online(member_ref=member.pk)),
        # No daily cap on an own phone (DIST-OWN-PHONE): the limits are null and `left_today` is null. `used_today`
        # is still the day's count of this distributor's texts, for display.
        "you": {"daily_limit": None, "used_today": sms.distributor_used_today(site, member.pk), "left_today": None},
        "site": {"daily_limit": None, "used_today": None, "left_today": None},
        "left_today": None,
        "max_length": sms.MAX_LENGTH,
        "window": {
            "start": store_bulk.WINDOW[0].strftime("%H:%M"), "end": store_bulk.WINDOW[1].strftime("%H:%M"),
            "timezone": "Asia/Manila",
        },
        "in_window": store_bulk.in_window(),
        "seconds_between": {"min": store_bulk.SECONDS[0], "max": store_bulk.SECONDS[1]},
        "mobile_verified": bool(member.mobile_state == "verified" and not member.mobile.startswith("+63900")),
        "active_batch": store_bulk.active_batch(site, member),
        "unread_total": unread_count(member),
    }


# -- conversations --------------------------------------------------------------------------

def _mine(member):
    return InquiryConversation.objects.filter(
        site=member.site, member=member, provider=InquiryConversation.SMS, stores_history=True,
    )


def _contact_of(member, mobile):
    from apps.inbox.models import Contact

    return Contact.objects.filter(owner_kind="member", member=member, mobile=mobile).first()


def _name_of(member, mobile):
    contact = _contact_of(member, mobile)
    return f"{contact.first_name} {contact.last_name}".strip() if contact else ""


def _contact_link(member, mobile):
    """The panel's link to this distributor's OWN saved contact with this number (never anyone else's): `contact_id`
    (null: the panel offers "Save as contact") and the name to pre-fill. A saved contact also carries its `groups` and
    `main_group_label` for the panel (CONTACT-PANEL-GROUP); not `main_group`, which would add one to her editor."""
    from apps.inbox import contact_main_group, member_team

    contact = _contact_of(member, mobile)
    groups = sorted(contact.groups.all(), key=lambda group: group.name.lower()) if contact else []
    label = contact_main_group.label_for(member.site, mobile, member_team.mobiles(member)) if contact else None
    return {
        "contacts_available": True, "contact_id": contact.public_id if contact else None, "member_id": None,
        "first_name": contact.first_name if contact else "", "last_name": contact.last_name if contact else "",
        "groups": [{"id": group.public_id, "name": group.name} for group in groups], "main_group_label": label,
    }


def conversation(site, member, mobile, now=None):
    """(conversation, created): this distributor's text conversation with this number. A race for the one
    row the unique constraint allows is settled by reading the winner's."""
    rows = InquiryConversation.objects.filter(
        site=site, member=member, provider=InquiryConversation.SMS, contact_mobile=mobile)
    found = rows.first()
    if found:
        return found, False
    name = _name_of(member, mobile)
    try:
        with transaction.atomic():
            return InquiryConversation.objects.create(
                site=site, member=member, provider=InquiryConversation.SMS, external_id=sms_inbox._new_ref(),
                stores_history=True, display_name=name, contact_name=name, contact_mobile=mobile,
                status=InquiryConversation.OPEN, last_message_at=now or timezone.now(),
            ), True
    except IntegrityError:
        return rows.get(), False


def _find(member, ref):
    if not isinstance(ref, str) or not stored.is_stored_ref(ref):
        return None
    return _mine(member).filter(external_id=ref).first()


def unread_count(member):
    return _mine(member).filter(unread=True).count()


def _snippet(conversation):
    last = InquiryMessage.objects.filter(conversation=conversation).order_by("-created_at", "-pk").first()
    return stored._snippet(last.body) if last else ""


def list_items(member, *, after=None, query=None, unread=None, limit=LIST_LIMIT):
    """(items, next_cursor): this distributor's conversations, latest first. `query` (already checked by
    `stored.valid_query`) matches the name, the number's digits or a message's text."""
    rows = _mine(member).order_by(F("last_message_at").desc(nulls_last=True), "-pk")
    if unread is not None:
        rows = rows.filter(unread=unread)
    if query:
        digits = "".join(ch for ch in query if ch.isdigit())
        match = Q(contact_name__icontains=query) | Q(display_name__icontains=query) | Q(messages__body__icontains=query)
        if len(digits) >= 3:
            match |= Q(contact_mobile__contains=digits[-10:])
        rows = rows.filter(match).distinct()
    if after:
        rows = stored._after(rows, after)
    rows = list(rows[: limit + 1])
    more, rows = len(rows) > limit, rows[:limit]
    items = [{
        "ref": c.external_id,
        "display_name": c.contact_name or c.display_name or _name_of(member, c.contact_mobile) or sms_inbox.CUSTOMER,
        "contact_mobile": mask_mobile(c.contact_mobile),
        "snippet": _snippet(c),
        "updated_at": c.last_message_at.isoformat() if c.last_message_at else None,
        "unread": c.unread,
    } for c in rows]
    return items, (stored.cursor_of(rows[-1]) if more else None)


def thread(member, ref):
    """The thread dict, or None when this distributor has no such conversation."""
    conv = _find(member, ref)
    if conv is None:
        return None
    latest = list(InquiryMessage.objects.filter(conversation=conv).order_by("-created_at", "-pk")[:THREAD_LIMIT])
    latest.reverse()
    sms_inbox.refresh(conv, latest)
    messages = []
    for m in latest:
        item = {
            "id": str(m.pk), "direction": m.direction, "text": m.body,
            "at": m.created_at.isoformat(), "delivery_state": m.delivery_state,
        }
        if sms_inbox.message_error(m):
            item["error_code"], item["error_message"] = m.error_code, sms_inbox.message_error(m)
        messages.append(item)
    out_of = sms_inbox.opted_out(member.site, conv.contact_mobile)
    code = blocked(member)
    reason = sms_inbox.OPTED_OUT if out_of else code
    return {
        "ref": conv.external_id,
        "display_name": conv.contact_name or conv.display_name or _name_of(member, conv.contact_mobile) or sms_inbox.CUSTOMER,
        # CONTACT-PANEL-EDIT (Coach Ed 2026-12-13): the conversation is this distributor's own, so the number is hers in full;
        # the masked form stays beside it, and the list below stays masked. Another distributor never reaches this thread (`_find`).
        "contact_mobile": conv.contact_mobile,
        "contact_mobile_masked": mask_mobile(conv.contact_mobile),
        "contact": _contact_link(member, conv.contact_mobile),
        "unread": conv.unread,
        "status": conv.status,
        "messages": messages,
        "opted_out": out_of,
        "max_length": sms.MAX_LENGTH,
        "reply": {"open": not reason, "reason": reason},
    }


def set_status(member, ref, status):
    """Close or reopen this distributor's own conversation (the dash's `stored.set_status`, scoped to theirs).
    Returns the dash summary {ref, status, unread}, or None when it is not theirs. No live event: the store's
    stream never carries a distributor's conversations."""
    conv = _find(member, ref)
    if conv is None:
        return None
    if conv.status != status:
        conv.status = status
        conv.save(update_fields=["status"])
    return {"ref": conv.external_id, "status": conv.status, "unread": conv.unread}


def mark_read(member, ref):
    conv = _find(member, ref)
    if conv is None:
        return None
    if conv.unread:
        InquiryConversation.objects.filter(pk=conv.pk).update(unread=False)
    return {"ref": conv.external_id, "unread": False}


# -- sending --------------------------------------------------------------------------------

def _existing(site, key):
    return InquiryReply.objects.filter(site=site, idempotency_key=key).select_related("conversation", "message").first()


def _contact(member, contact_id):
    """The distributor's own contact they may text, or None (404). Never the store's, HQ's or another distributor's."""
    from apps.inbox import contacts

    scope = contacts.member_scope(member)
    if scope is None or not is_public_id(contact_id or "", "cont"):
        return None
    contact = scope.contacts.filter(public_id=contact_id).first()
    if contact is None or contact.mobile.startswith("+63900"):
        return None
    return contact


def compose(member, contact_id, text, key):
    """One text to one of the distributor's own contacts. Returns (code, dict) like `sms_inbox.compose`."""
    site = member.site
    contact = _contact(member, contact_id)
    if contact is None:
        return outcomes.NOT_FOUND, None
    scoped = sms_inbox.scoped_key(member, key)
    existing = _existing(site, scoped)
    if existing:
        code, row = sms_inbox._earlier(existing, contact.mobile)
        if row is None:
            return code, None
        return outcomes.OK, {"ref": existing.conversation.external_id, "new_conversation": False, **sms_inbox._reply_out(row)}
    refuse_if_blocked(member, contact.mobile)
    body = sms_inbox._full_text(site, text, "distributor_reply")
    conv, created = conversation(site, member, contact.mobile)
    purpose = "distributor_compose" if created or not sms_inbox._has_inbound(conv) else "distributor_reply"
    code, row = sms_inbox._send(site, None, conv, body, scoped, purpose, distributor=member)
    if row is None:
        return code, None
    return outcomes.OK, {"ref": conv.external_id, "new_conversation": created, **sms_inbox._reply_out(row)}


def reply(member, ref, text, key):
    """The distributor's reply in their own inbox. Returns (code, dict)."""
    site = member.site
    conv = _find(member, ref)
    if conv is None:
        return outcomes.NOT_FOUND, None
    scoped = sms_inbox.scoped_key(member, key)
    existing = _existing(site, scoped)
    if existing:
        code, row = sms_inbox._earlier(existing, conv.contact_mobile)
        return (code, None) if row is None else (outcomes.OK, sms_inbox._reply_out(row))
    refuse_if_blocked(member, conv.contact_mobile)
    body = sms_inbox._full_text(site, text, "distributor_reply")
    code, row = sms_inbox._send(site, None, conv, body, scoped, "distributor_reply", distributor=member)
    if row is None:
        return code, None
    InquiryConversation.objects.filter(pk=conv.pk).update(unread=False)
    return outcomes.OK, sms_inbox._reply_out(row)
