"""The Subscriber's read-only list of pre-loaded distributors (ClickUp z8uq9mn1t8), under /v1/sites/{site_id}/members/:

    GET .../members/distributors/?state=all|claimed|unclaimed&q=&page=
        -> {counts: {invited, claimed, unclaimed}, distributors: [row], page, has_more}

`counts` always cover the whole site, whatever the filter or search. A row is {username, name,
mobile_masked, membership_type, claimed_at, member_id} (membership_type is "member" or "distributor": the claimed Member's, "distributor" while unclaimed; member_id is the claimed Member's public id, null while
unclaimed). Rows are in username order (case-insensitive), 20 a page. `q` matches the username or the
name, case-insensitively. Same gates as the other owner members routes (member_site): the site is
found first (404 for a missing, foreign or non-Santé site), then the Billing-only rule (403); 404
while MEMBERS_ENABLED is off. No export, no edit, never a full mobile. Cache-Control: no-store.
"""
from django.db.models import Count, Q
from django.db.models.functions import Lower
from django.http import JsonResponse
from ninja import Router

from apps.common.masking import mask_mobile

from .api_owner import member_site
from .models import DistributorInvite

PAGE_SIZE = 20
STATES = ("all", "claimed", "unclaimed")

router = Router(tags=["member-distributors"], auth=member_site)


def _counts(site):
    total = DistributorInvite.objects.filter(site=site).aggregate(
        invited=Count("pk"), claimed=Count("pk", filter=Q(claimed_at__isnull=False)))
    return {"invited": total["invited"], "claimed": total["claimed"],
            "unclaimed": total["invited"] - total["claimed"]}


def _row(invite):
    member = invite.claimed_member
    return {
        "username": invite.username,
        "name": invite.full_name or (member.full_name if member else ""),
        "mobile_masked": mask_mobile(invite.mobile),
        "membership_type": member.membership_type if member else "distributor",  # an unclaimed invite is a distributor
        "claimed_at": invite.claimed_at.isoformat() if invite.claimed_at else None,
        "member_id": member.public_id if member else None,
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
    return {"counts": _counts(site), "distributors": [_row(i) for i in window[:PAGE_SIZE]],
            "page": page, "has_more": len(window) > PAGE_SIZE}


@router.get("/sites/{site_id}/members/distributors/")
def distributors_list(request, site_id: str, state: str = "all", q: str = "", page: int = 1):
    state = state if state in STATES else "all"
    response = JsonResponse(distributors_page(request.member_site, state, q, page))
    response["Cache-Control"] = "no-store"
    return response
