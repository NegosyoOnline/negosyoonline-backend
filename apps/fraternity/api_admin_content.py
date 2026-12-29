"""Admin side of announcements, events, RSVP records and heritage, mounted at
/storefront/v1/fraternity/admin/. Every change and export is audited in its own transaction."""
from typing import Literal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from ninja import Field, File, Form
from ninja.files import UploadedFile
from pydantic import AwareDatetime

from apps.common import private_files
from apps.fraternity import audit, content_out, gates, heritage, web
from apps.fraternity.locks import lock_admin
from apps.fraternity.models import (
    DRAFT, PUBLISHED, TEXT, FraternityAnnouncement, FraternityEvent, FraternityHeritageItem, FraternityRsvp,
)

router = web.router()

AnnouncementState = Literal["draft", "published", "archived"]
EventState = Literal["draft", "published", "cancelled", "archived"]


class AnnouncementsIn(web.Paged):
    state: AnnouncementState | None = None


class AnnouncementIn(web.ById):
    title: str = Field(max_length=140)
    body: str = Field(max_length=5000)


class AnnouncementStateIn(web.ById):
    state: AnnouncementState


class EventsIn(web.Paged):
    state: EventState | None = None


class EventIn(web.ById):
    title: str = Field(max_length=140)
    description: str = Field("", max_length=5000)
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None = None
    location: str = Field("", max_length=200)


class EventStateIn(web.ById):
    state: EventState


class RsvpsIn(web.Paged):
    id: str = ""
    answer: Literal["going", "maybe", "not_going"] | None = None


class HeritageIn(web.ById):
    """The fields of the multipart form; every one arrives as text. No id = a new item."""

    kind: Literal["", "text", "photo", "document"] = ""
    title: str = Field("", max_length=140)
    body: str = Field("", max_length=10000)


class HeritageStateIn(web.ById):
    state: Literal["draft", "published", "archived"]


class HeritageMoveIn(web.ById):
    direction: Literal["up", "down"]


def _required(field, value):
    value = value.strip()
    if not value:
        raise web.invalid(field, "This is required.")
    return value


def _announcement(row):
    return {"announcement": content_out.announcement_out(row)}


@router.post("/announcements/")
def announcements(request, body: AnnouncementsIn):
    site = gates.admin_gate(body.host, body.token).site
    rows = FraternityAnnouncement.objects.filter(site=site)
    if body.state:
        rows = rows.filter(state=body.state)
    # Newest written first. Not published_at: drafts have none, and databases order blanks differently.
    rows = rows.select_related("author").order_by("-created_at", "-pk")
    return web.page(rows, body.page, content_out.announcement_out)


@router.post("/announcements/save/")
def announcement_save(request, body: AnnouncementIn):
    gate = gates.admin_gate(body.host, body.token)
    title, text = _required("title", body.title), _required("body", body.body)
    with transaction.atomic():
        lock_admin(gate)
        if body.id:
            row = gates.row(FraternityAnnouncement, gate.site, body.id, lock=True)
            row.title, row.body = title, text
            row.save(update_fields=["title", "body", "updated_at"])
            action = "announcement_updated"
        else:
            row = FraternityAnnouncement.objects.create(
                site=gate.site, title=title, body=text, state=DRAFT, author=gate.profile)
            action = "announcement_created"
        audit.note(gate.site, gate.profile, action, row.public_id)
    return _announcement(row)


@router.post("/announcements/state/")
def announcement_state(request, body: AnnouncementStateIn):
    gate = gates.admin_gate(body.host, body.token)
    with transaction.atomic():
        lock_admin(gate)
        row = gates.row(FraternityAnnouncement, gate.site, body.id, lock=True)
        if row.state != body.state:
            row.state = body.state
            if body.state == DRAFT:
                row.published_at = None
            elif body.state == PUBLISHED and row.published_at is None:
                row.published_at = timezone.now()
            row.save(update_fields=["state", "published_at", "updated_at"])
            audit.note(gate.site, gate.profile, "announcement_state", row.public_id, state=row.state)
    return _announcement(row)


@router.post("/events/")
def events(request, body: EventsIn):
    gate = gates.admin_gate(body.host, body.token)
    rows = FraternityEvent.objects.filter(site=gate.site)
    if body.state:
        rows = rows.filter(state=body.state)
    found = web.page(rows.order_by("-starts_at", "-pk"), body.page, lambda event: event)
    found["items"] = content_out.events_out(found["items"], gate.profile)
    return found


@router.post("/events/save/")
def event_save(request, body: EventIn):
    gate = gates.admin_gate(body.host, body.token)
    values = {
        "title": _required("title", body.title), "description": body.description.strip(),
        "starts_at": body.starts_at, "ends_at": body.ends_at, "location": body.location.strip(),
    }
    if body.ends_at and body.ends_at < body.starts_at:
        raise web.invalid("ends_at", "The end cannot be before the start.")
    with transaction.atomic():
        lock_admin(gate)
        if body.id:
            row = gates.row(FraternityEvent, gate.site, body.id, lock=True)
            for name, value in values.items():
                setattr(row, name, value)
            row.save(update_fields=[*values, "updated_at"])
            action = "event_updated"
        else:
            row = FraternityEvent.objects.create(site=gate.site, state=DRAFT, **values)
            action = "event_created"
        audit.note(gate.site, gate.profile, action, row.public_id)
    return {"event": content_out.event_out(row, gate.profile)}


