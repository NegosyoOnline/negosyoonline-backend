"""Messenger broadcast (ClickUp z8uq9n1e3m): one text, one picture or both from a store's Page to everyone whose
24-hour window is open. The 24-hour window is the only audience rule.

* `audience` lists the open conversations and keeps that list on the server for 15 minutes;
* `create` confirms it (all except some refs, or only some refs) once per `request_id`, one active per store;
* `drain` sends for about ten seconds: per person it locks the broadcast, checks the switch, store, Page and
  window again, marks the person `sending`, commits, then calls Meta. A send that may have arrived (timeout,
  5xx, a dead worker) is `failed` and never sent again, until Meta's echo proves delivery: then it counts as
  `sent`, also when the broadcast is over. Only Meta's clear slow-down is tried again;
* `stop` sends nothing further; `tick` (beat, every 60 s) picks up what was left.

A picture broadcast (z8uq9n1h19, plan section 10) sends each person up to two messages, picture then text, each
with its own claim, reply key and tag (`...:p` is the picture's). The picture is uploaded to Meta once per
broadcast and sent by id. `recipient.picture_state` is "" without a picture, else waiting, sending, sent or
failed; a person with the picture and a text still to go is `waiting` + `sent`. Such a broadcast never reaches
anyone as text only: the text is claimed only after the picture is known to have gone. A picture send that got
no answer stays `sending` for STALE, waiting for Meta's echo.

A broadcast is not a reply: it leaves `unread` as it is and never counts as an answer (stored._with_answered).

Meta echoes every message a Page sends. Each send carries the tag `bc:<broadcast id>:<position>` as the Send
API's `metadata`, which the echo brings back, so `echo` ties it to its recipient whether it arrives before the
result of the send or after a send that timed out, and it is never stored as an ordinary reply. Without the tag
(a dashboard reply, a message typed in Meta's own inbox) an echo is stored as before.
Nothing here logs or audits a text, a name or a customer id: audit entries carry the broadcast id, the store id,
counts and a reason code; logs carry table ids and error classes."""
import base64
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.accounts import services as account_services
from apps.billing import services as billing
from apps.common.errors import ApiError
from apps.common.ids import ALPHABET, RANDOM_LENGTH, is_public_id
from apps.inquiries import (
    crypto, limiter, live, messenger, messenger_inbox, outcomes, pictures, profile, store_bulk, stored,
)
from apps.inquiries.adapters.base import Result
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryConnection, InquiryConversation, InquiryMessage, InquiryReply,
)
from apps.inquiries.switch import broadcast_on_for, broadcast_schema_exists, picture_on, picture_schema_exists

logger = logging.getLogger(__name__)

LIST_SECONDS = 15 * 60  # how long the list the owner saw may be confirmed
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
RUN_SECONDS = 10  # one run of `drain`, then the next is queued
LOCK_SECONDS = 60  # one run at a time per broadcast; frees itself when a worker dies
LOCK_MARGIN = 5  # a lock this close to running out is treated as lost: it is neither refreshed nor deleted
# A claim older than this has no live call behind it (a text call gives up in 10 s, a picture's in 30 s). It is
# counted from the claim of that call. It is also how long an unanswered picture waits for Meta's echo.
STALE = timedelta(seconds=60)
STALL = timedelta(minutes=30)  # nothing went out for this long: the broadcast ends
WAITS = (60, 120, 300)  # seconds after Meta's first, second and every later slow-down in a row
PERMISSION_ROW = 3  # permission refusals in a row that end the broadcast
TAG_RE = re.compile(rf"^bc:(ibc_[{ALPHABET}]{{{RANDOM_LENGTH}}}):([0-9]{{1,9}})(:p)?$")  # `:p`: the picture
META_BLOCKED = 368  # Meta's temporary block for policy reasons

# drain results
OVER, MORE, WAIT, BUSY = "over", "more", "wait", "busy"
_SENT_NOTHING, _NEED_SLOT, _SEND, _UPLOAD = "next", "need_slot", "send", "upload"

# recipient reasons
WINDOW_CLOSED, CONVERSATION_REMOVED, PAGE_CHANGED = "window_closed", "conversation_removed", "page_changed"
MAY_HAVE_ARRIVED, NO_PERMISSION, UNREACHABLE, REFUSED = "may_have_arrived", "no_permission", "unreachable", "refused"
# picture and text (plan 10.4)
TEXT_NOT_SENT, TEXT_UNKNOWN, PICTURE_UNKNOWN = "text_not_sent", "text_unknown", "picture_unknown"
PARTLY = (TEXT_NOT_SENT, TEXT_UNKNOWN)  # the person has the picture but perhaps not the message

_clock = time.monotonic  # tests replace it
_lock_clock = time.monotonic  # the run lock's age; tests replace it


def _now():
    return timezone.now()


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def _invalid(field, message):
    return ApiError("invalid", message, status=422, fields={field: [message]})


def _refuse_reviewer(reviewer_session):
    """A second guard: the session layer already refuses a reviewer every broadcast route."""
    if reviewer_session:
        raise ApiError("forbidden", "This sign-in cannot do that.", status=403)


def _held(site):
    return bool(site.operator_hold or site.deleted_at)


def _billing_only(site):
    return bool(billing.position(site).billing_only)


def picture_available(reviewer_session=False):
    """`messenger_image_available`: false while the picture switch is off and for a reviewer's session."""
    return bool(picture_on() and picture_schema_exists() and not reviewer_session)


def check_pictures_on():
    if not (picture_on() and picture_schema_exists()):
        raise ApiError("pictures_off", "Sending pictures is turned off.", status=409)


def _ready_connection(site):
    """The store's connection when a broadcast can go out through it, else 409."""
    row = messenger_inbox.connection_of(site)
    if row is None or row.status != InquiryConnection.ACTIVE or not row.token_encrypted or not row.external_page_id:
        raise ApiError("page_not_connected", "Connect your Facebook Page first.", status=409)
    return row


def _check_store(site):
    if _held(site):
        raise ApiError("site_held", "This store cannot send right now.", status=409)
    if _billing_only(site):
        raise ApiError(
            "billing_only", "This site is limited to Billing until its subscription continues.",
            status=403, event="billing_only", reason="billing_only",
        )


def _open_conversations(site, connection, now):
    """This store's Messenger conversations on the connected Page whose window is open, closed ones included."""
    return InquiryConversation.objects.filter(
        site=site, provider=InquiryConversation.MESSENGER, connection=connection, page_id=connection.external_page_id,
        stores_history=True, member__isnull=True, last_inbound_at__gt=now - messenger_inbox.WINDOW,
    ).exclude(psid="")


