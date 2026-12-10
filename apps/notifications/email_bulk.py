"""A store's bulk and scheduled email to its Members (Email Marketing, ClickUp z8uq9mrxem, BE-B).

The flow mirrors the store's bulk text (apps/inquiries/store_bulk.py and store_bulk_schedule.py):

* `create` confirms a batch now (state `waiting`, recipients written) or schedules it (state `scheduled`, no
  recipients until it starts, up to 30 days ahead, Manila time when no zone is given);
* `drain` (a Celery task, nudged on commit and by the beat tick) sends a `waiting` batch through
  `email_transport.send_batch`, at most 100 a call, about 8 calls a second, retrying a 429;
* `start_due` turns a due scheduled batch into a `waiting` one, idempotently, under the batch's row lock.

Audience "all" is the store's Members with a valid email, each address once. Audience "pick" mirrors the bulk
text's picker: `groups` and `contacts` (public ids) of the store's own contact list. A Contact has no email, so each
picked contact is matched to this store's Member with the same mobile and that Member's email is used; a contact
with no such Member, or whose Member has no valid email, is left out under `no_email`. Unverified addresses are included
(NEVER-RESTRICT-SUBSCRIBER-AUDIENCE). Left out, with a count each: addresses that unsubscribed, bounced or
complained (`EmailUnsubscribe`), invalid addresses and repeats. A Contact has no email field.

Every email carries a visible unsubscribe link and the one-click headers. It is sent From the store's own
support address, with the store's Reply-To, so replies land in the store's Inbox (Coach Ed, 2026-12-11); a store
with no sender set up cannot send (409 `email_not_set_up`).

Retention: recipient addresses are masked when the batch ends, the batch (subject, text and recipients) is
deleted 180 days after it was created (apps/notifications/retention.py). Nothing here logs or audits an address,
a name, a subject or a body: audit entries carry the batch id and counts, logs carry ids and error classes.
"""
import logging
import re
import time
from datetime import datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts import services as account_services
from apps.common.errors import ApiError
from apps.common.ids import is_public_id
from apps.common.masking import mask_email
from apps.notifications import email_transport
from apps.notifications.email_transport import store_identity, store_reply_to
from apps.notifications.models import EmailBulkBatch, EmailBulkRecipient, EmailUnsubscribe

logger = logging.getLogger(__name__)

MANILA = ZoneInfo("Asia/Manila")
MIN_AHEAD = timedelta(minutes=10)
MAX_AHEAD = timedelta(days=30)
MAX_SCHEDULED = 20
RUN_LIMIT = 200  # due batches handled in one run
PAGE = (20, 100)  # default and maximum list size
CHUNK = 100  # emails per send_batch call (the transport's maximum)
CALL_GAP = 0.125  # seconds between provider calls: about 8 a second
RETRY_WAITS = (1, 2, 4, 8)  # seconds to wait after each 429 before the next try
LOCK_SECONDS = 900
SUBJECT_MAX, TEXT_MAX = 150, 20000
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
TOKEN_SALT = "email-unsubscribe"
WAITING, SENDING = EmailBulkRecipient.WAITING, "sending"

REASON_TEXTS = {
    "email_not_set_up": "Email is not set up for this store, so nothing was sent.",
    "daily_cap": "The store's daily email limit was reached.",
    "empty_audience": "There was nobody to send to when it started.",
    "batch_running": "Another email was still sending at the scheduled time.",
    "stopped": "Stopped by the owner.",
    "unsubscribe_link": "The unsubscribe link is not set up, so nothing was sent.",
}


def enabled():
    return bool(settings.EMAIL_MARKETING_ENABLED)


def _now():
    return timezone.now()


# -- the store's sender (apps/notifications/email_transport.py; tests mock these two names) ------------

def sender_ready(site):
    """The store has an email sender: a StoreEmailSettings row with a from_address (store_reply_to is that address)."""
    return bool(store_reply_to(site))


def _invalid(field, message):
    return ApiError("invalid", message, status=422, fields={field: [message]})


# -- unsubscribe -------------------------------------------------------------------------------

def token_for(site, email):
    """A signed, non-expiring token for the unsubscribe link: the store and the address."""
    return signing.dumps({"s": site.public_id, "e": email.lower()}, salt=TOKEN_SALT, compress=True)


