"""The Subscriber's read-only list of pre-loaded distributors (ClickUp z8uq9mn1t8), under /v1/sites/{site_id}/members/:

    GET .../members/distributors/?state=all|claimed|unclaimed&q=&page=  (ONE list of every legacy subscriber, affiliates
        included; LEGACY-SUBSCRIBERS-ONE-PAGE. `already_member` on an affiliate row whose claimant was already a member or
        distributor and kept their type. `ranks` is the six display ranks plus {code: "affiliate", label: "Affiliate"}:
        Affiliate is a value of the Rank field in the UI, this API and the import only; it is stored as membership_type
        affiliate with rank NULL, and an affiliate row is output as rank "affiliate", rank_label "Affiliate".)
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
name, case-insensitively, and a q that is a whole mobile (09.., 63.., +63.., spaces or dashes) also the invite's or the claimed member's mobile. Same gates as the other owner members routes (member_site): the site is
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
from django.utils import timezone
from ninja import Router, Schema

from apps.common.masking import mask_mobile

from .api_owner import member_site
from . import distributor_import as import_rules, legacy_access, services
from .models import DistributorInvite, MemberSecurityHold
from .types import AFFILIATE

PAGE_SIZE = 20
STATES = ("all", "claimed", "unclaimed")

router = Router(tags=["member-distributors"], auth=member_site)


def _counts(site):
    """One grouped query over the site's whole list (cheap at 50k rows)."""
    total = DistributorInvite.objects.filter(site=site).aggregate(
        invited=Count("pk"), claimed=Count("pk", filter=Q(claimed_at__isnull=False)))
    return {"invited": total["invited"], "claimed": total["claimed"], "unclaimed": total["invited"] - total["claimed"]}


def ranks_list():
    """The ranks of the Rank dropdown and filter: the six display ranks plus Affiliate. Affiliate is a UI / API / file
    value only (LEGACY-SUBSCRIBERS-ONE-PAGE): it is stored as membership_type affiliate with no rank, never a rank code."""
    return [{"code": c, "label": l} for c, l in services.RANKS] + [{"code": AFFILIATE, "label": "Affiliate"}]


class AddIn(Schema):
    username: str = ""
    mobile: str = ""
    first_name: str = ""
    last_name: str = ""
    type: str = ""
    rank: str = ""
    sponsor_username: str = ""
    diamond_username: str = ""
    email: str = ""  # optional; lowercased, validated; only prefills the claim's email step (LEGACY-EMAIL-FIELD)


class EditIn(Schema):
    """An omitted key keeps the row's value (callers pass only the keys that were sent)."""
    first_name: str | None = None
    last_name: str | None = None
    mobile: str | None = None
    username: str | None = None
    rank: str | None = None  # a code of services.RANKS; "" clears
    sponsor_username: str | None = None
    diamond_username: str | None = None
    email: str | None = None  # "" clears an unclaimed row's; a claimed row's changes via the audited override (z8uq9mw4py), never clears
    type: str | None = None  # optional (the page sends none): member, distributor or affiliate; Rank Affiliate decides the type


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


def _recovery_holds(members):
    """{member id: ISO end} of each member's open recovery hold (the latest end), one query."""
    ids = [m.pk for m in members if m is not None]
    out = {}
    if ids:
        now = timezone.now()
        for member_id, ends_at in MemberSecurityHold.objects.filter(
                member_id__in=ids, kind="recovery", ends_at__gt=now).order_by("ends_at").values_list("member_id", "ends_at"):
            out[member_id] = ends_at.isoformat()
    return out


def _hold_until(member, holds_by_member):
    """ISO end of the claimed member's open recovery hold (a store-side contact change starts it), else None."""
    if member is None:
        return None
    if holds_by_member is None:
        holds_by_member = _recovery_holds([member])
    return holds_by_member.get(member.pk)