# -- the list and the confirm ---------------------------------------------------------------------

def _list_key(site, list_id):
    return f"inq:bc:list:{site.pk}:{list_id}"


def audience(site, *, reviewer_session=False):
    """Everyone whose window is open now, the soonest to close first, kept on the server for 15 minutes."""
    _refuse_reviewer(reviewer_session)
    _check_store(site)
    connection = _ready_connection(site)
    now = _now()
    rows = list(_open_conversations(site, connection, now).order_by("last_inbound_at", "pk"))
    photos = profile.avatar_urls(c.pk for c in rows)
    list_id = secrets.token_hex(16)
    cache.set(_list_key(site, list_id), {
        "connection": connection.pk, "page_id": connection.external_page_id,
        "people": [(c.pk, c.external_id) for c in rows],
    }, LIST_SECONDS)
    people = []
    for conversation in rows:
        closes = conversation.last_inbound_at + messenger_inbox.WINDOW
        people.append({
            "ref": conversation.external_id, "display_name": stored._name(conversation),
            "avatar_url": photos.get(conversation.pk), "closes_at": closes.isoformat(),
            "seconds_left": max(0, int((closes - now).total_seconds())),
        })
    return {
        "list_id": list_id, "expires_at": (now + timedelta(seconds=LIST_SECONDS)).isoformat(),
        "count": len(people), "max_text": messenger.MAX_TEXT, "people": people,
        "messenger_image_available": picture_available(),
    }


def _existing(site, request_id):
    return InquiryBroadcast.objects.filter(site=site, request_id=request_id).first()


def _running():
    return ApiError("broadcast_running", "A broadcast is still sending. Wait for it or stop it.", status=409)


def _chosen(people, all_except, only):
    """The (pk, ref) pairs of the kept list the owner left ticked. A ref that is not in the list (another
    store's, a made-up one) refuses the whole request: nothing is sent."""
    if (all_except is None) == (only is None):
        raise _invalid("refs", "Send either all_except or only.")
    refs = set(all_except if only is None else only)
    if refs - {ref for _, ref in people}:
        raise _invalid("refs", "Some people are not in this list. Open the list again.")
    if only is None:
        return [(pk, ref) for pk, ref in people if ref not in refs]
    return [(pk, ref) for pk, ref in people if ref in refs]


def create(site, account, *, list_id, request_id, text, all_except=None, only=None, upload=None, picture=False,
           via="", reviewer_session=False):
    """Confirm the broadcast and queue it. Returns (the broadcast dict, created). The same `request_id` again
    answers with the first broadcast and sends nothing more. `picture`: this is the picture route, `upload` is
    its file and the text may be empty. The file is saved last, outside any transaction, and discarded when the
    broadcast is not made after all."""
    _refuse_reviewer(reviewer_session)
    if not isinstance(request_id, str) or not KEY_RE.match(request_id):
        raise _invalid("request_id", "That key does not look right.")
    earlier = _existing(site, request_id)
    if earlier:
        return broadcast_out(earlier), False
    text = (text or "").strip()
    if "\x00" in text or not (text or picture):  # PostgreSQL cannot keep a NUL character
        raise _invalid("text", "Write the message first.")
    if len(text) > messenger.MAX_TEXT:
        raise _invalid("text", f"The message is at most {messenger.MAX_TEXT} characters.")
    if picture:
        check_pictures_on()
    _check_store(site)
    connection = _ready_connection(site)
    if InquiryBroadcast.objects.filter(site=site, state__in=InquiryBroadcast.ACTIVE).exists():
        raise _running()
    kept = cache.get(_list_key(site, list_id)) if isinstance(list_id, str) and list_id.isalnum() else None
    if not kept:
        raise ApiError("list_expired", "That list is too old. Open the list again.", status=410)
    if kept["connection"] != connection.pk or kept["page_id"] != connection.external_page_id:
        raise ApiError("page_changed", "Your Facebook Page changed. Open the list again.", status=409)
    chosen = _chosen(kept["people"], all_except, only)
    still = set(InquiryConversation.objects.filter(
        site=site, connection=connection, pk__in=[pk for pk, _ in chosen]).values_list("pk", flat=True))
    ids = [pk for pk, _ in chosen if pk in still]
    if not ids:
        raise ApiError("empty_audience", "There is nobody to send to.", status=409)
    image = pictures.save(site, pictures.clean(upload)) if picture else None
    kept_file = False
    try:
        with transaction.atomic():
            broadcast = InquiryBroadcast.objects.create(
                site=site, created_by=account, connection=connection, page_id=connection.external_page_id,
                request_id=request_id, text=text, size=len(ids), image=image,
            )
            InquiryBroadcastRecipient.objects.bulk_create([
                InquiryBroadcastRecipient(
                    broadcast=broadcast, position=i, conversation_id=pk, picture_state="waiting" if image else "")
                for i, pk in enumerate(ids)
            ], batch_size=1000)
            _audit(broadcast, "messenger_broadcast_confirmed", via=via, size=len(ids))
            _nudge(broadcast.pk)
        kept_file = True
    except IntegrityError:  # a double click, or another broadcast took the store's one place a moment ago
        earlier = _existing(site, request_id)
        if earlier:
            return broadcast_out(earlier), False
        raise _running() from None
    finally:
        if image is not None and not kept_file:
            pictures.discard([image.pk])
    return broadcast_out(broadcast), True


def _nudge(broadcast_pk):
    from apps.inquiries.tasks import broadcast_drain

    def fire():
        try:
            broadcast_drain.delay(broadcast_pk)
        except Exception as error:  # noqa: BLE001 - a lost nudge is picked up by the beat tick
            logger.error("Broadcast nudge failed broadcast=%s error=%s", broadcast_pk, type(error).__name__)

    transaction.on_commit(fire)


# -- reads and Stop -------------------------------------------------------------------------------

def active_exists(site):
    """Whether the store has a broadcast waiting or sending: there is at most one."""
    return InquiryBroadcast.objects.filter(site=site, state__in=InquiryBroadcast.ACTIVE).exists()