def read_token(token):
    """(site, address) of a token, or None when it is not ours or the store is gone."""
    from apps.sites.models import Site

    try:
        data = signing.loads(token, salt=TOKEN_SALT)
        public_id, email = data["s"], data["e"]
    except (signing.BadSignature, KeyError, TypeError):
        return None
    site = Site.objects.filter(public_id=public_id).first() if isinstance(public_id, str) else None
    return (site, email) if site is not None and isinstance(email, str) and email else None


def unsubscribe_url(site, email):
    return f"{settings.EMAIL_UNSUBSCRIBE_BASE_URL}/v1/email/unsubscribe/{token_for(site, email)}/"


def suppress(site, email, reason=EmailUnsubscribe.UNSUBSCRIBED):
    """Record that the store will not send bulk email to `email` again. Idempotent; an earlier row keeps its
    reason. Returns True when a row was added."""
    email = (email or "").strip().lower()
    if not email:
        return False
    try:
        with transaction.atomic():
            _, created = EmailUnsubscribe.objects.get_or_create(site=site, email=email, defaults={"reason": reason})
    except IntegrityError:
        return False
    return created


def is_unsubscribed(site, email):
    return EmailUnsubscribe.objects.filter(site=site, email=(email or "").strip().lower()).exists()


# -- audience ----------------------------------------------------------------------------------

def _valid_email(value):
    try:
        validate_email(value)
    except ValidationError:
        return False
    return not any(c in value for c in "\r\n ,;<>")


def _blocked(site):
    return dict(EmailUnsubscribe.objects.filter(site=site).values_list("email", "reason"))


def _audience_all(site):
    """(chosen, left_out) for audience "all": chosen is [(member pk, name, address)] in member order; left_out is
    {reason: count} for the reasons that are not zero. Each address once."""
    from apps.members.models import Member

    blocked = _blocked(site)
    chosen, left, seen = [], {}, set()
    rows = Member.objects.filter(site=site).exclude(email="").order_by("pk").values_list("pk", "full_name", "email")
    for pk, name, address in rows.iterator(chunk_size=2000):
        address = (address or "").strip().lower()
        if not _valid_email(address):
            reason = "invalid"
        elif address in blocked:
            reason = blocked[address]
        elif address in seen:
            reason = "repeat"
        else:
            seen.add(address)
            chosen.append((pk, name, address))
            continue
        left[reason] = left.get(reason, 0) + 1
    return chosen, left


def _invalid_audience(message="Choose All members, or pick groups or contacts."):
    return ApiError("invalid_audience", message, status=400, fields={"audience": [message]})


def _kind(value):
    if value not in (EmailBulkBatch.ALL, EmailBulkBatch.PICK):
        raise _invalid_audience()
    return value


def _ids(value, what):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
        raise _invalid_audience(f"Choose {what} from your list.")
    return list(dict.fromkeys(value))


def _picked(kind, groups, contacts):
    """What a "pick" batch stores: the ids only ({} for "all")."""
    return {"groups": _ids(groups, "groups"), "contacts": _ids(contacts, "contacts")} if kind == EmailBulkBatch.PICK else {}


