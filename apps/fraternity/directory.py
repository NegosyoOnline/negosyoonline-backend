"""What fellow members see: the dashboard, the directory and a member's photo. Only active members of
the caller's own site, and only as `profiles.card_out` shows them."""
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.fraternity import content_out, fields, gates, profiles, web
from apps.fraternity.models import (
    ACTIVE, LAST_BATCH, PUBLISHED, FraternityAnnouncement, FraternityEvent, FraternityProfile,
)
from apps.members import account_settings


def listed(site):
    return FraternityProfile.objects.filter(
        site=site, status=ACTIVE, member__deactivated_at__isnull=True).select_related("member")


def search_name(rows, query):
    """Every typed word is in the first or the last name."""
    for word in fields.one_line(query)[:120].split():
        rows = rows.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word))
    return rows


def members(gate, *, q="", batch=None, city="", profession="", page=1):
    rows = search_name(listed(gate.site), q)
    if batch is not None:
        rows = rows.filter(batch=fields.batch(batch))
    city, profession = fields.one_line(city)[:80], fields.one_line(profession)[:120]
    if city:
        rows = rows.filter(city__icontains=city)
    if profession:
        rows = rows.filter(Q(profession__icontains=profession) | Q(business__icontains=profession))
    return web.page(rows, page, profiles.card_out)


def photo(gate, public_id):
    """The bytes of a listed member's photo, or 404."""
    profile = listed(gate.site).filter(public_id=public_id[:40]).first()
    found = account_settings.read_avatar(gate.site, profile.member) if profile else None
    if found is None:
        raise gates.not_found()
    return web.file_response(*found)


def dashboard(gate):
    site = gate.site
    news = FraternityAnnouncement.objects.filter(site=site, state=PUBLISHED).select_related("author")[:3]
    event = (FraternityEvent.objects.filter(site=site, state=PUBLISHED)
             .annotate(until=Coalesce("ends_at", "starts_at")).filter(until__gte=timezone.now())
             .order_by("starts_at", "pk").first())
    newest = listed(site).exclude(pk=gate.profile.pk).order_by("-approved_at", "-pk")[:3]
    return {
        "me": profiles.me_out(gate.profile),
        "batches": LAST_BATCH,
        "announcements": [content_out.announcement_out(row) for row in news],
        "next_event": content_out.event_out(event, gate.profile) if event else None,
        "members": [profiles.card_out(row) for row in newest],
    }