def broadcast_out(broadcast, busy=None):
    """The broadcast as both dashboards read it. While it is active `waiting` are still to go; once it is over
    they are `not_sent`, and `waiting` counts only a call that was still in flight. `busy` is `active_exists`
    when the caller has already asked (a list)."""
    rows = broadcast.recipients
    left = dict(rows.filter(state__in=("waiting", "sending")).values_list("state").annotate(n=Count("pk")))
    waiting, sending = left.get("waiting", 0), left.get("sending", 0)
    problems = []
    for row in rows.filter(state__in=("skipped", "failed")).select_related("conversation").order_by("position"):
        conversation = row.conversation
        problems.append({
            "ref": conversation.external_id if conversation else None,
            "display_name": stored._name(conversation) if conversation else stored.MESSENGER_CUSTOMER,
            "state": row.state, "reason": row.reason,
        })

    held_back = False
    if (broadcast.state == InquiryBroadcast.SCHEDULED and broadcast.scheduled_at is not None
            and broadcast.scheduled_at <= _now()):
        held_back = active_exists(broadcast.site) if busy is None else busy
    partly = sum(1 for p in problems if p["state"] == "failed" and p["reason"] in PARTLY)
    return {
        **_row_out(broadcast, waiting=waiting, sending=sending, partly=partly, held_back=held_back),
        "problems": problems,
    }


def _row_out(broadcast, *, waiting, sending, partly, held_back=False):
    """Every field of `broadcast_out` but `problems`. `waiting` and `sending` are the recipients in those states."""
    active = broadcast.state in InquiryBroadcast.ACTIVE

    def iso(value):
        return value.isoformat() if value else None

    return {
        "id": broadcast.public_id, "state": broadcast.state, "end_reason": broadcast.end_reason,
        "text": broadcast.text, "size": broadcast.size, "sent": broadcast.sent, "skipped": broadcast.skipped,
        "failed": broadcast.failed, "waiting": waiting + sending if active else sending,
        "not_sent": 0 if active else waiting, "created_at": iso(broadcast.created_at),
        "finished_at": iso(broadcast.finished_at), "stopped_at": iso(broadcast.stopped_at),
        "retry_at": iso(broadcast.retry_at),
        "scheduled_at": iso(broadcast.scheduled_at), "waiting_for_broadcast": held_back,
        "image_id": broadcast.image.public_id if broadcast.image_id else None,
        "partly": partly,
    }


# -- the list of all of them ------------------------------------------------------------------------

def _cursor(row):
    """The time the last row of a page started (which never changes once it is listed) and its id."""
    return base64.urlsafe_b64encode(json.dumps([row.started.isoformat(), row.public_id]).encode()).decode()


def _after(site, cursor):
    """(time, pk) of a cursor of this store, else 422."""
    try:
        if len(cursor) > 200:
            raise ValueError
        at, public_id = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        at = datetime.fromisoformat(at)
        if at.tzinfo is None or not is_public_id(public_id, "ibc"):
            raise ValueError
        at = at.astimezone(dt_timezone.utc)  # OverflowError for a time outside what a database can hold
        pk = InquiryBroadcast.objects.filter(site=site, public_id=public_id).values_list("pk", flat=True).get()
    except (ValueError, TypeError, OverflowError, InquiryBroadcast.DoesNotExist):
        raise ApiError("invalid_cursor", "That page marker is not valid.", status=422) from None
    return at, pk


def _rows_out(rows):
    """`_row_out` for a page of the list, with one query for the counts of all of them."""
    counts = {
        found["broadcast_id"]: found
        for found in InquiryBroadcastRecipient.objects.filter(broadcast__in=[row.pk for row in rows])
        .values("broadcast_id").annotate(
            waiting=Count("pk", filter=Q(state=InquiryBroadcastRecipient.WAITING)),
            sending=Count("pk", filter=Q(state=InquiryBroadcastRecipient.SENDING)),
            partly=Count("pk", filter=Q(state=InquiryBroadcastRecipient.FAILED, reason__in=PARTLY)),
        )
    }
    none = {"waiting": 0, "sending": 0, "partly": 0}
    out = []
    for row in rows:
        found = counts.get(row.pk, none)
        out.append(_row_out(row, waiting=found["waiting"], sending=found["sending"], partly=found["partly"]))
    return out


def list_all(site, *, cursor="", limit=None, reviewer_session=False):
    """Every broadcast of the store but the scheduled and cancelled ones (as the store's bulk texts are listed),
    the last started first: a scheduled one started at its time, any other when it was made. `active` is the one
    waiting or sending, in full, on every page; it is in `items` too."""
    _refuse_reviewer(reviewer_session)
    size = store_bulk._limit_of(limit)
    rows = InquiryBroadcast.objects.select_related("site", "image").filter(site=site)
    # Read before the list: one that ends in between is then still polled by the page, which reads it again.
    running = rows.filter(state__in=InquiryBroadcast.ACTIVE).first()
    listed = rows.exclude(state__in=(InquiryBroadcast.SCHEDULED, InquiryBroadcast.CANCELLED)).annotate(
        started=Coalesce("scheduled_at", "created_at"))
    if cursor:
        at, pk = _after(site, cursor)
        listed = listed.filter(Q(started__lt=at) | Q(started=at, pk__lt=pk))
    items = list(listed.order_by("-started", "-pk")[: size + 1])
    more = len(items) > size
    items = items[:size]
    return {
        "items": _rows_out(items),
        "next_cursor": _cursor(items[-1]) if more else None,
        "active": broadcast_out(running) if running else None,
        "messenger_image_available": picture_available(reviewer_session),
    }


def latest(site, *, reviewer_session=False):
    """The store's active broadcast (only one can be), else the one that ran last, or None. A scheduled,
    cancelled or never-started one is not the latest of anything."""
    _refuse_reviewer(reviewer_session)
    rows = InquiryBroadcast.objects.select_related("site", "image").filter(site=site)
    row = rows.filter(state__in=InquiryBroadcast.ACTIVE).first() or rows.exclude(
        state__in=(InquiryBroadcast.SCHEDULED, InquiryBroadcast.CANCELLED),
    ).exclude(state=InquiryBroadcast.ENDED, size=0, scheduled_at__isnull=False).order_by(
        # Only one runs at a time, so the end orders them. A Stop sets stopped_at, every other end finished_at.
        Coalesce("finished_at", "stopped_at", "scheduled_at", "created_at").desc(), "-pk").first()
    return broadcast_out(row) if row else None


def _find(site, public_id, *, lock=False):
    if not is_public_id(public_id, "ibc"):
        raise _not_found()
    rows = InquiryBroadcast.objects.select_related("site", "created_by", "image").filter(
        site=site, public_id=public_id)
    row = (rows.select_for_update(of=("self",)) if lock else rows).first()
    if row is None:
        raise _not_found()
    return row