def _audience_pick(site, account, picked):
    """(chosen, left_out) for audience "pick": the contacts of the picked groups plus the picked contacts (this
    store's own, as `store_bulk._select_pick` reads them), each matched to this store's Member by mobile."""
    from apps.inbox import contacts as inbox_contacts  # not at import: inbox is a later layer
    from apps.inquiries.store_bulk import CHUNK
    from apps.members.models import Member

    groups, contacts = _ids((picked or {}).get("groups"), "groups"), _ids((picked or {}).get("contacts"), "contacts")
    if not groups and not contacts:
        raise _invalid_audience("Pick at least one group or contact.")
    scope = inbox_contacts.site_scope(account, site)
    if scope is None:  # the store-contacts switch is off or the tables are not there
        raise _invalid_audience()
    found_groups = set()
    for i in range(0, len(groups), CHUNK):
        found_groups.update(scope.groups.filter(public_id__in=groups[i:i + CHUNK]).values_list("pk", flat=True))
    if len(found_groups) != len(groups):
        raise _invalid_audience("Choose groups from your list.")
    fields = ("pk", "first_name", "last_name", "mobile")
    people, group_pks = {}, list(found_groups)  # contact pk -> row, so a contact in two groups is read once
    for i in range(0, len(group_pks), CHUNK):
        for row in scope.contacts.filter(groups__in=group_pks[i:i + CHUNK]).values_list(*fields):
            people[row[0]] = row
    found_contacts = 0
    for i in range(0, len(contacts), CHUNK):
        got = list(scope.contacts.filter(public_id__in=contacts[i:i + CHUNK]).values_list(*fields))
        found_contacts += len(got)
        people.update((row[0], row) for row in got)
    if found_contacts != len(contacts):
        raise _invalid_audience("Choose contacts from your list.")
    rows = sorted(people.values())
    # mobile -> (pk, name, address) of this store's Member with an email; the lowest pk wins (written last)
    members = {}
    mobiles = list({row[3] for row in rows})
    for i in range(0, len(mobiles), CHUNK):
        found = Member.objects.filter(site=site, mobile__in=mobiles[i:i + CHUNK]).exclude(email="").order_by("-pk")
        for pk, name, address, mobile in found.values_list("pk", "full_name", "email", "mobile"):
            members[mobile] = (pk, name, (address or "").strip().lower())
    blocked = _blocked(site)
    chosen, left, seen = [], {}, set()
    for _, first, last, mobile in rows:
        member = members.get(mobile)
        if member is None or not _valid_email(member[2]):
            reason = "no_email"
        elif member[2] in blocked:
            reason = blocked[member[2]]
        elif member[2] in seen:
            reason = "repeat"
        else:
            seen.add(member[2])
            chosen.append(member)
            continue
        left[reason] = left.get(reason, 0) + 1
    return chosen, left


def audience(site, kind=EmailBulkBatch.ALL, account=None, picked=None):
    """(chosen, left_out): [(member pk, name, address)] and {reason: count} (reasons that are zero are absent)."""
    if _kind(kind) == EmailBulkBatch.PICK:
        return _audience_pick(site, account, picked)
    return _audience_all(site)


def preview(site, account=None, kind=EmailBulkBatch.ALL, groups=None, contacts=None):
    kind = _kind(kind)
    chosen, left = audience(site, kind, account, _picked(kind, groups, contacts))
    return {"audience": kind, "size": len(chosen), "left_out": left, "sender_ready": sender_ready(site)}


# -- the daily cap -----------------------------------------------------------------------------

def _day_start(now):
    return datetime.combine(now.astimezone(MANILA).date(), dt_time.min, MANILA)


def used_today(site, now=None):
    now = now or _now()
    return EmailBulkRecipient.objects.filter(
        batch__site=site, state=EmailBulkRecipient.SENT, sent_at__gte=_day_start(now)).count()


def left_today(site, now=None):
    return max(0, settings.EMAIL_BULK_DAILY_LIMIT - used_today(site, now))


# -- reads -------------------------------------------------------------------------------------

def names_of(batches):
    """{batch pk: (groups, contacts)}: the picked group names and masked contacts of "pick" batches (the bulk
    text's `picked_names`); ([], []) for "all"."""
    from apps.inquiries.store_bulk_schedule import picked_names

    batches = list(batches)
    return picked_names(batches[0].site, batches) if batches else {}


def batch_out(batch, names=None):
    groups, contacts = names or names_of([batch])[batch.pk]
    waiting = batch.recipients.filter(state__in=(WAITING, SENDING)).count() if batch.state in EmailBulkBatch.ACTIVE else 0
    return {
        "id": batch.public_id,
        "state": batch.state,
        "subject": batch.subject,
        "text": batch.text,
        "audience": batch.audience,
        "groups": groups,
        "contacts": contacts,
        "size": batch.size,
        "sent": batch.sent,
        "failed": batch.failed,
        "not_sent": batch.not_sent,
        "waiting": waiting,
        "left_out": batch.left_out,
        "end_reason": batch.end_reason,
        "end_message": REASON_TEXTS.get(batch.end_reason, ""),
        "scheduled_at": batch.scheduled_at.isoformat() if batch.scheduled_at else None,
        "created_at": batch.created_at.isoformat(),
        "stopped_at": batch.stopped_at.isoformat() if batch.stopped_at else None,
        "finished_at": batch.finished_at.isoformat() if batch.finished_at else None,
    }


def _find(site, public_id, *, lock=False):
    if not isinstance(public_id, str) or not is_public_id(public_id, "ebk"):
        raise ApiError("not_found", "Not found.", status=404)
    rows = EmailBulkBatch.objects.select_related("site").filter(site=site, public_id=public_id)
    batch = (rows.select_for_update(of=("self",)) if lock else rows).first()
    if batch is None:
        raise ApiError("not_found", "Not found.", status=404)
    return batch


