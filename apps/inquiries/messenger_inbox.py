"""The Messenger inbox's own logic: connections, incoming events, the reply, and Meta's two
callbacks. Every query carries the site (or the connection that belongs to one site), and no
token, Meta body or URL is logged or returned.

Customer messages are stored in InquiryMessage like the other stored channels (kept
MESSAGE_RETENTION, apps/inquiries/retention.py); an attachment is recorded as its type only."""
import logging
import re
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.inquiries import comment_media, comments, crypto, limiter, live, messenger, outcomes, profile
from apps.inquiries.models import (
    InquiryBroadcast, InquiryComment, InquiryConnection, InquiryConversation, InquiryMessage, InquiryMessageImage,
    InquiryPastConnector, InquiryPost, InquiryReply,
)
from apps.inquiries.switch import (
    broadcast_schema_exists, comment_tables_exist, comments_on, past_connector_table_exists,
)

logger = logging.getLogger(__name__)

PROVIDER = InquiryConversation.MESSENGER
WINDOW = timedelta(hours=24)  # Meta's standard messaging window (D2: no message tags)
PICK_SECONDS = 600
MAX_BODY = 4000
TYPE_RE = re.compile(r"^[a-z_]{1,20}$")


# -- the connection ---------------------------------------------------------------------------

def connection_of(site):
    return InquiryConnection.objects.filter(site=site, provider=PROVIDER).first()


def pick_key(site, account):
    return f"inq:fm:pick:{site.pk}:{account.pk}"


def status_of(row):
    """"unset", "active" or "invalid" for the site's connection row (None when there is none)."""
    return row.status if row and row.status in (InquiryConnection.ACTIVE, InquiryConnection.INVALID) else "unset"


def connection_out(site, account):
    row = connection_of(site)
    status = status_of(row)
    shown = status != "unset"
    return {
        "status": status,
        "page_id": row.external_page_id if shown else None,
        "page_name": (row.label or None) if shown else None,
        "connected_at": row.updated_at.isoformat() if shown else None,
        "pick_pending": cache.get(pick_key(site, account)) is not None,
        "comments_ready": comments_ready(site),
    }


def comments_ready(site):
    """True when comments are on and the site's Page was connected with the comments permissions."""
    return comments_on() and comment_tables_exist() and comments.readiness(site)[1] == ""


def unsubscribe_row(row):
    """Best effort: take the app off the row's Page with the row's decrypted token. Call it with the row
    instance as read before the stored row is cleared or overwritten (the instance keeps the old values). No token, no key or no Meta app settings: nothing is sent."""
    if not (row.external_page_id and row.token_encrypted and row.status == InquiryConnection.ACTIVE) \
            or not messenger.configured():
        return
    try:
        token = crypto.decrypt(row.token_encrypted)
    except crypto.TokenKeyError:
        return
    messenger.unsubscribe_page(row.external_page_id, token)


def disconnect(site):
    """Unsubscribe the Page (best effort) and delete the token. The conversations and their
    messages stay (they keep their own retention); the Page is free for another site. The
    connecting person's id stays, so that Meta's deletion request can still find them."""
    row = connection_of(site)
    if row is None:
        return
    unsubscribe_row(row)
    clear_connection(row, InquiryConnection.UNSET, keep_user_id=True)


def clear_connection(row, status, *, keep_user_id=False):
    """Drop the token and the Page. With `keep_user_id` the stored id is not written at all; the
    inquiry_connection_ids retention rule blanks it once the row holds nothing more."""
    row.token_encrypted, row.status = "", status
    row.external_page_id = row.label = ""
    fields = ["token_encrypted", "status", "external_page_id", "label", "updated_at"]
    if not keep_user_id:
        row.meta_user_id = ""
        fields.append("meta_user_id")
    row.save(update_fields=fields)
    if comment_tables_exist():  # the Page is gone: its feed subscription no longer counts
        from apps.inquiries.models import InquiryComment, InquiryCommentSettings
        comment_media.forget(list(InquiryComment.objects.filter(connection=row).values_list("pk", flat=True)))
        InquiryCommentSettings.objects.filter(site_id=row.site_id).update(feed_subscribed=False, page_id="")


# -- incoming events --------------------------------------------------------------------------