def get(site, public_id, *, reviewer_session=False):
    _refuse_reviewer(reviewer_session)
    return broadcast_out(_find(site, public_id))


def stop(site, account, public_id, *, via="", reviewer_session=False):
    """Nothing further goes out. One call already in flight may still arrive."""
    _refuse_reviewer(reviewer_session)
    with transaction.atomic():
        broadcast = _find(site, public_id, lock=True)
        if broadcast.state not in InquiryBroadcast.ACTIVE:
            raise ApiError("not_running", "That broadcast is not sending.", status=409)
        _end(broadcast, InquiryBroadcast.STOPPED, "", _now(), actor=account, via=via)
    return broadcast_out(broadcast)


# -- counts and the end ----------------------------------------------------------------------------

def _audit(broadcast, event, actor=None, via="", **detail):
    """The broadcast id, the store id, counts and a reason code, never the text or a person."""
    if via:
        detail["via"] = via
    account_services.record_event(
        actor or broadcast.created_by, event, broadcast=broadcast.public_id, site=broadcast.site.public_id, **detail)


def _settle(broadcast):
    """Recount from the recipients, the one source of truth. The caller holds the broadcast's row lock."""
    counts = dict(broadcast.recipients.values_list("state").annotate(n=Count("pk")))
    broadcast.sent = counts.get(InquiryBroadcastRecipient.SENT, 0)
    broadcast.skipped = counts.get(InquiryBroadcastRecipient.SKIPPED, 0)
    broadcast.failed = counts.get(InquiryBroadcastRecipient.FAILED, 0)


def _end(broadcast, state, reason, now, actor=None, via=""):
    broadcast.state, broadcast.end_reason, broadcast.retry_at = state, reason, None
    if state == InquiryBroadcast.STOPPED:
        broadcast.stopped_at = now
    else:
        broadcast.finished_at = now
    if broadcast.image_id:  # whoever has the picture and still waits for the text will not get it
        broadcast.recipients.filter(
            state=InquiryBroadcastRecipient.WAITING, picture_state="sent",
        ).update(state=InquiryBroadcastRecipient.FAILED, reason=TEXT_NOT_SENT, done_at=now)
    _settle(broadcast)
    broadcast.save(update_fields=[
        "state", "end_reason", "retry_at", "stopped_at", "finished_at", "sent", "skipped", "failed"])
    event = "messenger_broadcast_stopped" if state == InquiryBroadcast.STOPPED else "messenger_broadcast_ended"
    _audit(broadcast, event, actor=actor, via=via, reason=reason or state, size=broadcast.size, sent=broadcast.sent,
           skipped=broadcast.skipped, failed=broadcast.failed)


def _finish_if_done(broadcast, now):
    if broadcast.state in InquiryBroadcast.ACTIVE and not broadcast.recipients.filter(
            state__in=(InquiryBroadcastRecipient.WAITING, InquiryBroadcastRecipient.SENDING)).exists():
        _end(broadcast, InquiryBroadcast.FINISHED, "", now)
        return True
    return False


def _end_reason(broadcast):
    """Why an active broadcast must end now, or ""."""
    site = broadcast.site
    if not broadcast_on_for(site):
        return "switched_off"
    if _held(site):
        return "site_held"
    if _billing_only(site):
        return "billing_only"
    row = InquiryConnection.objects.filter(pk=broadcast.connection_id, site=site).first()
    if row is None:
        return "page_disconnected"
    if row.status == InquiryConnection.INVALID:
        return "page_invalid"
    if row.status != InquiryConnection.ACTIVE or not row.token_encrypted or not row.external_page_id:
        return "page_disconnected"
    if row.external_page_id != broadcast.page_id:
        return "page_changed"
    if not messenger.configured():
        return "not_configured"
    return "picture_switched_off" if broadcast.image_id and not picture_on() else ""


def _locked(broadcast_pk):
    return InquiryBroadcast.objects.select_for_update(of=("self",)).select_related("site", "created_by", "image").filter(
        pk=broadcast_pk).first()


def _mark(recipient, state, reason, now):
    recipient.state, recipient.reason, recipient.done_at = state, reason, now
    recipient.save(update_fields=["state", "reason", "done_at", "picture_state"])


# -- the send --------------------------------------------------------------------------------------

def _reply_key(broadcast, recipient, picture=False):
    """The send's key in the reply audit table, and the tag Meta's echo brings back (TAG_RE). The colons keep
    it apart from any key a dashboard may send."""
    return f"bc:{broadcast.public_id}:{recipient.position}" + (":p" if picture else "")


def _reply_sent(broadcast, recipient, message, picture=False):
    """The send's audit row, in step with an echo that proved delivery."""
    InquiryReply.objects.filter(
        site=broadcast.site, idempotency_key=_reply_key(broadcast, recipient, picture),
    ).update(state=InquiryReply.SENT, provider_message_ref=message.external_id, error_code="", message=message)


def _unknown(broadcast, recipient, picture):
    """The reason when nobody knows whether a message arrived."""
    if picture:
        return PICTURE_UNKNOWN if broadcast.text else MAY_HAVE_ARRIVED
    return TEXT_UNKNOWN if recipient.picture_state == "sent" else MAY_HAVE_ARRIVED


def _progress(broadcast, at):
    """A message went out. Kept also when the broadcast is over: the retention rule counts from the last one.
    The 30-minute "nothing sent" rule reads it for an active broadcast only."""
    if broadcast.state in InquiryBroadcast.ACTIVE or broadcast.progress_at is None or broadcast.progress_at < at:
        broadcast.progress_at = at


def _picture_arrived(broadcast, recipient, now):
    """The picture is known to have gone. The person now waits for the text, or is done."""
    recipient.picture_state = "sent"
    if not broadcast.text:
        _mark(recipient, InquiryBroadcastRecipient.SENT, "", now)
    elif broadcast.state in InquiryBroadcast.ACTIVE:
        recipient.state, recipient.reason = InquiryBroadcastRecipient.WAITING, ""
        recipient.claimed_at = recipient.done_at = None
        recipient.save(update_fields=["state", "reason", "claimed_at", "done_at", "picture_state"])
    else:
        _mark(recipient, InquiryBroadcastRecipient.FAILED, TEXT_NOT_SENT, now)


