"""Scheduled Messenger broadcast (ClickUp z8uq9n1h19), after `store_bulk_schedule.py`.

A scheduled row holds the text, the picture if any, and the time, and no recipients. A picture file is saved
before any row is locked and discarded when the change it was for is not made; a replaced or removed one is
deleted after the commit that let go of it. `start_due` (the 60-second beat) turns a due one
into an ordinary `waiting` broadcast whose people are those with an open window then, so the send, the pace, Stop,
the results and the echo are those of apps/inquiries/broadcast.py. It may instead end it with a reason code. It
runs under the row's lock, as edit and cancel do.

Nothing here logs or audits a text, a name or a customer id: audit entries carry the broadcast id, the store id,
counts and a reason code."""
import base64
import json
import logging
from datetime import datetime, timedelta, timezone

from django.db import IntegrityError, transaction
from django.db.models import Case, Exists, OuterRef, Q, When

from apps.common.errors import ApiError
from apps.common.ids import is_public_id
from apps.inquiries import broadcast, messenger, pictures, store_bulk, store_bulk_schedule
from apps.inquiries.models import InquiryBroadcast, InquiryBroadcastRecipient, InquiryConnection
from apps.inquiries.switch import broadcast_schema_exists

logger = logging.getLogger(__name__)

MIN_AHEAD = timedelta(minutes=10)
MAX_AHEAD = timedelta(days=30)
LATE = timedelta(hours=1)  # a due one not started within this is not started any more
MAX_SCHEDULED = 20  # per store
MAX_TEXT = messenger.MAX_TEXT
RUN_LIMIT = 200  # due rows handled in one run
# The list has two groups: still to happen or happening (soonest first), then past (newest first).
UNFINISHED = (InquiryBroadcast.SCHEDULED, InquiryBroadcast.WAITING, InquiryBroadcast.SENDING)


def _text(value, *, picture=False):
    """The text, stripped. Empty only with a picture."""
    text = (value or "").strip()
    if "\x00" in text or not (text or picture):  # PostgreSQL cannot keep a NUL character
        raise broadcast._invalid("text", "Write the message first.")
    if len(text) > MAX_TEXT:
        raise broadcast._invalid("text", f"The message is at most {MAX_TEXT} characters.")
    return text


def _time(value, now):
    when = store_bulk_schedule.parse_time(value)
    for wrong, code, message, field in (
        (when < now + MIN_AHEAD, "too_soon", "Choose a time at least 10 minutes from now.", "Too soon."),
        (when > now + MAX_AHEAD, "too_far", "Choose a time within the next 30 days.", "Too far ahead."),
    ):
        if wrong:
            raise ApiError(code, message, status=422, fields={"scheduled_at": [field]})
    return when


def _full():
    return ApiError("schedule_limit", "You can have at most 20 scheduled messages. Cancel one first.", status=409)


def _scheduled_count(site):
    return InquiryBroadcast.objects.filter(site=site, state=InquiryBroadcast.SCHEDULED).count()


def create(site, account, *, request_id, scheduled_at, text, upload=None, picture=False, via="",
           reviewer_session=False):
    """Schedule a broadcast. Returns (the broadcast dict, created). The same `request_id` answers the first one.
    `picture`: this is the picture route, `upload` is its file and the text may be empty."""
    broadcast._refuse_reviewer(reviewer_session)
    if not isinstance(request_id, str) or not broadcast.KEY_RE.match(request_id):
        raise broadcast._invalid("request_id", "That key does not look right.")
    earlier = broadcast._existing(site, request_id)
    if earlier:
        return broadcast.broadcast_out(earlier), False
    text = _text(text, picture=picture)
    when = _time(scheduled_at, broadcast._now())
    if picture:
        broadcast.check_pictures_on()
    broadcast._check_store(site)
    connection = broadcast._ready_connection(site)
    image = None
    if picture:
        if _scheduled_count(site) >= MAX_SCHEDULED:  # asked again under the lock
            raise _full()
        image = pictures.save(site, pictures.clean(upload))
    kept = False
    try:
        with transaction.atomic():
            # One create at a time per store, so two cannot both take the 20th place. NO KEY: rows that only
            # point at the connection (an incoming message) are not held up.
            InquiryConnection.objects.select_for_update(no_key=True).get(pk=connection.pk)
            earlier = broadcast._existing(site, request_id)
            if earlier:
                return broadcast.broadcast_out(earlier), False
            if _scheduled_count(site) >= MAX_SCHEDULED:
                raise _full()
            row = InquiryBroadcast.objects.create(
                site=site, created_by=account, connection=connection, page_id=connection.external_page_id,
                request_id=request_id, text=text, state=InquiryBroadcast.SCHEDULED, scheduled_at=when, image=image,
            )
            broadcast._audit(row, "messenger_broadcast_scheduled", via=via)
        kept = True
    except IntegrityError:  # a send-now broadcast took this key a moment ago
        earlier = broadcast._existing(site, request_id)
        if earlier:
            return broadcast.broadcast_out(earlier), False
        raise
    finally:
        if image is not None and not kept:
            pictures.discard([image.pk])
    return broadcast.broadcast_out(row), True


