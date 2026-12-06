"""The Subscriber's read-only list of pre-loaded distributors (ClickUp z8uq9mn1t8), under /v1/sites/{site_id}/members/:

    GET .../members/distributors/?state=all|claimed|unclaimed&q=&page=&type=distributor|affiliate (default distributor: every row
        that is not an affiliate; counts are the shown tab's, `tabs` the invited totals of both; `already_member` on an affiliate row whose
        claimant was already a member or distributor and kept their type)
        -> {counts: {invited, claimed, unclaimed}, ranks: [{code, label}], distributors: [row], page, has_more}

POST .../members/distributors/  body {username, mobile, first_name, last_name, type, rank, sponsor_username, diamond_username}
        -> 201 the row (400 invalid_request with field errors; OWN-1 fix round)
    POST .../members/distributors/import/  body {text: the CSV file's text}  -> {counts: {new, updated, unchanged, refused},
        refused: [{line, reason}]}, one atomic call (no preview step); layouts in apps/members/distributor_import.py
    A row also has type (membership_type), sponsor_username, sponsor_name, diamond_username, diamond_name (the name of the
    list row with that username on this site, else null; tracking only).

`counts` always cover the whole site, whatever the filter or search. A row is {invite_id, username, name,
mobile_masked, membership_type, claimed_at, member_id, rank, rank_label} (membership_type is "member" or "distributor": the claimed Member's, "distributor" while unclaimed; member_id is the claimed Member's public id, null while
unclaimed). Rows are in username order (case-insensitive), 20 a page. `q` matches the username or the
name, case-insensitively. Same gates as the other owner members routes (member_site): the site is
found first (404 for a missing, foreign or non-Santé site), then the Billing-only rule (403); 404
while MEMBERS_ENABLED is off. `rank` is the invite's display rank (a code of `ranks`, ladder order) or null, `rank_label` its label or null; rank has no commission or payout meaning. The owner changes it with
    POST .../members/distributors/{invite_id}/rank/ body {rank: a code of `ranks`, or "" (or null) to clear}
        -> the updated row (200); 404 not_found for a missing or another site's invite, 400 invalid_request {fields: {rank}}
        for an unknown code; claimed and unclaimed rows alike (services.set_distributor_rank: audited, refreshes a claimed member's auto-groups). No export, never a full mobile. Cache-Control: no-store.
    PATCH .../members/distributors/{invite_id}/ body {first_name, last_name, mobile, username, rank, sponsor_username,
        diamond_username}  (LEGACY-DIST-EDIT z8uq9mqbt2, LEGACY-DIST-TABLE-REWORK; services.edit_distributor)
        -> the updated row (200, mobile_masked only). An omitted key keeps its value; a blank mobile keeps the mobile; rank ""
        clears. Validation and messages as Add/import; field error keys are the request keys; username unique per site
        (case-insensitive, the row's own allowed), mobile unique per site (the row's own allowed). Unclaimed row: all fields;
        a username change cascades to every site invite whose sponsor/diamond username equals the old one (any case).
        Claimed row: name, rank, sponsor, diamond; a username change also moves the member's referral_username (same code as
        members/{member_id}/username/, cascade included); a different mobile answers 400 fields.mobile "This member
        changes their mobile number in their own Account." 404 not_found (missing or another site's invite). A save with no
        change answers 200 and writes no audit entry. Audit members_distributor_edited holds the invite id, the changed
        model field names, via and, for a cascade, invites_updated/invite_ids: never a username, mobile or name.
        Cache-Control: no-store.
    The owner storefront routes (api_owner_contacts.py) answer the same rows with a full `mobile` added (the claimed
    Member's number, else the invite's); the dash/HQ rows never carry it.
"""
from django.db.models import Count, Q
from django.db.models.functions import Lower
from django.http import JsonResponse
from ninja import Router, Schema

from apps.common.masking import mask_mobile

from .api_owner import member_site
from . import legacy_access, services
from .models import DistributorInvite
from .types import AFFILIATE

PAGE_SIZE = 20
STATES = ("all", "claimed", "unclaimed")

router = Router(tags=["member-distributors"], auth=member_site)


KINDS = ("distributor", "affiliate")  # the list's tabs; `distributor` is every row that is not an affiliate


def _of_kind(found, kind):
    return found.filter(membership_type=AFFILIATE) if kind == "affiliate" else found.exclude(membership_type=AFFILIATE)


def _counts(site, kind="distributor"):
    """One grouped query for both tabs (cheap at 50k rows): `counts` are those of the shown tab, `tabs` the invited
    totals of both."""
    groups = DistributorInvite.objects.filter(site=site).values("membership_type").annotate(
        invited=Count("pk"), claimed=Count("pk", filter=Q(claimed_at__isnull=False)))
    totals = {k: {"invited": 0, "claimed": 0} for k in KINDS}
    for g in groups:
        k = "affiliate" if g["membership_type"] == AFFILIATE else "distributor"
        totals[k]["invited"] += g["invited"]
        totals[k]["claimed"] += g["claimed"]
    shown = totals[kind]
    return {"invited": shown["invited"], "claimed": shown["claimed"], "unclaimed": shown["invited"] - shown["claimed"]}, \
        {k: v["invited"] for k, v in totals.items()}


class AddIn(Schema):
    username: str = ""
    mobile: str = ""
    first_name: str = ""
    last_name: str = ""
    type: str = ""
    rank: str = ""
    sponsor_username: str = ""
    diamond_username: str = ""


class EditIn(Schema):
    """An omitted key keeps the row's value (callers pass only the keys that were sent)."""
    first_name: str | None = None
    last_name: str | None = None
    mobile: str | None = None
    username: str | None = None
    rank: str | None = None  # a code of services.RANKS; "" clears
    sponsor_username: str | None = None
    diamond_username: str | None = None
    type: str | None = None  # member, distributor or affiliate; a claimed row keeps its type