def _proven(broadcast, recipient, picture, now):
    """A message of a person not being sent to right now turns out to have gone (a late echo or result). Settles
    only what was open or unknown; returns whether the person changed. A clear refusal stays."""
    state, reason = recipient.state, recipient.reason
    waiting, failed = InquiryBroadcastRecipient.WAITING, InquiryBroadcastRecipient.FAILED
    if picture:
        if state == waiting and recipient.picture_state == "waiting":
            _picture_arrived(broadcast, recipient, now)
        elif state == failed and recipient.picture_state == "failed" and reason in (PICTURE_UNKNOWN, MAY_HAVE_ARRIVED):
            recipient.picture_state = "sent"
            if broadcast.text:  # it stays unsent: the person was given up
                _mark(recipient, failed, TEXT_NOT_SENT, recipient.done_at or now)
            else:
                _mark(recipient, InquiryBroadcastRecipient.SENT, "", recipient.done_at or now)
        else:
            return False
        return True
    if recipient.picture_state not in ("", "sent"):  # a text tag says nothing about the picture
        return False
    if state == waiting or (state == failed and reason in (MAY_HAVE_ARRIVED, TEXT_UNKNOWN)):
        _mark(recipient, InquiryBroadcastRecipient.SENT, "", recipient.done_at or now)
        return True
    return False


def _recover(broadcast_pk, now):
    """A person still `sending` long after the claim belongs to a run that died, or to a picture that got no
    answer: the message may have arrived, so it is never sent again. When its echo is already here, it went."""
    with transaction.atomic():
        broadcast = _locked(broadcast_pk)
        if broadcast is None:
            return
        dead = list(broadcast.recipients.filter(state=InquiryBroadcastRecipient.SENDING, claimed_at__lte=now - STALE))
        if not dead:
            return
        for recipient in dead:
            picture = recipient.picture_state == "sending"
            message = recipient.picture_message if picture else recipient.message
            if message is not None and (message.external_id or not picture):  # only the echo links one here
                _reply_sent(broadcast, recipient, message, picture)
                _progress(broadcast, now)
                if picture:
                    _picture_arrived(broadcast, recipient, now)
                    if recipient.state == InquiryBroadcastRecipient.WAITING:
                        _nudge(broadcast.pk)
                else:
                    _mark(recipient, InquiryBroadcastRecipient.SENT, "", now)
                continue
            reason = _unknown(broadcast, recipient, picture)
            if picture:
                recipient.picture_state = "failed"
            _mark(recipient, InquiryBroadcastRecipient.FAILED, reason, now)
            InquiryReply.objects.filter(
                site=broadcast.site, idempotency_key=_reply_key(broadcast, recipient, picture),
                state=InquiryReply.SENDING,
            ).update(state=InquiryReply.FAILED, error_code=outcomes.PROVIDER_DOWN)
        _settle(broadcast)
        broadcast.save(update_fields=["sent", "skipped", "failed", "progress_at"])
        _finish_if_done(broadcast, now)


def _claim_reply(broadcast, recipient, conversation, picture):
    """The audit row that guards this send a second time, or None when it may already have gone out."""
    key = _reply_key(broadcast, recipient, picture)
    try:
        with transaction.atomic():
            return InquiryReply.objects.create(
                site=broadcast.site, conversation=conversation, author=broadcast.created_by, idempotency_key=key,
                body_length=0 if picture else len(broadcast.text), state=InquiryReply.SENDING,
            )
    except IntegrityError:
        pass
    # A row Meta clearly refused with a slow-down is used again; any other means the call may have been made.
    again = InquiryReply.objects.filter(site=broadcast.site, idempotency_key=key, state=InquiryReply.BLOCKED_RATE)
    if not again.update(state=InquiryReply.SENDING, error_code=""):
        return None
    return InquiryReply.objects.get(site=broadcast.site, idempotency_key=key)


def _next_waiting(broadcast):
    rows = broadcast.recipients.filter(state=InquiryBroadcastRecipient.WAITING).select_related("conversation")
    if broadcast.image_id is None:
        return rows.order_by("position").first()
    # A person with the picture gets the text before anyone else gets the picture.
    text_first = Case(When(picture_state="sent", then=Value(0)), default=Value(1), output_field=IntegerField())
    return rows.order_by(text_first, "position").first()


def _claim(broadcast_pk, have_slot, now):
    """One step under the broadcast's lock: end it, skip the next person, ask for the picture's upload, or mark
    them `sending` and return what the call to Meta needs. The switches, the store, the Page and the window are
    read again here before each message."""
    with transaction.atomic():
        broadcast = _locked(broadcast_pk)
        if broadcast is None or broadcast.state not in InquiryBroadcast.ACTIVE:
            return OVER, None
        reason = _end_reason(broadcast)
        if reason:
            _end(broadcast, InquiryBroadcast.ENDED, reason, now)
            return OVER, None
        if now - (broadcast.progress_at or broadcast.created_at) > STALL:
            _end(broadcast, InquiryBroadcast.ENDED, "stalled", now)
            return OVER, None
        if broadcast.retry_at and broadcast.retry_at > now:
            return WAIT, None
        recipient = _next_waiting(broadcast)
        if recipient is None:
            return (OVER, None) if _finish_if_done(broadcast, now) else (BUSY, None)
        picture = recipient.picture_state == "waiting"
        if picture and broadcast.image_id is None:  # never the text alone
            _end(broadcast, InquiryBroadcast.ENDED, "picture_missing", now)
            return OVER, None
        conversation = recipient.conversation
        skip = ""
        if (conversation is None or not conversation.psid or conversation.site_id != broadcast.site_id
                or conversation.connection_id != broadcast.connection_id):
            skip = CONVERSATION_REMOVED
        elif conversation.page_id != broadcast.page_id:
            skip = PAGE_CHANGED
        elif not messenger_inbox.window_of(conversation, now)["open"]:
            skip = WINDOW_CLOSED
        if skip:
            if recipient.picture_state == "sent":
                _mark(recipient, InquiryBroadcastRecipient.FAILED, TEXT_NOT_SENT, now)
            else:
                _mark(recipient, InquiryBroadcastRecipient.SKIPPED, skip, now)
            _settle(broadcast)
            broadcast.save(update_fields=["sent", "skipped", "failed"])
            return (OVER, None) if _finish_if_done(broadcast, now) else (_SENT_NOTHING, None)
        if not have_slot:
            return _NEED_SLOT, broadcast.connection_id
        connection = InquiryConnection.objects.get(pk=broadcast.connection_id)
        try:
            token = crypto.decrypt(connection.token_encrypted)
        except crypto.TokenKeyError:
            _end(broadcast, InquiryBroadcast.ENDED, "not_configured", now)
            return OVER, None
        if picture and not broadcast.image.meta_attachment_id:
            return _UPLOAD, {
                "image": broadcast.image, "token": token, "page_id": broadcast.page_id,
                "connection": broadcast.connection_id,
            }
        reply = _claim_reply(broadcast, recipient, conversation, picture)
        if reply is None:
            reason = _unknown(broadcast, recipient, picture)
            if picture:
                recipient.picture_state = "failed"
            _mark(recipient, InquiryBroadcastRecipient.FAILED, reason, now)
            _settle(broadcast)
            broadcast.save(update_fields=["sent", "skipped", "failed"])
            return (OVER, None) if _finish_if_done(broadcast, now) else (_SENT_NOTHING, None)
        recipient.state, recipient.claimed_at = InquiryBroadcastRecipient.SENDING, now
        if picture:
            recipient.picture_state = "sending"
        recipient.save(update_fields=["state", "claimed_at", "picture_state"])
        if broadcast.state == InquiryBroadcast.WAITING:
            broadcast.state = InquiryBroadcast.SENDING
            broadcast.save(update_fields=["state"])
        return _SEND, {
            "recipient": recipient.pk, "reply": reply.pk, "conversation": conversation, "token": token,
            "page_id": broadcast.page_id, "connection": broadcast.connection_id, "picture": picture,
            "image": broadcast.image if picture else None, "text": "" if picture else broadcast.text,
            "tag": _reply_key(broadcast, recipient, picture),
        }


