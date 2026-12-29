"""The member-facing shapes of an announcement and an event (API-CONTRACT.md). The dashboard and the
content routes both use these, so the two never disagree."""
from django.db.models import Count

from apps.fraternity.models import GOING, MAYBE, NOT_GOING


def announcement_out(row):
    return {
        "id": row.public_id,
        "title": row.title,
        "body": row.body,
        "state": row.state,
        "published_at": row.published_at.isoformat() if row.published_at else None,
        "author_name": row.author.full_name if row.author_id else "",
    }


def event_out(event, profile):
    counts = dict(event.rsvps.order_by().values_list("answer").annotate(n=Count("pk")))
    mine = event.rsvps.filter(profile=profile).values_list("answer", flat=True).first()
    return {
        "id": event.public_id,
        "title": event.title,
        "description": event.description,
        "starts_at": event.starts_at.isoformat(),
        "ends_at": event.ends_at.isoformat() if event.ends_at else None,
        "location": event.location,
        "state": event.state,
        "my_answer": mine,
        "counts": {answer: counts.get(answer, 0) for answer in (GOING, MAYBE, NOT_GOING)},
    }