def _find_scheduled(site, public_id, *, lock=True):
    """The store's row that has a scheduled time."""
    row = broadcast._find(site, public_id, lock=lock)
    if row.scheduled_at is None:
        raise broadcast._not_found()
    return row


def _started():
    return ApiError(
        "already_started", "That message has already started or was cancelled, so it cannot be changed.", status=409)


def _locked_scheduled(site, public_id):
    row = _find_scheduled(site, public_id)
    if row.state != InquiryBroadcast.SCHEDULED:
        raise _started()
    return row


def _neither():
    return broadcast._invalid("text", "Write a message or add a picture.")


def edit(site, account, public_id, data, *, via="", reviewer_session=False):
    """Change the text, the time, or both, or remove the picture (`data`), until it starts."""
    broadcast._refuse_reviewer(reviewer_session)
    with transaction.atomic():
        row = _locked_scheduled(site, public_id)
        old = row.image_id
        if data.get("remove_picture"):
            row.image = None
        if "text" in data or row.image_id != old:
            text = (data.get("text", row.text) or "").strip()
            if not text and row.image_id is None:
                raise _neither()
            row.text = _text(text, picture=True)
        if "scheduled_at" in data:
            row.scheduled_at = _time(data["scheduled_at"], broadcast._now())
        row.save(update_fields=["text", "scheduled_at", "image"])
        if old and row.image_id != old:
            pictures.discard_after_commit([old])
        broadcast._audit(row, "messenger_broadcast_schedule_edited", actor=account, via=via)
    return broadcast.broadcast_out(row)


def set_picture(site, account, public_id, upload, data, *, via="", reviewer_session=False):
    """Add or replace the picture of one not started yet, with a new text or time if `data` has them."""
    broadcast._refuse_reviewer(reviewer_session)
    row = _find_scheduled(site, public_id, lock=False)  # another store's is a 404 whatever the switch says
    broadcast.check_pictures_on()
    if row.state != InquiryBroadcast.SCHEDULED:
        raise _started()
    changes = {}
    if "text" in data:
        changes["text"] = _text(data["text"], picture=True)
    if "scheduled_at" in data:
        changes["scheduled_at"] = _time(data["scheduled_at"], broadcast._now())
    image = pictures.save(site, pictures.clean(upload))  # before the row is locked
    kept = False
    try:
        with transaction.atomic():
            row = _locked_scheduled(site, public_id)
            old, row.image = row.image_id, image
            for name, value in changes.items():
                setattr(row, name, value)
            row.save(update_fields=["image", *changes])
            if old:
                pictures.discard_after_commit([old])
            broadcast._audit(row, "messenger_broadcast_schedule_edited", actor=account, via=via)
        kept = True
    finally:
        if not kept:  # it started meanwhile, or anything else
            pictures.discard([image.pk])
    return broadcast.broadcast_out(row)


def cancel(site, account, public_id, *, via="", reviewer_session=False):
    """Cancel before it starts. A second cancel answers the same. The picture goes; the row stays."""
    broadcast._refuse_reviewer(reviewer_session)
    with transaction.atomic():
        row = _find_scheduled(site, public_id)
        if row.state != InquiryBroadcast.CANCELLED:
            if row.state != InquiryBroadcast.SCHEDULED:
                raise _started()
            old, row.image = row.image_id, None
            row.state, row.end_reason, row.stopped_at = InquiryBroadcast.CANCELLED, "cancelled", broadcast._now()
            row.save(update_fields=["state", "end_reason", "stopped_at", "image"])
            if old:
                pictures.discard_after_commit([old])
            broadcast._audit(row, "messenger_broadcast_schedule_cancelled", actor=account, via=via)
    return broadcast.broadcast_out(row)


# -- the list ---------------------------------------------------------------------------------------