class ImportIn(Schema):
    text: str


class RankIn(Schema):
    rank: str | None = ""  # a code of services.RANKS; "" or null clears


def _names(site, invites):
    """{lower username: full name} for the sponsors and diamonds named by `invites`: one lookup for the page."""
    wanted = {u.lower() for i in invites for u in (i.sponsor_username, i.diamond_username) if u}
    if not wanted:
        return {}
    found = DistributorInvite.objects.annotate(low=Lower("username")).filter(site=site, low__in=wanted)
    return dict(found.values_list("low", "full_name"))


def _row(invite, names=None, full_mobile=False):
    member = invite.claimed_member
    names = names if names is not None else _names(invite.site, [invite])
    row = {
        "invite_id": invite.public_id,
        "username": invite.username,
        "name": invite.full_name or (member.full_name if member else ""),
        "mobile_masked": mask_mobile(invite.mobile),
        "membership_type": member.membership_type if member else invite.membership_type,  # an unclaimed row's uploaded Type
        "already_member": bool(member and invite.membership_type == AFFILIATE and member.membership_type != AFFILIATE),
        "claimed_at": invite.claimed_at.isoformat() if invite.claimed_at else None,
        "member_id": member.public_id if member else None,
        "referral_username": member.referral_username if member else None,  # the claimed member's current handle
        "rank": invite.rank or None,
        "rank_label": dict(services.RANKS).get(invite.rank) if invite.rank else None,
        "sponsor_username": invite.sponsor_username,
        "sponsor_name": names.get(invite.sponsor_username.lower()) or None,
        "diamond_username": invite.diamond_username,
        "diamond_name": names.get(invite.diamond_username.lower()) or None,
    }
    if full_mobile:  # the owner storefront routes only (Coach Ed, LEGACY-DIST-TABLE-REWORK); dash/HQ stay masked
        row["mobile"] = member.mobile if member else invite.mobile
    return row


def distributors_page(site, state="all", q="", page=1, full_mobile=False, kind="distributor"):
    kind = kind if kind in KINDS else "distributor"
    found = _of_kind(DistributorInvite.objects.filter(site=site), kind).select_related("claimed_member")
    if state == "claimed":
        found = found.filter(claimed_at__isnull=False)
    elif state == "unclaimed":
        found = found.filter(claimed_at__isnull=True)
    q = (q or "").strip()
    if q:
        found = found.filter(Q(username__icontains=q) | Q(full_name__icontains=q))
    page = max(page, 1)
    window = list(found.order_by(Lower("username"), "pk")[(page - 1) * PAGE_SIZE:page * PAGE_SIZE + 1])
    names = _names(site, window)
    counts, tabs = _counts(site, kind)
    return {"counts": counts, "tabs": tabs, "type": kind, "ranks": [{"code": c, "label": l} for c, l in services.RANKS],
            "distributors": [_row(i, names, full_mobile) for i in window[:PAGE_SIZE]],
            "page": page, "has_more": len(window) > PAGE_SIZE}


def _no_store(payload, status=200):
    response = JsonResponse(payload, status=status)
    response["Cache-Control"] = "no-store"
    return response


# Shared with the owner's Santé Dashboard routes (apps/members/api_owner_contacts.py): the same answers.

def list_response(site, state="all", q="", page=1, full_mobile=False, kind="distributor"):
    legacy_access.require(site)
    state = state if state in STATES else "all"
    return _no_store(distributors_page(site, state, q, page, full_mobile, kind))


def add_response(site, data, via="", full_mobile=False):
    legacy_access.require(site)
    invite = services.add_distributor(site, data, None, via=via)
    invite = DistributorInvite.objects.select_related("claimed_member", "site").get(pk=invite.pk)
    return _no_store(_row(invite, full_mobile=full_mobile), 201)


def import_response(site, text, via=""):
    legacy_access.require(site)
    return _no_store(services.import_distributors(site, text, None, via=via), 200)


def rank_response(site, invite_id, rank, full_mobile=False):
    legacy_access.require(site)
    services.set_distributor_rank(site, invite_id, rank, None)
    invite = DistributorInvite.objects.select_related("claimed_member", "site").get(site=site, public_id=invite_id)
    return _no_store(_row(invite, full_mobile=full_mobile))


def edit_response(site, invite_id, data, via="", full_mobile=False):
    legacy_access.require(site)
    services.edit_distributor(site, invite_id, data, None, via=via)
    invite = DistributorInvite.objects.select_related("claimed_member", "site").get(site=site, public_id=invite_id)
    return _no_store(_row(invite, full_mobile=full_mobile))


@router.get("/sites/{site_id}/members/distributors/")
def distributors_list(request, site_id: str, state: str = "all", q: str = "", page: int = 1, type: str = "distributor"):
    return list_response(request.member_site, state, q, page, kind=type)


@router.post("/sites/{site_id}/members/distributors/")
def distributor_add(request, site_id: str, payload: AddIn):
    return add_response(request.member_site, payload.dict())


@router.post("/sites/{site_id}/members/distributors/import/")
def distributor_import(request, site_id: str, payload: ImportIn):
    return import_response(request.member_site, payload.text)


@router.post("/sites/{site_id}/members/distributors/{invite_id}/rank/")
def distributor_rank(request, site_id: str, invite_id: str, payload: RankIn):
    return rank_response(request.member_site, invite_id, payload.rank)


@router.patch("/sites/{site_id}/members/distributors/{invite_id}/")
def distributor_edit(request, site_id: str, invite_id: str, payload: EditIn):
    return edit_response(request.member_site, invite_id, payload.dict(exclude_unset=True))
