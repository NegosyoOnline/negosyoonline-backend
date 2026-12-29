"""Member side of announcements, events, RSVP and heritage, mounted at /storefront/v1/fraternity/.
Members see published announcements and heritage, and published or cancelled events. A draft or
archived row answers as if it did not exist."""
from typing import Literal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import content_out, gates, heritage, web
from apps.fraternity.models import (
    CANCELLED, PUBLISHED, FraternityAnnouncement, FraternityEvent, FraternityHeritageItem, FraternityRsvp,
)

router = web.router()

SEEN_EVENT_STATES = (PUBLISHED, CANCELLED)


class EventsIn(web.Paged):
    when: Literal["upcoming", "past"] = "upcoming"


class RsvpIn(web.ById):
    answer: Literal["going", "maybe", "not_going"]


def passed(now):
    """An event is past once it has ended; with no end time, once it has started."""
    return Q(ends_at__lt=now) | Q(ends_at__isnull=True, starts_at__lt=now)


@router.post("/announcements/")
def announcements(request, body: web.Paged):
    site = gates.member_gate(body.host, body.token).site
    rows = (FraternityAnnouncement.objects.filter(site=site, state=PUBLISHED)
            .select_related("author").order_by("-published_at", "-pk"))
    return web.page(rows, body.page, content_out.announcement_out)


@router.post("/events/")
def events(request, body: EventsIn):
    gate = gates.member_gate(body.host, body.token)
    rows = FraternityEvent.objects.filter(site=gate.site, state__in=SEEN_EVENT_STATES)
    now = timezone.now()
    if body.when == "past":
        rows = rows.filter(passed(now)).order_by("-starts_at", "-pk")
    else:
        rows = rows.exclude(passed(now)).order_by("starts_at", "pk")
    found = web.page(rows, body.page, lambda event: event)
    found["items"] = content_out.events_out(found["items"], gate.profile)
    return found


def answer_event(site, profile, event_id, value):
    """Record one answer. A person has one row per event, however many requests arrive together."""
    with transaction.atomic():
        # The lock makes answers to one event take turns, and stops a cancel slipping in between.
        event = gates.row(FraternityEvent, site, event_id, lock=True)
        if event.state not in SEEN_EVENT_STATES:
            raise gates.not_found()
        if event.state == CANCELLED:
            raise ApiError("rsvp_closed", "This event was cancelled.", status=409)
        if (event.ends_at or event.starts_at) < timezone.now():
            raise ApiError("rsvp_closed", "This event has already passed.", status=409)
        FraternityRsvp.objects.update_or_create(
            event=event, profile=profile, defaults={"site": site, "answer": value})
    return event


@router.post("/events/rsvp/")
def rsvp(request, body: RsvpIn):
    gate = gates.member_gate(body.host, body.token)
    event = answer_event(gate.site, gate.profile, body.id, body.answer)
    return {"event": content_out.event_out(event, gate.profile)}


@router.post("/heritage/")
def heritage_items(request, body: web.Private):
    site = gates.member_gate(body.host, body.token).site
    rows = FraternityHeritageItem.objects.filter(site=site, state=PUBLISHED).order_by("position", "pk")
    return {"items": [heritage.item_out(item) for item in rows]}


@router.post("/heritage/file/")
def heritage_file(request, body: web.ById):
    site = gates.member_gate(body.host, body.token).site
    item = gates.row(FraternityHeritageItem, site, body.id)
    content = heritage.read(site, item) if item.state == PUBLISHED else None
    if content is None:
        raise gates.not_found()
    return web.file_response(content, item.content_type, filename=heritage.download_name(item))