def window_of(conversation, now=None):
    """{"open", "closes_at"}: Meta lets a Page reply 24 hours after the customer's last message."""
    now = now or timezone.now()
    last = conversation.last_inbound_at
    if last is None:
        return {"open": False, "closes_at": None}
    closes = last + WINDOW
    return {"open": closes > now, "closes_at": closes.isoformat()}


def _when(value, now):
    try:
        at = datetime.fromtimestamp(int(value) / 1000, tz=dt_timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return now
    return min(at, now)


def _attachment_types(message):
    types = []
    for item in message.get("attachments") or []:
        kind = item.get("type") if isinstance(item, dict) else None
        types.append(kind if isinstance(kind, str) and TYPE_RE.match(kind) else "file")
    return ",".join(types)[:60]


def _conversation(connection, psid, now, page_id=""):
    found = InquiryConversation.objects.filter(connection=connection, psid=psid).first()
    if found:
        return found
    try:
        with transaction.atomic():
            return InquiryConversation.objects.create(
                site=connection.site, connection=connection, provider=PROVIDER, psid=psid, page_id=page_id,
                external_id=_new_ref(), stores_history=True, status=InquiryConversation.OPEN,
                last_message_at=now,
            )
    except IntegrityError:  # two events for a new customer at once: the first one wins
        return InquiryConversation.objects.get(connection=connection, psid=psid)


def _still_connected(connection, page_id):
    """Read now: the store still has this Page. A disconnect, a deauthorize and a deletion request clear it."""
    return InquiryConnection.objects.filter(pk=connection.pk, external_page_id=page_id).exists()


def _new_ref():
    from apps.inquiries import stored
    return stored.new_ref(PROVIDER)


STORED, NOT_ADDRESSED, EMPTY, DUPLICATE = "stored", "not_addressed", "empty", "duplicate"
ENTRY_KEYS = ("messaging", "standby", "changes", "other")
EVENT_KINDS = ("message", "echo", "delivery", "read", "postback", "pass_thread_control", "take_thread_control", "other")
DROPS = ("no_connection", NOT_ADDRESSED, EMPTY, DUPLICATE)


def _kind(event):
    """The fixed kind code of one webhook event (never any of its content)."""
    message = event.get("message")
    if isinstance(message, dict):
        return "echo" if message.get("is_echo") else "message"
    for kind in ("delivery", "read", "postback", "pass_thread_control", "take_thread_control"):
        if kind in event:
            return kind
    return "other"


def _store_event(connection, page_id, event, now):
    """Store one messaging event. Returns STORED, a drop reason (NOT_ADDRESSED, EMPTY, DUPLICATE), or
    None for an event that carries no message (postbacks, deliveries and reads)."""
    message = event.get("message")
    if not isinstance(message, dict):
        return None
    mid = str(message.get("mid") or "")[:128]
    sender = str((event.get("sender") or {}).get("id") or "")[:64]
    recipient = str((event.get("recipient") or {}).get("id") or "")[:64]
    echo = bool(message.get("is_echo"))
    # An echo is the Page's own message: the customer is the recipient. Anything else must be
    # addressed to this Page.
    psid, valid = (recipient, sender == page_id) if echo else (sender, recipient == page_id)
    text = str(message.get("text") or "")[:MAX_BODY]
    attachments = _attachment_types(message)
    if not (mid and psid and valid):
        return NOT_ADDRESSED
    if not (text or attachments):
        return EMPTY
    if InquiryMessage.objects.filter(site=connection.site, external_id=mid).exists():
        return DUPLICATE  # Meta retries: the message id is the idempotency key
    at = _when(event.get("timestamp"), now)
    if echo and message.get("metadata"):  # a broadcast's own echo is never an ordinary reply
        from apps.inquiries import broadcast
        taken = broadcast.echo(connection, page_id, psid, mid, message["metadata"], text, attachments, at)
        if not taken:  # or a picture reply's
            from apps.inquiries import pictures
            taken = pictures.echo(connection, psid, mid, message["metadata"])
        if taken:
            return taken
    try:
        with transaction.atomic():
            conversation = _conversation(connection, psid, now, page_id)
            # Hold the conversation while writing into it, so that a deletion request cannot remove it under us.
            # One that was removed or blanked while we waited is not this customer's any more: start again.
            if not InquiryConversation.objects.select_for_update(no_key=True).filter(
                    pk=conversation.pk, psid=psid).first():
                conversation = _conversation(connection, psid, now, page_id)
            # A request that disconnected the Page while we waited: keep nothing, a new conversation neither.
            if not _still_connected(connection, page_id):
                transaction.set_rollback(True)
                return NOT_ADDRESSED
            InquiryMessage.objects.create(
                site=connection.site, conversation=conversation, external_id=mid, body=text,
                attachment_types=attachments, created_at=at,
                direction=InquiryMessage.OUT if echo else InquiryMessage.IN,
                sender_kind=InquiryMessage.OWNER if echo else InquiryMessage.CUSTOMER,
                delivery_state="sent" if echo else "",
            )
            changes = {"last_message_at": max(conversation.last_message_at or at, at)}
            if not echo:
                changes.update(
                    last_inbound_at=max(conversation.last_inbound_at or at, at), unread=True,
                    status=InquiryConversation.OPEN,
                )
            InquiryConversation.objects.filter(pk=conversation.pk).update(**changes)
            profile.schedule(conversation.pk)  # the customer's name and photo, after commit (U1)
            live.publish(connection.site, conversation.external_id, live.KIND_MESSAGE, changes["last_message_at"])
    except IntegrityError:  # the same mid arrived twice at once
        return DUPLICATE
    return STORED


# -- delivery and read receipts (U2) ----------------------------------------------------------

# An outgoing Messenger message only moves forward: sent -> delivered -> seen. `failed` and the rest never change.
STATE_BELOW = {"delivered": ("sent",), "seen": ("sent", "delivered")}
MAX_MIDS = 100


def _watermark(value, now):
    """The receipt's watermark as a time, or None when it is missing or not a number. Never in the future."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return min(datetime.fromtimestamp(int(value) / 1000, tz=dt_timezone.utc), now)
    except (ValueError, OverflowError, OSError):
        return None


def _publish_status(site, ref):
    """Tell the owner's open Inbox that a message's state changed (`message_status`, after commit,
    ref only). live.publish swallows a Redis failure; the guard keeps a webhook safe regardless."""
    try:
        live.publish(site, ref, live.KIND_STATUS, event=live.MESSAGE_STATUS)
    except Exception as error:  # noqa: BLE001 - a live-push failure never fails a webhook
        logger.warning("Messenger status not published (%s)", type(error).__name__)


def _status_event(connection, page_id, event, now):
    """Apply one `delivery` or `read` event to the Page's own outgoing messages in that customer's
    conversation. Returns how many messages moved forward; other events and unknown customers: 0."""
    sender = str((event.get("sender") or {}).get("id") or "")[:64]
    recipient = str((event.get("recipient") or {}).get("id") or "")[:64]
    delivery, read = event.get("delivery"), event.get("read")
    if not sender or recipient != page_id or not (isinstance(delivery, dict) or isinstance(read, dict)):
        return 0
    conversation = InquiryConversation.objects.filter(connection=connection, psid=sender).first()
    if conversation is None:
        return 0
    target = "seen" if isinstance(read, dict) else "delivered"
    receipt = read if isinstance(read, dict) else delivery
    mids = receipt.get("mids") if target == "delivered" else None
    mids = [str(m)[:128] for m in mids[:MAX_MIDS] if isinstance(m, str) and m] if isinstance(mids, list) else []
    watermark = _watermark(receipt.get("watermark"), now)
    match = Q(pk__in=[])
    if mids:
        match |= Q(external_id__in=mids)
    if watermark is not None:
        match |= Q(created_at__lte=watermark)
    moved = InquiryMessage.objects.filter(
        match, conversation=conversation, site=connection.site, direction=InquiryMessage.OUT,
        delivery_state__in=STATE_BELOW[target],
    ).update(delivery_state=target)
    if moved:
        _publish_status(connection.site, conversation.external_id)
    return moved


def _events_of(entry, key):
    events = entry.get(key)
    return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []


def receive(payload):
    """Store the messaging events of one signed webhook POST. `payload` is the parsed JSON. Unknown
    Pages and malformed events are dropped. Standby events (another app holds the thread) are counted
    and never stored; nothing is sent to Meta. One warning summary line per POST carries fixed codes
    and counts only (no id, page id, customer id, message id or text); a failure logs its class name."""
    if not isinstance(payload, dict) or payload.get("object") != "page":
        return
    now = timezone.now()
    entries = dict.fromkeys(ENTRY_KEYS, 0)
    kinds = dict.fromkeys(EVENT_KINDS, 0)
    dropped = dict.fromkeys(DROPS, 0)
    stored = 0
    raw_entries = payload.get("entry")
    for entry in raw_entries if isinstance(raw_entries, list) else []:
        if not isinstance(entry, dict):
            continue
        for key in entry:
            if key in ("id", "time"):
                continue
            entries[key if key in ("messaging", "standby", "changes") else "other"] += 1
        messaging, standby = _events_of(entry, "messaging"), _events_of(entry, "standby")
        for event in messaging + standby:
            kinds[_kind(event)] += 1
        page_id = str(entry.get("id") or "")[:64]
        connections = list(InquiryConnection.objects.filter(
            provider=PROVIDER, external_page_id=page_id, status=InquiryConnection.ACTIVE,
        ).select_related("site")[:2]) if page_id else []
        if len(connections) != 1:
            dropped["no_connection"] += len(messaging) + len(standby) or 1
            continue
        changes = _events_of(entry, "changes")
        if changes and comments_on() and comment_tables_exist():
            try:
                comments.receive(connections[0], page_id, changes, now)
            except Exception as error:  # noqa: BLE001 - comments never fail the messaging events
                logger.error("Comment changes not stored (%s)", type(error).__name__)
        for event in messaging:
            try:
                if "delivery" in event or "read" in event:
                    _status_event(connections[0], page_id, event, now)
                    continue
                result = _store_event(connections[0], page_id, event, now)
            except Exception as error:  # noqa: BLE001 - one bad event must not lose the others
                logger.error("Messenger event not stored (%s)", type(error).__name__)
                continue
            if result == STORED:
                stored += 1
            elif result in dropped:
                dropped[result] += 1
    logger.warning(
        "Messenger webhook summary entries=%s events=%s stored=%d dropped=%s",
        ",".join(f"{k}:{v}" for k, v in entries.items()), ",".join(f"{k}:{v}" for k, v in kinds.items()),
        stored, ",".join(f"{k}:{v}" for k, v in dropped.items()),
    )


# -- the reply --------------------------------------------------------------------------------

def reply(site, account, conversation, text, key):
    """Reply on a Messenger conversation. Returns (OK, reply dict). The window is checked from the
    customer's last message before any call to Meta. The audit row holds the outcome code and Meta's
    message id only (the text lives in InquiryMessage)."""
    from apps.inquiries import stored

    now = timezone.now()
    connection = conversation.connection
    blocked = _blocked(site, conversation, now)
    if blocked:
        row = _audit(site, account, conversation, key, text, state=(
            InquiryReply.BLOCKED_WINDOW if blocked == outcomes.WINDOW_CLOSED else InquiryReply.FAILED), code=blocked)
        return _done(row)
    if not limiter.acquire(connection.pk):
        row = _audit(site, account, conversation, key, text, state=InquiryReply.BLOCKED_RATE, code=outcomes.RATE_LIMITED)
        return _done(row)
    try:
        token = crypto.decrypt(connection.token_encrypted)
    except crypto.TokenKeyError:
        row = _audit(site, account, conversation, key, text, state=InquiryReply.FAILED, code=outcomes.NOT_CONFIGURED)
        return _done(row)
    # Claim the idempotency key before the call, so a repeat never sends twice.
    row = _audit(site, account, conversation, key, text, state=InquiryReply.SENDING, code="")
    if isinstance(row, tuple):
        return _done(row)
    result = messenger.send_text(connection.external_page_id, token, conversation.psid, text)
    if result.code == outcomes.BAD_RESPONSE and messenger.last_error_code() is None:
        result = messenger.Result(outcomes.PROVIDER_DOWN)  # neither a message id nor an error: it may have arrived
    if result.ok:
        row.state, row.provider_message_ref = InquiryReply.SENT, result.value
        row.error_code = ""
    else:
        row.state = InquiryReply.BLOCKED_WINDOW if result.code == outcomes.WINDOW_CLOSED else (
            InquiryReply.BLOCKED_RATE if result.code == outcomes.RATE_LIMITED else InquiryReply.FAILED)
        row.error_code = result.code
        if result.code in outcomes.CREDENTIAL_FAILURES:
            InquiryConnection.objects.filter(pk=connection.pk).update(
                status=InquiryConnection.INVALID, last_test_at=now, last_test_outcome=result.code,
            )
    message = _store_reply(site, conversation, text, row, result, now)
    row.message = message
    row.save(update_fields=["state", "error_code", "provider_message_ref", "message"])
    if result.ok:
        InquiryConversation.objects.filter(pk=conversation.pk).update(last_message_at=now, unread=False)
    live.publish(site, conversation.external_id, live.KIND_MESSAGE, now if result.ok else conversation.last_message_at)
    return outcomes.OK, stored._posted(row)


def _blocked(site, conversation, now):
    """Why nothing can be sent on this conversation, or ""."""
    connection = conversation.connection
    if not window_of(conversation, now)["open"]:
        return outcomes.WINDOW_CLOSED
    if connection is None or connection.site_id != site.pk or connection.status != InquiryConnection.ACTIVE \
            or not connection.token_encrypted or not messenger.configured() \
            or conversation.page_id != connection.external_page_id:  # the connection was switched to another Page
        return outcomes.TOKEN_INVALID if connection and connection.status == InquiryConnection.INVALID \
            else outcomes.NOT_CONFIGURED
    return ""


def reply_picture(site, account, conversation, upload, key):
    """Send one picture on a Messenger conversation, at most once for a key. Nothing is saved unless it is about
    to be sent. The message and the key are saved before the call, so a worker that dies leaves a row that
    pictures.settle_dead_replies marks as may-have-arrived; it is never sent again. Returns (OK, reply dict)."""
    from apps.inquiries import pictures, stored

    earlier = InquiryReply.objects.select_related("conversation", "message").filter(
        site=site, idempotency_key=key).first()
    if earlier:
        return stored._earlier(earlier, conversation.external_id)
    now = timezone.now()
    connection = conversation.connection

    def refused(state, code):
        return _done(_audit(site, account, conversation, key, "", state=state, code=code))

    blocked = _blocked(site, conversation, now)
    if blocked:
        return refused(
            InquiryReply.BLOCKED_WINDOW if blocked == outcomes.WINDOW_CLOSED else InquiryReply.FAILED, blocked)
    cleaned = pictures.clean(upload)
    if not limiter.acquire(connection.pk):
        return refused(InquiryReply.BLOCKED_RATE, outcomes.RATE_LIMITED)
    try:
        token = crypto.decrypt(connection.token_encrypted)
    except crypto.TokenKeyError:
        return refused(InquiryReply.FAILED, outcomes.NOT_CONFIGURED)
    image = pictures.save(site, cleaned)
    try:
        with transaction.atomic():
            message = InquiryMessage.objects.create(
                site=site, conversation=conversation, direction=InquiryMessage.OUT, sender_kind=InquiryMessage.OWNER,
                body="", attachment_types="image", created_at=now,
            )
            row = InquiryReply.objects.create(
                site=site, conversation=conversation, author=account, idempotency_key=key, body_length=0,
                state=InquiryReply.SENDING, message=message,
            )
            InquiryMessageImage.objects.filter(pk=image.pk).update(message=message)
    except IntegrityError:  # the same key arrived twice at once: the first one wins, this file goes
        pictures.discard([image.pk])
        earlier = InquiryReply.objects.select_related("conversation", "message").get(site=site, idempotency_key=key)
        return stored._earlier(earlier, conversation.external_id)
    result = messenger.send_image(
        connection.external_page_id, token, conversation.psid, metadata=pictures.tag_of(image),
        file=(pictures.filename(cleaned.content_type), cleaned.content, cleaned.content_type))
    code = result.code
    if code == outcomes.BAD_RESPONSE and messenger.last_error_code() is None:
        code = outcomes.PROVIDER_DOWN  # neither a message id nor an error: it may have arrived
    if code in outcomes.CREDENTIAL_FAILURES:
        InquiryConnection.objects.filter(pk=connection.pk).update(
            status=InquiryConnection.INVALID, last_test_at=now, last_test_outcome=code,
        )
    pictures.finish_reply(row.pk, code, result.value if result.ok else "")
    row = InquiryReply.objects.select_related("conversation", "message").get(pk=row.pk)
    return outcomes.OK, stored._posted(row)


def _done(row):
    from apps.inquiries import stored
    if isinstance(row, tuple):
        return stored._earlier(*row)
    return outcomes.OK, stored._posted(row)


def _audit(site, account, conversation, key, text, *, state, code):
    """Create the audit row, or return (existing row, ref) when the key was used meanwhile."""
    try:
        with transaction.atomic():
            return InquiryReply.objects.create(
                site=site, conversation=conversation, author=account, idempotency_key=key,
                body_length=len(text), state=state, error_code=code,
            )
    except IntegrityError:
        existing = InquiryReply.objects.select_related("conversation", "message").get(site=site, idempotency_key=key)
        return existing, conversation.external_id


def _store_reply(site, conversation, text, row, result, now):
    """The owner's message as stored for the thread. When Meta's echo of it already arrived, that
    row is the message (the message id is unique)."""
    mid = result.value if result.ok else ""
    if mid:
        earlier = InquiryMessage.objects.filter(site=site, external_id=mid).first()
        if earlier:
            return earlier
    try:
        with transaction.atomic():
            return InquiryMessage.objects.create(
                site=site, conversation=conversation, direction=InquiryMessage.OUT, sender_kind=InquiryMessage.OWNER,
                body=text, external_id=mid, created_at=now,
                delivery_state="sent" if result.ok else "failed", error_code="" if result.ok else result.code,
            )
    except IntegrityError:  # the echo arrived between the two statements
        if not mid:
            raise
        return InquiryMessage.objects.get(site=site, external_id=mid)


# -- Meta's callbacks -------------------------------------------------------------------------

def deauthorize(meta_user_id):
    """The person removed the app: every Page they connected is invalid and its token is gone. A row
    the store already disconnected stays `unset`."""
    rows = list(InquiryConnection.objects.filter(provider=PROVIDER, meta_user_id=meta_user_id).exclude(
        status=InquiryConnection.UNSET))
    for row in rows:
        # No unsubscribe here: the person already removed the app, so Meta has dropped the subscription.
        clear_connection(row, InquiryConnection.INVALID, keep_user_id=True)
    profile.forget(InquiryConversation.objects.filter(
        provider=PROVIDER, connection__in=[r.pk for r in rows]).values_list("pk", flat=True))
    return len(rows)


def erase_user(meta_user_id):
    """Meta's data deletion request for one Facebook user. What is theirs: the Messenger messages, customer
    fields, comments, posts and broadcasts stored on a connection while they were its connecting person. On the
    connections they hold now the token and the Page go too; on one another person has since replaced them on
    (InquiryPastConnector), only their own time's data goes and the connection is untouched. Reply audit rows
    hold no personal data and stay for their own retention. A customer id is page-scoped and never equals a Meta
    user id. Returns how many conversations were erased."""
    current = list(InquiryConnection.objects.filter(provider=PROVIDER, meta_user_id=meta_user_id))
    pks = {c.pk for c in current}
    remembered = past_connector_table_exists()
    if remembered:
        pks |= set(InquiryPastConnector.objects.filter(
            meta_user_id=meta_user_id, connection__provider=PROVIDER).values_list("connection_id", flat=True))
    for row in current:
        # Read again just before the call: not the Page of a person who has connected since.
        fresh = InquiryConnection.objects.filter(pk=row.pk, meta_user_id=meta_user_id).first()
        if fresh is not None:
            unsubscribe_row(fresh)
    gone = []
    with transaction.atomic():
        # Locked in the order a broadcast takes them: its own row first, then the connection.
        if broadcast_schema_exists():
            list(InquiryBroadcast.objects.select_for_update(of=("self",)).filter(connection__in=pks)
                 .order_by("pk").values_list("pk", flat=True))
        # Read again under the lock: another person may have connected since, and none can until we commit.
        rows = list(InquiryConnection.objects.select_for_update(no_key=True).filter(pk__in=pks).order_by("pk"))
        for row in rows:
            if remembered:
                spans = _spans(row, meta_user_id)
                is_current = row.meta_user_id == meta_user_id
            else:  # before inquiries.0016: everything on a connection that was theirs when the request came
                spans, is_current = [(None, None)], True
            gone += _erase_row(row, spans, is_current)
        for row in rows:
            if row.meta_user_id == meta_user_id:
                clear_connection(row, InquiryConnection.UNSET)
        if remembered:
            InquiryPastConnector.objects.filter(connection__in=pks, meta_user_id=meta_user_id).delete()
    profile.forget(gone)  # the cached photos go with the rest
    return len(gone)


def _spans(row, meta_user_id):
    """The [start, end) times on the connection that are this user's; None is unbounded. A past person's time
    ends at their row's `ended_at` and starts where the row before it ended."""
    spans, start = [], None
    for user, ended in InquiryPastConnector.objects.filter(connection=row).order_by(
            "ended_at", "pk").values_list("meta_user_id", "ended_at"):
        if user == meta_user_id:
            spans.append((start, ended))
        start = ended
    if row.meta_user_id == meta_user_id:
        spans.append((start, None))
    return spans


def _within(field, spans):
    any_of = Q(pk__in=[])
    for start, end in spans:
        part = Q(pk__isnull=False)
        if start is not None:
            part &= Q(**{f"{field}__gte": start})
        if end is not None:
            part &= Q(**{f"{field}__lt": end})
        any_of |= part
    return any_of


def _erase_row(row, spans, is_current):
    """Delete what one connection holds from the given times. `is_current`: the user is the connection's person
    now, so the broadcasts not finished yet are theirs, whenever they were made. Returns the ids of the
    conversations left with no message (deleted, or blanked when a reply audit row points at them)."""
    from apps.inquiries.retention import PERSONAL

    mine = InquiryConversation.objects.filter(provider=PROVIDER, connection=row)
    messages = InquiryMessage.objects.filter(_within("created_at", spans), conversation__in=mine)
    touched = set(messages.values_list("conversation_id", flat=True))
    touched |= set(mine.filter(_within("created_at", spans), messages__isnull=True).values_list("pk", flat=True))
    messages = messages.filter(conversation_id__in=touched)
    # Held until we commit: a message arriving for one of these conversations waits (_store_event). When the
    # connection is being cleared that is every conversation on it, or a first message in an earlier person's
    # one would be stored on the cleared row. Locked in the order a picture reply's result takes them (pictures.finish_reply): reply row, message, conversation.
    list(InquiryReply.objects.select_for_update().filter(message__in=messages).order_by("pk")
         .values_list("pk", flat=True))
    list(messages.select_for_update().order_by("pk").values_list("pk", flat=True))
    held = mine if is_current else InquiryConversation.objects.filter(pk__in=touched)
    list(held.select_for_update().order_by("pk").values_list("pk", flat=True))

    if comment_tables_exist():
        comments_gone = InquiryComment.objects.filter(_within("received_at", spans), connection=row)
        post_ids = set(comments_gone.values_list("post_id", flat=True))
        post_ids |= set(InquiryPost.objects.filter(_within("created_at", spans), connection=row)
                        .values_list("pk", flat=True))
        # Held like the conversations (every post when the connection is being cleared), so that a comment
        # arriving now waits.
        held = InquiryPost.objects.filter(connection=row) if is_current else InquiryPost.objects.filter(pk__in=post_ids)
        list(held.select_for_update().order_by("pk").values_list("pk", flat=True))
        comment_media.forget(list(comments_gone.values_list("pk", flat=True)))  # the cached photos go too
        comments_gone.delete()
        InquiryPost.objects.filter(pk__in=post_ids, comments__isnull=True).delete()

    if broadcast_schema_exists():  # with their recipients
        unfinished = Q(state__in=(*InquiryBroadcast.ACTIVE, InquiryBroadcast.SCHEDULED))
        theirs = _within("clock", spans) & ~unfinished
        if is_current:
            theirs |= unfinished
        ids = InquiryBroadcast.objects.annotate(clock=Coalesce("progress_at", "created_at")).filter(
            theirs, connection=row).values_list("pk", flat=True)
        InquiryBroadcast.objects.filter(pk__in=list(ids)).delete()

    messages.delete()
    empty = list(mine.filter(pk__in=touched, messages__isnull=True).values_list("pk", flat=True))
    InquiryConversation.objects.filter(pk__in=empty, replies__isnull=True).delete()
    InquiryConversation.objects.filter(pk__in=empty).update(
        status=InquiryConversation.CLOSED, unread=False, **{f: "" for f in PERSONAL},
    )
    return empty
