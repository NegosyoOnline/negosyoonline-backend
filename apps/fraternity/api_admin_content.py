"""Admin side of announcements, events, RSVP records and heritage, mounted at
/storefront/v1/fraternity/admin/. Every change and export is audited in its own transaction."""
from typing import Literal

from django.db import transaction
from django.utils import timezone
from ninja import Field
from pydantic import AwareDatetime

from apps.fraternity import audit, content_out, gates, web
from apps.fraternity.models import (
    DRAFT, PUBLISHED, FraternityAnnouncement, FraternityEvent, FraternityRsvp,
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
        event = gates.row(FraternityEvent, gate.site, body.id)
        rows = [_rsvp_out(row) for row in _rsvps(gate.site, event)]
        audit.note(gate.site, gate.profile, "event_rsvps_exported", event.public_id, rows=len(rows))
    return web.csv_response(
        f"attendance-{event.public_id}.csv", ["name", "batch", "answer", "answered_at"],
        [[row["name"], row["batch"], row["answer"], row["at"]] for row in rows])
