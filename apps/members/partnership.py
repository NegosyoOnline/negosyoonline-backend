"""The member's Partner HQ view of their referrals (ClickUp z8uq9mnumq, option B). Written for NegosyoOnline.

Prospects are the visits whose first referrer is this member (for the linked store owner also the direct
arrivals since the link) and that have no paid order (never the
referrer's own visits, matched by mobile); My Team is the members whose `referred_by` is this member and
who have a paid order. Everything is filtered by the member's own site. A row shows a
first name and last initial, a stage, the video percent, the last activity and the full mobile as stored
(Coach Ed, PARTNER-REF-MOBILE-FULL): never an email, an address, an order number, an amount, or the visit's own ref. Rows carry an
opaque id made from the row and the server key, never a database number. At most 200 rows each, newest first.
"""
import hashlib

from django.conf import settings
from django.db.models import Min, Q
from django.db.models.functions import Coalesce

from apps.members import owner_link, referral, types
from apps.members.models import Member
from apps.pack.constants import SALE_PACKAGES

MAX_ROWS = 200
PAGE, UPGRADE_SALE = "pack_page", "upgrade_sale"  # the funnel a prospect came through (a key, not a label)


def _opaque(kind, site_id, pk):
    return hashlib.sha256(f"{kind}:{site_id}:{pk}:{settings.SECRET_KEY}".encode()).hexdigest()[:16]


def short_name(full_name, blank):
    """First name and last initial ("Ana Cruz" -> "Ana C."); `blank` when no name is stored."""
    parts = (full_name or "").split()
    if not parts:
        return blank
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0].upper()}."


def _stage(visit):
    from apps.pack.prospects import visit_stage

    if visit.order_id is not None:
        return "checked_out"  # an order was placed and is not paid
    stage = visit_stage({
        "checkout_started_at": visit.checkout_started_at, "done_watching_at": visit.done_watching_at,
        "started_watching_at": visit.started_watching_at, "video_percent": visit.video_percent})
    return "added_to_cart" if stage == "checked_out" else stage


def _tail(mobile):
    """The last ten digits of a mobile as typed (+639171234567, 0917 123 4567 and 9171234567 agree)."""
    return "".join(c for c in (mobile or "") if c.isdigit())[-10:]


def _is_own(visit, own):
    order = visit.order
    mobiles = (visit.contact_mobile, order.buyer_mobile if order is not None else "",
               order.member.mobile if order is not None and order.member_id else "")
    return any(_tail(m) == own for m in mobiles if m)


def _source(visit, order):
    """The order's own funnel; else upgrade_sale for package A or B; else the visit's own funnel."""
    if order is not None and order.funnel:
        return order.funnel
    if order is not None and order.package in SALE_PACKAGES:
        return UPGRADE_SALE
    return visit.funnel if visit.funnel in (PAGE, UPGRADE_SALE) else PAGE


def prospects(member):
    from apps.pack.models import PackVisit

    mine = Q(referrer=member)
    site = member.site
    if owner_link.is_owner(site, member) and site.owner_member_linked_at is not None:
        # The linked store owner also gets the direct arrivals since the link (plan section 11): no referrer on
        # the visit, and no other member's referral on its order. A later ?ref= visit leaves this list by itself.
        mine |= (Q(referrer__isnull=True, landed_at__gte=site.owner_member_linked_at)
                 & (Q(order__isnull=True) | Q(order__referred_by__isnull=True) | Q(order__referred_by=member)))
    rows = (PackVisit.objects.filter(site=member.site_id).filter(mine)
            .filter(Q(order__isnull=True) | Q(order__paid_at__isnull=True, order__verified_at__isnull=True))
            .select_related("order", "order__member").order_by("-last_activity_at", "-pk"))
    own, out = _tail(member.mobile), []
    for v in rows.iterator():
        if own and _is_own(v, own):  # the referrer's own visits are never their prospects
            continue
        order = v.order
        name = v.contact_name or (order.buyer_name if order is not None else "")
        mobile = v.contact_mobile or (order.member.mobile if order is not None and order.member_id else "") \
            or (order.buyer_mobile if order is not None else "")
        out.append({
            "id": _opaque("visit", member.site_id, v.pk), "name": short_name(name, "Visitor"), "source": _source(v, order),
            "video_percent": v.video_percent, "stage": _stage(v),
            "last_activity": v.last_activity_at.isoformat(), "mobile": mobile,
        })
        if len(out) == MAX_ROWS:
            break
    return out


def team_members(member):
    """The members this member referred who have paid (a paid_at or a verified_at on a Pack order: the same
    meaning of paid as the prospects list, so nobody is in both), annotated with `joined_at` (the first
    payment), newest first, unsliced. Partner HQ's My Team and the distributor's My Team table share it."""
    paid = Q(pack_orders__paid_at__isnull=False) | Q(pack_orders__verified_at__isnull=False)
    return (Member.objects.filter(site=member.site_id, referred_by=member)
            .annotate(joined_at=Min(Coalesce("pack_orders__paid_at", "pack_orders__verified_at"), filter=paid))
            .filter(joined_at__isnull=False).order_by("-joined_at", "-pk"))


def team(member):
    """Members this member referred who have paid (see `team_members`). Joined is the first payment."""
    rows = team_members(member)[:MAX_ROWS]
    return [{
        "id": _opaque("member", member.site_id, m.pk), "name": short_name(m.full_name, "Member"),
        "type": "distributor" if types.is_distributor(m) else "member", "joined": m.joined_at.isoformat(),
    } for m in rows]


def overview(member):
    return {"referral_username": referral.ensure_username(member), "prospects": prospects(member), "team": team(member)}