@router.post("/events/state/")
def event_state(request, body: EventStateIn):
    gate = gates.admin_gate(body.host, body.token)
    with transaction.atomic():
        lock_admin(gate)
        row = gates.row(FraternityEvent, gate.site, body.id, lock=True)
        if row.state != body.state:
            row.state = body.state
            row.save(update_fields=["state", "updated_at"])
            audit.note(gate.site, gate.profile, "event_state", row.public_id, state=row.state)
    return {"event": content_out.event_out(row, gate.profile)}


def _rsvps(site, event):
    return (FraternityRsvp.objects.filter(site=site, event=event).select_related("profile")
            .order_by("profile__last_name", "profile__first_name", "profile__pk"))


def _rsvp_out(row):
    return {"member_id": row.profile.public_id, "name": row.profile.full_name, "batch": row.profile.batch,
            "answer": row.answer, "at": row.updated_at.isoformat()}


@router.post("/events/rsvps/")
def event_rsvps(request, body: RsvpsIn):
    site = gates.admin_gate(body.host, body.token).site
    rows = _rsvps(site, gates.row(FraternityEvent, site, body.id))
    if body.answer:
        rows = rows.filter(answer=body.answer)
    return web.page(rows, body.page, _rsvp_out)


@router.post("/events/export/")
def event_export(request, body: web.ById):
    gate = gates.admin_gate(body.host, body.token)
    with transaction.atomic():
        lock_admin(gate)
        event = gates.row(FraternityEvent, gate.site, body.id)
        rows = [_rsvp_out(row) for row in _rsvps(gate.site, event)]
        audit.note(gate.site, gate.profile, "event_rsvps_exported", event.public_id, rows=len(rows))
    return web.csv_response(
        f"attendance-{event.public_id}.csv", ["name", "batch", "answer", "answered_at"],
        [[row["name"], row["batch"], row["answer"], row["at"]] for row in rows])


def _heritage(item):
    return {"item": heritage.item_out(item)}


@router.post("/heritage/")
def heritage_items(request, body: web.Private):
    site = gates.admin_gate(body.host, body.token).site
    rows = FraternityHeritageItem.objects.filter(site=site).order_by("position", "pk")
    return {"items": [heritage.item_out(item) for item in rows]}


@router.post("/heritage/save/")
def heritage_save(request, body: Form[HeritageIn], file: File[UploadedFile] = None):
    gate = gates.admin_gate(body.host, body.token)
    # A form drops unknown names silently, unlike a JSON body, so they are refused here.
    for name in [*request.POST, *request.FILES]:
        if name not in (*HeritageIn.model_fields, "file"):
            raise web.invalid(name, "Unknown field.")
    title = _required("title", body.title)
    existing = gates.row(FraternityHeritageItem, gate.site, body.id) if body.id else None
    if existing is None:
        kind = _required("kind", body.kind)
        if file is None and kind != TEXT:
            raise web.invalid("file", "Choose a file.")
    else:
        kind = existing.kind
        if body.kind and body.kind != kind:
            raise web.invalid("kind", "The kind of an item cannot change.")
    new_key, stored = "", {}
    if file is not None:
        content, content_type = heritage.prepare(kind, file)
        new_key = heritage.store(gate.site, content, content_type)
        stored = {"file_key": new_key, "content_type": content_type, "size": len(content)}
    try:
        with transaction.atomic():
            lock_admin(gate)
            values = {"title": title, "body": body.body.strip(), **stored}
            if existing is None:
                last = FraternityHeritageItem.objects.filter(site=gate.site).aggregate(last=Max("position"))["last"]
                item = FraternityHeritageItem.objects.create(
                    site=gate.site, kind=kind, position=(last or 0) + 1, state=DRAFT, **values)
                action = "heritage_created"
            else:
                item = gates.row(FraternityHeritageItem, gate.site, body.id, lock=True)
                old_key = item.file_key
                for name, value in values.items():
                    setattr(item, name, value)
                item.save(update_fields=[*values, "updated_at"])
                if new_key and old_key:
                    transaction.on_commit(lambda: private_files.discard(old_key))
                action = "heritage_updated"
            audit.note(gate.site, gate.profile, action, item.public_id, file_replaced=bool(new_key))
    except BaseException:
        private_files.discard(new_key)
        raise
    return _heritage(item)


@router.post("/heritage/state/")
def heritage_state(request, body: HeritageStateIn):
    gate = gates.admin_gate(body.host, body.token)
    with transaction.atomic():
        lock_admin(gate)
        item = gates.row(FraternityHeritageItem, gate.site, body.id, lock=True)
        if item.state != body.state:
            item.state = body.state
            item.save(update_fields=["state", "updated_at"])
            audit.note(gate.site, gate.profile, "heritage_state", item.public_id, state=item.state)
    return _heritage(item)


@router.post("/heritage/move/")
def heritage_move(request, body: HeritageMoveIn):
    gate = gates.admin_gate(body.host, body.token)
    with transaction.atomic():
        lock_admin(gate)
        item = gates.row(FraternityHeritageItem, gate.site, body.id)
        rows = list(FraternityHeritageItem.objects.filter(site=gate.site)
                    .select_for_update().order_by("position", "pk"))
        at = next(n for n, row in enumerate(rows) if row.pk == item.pk)
        to = at - 1 if body.direction == "up" else at + 1
        if 0 <= to < len(rows):
            rows[at], rows[to] = rows[to], rows[at]
            # Numbered again from 1, so that two items with one position cannot stay stuck.
            for number, row in enumerate(rows, 1):
                if row.position != number:
                    row.position = number
                    row.save(update_fields=["position", "updated_at"])
            audit.note(gate.site, gate.profile, "heritage_moved", item.public_id, direction=body.direction)
        item = next(row for row in rows if row.pk == item.pk)
    return _heritage(item)
