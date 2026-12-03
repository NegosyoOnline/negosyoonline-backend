"""The owner's link between the dash Account and the Santé member (ClickUp z8uq9mpr5g, S0), under
/v1/sites/{site_id}/owner-link/:

    GET   .../owner-link/          -> {linked, member_email_masked, linked_at}
    POST  .../owner-link/send/     {email}        -> {status, message}  (the same answer for every email)
    POST  .../owner-link/verify/   {email, code}  -> {linked, member_email_masked, linked_at}
    POST  .../owner-link/unlink/   {}             -> {linked, member_email_masked, linked_at}

Only the signed-in owner Account reaches these (the site is found first through site_for: 404 for a missing,
foreign or non-Santé site; then the Billing-only rule, 403). While MEMBERS_ENABLED is off every route answers 404.
See apps/members/owner_link.py. Every answer is Cache-Control: no-store.
"""
from django.conf import settings
from django.http import JsonResponse
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.accounts.api import signed_in
from apps.accounts.sessions import client_ip
from apps.common.errors import ApiError
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

from . import owner_link, signin


def link_site(request):
    if not settings.MEMBERS_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.owner_link_site = _owner_site(request, site_id)
    return account


router = Router(tags=["owner-link"], auth=link_site)


class EmailIn(Schema):
    model_config = ConfigDict(extra="forbid")
    email: str = ""


class VerifyIn(EmailIn):
    code: str = ""


def _json(data):
    response = JsonResponse(data)
    response["Cache-Control"] = "no-store"
    return response


@router.get("/sites/{site_id}/owner-link/")
def link_status(request, site_id: str):
    return _json(owner_link.status(request.owner_link_site))


@router.post("/sites/{site_id}/owner-link/send/")
def link_send(request, site_id: str, body: EmailIn):
    started, deferred = signin.clock(), []
    message = owner_link.send_code(request.owner_link_site, request.account, body.email,
                                   ip=client_ip(request), defer=deferred.append)
    for send in deferred:
        send()
    signin.pad(started)
    return _json({"status": "sent", "message": message})


@router.post("/sites/{site_id}/owner-link/verify/")
def link_verify(request, site_id: str, body: VerifyIn):
    return _json(owner_link.verify_code(request.owner_link_site, request.account, body.email, body.code,
                                        ip=client_ip(request)))


@router.post("/sites/{site_id}/owner-link/unlink/")
def link_unlink(request, site_id: str):
    return _json(owner_link.unlink(request.owner_link_site, request.account))