def _message(broadcast, recipient, sent, result, code, now):
    """The store's message as the thread shows it. When Meta's echo of it already arrived, that row is it."""
    linked = recipient.picture_message if sent["picture"] else recipient.message
    if linked is not None:
        return linked
    mid = result.value if result.ok else ""
    if mid:
        earlier = InquiryMessage.objects.filter(site=broadcast.site, external_id=mid).first()
        if earlier:
            return earlier
    try:
        with transaction.atomic():
            return InquiryMessage.objects.create(
                site=broadcast.site, conversation=sent["conversation"], direction=InquiryMessage.OUT,
                sender_kind=InquiryMessage.OWNER, body=sent["text"],
                attachment_types="image" if sent["picture"] else "", external_id=mid, created_at=now,
                delivery_state="sent" if result.ok else "failed", error_code=code,
            )
    except IntegrityError:  # the echo arrived between the two statements
        return InquiryMessage.objects.get(site=broadcast.site, external_id=mid)


def _touch(conversation_pk, at):
    """The conversation moves up the list; `unread` and the status stay as they are."""
    InquiryConversation.objects.filter(
        Q(last_message_at__isnull=True) | Q(last_message_at__lt=at), pk=conversation_pk,
    ).update(last_message_at=at)


def echo(connection, page_id, psid, mid, tag, body, attachment_types, at):
    """Meta's echo of a message sent from the Page. When `tag` names a recipient of this store's broadcast to
    this person, the message is that recipient's: it is shown in the thread and never counts as an answer.
    A picture's tag only ever settles the picture, the other only the text.
    Returns "stored" or "duplicate", or None when the echo is not a broadcast's (stored as before).
    Runs whatever the switch says."""
    found = TAG_RE.match(tag) if isinstance(tag, str) else None
    if not found or not broadcast_schema_exists():
        return None
    picture = bool(found[3])
    with transaction.atomic():
        broadcast = InquiryBroadcast.objects.select_for_update(of=("self",)).select_related("site", "created_by").filter(
            public_id=found[1], site=connection.site, page_id=page_id).first()
        if broadcast is None:
            return None
        recipient = broadcast.recipients.filter(
            position=int(found[2]), conversation__connection=connection, conversation__psid=psid,
        ).select_related("conversation", "message", "picture_message").first()
        if recipient is None or (not recipient.picture_state if picture else not broadcast.text):
            return None
        if InquiryMessage.objects.filter(site=connection.site, external_id=mid).exists():
            return "duplicate"
        message = recipient.picture_message if picture else recipient.message
        unanswered = message is not None and not message.external_id  # the call is over, and was not confirmed
        if message is None:  # the result of the send is not saved yet, or its run died
            try:
                with transaction.atomic():
                    message = InquiryMessage.objects.create(
                        site=connection.site, conversation=recipient.conversation, direction=InquiryMessage.OUT,
                        sender_kind=InquiryMessage.OWNER, body="" if picture else body,
                        attachment_types="image" if picture else attachment_types, external_id=mid,
                        created_at=at, delivery_state="sent",
                    )
            except IntegrityError:  # stored this moment without our tag: that row is this message
                message = InquiryMessage.objects.get(site=connection.site, external_id=mid)
            if picture:
                recipient.picture_message = message
                recipient.save(update_fields=["picture_message"])
            else:
                recipient.message = message
                recipient.save(update_fields=["message"])
        elif unanswered:  # the send got no answer: this is the message that was kept as failed
            message.external_id, message.delivery_state, message.error_code = mid, "sent", ""
            message.save(update_fields=["external_id", "delivery_state", "error_code"])
        else:
            return "duplicate"
        # It did go. A `sending` person is left to _record or _recover, which see the message, except a picture
        # whose call is over: its text goes now.
        now = _now()
        settled = False
        if recipient.state == InquiryBroadcastRecipient.SENDING:
            if picture and unanswered and recipient.picture_state == "sending":
                _picture_arrived(broadcast, recipient, now)
                settled = True
        else:
            settled = _proven(broadcast, recipient, picture, now)
        if settled:
            _reply_sent(broadcast, recipient, message, picture)
            _progress(broadcast, now if broadcast.state in InquiryBroadcast.ACTIVE else at)
            _settle(broadcast)
            broadcast.save(update_fields=["sent", "skipped", "failed", "progress_at"])
            _finish_if_done(broadcast, now)
            if recipient.state == InquiryBroadcastRecipient.WAITING:
                _nudge(broadcast.pk)  # the text waits: the window may close
        _touch(recipient.conversation_id, at)
        live.publish(connection.site, recipient.conversation.external_id, live.KIND_MESSAGE, at)
    return "stored"


def _uncertain(code, meta_code):
    """No answer, a 5xx, or an answer with neither a message id nor an error: it may have arrived."""
    return code == outcomes.PROVIDER_DOWN or (code == outcomes.BAD_RESPONSE and meta_code is None)