def get(site, public_id):
    start_due(site=site)
    return batch_out(_find(site, public_id))


def list_batches(site, *, cursor="", limit=None):
    """The store's batches, newest first. Returns (items, next cursor or None)."""
    start_due(site=site)
    rows = EmailBulkBatch.objects.filter(site=site).order_by("-pk")
    if cursor:
        last = EmailBulkBatch.objects.filter(site=site, public_id=cursor).first() if (
            isinstance(cursor, str) and is_public_id(cursor, "ebk")) else None
        if last is None:
            raise ApiError("invalid_cursor", "That page marker is not valid.", status=422)
        rows = rows.filter(pk__lt=last.pk)
    size = max(1, min(limit if limit is not None else PAGE[0], PAGE[1]))
    items = list(rows[: size + 1])
    more = len(items) > size
    items = items[:size]
    names = names_of(items)
    return [batch_out(b, names[b.pk]) for b in items], (items[-1].public_id if more else None)


def status(site):
    start_due(site=site)
    active = EmailBulkBatch.objects.filter(site=site, state__in=EmailBulkBatch.ACTIVE).first()
    return {
        "available": True,
        "sender_ready": sender_ready(site),
        "daily_limit": settings.EMAIL_BULK_DAILY_LIMIT,
        "used_today": used_today(site),
        "left_today": left_today(site),
        "active": batch_out(active) if active else None,
    }


# -- create / schedule -------------------------------------------------------------------------

def _clean(data):
    subject = data.get("subject")
    text = data.get("text")
    if not isinstance(subject, str) or not subject.strip() or any(c in subject for c in "\r\n"):
        raise _invalid("subject", "Write a one-line subject.")
    if len(subject.strip()) > SUBJECT_MAX:
        raise _invalid("subject", f"The subject can be at most {SUBJECT_MAX} characters.")
    if not isinstance(text, str) or not text.strip():
        raise _invalid("text", "Write the message.")
    if len(text) > TEXT_MAX:
        raise _invalid("text", f"The message can be at most {TEXT_MAX} characters.")
    return subject.strip(), text.strip()


def _key(value):
    if not isinstance(value, str) or not KEY_RE.match(value):
        raise _invalid("idempotency_key", "That key does not look right.")
    return value


def parse_time(value):
    """An ISO datetime; without a timezone it is Asia/Manila time."""
    try:
        when = datetime.fromisoformat(value.strip()) if isinstance(value, str) else None
    except ValueError:
        when = None
    if when is None:
        raise _invalid("scheduled_at", "Choose a date and time.")
    return when if when.tzinfo else when.replace(tzinfo=MANILA)


def _check_time(when, now):
    if when < now + MIN_AHEAD:
        raise ApiError("too_soon", "Choose a time at least 10 minutes from now.", status=422, fields={"scheduled_at": ["Too soon."]})
    if when > now + MAX_AHEAD:
        raise ApiError("too_far", "Choose a time within the next 30 days.", status=422, fields={"scheduled_at": ["Too far ahead."]})


def _require_sender(site):
    if not sender_ready(site):
        raise ApiError("email_not_set_up", "Set up your store's email address before sending.", status=409)
    if not settings.EMAIL_UNSUBSCRIBE_BASE_URL:  # every email needs a working unsubscribe link
        raise ApiError("unsubscribe_link", "The unsubscribe link is not set up yet.", status=409)


def _event(batch, event, actor=None, via="", **counts):
    """The batch id and counts only, never a subject, a text or an address."""
    if via:
        counts["via"] = via
    who = actor or batch.created_by
    account_services.record_event(who, event, batch=batch.public_id, site=batch.site.public_id, **counts)


def _make_recipients(batch, chosen):
    rows = [EmailBulkRecipient(batch=batch, position=i, member_ref=pk, name=(name or "")[:120], email=address)
            for i, (pk, name, address) in enumerate(chosen)]
    EmailBulkRecipient.objects.bulk_create(rows, batch_size=1000)


def _nudge(batch_pk):
    from apps.notifications.tasks import email_bulk_drain

    def fire():
        try:
            email_bulk_drain.delay(batch_pk)
        except Exception as error:  # a lost nudge is picked up by the beat tick
            logger.error("email bulk nudge failed batch=%s error=%s", batch_pk, type(error).__name__)

    transaction.on_commit(fire)


