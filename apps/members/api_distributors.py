"""The Subscriber's read-only list of pre-loaded distributors (ClickUp z8uq9mn1t8), under /v1/sites/{site_id}/members/:

    GET .../members/distributors/?state=all|claimed|unclaimed&q=&page=
        -> {counts: {invited, claimed, unclaimed}, ranks: [{code, label}], distributors: [row], page, has_more}
    PATCH .../members/distributors/{invite_id}/rank/  body {rank: code|null}  -> the updated row (OWN-1b, z8uq9mn6nz)

`counts` always cover the whole site, whatever the filter or search. A row is {invite_id, username, name,
mobile_masked, membership_type, claimed_at, member_id, rank, rank_label} (membership_type is "member" or "distributor": the claimed Member's, "distributor" while unclaimed; member_id is the claimed Member's public id, null while
unclaimed). Rows are in username order (case-insensitive), 20 a page. `q` matches the username or the
name, case-insensitively. Same gates as the other owner members routes (member_site): the site is
found first (404 for a missing, foreign or non-Santé site), then the Billing-only rule (403); 404
while MEMBERS_ENABLED is off. `rank` is the invite's display rank (a code of `ranks`, ladder order) or null, `rank_label` its label or null; rank has no commission or payout meaning. The PATCH is the only edit: BE-3's set_distributor_rank (site-scoped, audited; 404 for another site's or an unknown invite, 400 for an unknown code). No export, never a full mobile. Cache-Control: no-store.
"""
from django.db.models import Count, Q
from django.db.models.functions import Lower
from django.http import JsonResponse
from ninja import Router, Schema

from apps.common.masking import mask_mobile

from .api_owner import member_site
from . import services
from .models import DistributorInvite

PAGE_SIZE = 20
STATES = ("all", "claimed", "unclaimed")

router = Router(tags=["member-distributors"], auth=member_site)


def _counts(site):
    total = DistributorInvite.objects.filter(site=site).aggregate(
        invited=Count("pk"), claimed=Count("pk", filter=Q(claimed_at__isnull=False)))
    return {"invited": total["invited"], "claimed": total["claimed"],
            "unclaimed": total["invited"] - total["claimed"]}


class RankIn(Schema):
    rank: str | None = None


def _row(invite):
    member = invite.claimed_member
    return {
        "invite_id": invite.public_id,
        "username": invite.username,
        "name": invite.full_name or (member.full_name if member else ""),
        "mobile_masked": mask_mobile(invite.mobile),
        "membership_type": member.membership_type if member else "distributor",  # an unclaimed invite is a distributor
        "claimed_at": invite.claimed_at.isoformat() if invite.claimed_at else None,
        "member_id": member.public_id if member else None,
        "rank": invite.rank or None,
        "rank_label": dict(services.RANKS).get(invite.rank) if invite.rank else None,
    }


def distributors_page(site, state="all", q="", page=1):
    found = DistributorInvite.objects.filter(site=site).select_related("claimed_member")
    if state == "claimed":
        found = found.filter(claimed_at__isnull=False)
    elif state == "unclaimed":
        found = found.filter(claimed_at__isnull=True)
    q = (q or "").strip()
    if q:
        found = found.filter(Q(username__icontains=q) | Q(full_name__icontains=q))
    page = max(page, 1)
    window = list(found.order_by(Lower("username"), "pk")[(page - 1) * PAGE_SIZE:page * PAGE_SIZE + 1])
    return {"counts": _counts(site), "ranks": [{"code": c, "label": l} for c, l in services.RANKS],
            "distributors": [_row(i) for i in window[:PAGE_SIZE]],
            "page": page, "has_more": len(window) > PAGE_SIZE}


@router.get("/sites/{site_id}/members/distributors/")
def distributors_list(request, site_id: str, state: str = "all", q: str = "", page: int = 1):
    state = state if state in STATES else "all"
    response = JsonResponse(distributors_page(request.member_site, state, q, page))
    response["Cache-Control"] = "no-store"
    return response


@router.patch("/sites/{site_id}/members/distributors/{invite_id}/rank/")
def distributor_rank(request, site_id: str, invite_id: str, payload: RankIn):
    # actor None: the audit's operator column holds staff users, and the site owner is an Account, so the row
    # is written as the system's; it still names the site, the invite and the old and new codes.
    invite = services.set_distributor_rank(request.member_site, invite_id, payload.rank, None)
    invite = DistributorInvite.objects.select_related("claimed_member").get(pk=invite.pk)
    response = JsonResponse(_row(invite))
    response["Cache-Control"] = "no-store"
    return response