def _invalidate(sent, code, now):
    """As reply() does, so the owner sees Reconnect."""
    if code in outcomes.CREDENTIAL_FAILURES:
        InquiryConnection.objects.filter(pk=sent["connection"], external_page_id=sent["page_id"]).update(
            status=InquiryConnection.INVALID, last_test_at=now, last_test_outcome=code,
        )


def _slow_down(broadcast, now):
    """Wait before the next call. Returns the seconds."""
    delay = WAITS[min(broadcast.slow_downs, len(WAITS) - 1)]
    broadcast.slow_downs = min(broadcast.slow_downs + 1, 1000)
    broadcast.retry_at = now + timedelta(seconds=delay)
    broadcast.save(update_fields=["slow_downs", "retry_at"])
    return delay


def _record(broadcast_pk, sent, result, meta_code, now):
    """Keep what Meta answered. Returns (the drain result or None to go on, delay, whether a message was stored).
    The broadcast may have been stopped or ended while the call was out: the person is still recorded."""
    with transaction.atomic():
        broadcast = _locked(broadcast_pk)
        if broadcast is None:  # deleted with its store while the call was out
            return OVER, None, False
        recipient = broadcast.recipients.select_related("message", "picture_message").get(pk=sent["recipient"])
        reply = InquiryReply.objects.get(pk=sent["reply"])
        conversation = sent["conversation"]
        picture = sent["picture"]
        active = broadcast.state in InquiryBroadcast.ACTIVE
        linked = recipient.picture_message if picture else recipient.message
        # Its echo is here (only the echo links a message before the result): it went, never again.
        if linked is not None and linked.external_id and not result.ok and (
                result.code == outcomes.RATE_LIMITED or _uncertain(result.code, meta_code)):
            result = Result(outcomes.OK, linked.external_id)
        code = "" if result.ok else result.code
        if not result.ok and _uncertain(code, meta_code):
            code = outcomes.PROVIDER_DOWN  # as a reply stores it: the thread must not read as a certain failure
        ended, delay, stored_message, keep = "", None, False, False

        # A person of a picture broadcast who was settled meanwhile (recovered) is never reopened or recounted.
        settled_already = bool(recipient.picture_state) and not (
            recipient.state == InquiryBroadcastRecipient.SENDING
            and recipient.picture_state == ("sending" if picture else "sent"))

        if settled_already:
            if not result.ok:
                return (None if active else OVER), None, False
            reply.state, reply.provider_message_ref, reply.error_code = InquiryReply.SENT, result.value, ""
            if _proven(broadcast, recipient, picture, now):
                _progress(broadcast, now)
            keep = True
        elif code == outcomes.RATE_LIMITED:  # Meta clearly did not send it: it waits and is tried again
            reply.state, reply.error_code = InquiryReply.BLOCKED_RATE, code
            _requeue(recipient, picture)
            if active:
                delay = _slow_down(broadcast, now)
        elif code in outcomes.CREDENTIAL_FAILURES or meta_code == META_BLOCKED:  # refused: not sent to anyone more
            reply.state, reply.error_code = InquiryReply.FAILED, code
            _requeue(recipient, picture)
            ended = "meta_blocked" if meta_code == META_BLOCKED else "page_invalid"
            _invalidate(sent, code, now)
        elif code == outcomes.WINDOW_CLOSED:
            reply.state, reply.error_code = InquiryReply.BLOCKED_WINDOW, code
            if recipient.picture_state == "sent":
                _mark(recipient, InquiryBroadcastRecipient.FAILED, TEXT_NOT_SENT, now)
            else:
                if picture:
                    recipient.picture_state = "failed"
                _mark(recipient, InquiryBroadcastRecipient.SKIPPED, WINDOW_CLOSED, now)
        elif result.ok:
            reply.state, reply.provider_message_ref, reply.error_code = InquiryReply.SENT, result.value, ""
            _progress(broadcast, now)
            if active:
                broadcast.slow_downs, broadcast.retry_at = 0, None
                broadcast.save(update_fields=["slow_downs", "retry_at"])
            if picture:
                _picture_arrived(broadcast, recipient, now)
            else:
                _mark(recipient, InquiryBroadcastRecipient.SENT, "", now)
            _touch(conversation.pk, now)
            keep = True
        else:
            unknown = _uncertain(code, meta_code)
            reply.state, reply.error_code = InquiryReply.FAILED, code
            if picture and unknown:  # it waits for Meta's echo until STALE, then _recover gives it up
                recipient.claimed_at = now
                recipient.save(update_fields=["claimed_at"])
            else:
                if unknown:
                    reason = _unknown(broadcast, recipient, picture)
                elif recipient.picture_state == "sent":
                    reason = TEXT_NOT_SENT
                else:
                    reason = {outcomes.FORBIDDEN_PAGE: NO_PERMISSION, outcomes.NOT_FOUND: UNREACHABLE}.get(code, REFUSED)
                    # Meta refuses the request that carries the upload's id (100, 2018074): the id is no use.
                    if picture and code == outcomes.BAD_RESPONSE and meta_code == 100:
                        ended = "picture_refused"
                if picture:
                    recipient.picture_state = "failed"
                _mark(recipient, InquiryBroadcastRecipient.FAILED, reason, now)
            keep = True

        if keep:
            message = _message(broadcast, recipient, sent, result, code, now)
            reply.message = message
            if picture:
                recipient.picture_message = message
                recipient.save(update_fields=["picture_message"])
            else:
                recipient.message = message
                recipient.save(update_fields=["message"])
            stored_message = True
        reply.save(update_fields=["state", "error_code", "provider_message_ref", "message"])
        if not active and recipient.state == InquiryBroadcastRecipient.WAITING and recipient.picture_state == "sent":
            _mark(recipient, InquiryBroadcastRecipient.FAILED, TEXT_NOT_SENT, now)
        _settle(broadcast)
        broadcast.save(update_fields=["sent", "skipped", "failed", "progress_at"])
        if not active:
            return OVER, None, stored_message
        # The person of a refused text after an accepted picture keeps `text_not_sent`; it still counts.
        if not ended and code == outcomes.FORBIDDEN_PAGE and _permission_row(broadcast):
            ended = "no_permission"
        if ended:
            _end(broadcast, InquiryBroadcast.ENDED, ended, now)
            return OVER, None, stored_message
        if delay:
            return WAIT, delay, stored_message
        return (OVER if _finish_if_done(broadcast, now) else None), None, stored_message


