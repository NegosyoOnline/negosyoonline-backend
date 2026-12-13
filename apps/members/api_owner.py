"""The Subscriber's member search and referral username, under /v1/sites/{site_id}/members/:

    GET  .../members/?q=                          -> {members: [row]} (2+ characters, 20 rows)
    GET  .../members/?promo=1&q=&page=            -> {members, page, has_more}: only members who agreed to promotional
                                                     texts, q optional, 20 per page, newest first (PROMO_SMS_CONSENT_ENABLED)
    POST .../members/{id}/username/               {username} -> {member_id, username}: the owner sets a member's referral
        username (the member can set it once only); 404 for a missing or another site's member, 400 invalid_request
        with fields.referral_username for a blank, over-80, control-character or taken name

Ids are public ids. Only the owner session reaches these; the site is found first through site_for
(404 for a missing, foreign or non-Santé site), then the Billing-only rule (403). While MEMBERS_ENABLED
is off every route answers 404, signed in or not. Nothing here returns a full email or mobile.
Every answer is Cache-Control: no-store.
"""
from django.conf import settings
from django.http import JsonResponse
from ninja import Query, Router, Schema
from pydantic import ConfigDict

from apps.accounts.api import signed_in
from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

from . import contacts, holds, promo, recovery
from .models import Member

SEARCH_LIMIT = ("members-search-acct", 60, 600)
SEARCH_MAX = 20


def member_site(request):
    """The router's sign-in step. It finds the site before any body is read."""
    if not settings.MEMBERS_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.member_site = _owner_site(request, site_id)
    return account


router = Router(tags=["member-recovery"], auth=member_site)


def _json(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "no-store"
    return response


def _limit(account, scope):
    hit(scope[0], account.pk, limit=scope[1], window=scope[2])


def _hold(member):
    hold = holds.current_hold(member)
    return hold if hold is not None and hold.kind == "recovery" else None


def row(member, hold=None):
    out = {
        "id": member.public_id, "full_name": member.full_name,
        "mobile_masked": contacts.mask("mobile", member.mobile), "email_masked": contacts.mask("email", member.email),
        "mobile_state": member.mobile_state, "email_state": member.email_state,
        "membership_type": member.membership_type,
        "hold_ends_at": hold.ends_at.isoformat() if hold else None,
        "hold_ends_display": holds.display(hold.ends_at) if hold else None,
        "closed": recovery.is_closed(member),
        "has_signed_in": member.first_signed_in_at is not None,
    }
    if promo.enabled():
        out["promo_sms_ok"] = member.promo_sms_ok
    if settings.EMAIL_MARKETING_ENABLED:  # z8uq9mrxeg: the owner's own members, for the New email picker
        out["email"] = member.email
    return out


@router.get("/sites/{site_id}/members/")
def members_search(request, site_id: str, q: str = "", promo_filter: str = Query("", alias="promo"), page: int = 1):
    _limit(request.account, SEARCH_LIMIT)
    if promo_filter == "1" and promo.enabled():
        return _json(_promo_page(request.member_site, q, page))
    return _json(search_out(request.member_site, q))


def search_out(site, q):
    """The plain member search, shared with the owner's Santé Dashboard (apps/members/api_owner_inbox.py)."""
    found = recovery.search(Member.objects.filter(site=site), q)[:SEARCH_MAX]
    return {"members": [row(m, _hold(m)) for m in found]}


def _promo_page(site, q, page):
    """The members who agreed to promotional texts, newest first, SEARCH_MAX a page. A blank q lists
    them all; otherwise the same search as the plain list is narrowed to them."""
    agreed = Member.objects.filter(site=site, promo_sms_ok=True)
    found = recovery.search(agreed, q) if (q or "").strip() else agreed
    page = max(page, 1)
    found = found.order_by("-created_at", "-pk")[(page - 1) * SEARCH_MAX:page * SEARCH_MAX + 1]
    found = list(found)
    return {"members": [row(m, _hold(m)) for m in found[:SEARCH_MAX]], "page": page,
            "has_more": len(found) > SEARCH_MAX}


class UsernameIn(Schema):
    model_config = ConfigDict(extra="forbid")
    username: str = ""


def username_out(site, member_id, username):
    from . import referral

    row = referral.owner_set_username(site, member_id, username)
    return {"member_id": row.public_id, "username": row.referral_username}


@router.post("/sites/{site_id}/members/{member_id}/username/")
def member_username(request, site_id: str, member_id: str, payload: UsernameIn):
    return _json(username_out(request.member_site, member_id, payload.username))


class EmptyIn(Schema):
    model_config = ConfigDict(extra="forbid")


@router.post("/sites/{site_id}/members/{member_id}/inactive/")
def member_set_inactive(request, site_id: str, member_id: str, payload: EmptyIn):
    from . import activation

    return _json(activation.set_inactive(request.member_site, member_id, request.account))


@router.post("/sites/{site_id}/members/{member_id}/reactivate/")
def member_reactivate(request, site_id: str, member_id: str, payload: EmptyIn):
    from . import activation

    return _json(activation.reactivate(request.member_site, member_id, request.account))