def _cursor(row):
    """Where the list was: the group and the time as the row was read, so a row that starts or ends before the
    next page does not move that place."""
    group = 0 if row.state in UNFINISHED else 1
    raw = json.dumps([group, row.scheduled_at.isoformat(), row.public_id]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _after(site, cursor):
    """(group, time, pk) of a cursor of this store, else 422."""
    try:
        if len(cursor) > 200:
            raise ValueError
        group, at, public_id = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        at = datetime.fromisoformat(at)
        if group not in (0, 1) or at.tzinfo is None or not is_public_id(public_id, "ibc"):
            raise ValueError
        at = at.astimezone(timezone.utc)  # OverflowError for a time outside what a database can hold
        pk = InquiryBroadcast.objects.filter(site=site, public_id=public_id).values_list("pk", flat=True).get()
    except (ValueError, TypeError, OverflowError, InquiryBroadcast.DoesNotExist):
        raise ApiError("invalid_cursor", "That page marker is not valid.", status=422) from None
    return group, at, pk


def list_scheduled(site, *, cursor="", limit=None, reviewer_session=False):
    """Every broadcast of the store that has a scheduled time: the unfinished ones, soonest first, then the past
    ones, newest first."""
    broadcast._refuse_reviewer(reviewer_session)
    size = store_bulk._limit_of(limit)
    group, at, pk = _after(site, cursor) if cursor else (0, None, None)
    rows = InquiryBroadcast.objects.select_related("site", "image").filter(site=site, scheduled_at__isnull=False)
    items = []
    if group == 0:
        first = rows.filter(state__in=UNFINISHED)
        if cursor:
            first = first.filter(Q(scheduled_at__gt=at) | Q(scheduled_at=at, pk__gt=pk))
        items = list(first.order_by("scheduled_at", "pk")[: size + 1])
    if len(items) <= size:
        past = rows.exclude(state__in=UNFINISHED).exclude(pk__in=[r.pk for r in items])
        if group == 1:
            past = past.filter(Q(scheduled_at__lt=at) | Q(scheduled_at=at, pk__lt=pk))
        items += list(past.order_by("-scheduled_at", "-pk")[: size + 1 - len(items)])
    more = len(items) > size
    items = items[:size]
    busy = broadcast.active_exists(site)
    return {
        "items": [broadcast.broadcast_out(row, busy=busy) for row in items],
        "next_cursor": _cursor(items[-1]) if more else None,
        "max_text": MAX_TEXT, "messenger_image_available": broadcast.picture_available(reviewer_session),
    }


# -- the start --------------------------------------------------------------------------------------

def _start_one(pk, now):
    # Read again under the lock: cancelled, moved later or started by another run is left alone.
    row = InquiryBroadcast.objects.select_for_update(of=("self",)).select_related("site", "created_by").filter(
        pk=pk, state=InquiryBroadcast.SCHEDULED, scheduled_at__lte=now).first()
    if row is None:
        return
    reason = broadcast._end_reason(row)  # the switch, the store, the Page
    if not reason:
        late = now - row.scheduled_at > LATE
        if broadcast.active_exists(row.site):
            if not late:
                return  # tried again on the next run
            reason = "broadcast_running"
        elif late:
            reason = "missed"
    if not reason:
        connection = InquiryConnection.objects.get(pk=row.connection_id)
        ids = list(broadcast._open_conversations(row.site, connection, now)
                   .order_by("last_inbound_at", "pk").values_list("pk", flat=True))
        reason = "" if ids else "empty_audience"
    if reason:
        broadcast._end(row, InquiryBroadcast.ENDED, reason, now)
        return
    try:
        with transaction.atomic():
            # progress_at: the 30-minute "nothing sent" clock starts now, not when the row was made.
            row.state, row.size, row.progress_at = InquiryBroadcast.WAITING, len(ids), now
            row.save(update_fields=["state", "size", "progress_at"])
            InquiryBroadcastRecipient.objects.bulk_create([
                InquiryBroadcastRecipient(
                    broadcast=row, position=i, conversation_id=conversation,
                    picture_state="waiting" if row.image_id else "")
                for i, conversation in enumerate(ids)
            ], batch_size=1000)
            broadcast._audit(row, "messenger_broadcast_schedule_started", size=len(ids))
            broadcast._nudge(row.pk)
    except IntegrityError:  # a send-now broadcast took the store's one place a moment ago: wait for the next run
        pass


def start_due():
    """Start (or end) every due scheduled broadcast. Safe from any number of callers."""
    if not broadcast_schema_exists():
        return
    now = broadcast._now()
    rows = InquiryBroadcast.objects.filter(state=InquiryBroadcast.SCHEDULED, scheduled_at__lte=now)
    # A row waiting behind its own store's broadcast goes last, so it cannot fill the run and hold up other
    # stores. It is still looked at when there is room, and past LATE it is not waiting any more.
    active = InquiryBroadcast.objects.filter(site=OuterRef("site_id"), state__in=InquiryBroadcast.ACTIVE)
    waits = Case(When(Exists(active) & Q(scheduled_at__gte=now - LATE), then=1), default=0)
    for pk in list(rows.order_by(waits, "scheduled_at", "pk").values_list("pk", flat=True)[:RUN_LIMIT]):
        try:
            with transaction.atomic():
                _start_one(pk, now)
        except Exception as error:  # noqa: BLE001 - one row never stops the others; only the id and class
            logger.error("Scheduled broadcast start failed broadcast=%s error=%s", pk, type(error).__name__)