def _requeue(recipient, picture):
    """Meta did not send it: the person waits again, for the same message."""
    recipient.state, recipient.claimed_at = InquiryBroadcastRecipient.WAITING, None
    if picture:
        recipient.picture_state = "waiting"
    recipient.save(update_fields=["state", "claimed_at", "picture_state"])


def _permission_row(broadcast):
    """Whether Meta's last PERMISSION_ROW answers were all permission refusals."""
    last = list(broadcast.recipients.filter(
        state__in=(InquiryBroadcastRecipient.SENT, InquiryBroadcastRecipient.FAILED))
        .order_by("-done_at", "-position").values_list("reason", "message__error_code")[:PERMISSION_ROW])
    return len(last) == PERMISSION_ROW and all(
        reason == NO_PERMISSION or (reason == TEXT_NOT_SENT and code == outcomes.FORBIDDEN_PAGE)
        for reason, code in last)


def _upload(broadcast_pk, found):
    """Upload the broadcast's picture to Meta, once. It reaches nobody, so a failure is simply tried again after
    the usual waits. Returns None to go on, else (drain result, delay). Only one run per broadcast gets here."""
    try:
        pictures.read(found["image"])
    except Exception as error:  # noqa: BLE001 - whatever the store says, the picture cannot be sent
        logger.warning("Broadcast picture unreadable broadcast=%s error=%s", broadcast_pk, type(error).__name__)
        result, meta_code, missing = None, None, True
    else:
        result = pictures.upload_once(found["image"], found["page_id"], found["token"])
        meta_code, missing = None if result.ok else messenger.last_error_code(), False
    now = _now()
    with transaction.atomic():
        broadcast = _locked(broadcast_pk)
        if broadcast is None or broadcast.state not in InquiryBroadcast.ACTIVE:
            return OVER, None
        if missing:
            reason = "picture_missing"
        elif result.ok:
            if broadcast.slow_downs or broadcast.retry_at:  # the upload's waits are not the people's
                broadcast.slow_downs, broadcast.retry_at = 0, None
                broadcast.save(update_fields=["slow_downs", "retry_at"])
            return None
        elif result.code in outcomes.CREDENTIAL_FAILURES:
            reason = "page_invalid"
            _invalidate(found, result.code, now)
        elif meta_code == META_BLOCKED:
            reason = "meta_blocked"
        else:
            return WAIT, _slow_down(broadcast, now)
        _end(broadcast, InquiryBroadcast.ENDED, reason, now)
        return OVER, None


class _RunLock:
    """One run at a time per broadcast. Each run holds its own token, and refreshes before each call to Meta. A
    lock near its end, or no longer this run's, is neither refreshed nor deleted: it may be another run's."""

    def __init__(self, broadcast_pk):
        self.key, self.token, self.at = f"inq:bc:drain:{broadcast_pk}", secrets.token_hex(8), 0

    def take(self):
        self.at = _lock_clock()
        return cache.add(self.key, self.token, LOCK_SECONDS)

    def _held(self):
        return _lock_clock() - self.at < LOCK_SECONDS - LOCK_MARGIN and cache.get(self.key) == self.token

    def refresh(self):
        if not self._held():
            return False
        self.at = _lock_clock()
        cache.touch(self.key, LOCK_SECONDS)
        return True

    def release(self):
        if self._held():
            cache.delete(self.key)


def _call(found):
    """The one call to Meta of a claimed person."""
    conversation = found["conversation"]
    if found["picture"]:
        return pictures.send_by_id(
            found["page_id"], found["token"], conversation.psid, found["image"], tag=found["tag"],
            messaging_type="UPDATE")
    return messenger.send_text(
        found["page_id"], found["token"], conversation.psid, found["text"],
        messaging_type="UPDATE", private="/{page}/messages(broadcast)", metadata=found["tag"],
    )


def drain(broadcast_pk):
    """Send one broadcast for about RUN_SECONDS. Returns (result, delay): MORE queue the next run; WAIT Meta
    asked to slow down (`delay` seconds when this run was told); OVER nothing left; BUSY another run has it."""
    if not broadcast_schema_exists():
        return OVER, None
    lock = _RunLock(broadcast_pk)
    if not lock.take():
        return BUSY, None
    published = None  # (site, ref) of the latest message stored in this run
    try:
        _recover(broadcast_pk, _now())
        started = _clock()
        while _clock() - started < RUN_SECONDS:
            step, found = _claim(broadcast_pk, False, _now())
            if step == _NEED_SLOT:
                if not lock.refresh():
                    return BUSY, None
                if not limiter.acquire_bulk(found):
                    return MORE, None
                step, found = _claim(broadcast_pk, True, _now())  # everything is checked again after the wait
            if step == _SENT_NOTHING:
                continue
            if step == _UPLOAD:
                outcome = _upload(broadcast_pk, found)
                if outcome:
                    return outcome
                continue
            if step != _SEND:
                return step, None
            result = _call(found)
            meta_code = None if result.ok else messenger.last_error_code()
            outcome, delay, stored_message = _record(broadcast_pk, found, result, meta_code, _now())
            if stored_message:
                published = (found["conversation"].site, found["conversation"].external_id)
            if outcome:
                return outcome, delay
        return MORE, None
    except Exception as error:  # noqa: BLE001 - the id and class only; a claimed person is settled by _recover
        logger.error("Broadcast run failed broadcast=%s error=%s", broadcast_pk, type(error).__name__)
        return WAIT, None
    finally:
        lock.release()
        if published:
            live.publish(published[0], published[1], live.KIND_MESSAGE, _now())


def tick():
    """The beat tick: settle the claims of dead runs (a stopped broadcast's too) and queue every active
    broadcast. Safe at any time; with the switch off a queued run only ends its broadcast."""
    from apps.inquiries.tasks import broadcast_drain

    if not broadcast_schema_exists():
        return
    now = _now()
    stale = InquiryBroadcastRecipient.objects.filter(
        state=InquiryBroadcastRecipient.SENDING, claimed_at__lte=now - STALE,
    ).values_list("broadcast_id", flat=True)
    for pk in sorted(set(stale)):
        try:
            _recover(pk, now)
        except Exception as error:  # noqa: BLE001 - one broadcast never stops the others; only the id and class
            logger.error("Broadcast recovery failed broadcast=%s error=%s", pk, type(error).__name__)
    for pk in list(InquiryBroadcast.objects.filter(state__in=InquiryBroadcast.ACTIVE).values_list("pk", flat=True)):
        broadcast_drain.delay(pk)