def create(site, account, data, now=None, via=""):
    """Confirm a batch now, or schedule it when `scheduled_at` is given. Returns (batch dict, created).
    `data`: subject, text, audience, idempotency_key, scheduled_at?."""
    now = now or _now()
    key = _key(data.get("idempotency_key"))
    existing = EmailBulkBatch.objects.filter(site=site, request_id=key).first()
    if existing:
        return batch_out(existing), False
    subject, text = _clean(data)
    kind = _kind(data.get("audience", EmailBulkBatch.ALL))
    picked = _picked(kind, data.get("groups"), data.get("contacts"))
    scheduled = data.get("scheduled_at")
    if scheduled is not None:
        return _schedule(site, account, key, subject, text, parse_time(scheduled), now, via, kind, picked)
    _require_sender(site)
    start_due(site=site)
    if EmailBulkBatch.objects.filter(site=site, state__in=EmailBulkBatch.ACTIVE).exists():
        raise ApiError("batch_running", "An email is still sending. Wait for it to finish or stop it first.", status=409)
    chosen, left = audience(site, kind, account, picked)
    if not chosen:
        raise ApiError("empty_audience", "There is nobody to send to.", status=409)
    room = left_today(site, now)
    if len(chosen) > room:
        raise ApiError(
            "daily_cap", f"You can send {room} more emails today. This one is for {len(chosen)}.", status=409,
            fields={"size": [str(len(chosen))]})
    try:
        with transaction.atomic():
            batch = EmailBulkBatch.objects.create(
                site=site, created_by=account, request_id=key, subject=subject, text=text,
                audience=kind, picked=picked, size=len(chosen), left_out=left, state=EmailBulkBatch.WAITING)
            _make_recipients(batch, chosen)
            _event(batch, "email_bulk_confirmed", via=via, audience=kind, size=batch.size, left_out=left)
            _nudge(batch.pk)
    except IntegrityError:
        again = EmailBulkBatch.objects.filter(site=site, request_id=key).first()
        if again:
            return batch_out(again), False
        raise ApiError("batch_running", "An email is still sending. Wait for it to finish or stop it first.", status=409)
    return batch_out(batch), True


def _schedule(site, account, key, subject, text, when, now, via, kind=EmailBulkBatch.ALL, picked=None):
    _check_time(when, now)
    _require_sender(site)
    if EmailBulkBatch.objects.filter(site=site, state=EmailBulkBatch.SCHEDULED).count() >= MAX_SCHEDULED:
        raise ApiError("schedule_limit", "You can have at most 20 scheduled emails. Cancel one first.", status=409)
    chosen, left = audience(site, kind, account, picked)
    if not chosen:
        raise ApiError("empty_audience", "There is nobody to send to.", status=409)
    try:
        with transaction.atomic():
            batch = EmailBulkBatch.objects.create(
                site=site, created_by=account, request_id=key, subject=subject, text=text,
                audience=kind, picked=picked or {}, size=len(chosen), left_out=left,
                state=EmailBulkBatch.SCHEDULED, scheduled_at=when)
            _event(batch, "email_bulk_scheduled", via=via, audience=kind, size=batch.size, left_out=left)
    except IntegrityError:
        again = EmailBulkBatch.objects.filter(site=site, request_id=key).first()
        if again:
            return batch_out(again), False
        raise
    return batch_out(batch), True


def _started():
    return ApiError("already_started", "That email has already started or was cancelled, so it cannot be changed.", status=409)


def _find_scheduled(site, public_id, *, lock=False):
    batch = _find(site, public_id, lock=lock)
    if batch.scheduled_at is None:
        raise ApiError("not_found", "Not found.", status=404)
    return batch


