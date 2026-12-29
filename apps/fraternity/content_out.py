"""The member-facing shapes of an announcement and an event (API-CONTRACT.md). The dashboard and the
content routes both use these, so the two never disagree."""
from django.db.models import Count, Q

from apps.fraternity.models import GOING, MAYBE, NOT_GOING, FraternityRsvp


def passed(now):
    """An event is past once it has ended; with no end time, once it has started."""
    return Q(ends_at__lt=now) | Q(ends_at__isnull=True, starts_at__lt=now)


def announcement_out(row):
    return {
        "id": row.public_id,
        "title": row.title,
        "body": row.body,
        "state": row.state,
        "published_at": row.published_at.isoformat() if row.published_at else None,
        "author_name": row.author.full_name if row.author_id else "",
    }


def events_out(events, profile):
    """The shapes of many events with two queries in all, in the order given."""
    events = list(events)
    counts, mine = {}, {}
    rows = FraternityRsvp.objects.filter(event__in=events).order_by()
    for event_id, answer, n in rows.values_list("event_id", "answer").annotate(n=Count("pk")):
        counts.setdefault(event_id, {})[answer] = n
    for event_id, answer in rows.filter(profile=profile).values_list("event_id", "answer"):
        mine[event_id] = answer
    return [_event(event, mine.get(event.pk), counts.get(event.pk, {})) for event in events]


def event_out(event, profile):
    return events_out([event], profile)[0]


def _event(event, my_answer, counts):
    return {
        "id": event.public_id,
        "title": event.title,
        "description": event.description,
        "starts_at": event.starts_at.isoformat(),
        "ends_at": event.ends_at.isoformat() if event.ends_at else None,
        "location": event.location,
        "state": event.state,
        "my_answer": my_answer,
        "counts": {answer: counts.get(answer, 0) for answer in (GOING, MAYBE, NOT_GOING)},
    }
