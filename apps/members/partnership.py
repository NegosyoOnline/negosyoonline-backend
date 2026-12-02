"""The member's Partner HQ view of their referrals (ClickUp z8uq9mnumq, option B). Written for NegosyoOnline.

Prospects are the visits whose first referrer is this member and that have no paid order; My Team is the
members whose `referred_by` is this member. Everything is filtered by the member's own site. A row shows a
first name and last initial, a stage, the video percent, the last activity and a mobile masked to its last
four digits: never an email, an address, an order number, an amount, or the visit's own ref. Rows carry an
opaque id made from the row and the server key, never a database number. At most 200 rows each, newest first.
"""
import hashlib

from django.conf import settings
from django.db.models import Q

from apps.members import referral, types
from apps.members.models import Member

MAX_ROWS = 200
SOURCE = "Referral link"


def _opaque(kind, site_id, pk):
    return hashlib.sha256(f"{kind}:{site_id}:{pk}:{settings.SECRET_KEY}".encode()).hexdigest()[:16]


def short_name(full_name, blank):
    """First name and last initial ("Ana Cruz" -> "Ana C."); `blank` when no name is stored."""
    parts = (full_name or "").split()
    if not parts:
        return blank
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0].upper()}."


def mask_mobile(mobile):
    digits = "".join(c for c in (mobile or "") if c.isdigit())
    return f"•••• {digits[-4:]}" if len(digits) >= 4 else ""


def _stage(visit):
    from apps.pack.prospects import visit_stage

    if visit.order_id is not None:
        return "checked_out"  # an order was placed and is not paid
    stage = visit_stage({
        "checkout_started_at": visit.checkout_started_at, "done_watching_at": visit.done_watching_at,
        "started_watching_at": visit.started_watching_at, "video_percent": visit.video_percent})
    return "added_to_cart" if stage == "checked_out" else stage


def prospects(member):
    from apps.pack.models import PackVisit

    rows = (PackVisit.objects.filter(site=member.site_id, referrer=member)
            .filter(Q(order__isnull=True) | Q(order__paid_at__isnull=True, order__verified_at__isnull=True))
            .select_related("order", "order__member").order_by("-last_activity_at", "-pk")[:MAX_ROWS])
    out = []
    for v in rows:
        order = v.order
        name = v.contact_name or (order.buyer_name if order is not None else "")
        mobile = v.contact_mobile or (order.member.mobile if order is not None and order.member_id else "") \
            or (order.buyer_mobile if order is not None else "")
        out.append({
            "id": _opaque("visit", member.site_id, v.pk), "name": short_name(name, "Visitor"), "source": SOURCE,
            "video_percent": v.video_percent, "stage": _stage(v),
            "last_activity": v.last_activity_at.isoformat(), "mobile_masked": mask_mobile(mobile),
        })
    return out


def team(member):
    rows = Member.objects.filter(site=member.site_id, referred_by=member).order_by("-created_at", "-pk")[:MAX_ROWS]
    return [{
        "id": _opaque("member", member.site_id, m.pk), "name": short_name(m.full_name, "Member"),
        "type": "distributor" if types.is_distributor(m) else "member", "joined": m.created_at.isoformat(),
    } for m in rows]


def overview(member):
    return {"referral_username": referral.ensure_username(member), "prospects": prospects(member), "team": team(member)}