def edit(site, account, public_id, data, now=None, via=""):
    """Change a scheduled batch (any of subject, text, scheduled_at), same checks as create."""
    now = now or _now()
    with transaction.atomic():
        batch = _find_scheduled(site, public_id, lock=True)
        if batch.state != EmailBulkBatch.SCHEDULED:
            raise _started()
        subject, text = _clean({"subject": data.get("subject", batch.subject), "text": data.get("text", batch.text)})
        batch.subject, batch.text = subject, text
        if data.get("scheduled_at") is not None:
            when = parse_time(data["scheduled_at"])
            _check_time(when, now)
            batch.scheduled_at = when
        if any(k in data for k in ("audience", "groups", "contacts")):
            kind = _kind(data.get("audience", batch.audience))
            old = batch.picked or {}
            batch.audience = kind
            batch.picked = _picked(kind, data.get("groups", old.get("groups")), data.get("contacts", old.get("contacts")))
        _require_sender(site)
        chosen, left = audience(site, batch.audience, account, batch.picked)
        if not chosen:
            raise ApiError("empty_audience", "There is nobody to send to.", status=409)
        batch.size, batch.left_out = len(chosen), left
        batch.save(update_fields=["subject", "text", "scheduled_at", "audience", "picked", "size", "left_out"])
        _event(batch, "email_bulk_schedule_edited", actor=account, via=via, audience=batch.audience,
               size=batch.size, left_out=left)
    return batch_out(batch)


def cancel(site, account, public_id, now=None, via=""):
    """Cancel a scheduled batch; on an active batch it is the same as stop (nothing already sent is undone).
    A second cancel answers the same. A batch that is over answers 409 `not_running`."""
    now = now or _now()
    with transaction.atomic():
        batch = _find(site, public_id, lock=True)
        if batch.state in (EmailBulkBatch.CANCELLED, EmailBulkBatch.STOPPED):
            return batch_out(batch)
        if batch.state == EmailBulkBatch.SCHEDULED:
            batch.state, batch.end_reason, batch.stopped_at = EmailBulkBatch.CANCELLED, "cancelled", now
            batch.save(update_fields=["state", "end_reason", "stopped_at"])
            _event(batch, "email_bulk_schedule_cancelled", actor=account, via=via, size=batch.size)
            return batch_out(batch)
        if batch.state not in EmailBulkBatch.ACTIVE:
            raise ApiError("not_running", "That email is not sending.", status=409)
        _end(batch, EmailBulkBatch.STOPPED, "stopped", now, actor=account, via=via)
    return batch_out(batch)


# -- ending a batch ----------------------------------------------------------------------------

def _settle(batch):
    """Recount the batch from its recipients (the one source of truth), under the batch's row lock."""
    counts = dict(batch.recipients.values_list("state").annotate(n=Count("pk")))
    batch.sent = counts.get(EmailBulkRecipient.SENT, 0)
    batch.failed = counts.get(EmailBulkRecipient.FAILED, 0)
    batch.not_sent = counts.get(EmailBulkRecipient.NOT_SENT, 0)


def _mask(batch):
    """Mask the address and drop the name of every recipient that is over (none left to send or sending)."""
    done = batch.recipients.exclude(state__in=(WAITING, SENDING)).exclude(email__contains="***")
    for pk, address in list(done.values_list("pk", "email")):
        EmailBulkRecipient.objects.filter(pk=pk).update(email=mask_email(address), name="")


def _end(batch, state, reason, now, actor=None, via=""):
    """Close an active batch: whatever has not been sent is `not_sent`, addresses are masked, counts settled.
    A recipient a drain run is sending right now is left for that run, which closes the batch when it is done."""
    batch.recipients.filter(state=WAITING).update(state=EmailBulkRecipient.NOT_SENT, reason=reason[:40])
    batch.state, batch.end_reason = state, reason
    if state == EmailBulkBatch.STOPPED:
        batch.stopped_at = now
    else:
        batch.finished_at = now
    _settle(batch)
    batch.save(update_fields=["state", "end_reason", "stopped_at", "finished_at", "sent", "failed", "not_sent"])
    _mask(batch)
    counts = {"reason": reason, "size": batch.size, "sent": batch.sent, "failed": batch.failed, "not_sent": batch.not_sent}
    if state == EmailBulkBatch.STOPPED:
        _event(batch, "email_bulk_stopped", actor=actor, via=via, **counts)
    else:
        _event(batch, "email_bulk_ended", actor=actor, via=via, **counts)


def _end_scheduled(batch, reason, now):
    """A scheduled batch that never started: nothing was queued."""
    batch.state, batch.end_reason, batch.finished_at, batch.not_sent = EmailBulkBatch.ENDED, reason, now, batch.size
    batch.save(update_fields=["state", "end_reason", "finished_at", "not_sent"])
    _event(batch, "email_bulk_ended", reason=reason, size=batch.size, sent=0, failed=0, not_sent=batch.size)


# -- the scheduled runner ----------------------------------------------------------------------

