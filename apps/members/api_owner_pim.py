"""The Command Center's Product Information for the store owner (ClickUp z8uq9m92fv, step 2f), mounted under
/storefront/v1/member/owner/pim/. It is the dash's Product Information editor (apps/education/api_owner_pim.py,
/v1/sites/{site}/pim/{rest}) behind the S0 owner gate, and it is answered by the SAME apps.education.staff_pim
routing, so every validation, the workflow (draft -> pending_review -> approved -> published) and the
`pic.<action>` audit are one code path with the dash and the HQ editor.

    pim/c/{rest}/   {host, token, visitor_ip, method: GET|POST|PATCH, query: {..}, data: {..}}   -> the staff answer
    pim/u/{rest}/   multipart {host, token, visitor_ip, file, kind, name, alt, restricted}       -> the staff answer
                    (rest is `media` or `marketing-resources/{id}/file`; the only file uploads of the editor)

`rest` is exactly the HQ path under /staff/v1/pim/ (me, {kind}/, {kind}/{id}/, {kind}/{id}/status/, media/...,
bulk-assign/ ...). The site is the one of the signed-in owner (the host), never a value the browser sends.
Gates, in order: MEMBERS_ENABLED and the S0 owner check (the same 404 as a missing route for anything else),
the Billing-only rule, then apps.sante.services.is_catalog_writer (404 for every Santé site that is not the
designated catalog owner, the dash's catalog_owner rule). Every answer is Cache-Control: no-store.
"""
import json

from django.conf import settings
from django.http import QueryDict
from django.utils.datastructures import MultiValueDict
from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile
from pydantic import ConfigDict

from apps.billing import services as billing
from apps.common.errors import ApiError
from apps.education import editorial, staff_pim
from apps.education.api_owner_pim import _audit
from apps.sante.services import is_catalog_writer

from . import owner_link
from .api_owner_store import OwnerIn, owner_context

router = Router()
METHODS = ("GET", "POST", "PATCH")


class PimIn(OwnerIn):
    model_config = ConfigDict(extra="forbid")
    method: str = "GET"
    query: dict[str, str] = {}
    data: dict | None = None


class PimUploadIn(OwnerIn):
    kind: str = ""
    name: str = ""
    alt: str = ""
    restricted: str = ""


class ShimRequest:
    """What staff_pim.serve reads from a request, built from the owner call: the method, the query, the JSON body
    or the multipart fields and the one file. It carries the Account and Site the audit row needs."""

    def __init__(self, method, query=None, data=None, multipart=False, form=None, files=None):
        self.method = method
        self.GET = QueryDict(mutable=True)
        for key, value in (query or {}).items():
            self.GET[key] = value
        self.body = b"" if data is None else json.dumps(data).encode()
        self.content_type = "multipart/form-data" if multipart else "application/json"
        self.META = {"CONTENT_LENGTH": str(len(self.body))}
        self.POST = dict(form or {})
        self.FILES = MultiValueDict({k: [v] for k, v in (files or {}).items()})
        self.account = self.member_site = None


def _gate(body):
    site, _member = owner_context(body)
    if not settings.MEMBERS_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    if billing.position(site).billing_only:  # the dash's _owner_site rule
        raise ApiError("billing_only", "This site is limited to Billing until its subscription continues.",
                       status=403, event="billing_only", reason="billing_only")
    if not is_catalog_writer(site):
        raise ApiError("not_found", "Not found.", status=404)
    account, _label = owner_link.owner_actor(site)
    return site, account


def _serve(site, account, rest, shim):
    shim.account, shim.member_site = account, site
    return staff_pim.serve(shim, editorial.OwnerActor(account, site), rest, audit=_audit)


@router.post("/pim/c/{path:rest}/")
def pim_call(request, rest: str, body: PimIn):
    site, account = _gate(body)
    method = body.method.upper()
    if method not in METHODS:
        raise ApiError("not_found", "Not found.", status=404)
    shim = ShimRequest(method, query=body.query, data=body.data)
    return _serve(site, account, rest, shim)


UPLOADS = ("media", "marketing-resources")


@router.post("/pim/u/{path:rest}/")
def pim_upload(request, rest: str, body: Form[PimUploadIn], file: File[UploadedFile] = None):
    site, account = _gate(body)
    parts = [p for p in rest.split("/") if p]
    ok = parts == ["media"] or (len(parts) == 3 and parts[0] == "marketing-resources" and parts[1].isdigit()
                                and parts[2] == "file")
    if not ok:
        raise ApiError("not_found", "Not found.", status=404)
    form = {k: v for k, v in (("kind", body.kind), ("name", body.name), ("alt", body.alt),
                              ("restricted", body.restricted)) if v != ""}
    shim = ShimRequest("POST", multipart=True, form=form, files={"file": file} if file is not None else {})
    return _serve(site, account, rest, shim)