def _row(invite, names=None, full_mobile=False, holds_by_member=None):
    member = invite.claimed_member
    owner_row = member is not None and member.pk == invite.site.owner_member_id  # the store owner is never set inactive
    names = names if names is not None else _names(invite.site, [invite])
    row = {
        "invite_id": invite.public_id,
        "username": invite.username,
        "name": invite.full_name or (member.full_name if member else ""),
        "mobile_masked": mask_mobile(invite.mobile),
        "email": services.claimed_email(invite),  # the list entry (LEGACY-EMAIL-FIELD); a claimed row shows the member's email
        "contact_pending": bool(member and "pending" in (member.mobile_state, member.email_state)),  # z8uq9mw4py
        "hold_until": _hold_until(member, holds_by_member),
        "membership_type": member.membership_type if member else invite.membership_type,  # an unclaimed row's uploaded Type
        "already_member": bool(member and invite.membership_type == AFFILIATE and member.membership_type != AFFILIATE),
        "claimed_at": invite.claimed_at.isoformat() if invite.claimed_at else None,
        "member_id": member.public_id if member else None,
        # What the owner's Set inactive / Reactivate take (OWNER-REMOVE-ANSWERS): the member id once claimed, else the invite id.
        "person_id": None if owner_row else (member.public_id if member else invite.public_id),
        "can_deactivate": not owner_row,
        "is_inactive": (member.deactivated_at if member else invite.deactivated_at) is not None,
        "referral_username": member.referral_username if member else None,  # the claimed member's current handle
        "rank": AFFILIATE if invite.membership_type == AFFILIATE else (invite.rank or None),
        "rank_label": ("Affiliate" if invite.membership_type == AFFILIATE
                       else dict(services.RANKS).get(invite.rank) if invite.rank else None),
        "sponsor_username": invite.sponsor_username,
        "sponsor_name": names.get(invite.sponsor_username.lower()) or None,
        "diamond_username": invite.diamond_username,
        "diamond_name": names.get(invite.diamond_username.lower()) or None,
    }
    if full_mobile:  # the owner storefront routes only (Coach Ed, LEGACY-DIST-TABLE-REWORK); dash/HQ stay masked
        row["mobile"] = member.mobile if member else invite.mobile
    return row


def distributors_page(site, state="all", q="", page=1, full_mobile=False):
    found = DistributorInvite.objects.filter(site=site).select_related("claimed_member")
    if state == "claimed":
        found = found.filter(claimed_at__isnull=False)
    elif state == "unclaimed":
        found = found.filter(claimed_at__isnull=True)
    q = (q or "").strip()
    if q:
        match = Q(username__icontains=q) | Q(full_name__icontains=q)
        try:  # LEGACY-LIST-MOBILE-SEARCH: a q that is a whole mobile also finds the invite or its claimed member by number
            mobile = import_rules.row_mobile(q)
        except ValueError:
            mobile = ""
        if mobile:
            match |= Q(mobile=mobile) | Q(claimed_member__mobile=mobile)
        found = found.filter(match)
    page = max(page, 1)
    window = list(found.order_by(Lower("username"), "pk")[(page - 1) * PAGE_SIZE:page * PAGE_SIZE + 1])
    names = _names(site, window)
    holds_by_member = _recovery_holds([i.claimed_member for i in window[:PAGE_SIZE]])
    return {"counts": _counts(site), "ranks": ranks_list(),
            "distributors": [_row(i, names, full_mobile, holds_by_member) for i in window[:PAGE_SIZE]],
            "page": page, "has_more": len(window) > PAGE_SIZE}


def _no_store(payload, status=200):
    response = JsonResponse(payload, status=status)
    response["Cache-Control"] = "no-store"
    return response


# Shared with the owner's Santé Dashboard routes (apps/members/api_owner_contacts.py): the same answers.

def list_response(site, state="all", q="", page=1, full_mobile=False):
    legacy_access.require(site)
    state = state if state in STATES else "all"
    return _no_store(distributors_page(site, state, q, page, full_mobile))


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


def edit_response(site, invite_id, data, via="", full_mobile=False, contact_actor=None):
    """`contact_actor` = (actor_type, actor_ref, actor_label): the audit actor of a claimed row's mobile/email override."""
    legacy_access.require(site)
    services.edit_distributor(site, invite_id, data, None, via=via, contact_actor=contact_actor)
    invite = DistributorInvite.objects.select_related("claimed_member", "site").get(site=site, public_id=invite_id)
    return _no_store(_row(invite, full_mobile=full_mobile))


@router.get("/sites/{site_id}/members/distributors/")
def distributors_list(request, site_id: str, state: str = "all", q: str = "", page: int = 1):
    return list_response(request.member_site, state, q, page)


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
    account = request.auth
    return edit_response(request.member_site, invite_id, payload.dict(exclude_unset=True),
                         contact_actor=("subscriber", account.pk, account.email))