def _start_one(pk, now):
    batch = EmailBulkBatch.objects.select_for_update(of=("self",)).select_related("site", "created_by").filter(
        pk=pk, state=EmailBulkBatch.SCHEDULED, scheduled_at__lte=now).first()
    if batch is None:  # cancelled, edited later or started by another run
        return
    site = batch.site
    if EmailBulkBatch.objects.filter(site=site, state__in=EmailBulkBatch.ACTIVE).exists():
        if now - batch.scheduled_at > timedelta(hours=24):
            _end_scheduled(batch, "batch_running", now)
        return  # tried again on the next run
    if site.operator_hold or site.deleted_at or not sender_ready(site):
        _end_scheduled(batch, "email_not_set_up", now)
        return
    if not settings.EMAIL_UNSUBSCRIBE_BASE_URL:
        _end_scheduled(batch, "unsubscribe_link", now)
        return
    try:
        chosen, left = audience(site, batch.audience, batch.created_by, batch.picked)
    except ApiError:  # a picked group or contact is gone, or the contact list is off
        chosen, left = [], batch.left_out
    if not chosen:
        _end_scheduled(batch, "empty_audience", now)
        return
    if len(chosen) > left_today(site, now):
        _end_scheduled(batch, "daily_cap", now)
        return
    try:
        with transaction.atomic():
            batch.size, batch.left_out, batch.state = len(chosen), left, EmailBulkBatch.WAITING
            batch.save(update_fields=["size", "left_out", "state"])
            _make_recipients(batch, chosen)
            _event(batch, "email_bulk_schedule_started", audience=batch.audience, size=batch.size, left_out=left)
            _nudge(batch.pk)
    except IntegrityError:  # an ordinary batch took the place a moment ago: wait for the next run
        pass


def start_due(site=None, now=None):
    """Start every due scheduled batch (of one store, or of all). Safe to call at any time and from any number of
    callers. Returns how many were handled. Does nothing while EMAIL_MARKETING_ENABLED is off."""
    if not enabled():
        return 0
    now = now or _now()
    rows = EmailBulkBatch.objects.filter(state=EmailBulkBatch.SCHEDULED, scheduled_at__lte=now)
    if site is not None:
        rows = rows.filter(site=site)
    done = 0
    for pk in list(rows.order_by("scheduled_at", "pk").values_list("pk", flat=True)[:RUN_LIMIT]):
        try:
            with transaction.atomic():
                _start_one(pk, now)
            done += 1
        except Exception as error:  # one batch never stops the others; only the id and class are logged
            logger.error("email bulk schedule start failed batch=%s error=%s", pk, type(error).__name__)
    return done


# -- sending -----------------------------------------------------------------------------------

def _footer(url):
    return f"\n\n--\nYou get this because you are a member of this store. To stop getting its emails, unsubscribe here:\n{url}\n"


def _message(batch, recipient, identity, reply_to):
    url = unsubscribe_url(batch.site, recipient.email)
    return email_transport.OutEmail(
        from_addr=identity[0], from_name=identity[1], to=recipient.email, subject=batch.subject,
        text=batch.text + _footer(url), reply_to=reply_to,
        headers={"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        tags={"kind": "bulk", "batch": batch.public_id},
    )


def _send_with_retry(messages):
    """send_batch, retrying a rate-limited call with a growing wait. Returns the results, or None when it was
    still rate-limited after the last try (the caller puts the emails back to wait)."""
    for wait in (*RETRY_WAITS, None):
        time.sleep(CALL_GAP)
        results = email_transport.send_batch(messages)
        if not (results and all(r.error_code == "rate_limited" for r in results)):
            return results
        if wait is None:
            return None
        time.sleep(wait)
    return None


def _claim(pk, now):
    """One chunk of a batch's waiting recipients, marked `sending`, or None when the batch has nothing to send now.
    Ends the batch when it has nothing left, the store cannot send, or the day's cap is used up."""
    with transaction.atomic():
        batch = EmailBulkBatch.objects.select_for_update(of=("self",)).select_related("site", "created_by").filter(
            pk=pk, state__in=EmailBulkBatch.ACTIVE).first()
        if batch is None:
            return None
        waiting = batch.recipients.filter(state=WAITING)
        if not waiting.exists():
            if not batch.recipients.filter(state=SENDING).exists():
                _end(batch, EmailBulkBatch.FINISHED, "", now)
            return None
        site = batch.site
        if site.operator_hold or site.deleted_at or not sender_ready(site):
            _end(batch, EmailBulkBatch.ENDED, "email_not_set_up", now)
            return None
        room = left_today(site, now)
        if room <= 0:
            _end(batch, EmailBulkBatch.ENDED, "daily_cap", now)
            return None
        ids = list(waiting.order_by("position").values_list("pk", flat=True)[: min(CHUNK, room)])
        EmailBulkRecipient.objects.filter(pk__in=ids).update(state=SENDING)
        if batch.state == EmailBulkBatch.WAITING:
            batch.state = EmailBulkBatch.SENDING
            batch.save(update_fields=["state"])
        return batch, ids


def _store_results(batch_pk, recipients, results, now):
    with transaction.atomic():
        batch = EmailBulkBatch.objects.select_for_update(of=("self",)).select_related("site", "created_by").get(pk=batch_pk)
        for recipient, result in zip(recipients, results):
            if result.ok:
                fields = {"state": EmailBulkRecipient.SENT, "provider_id": result.provider_id[:80], "sent_at": now}
            else:
                fields = {"state": EmailBulkRecipient.FAILED, "reason": (result.error_code or "failed")[:40]}
            EmailBulkRecipient.objects.filter(pk=recipient.pk).update(**fields)
        _settle(batch)
        batch.save(update_fields=["sent", "failed", "not_sent"])
        if batch.state in EmailBulkBatch.ACTIVE and not batch.recipients.filter(state__in=(WAITING, SENDING)).exists():
            _end(batch, EmailBulkBatch.FINISHED, "", now)
        elif batch.state not in EmailBulkBatch.ACTIVE:  # stopped while this chunk was out
            _mask(batch)


def _release(recipients):
    """Put claimed recipients back to waiting (rate limited, or the provider is away)."""
    EmailBulkRecipient.objects.filter(pk__in=[r.pk for r in recipients], state=SENDING).update(state=WAITING)


def drain(batch_pk, now=None):
    """Send one batch's waiting emails, a chunk at a time, until it is over, stopped or the provider rate-limits
    us for good (the beat tick picks it up again). One drain per batch at a time. Does nothing while the switch
    is off. Returns the number of emails handed to the provider."""
    if not enabled():
        return 0
    lock = f"email-bulk-drain:{batch_pk}"
    if not cache.add(lock, 1, LOCK_SECONDS):
        return 0
    handed = 0
    try:
        # Anything still `sending` belongs to a run that died: it is not sent again (at most once).
        EmailBulkRecipient.objects.filter(batch_id=batch_pk, state=SENDING).update(state=EmailBulkRecipient.FAILED, reason="interrupted")
        while True:
            now_ = now or _now()
            claimed = _claim(batch_pk, now_)
            if claimed is None:
                return handed
            batch, ids = claimed
            recipients = list(EmailBulkRecipient.objects.filter(pk__in=ids).order_by("position"))
            unsub = set(EmailUnsubscribe.objects.filter(
                site=batch.site, email__in=[r.email for r in recipients]).values_list("email", flat=True))
            skipped = [r for r in recipients if r.email in unsub]
            to_send = [r for r in recipients if r.email not in unsub]
            if skipped:
                EmailBulkRecipient.objects.filter(pk__in=[r.pk for r in skipped]).update(
                    state=EmailBulkRecipient.NOT_SENT, reason="unsubscribed")
            if to_send:
                identity, reply_to = store_identity(batch.site), store_reply_to(batch.site)
                results = _send_with_retry([_message(batch, r, identity, reply_to) for r in to_send])
                if results is None:
                    _release(to_send)
                    return handed
                handed += len(to_send)
            else:
                results = []
            _store_results(batch.pk, to_send, results, now_)
    except Exception as error:  # the id and class only; the recipients stay `sending` and are failed next run
        logger.error("email bulk drain failed batch=%s error=%s", batch_pk, type(error).__name__)
        return handed
    finally:
        cache.delete(lock)


def drain_active(now=None):
    """The beat tick: start due batches, then drain every active batch (picks up a lost nudge)."""
    if not enabled():
        return 0
    start_due(now=now)
    done = 0
    for pk in list(EmailBulkBatch.objects.filter(state__in=EmailBulkBatch.ACTIVE).order_by("pk").values_list("pk", flat=True)):
        drain(pk, now=now)
        done += 1
    return done
