"""The store owner's Overview figures (ClickUp z8uq9muqqw), two read-only routes with one answer
({store, kpis}, apps/members/overview.py):

    POST /storefront/v1/member/owner/overview/   {host, token, visitor_ip}  (Command Center; the S0 owner gate)
    GET  /v1/sites/{site_id}/overview/                                       (the dash; signed-in Account)

Both answer 404 to anyone who is not the site's owner (staff included: an operator has neither an Account
session nor a member session), and 403 `billing_only` while the site is limited to Billing.
"""
from django.conf import settings
from ninja import File, Form, Router
from ninja.files import UploadedFile

from apps.accounts.api import signed_in
from apps.common.errors import ApiError
from apps.pack import api_owner as pack, jnt_import
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

from . import overview, sns
from .api_owner_orders import Gate
from .api_owner_store import OwnerIn

router = Router()


def _on():
    return settings.PACK_ENABLED or settings.SHOP_ENABLED


@router.post("/overview/")
def overview_owner(request, body: OwnerIn):
    return overview.payload(Gate(body, _on).site)


@router.post("/overview/sns/")
def sns_upload(request, body: Form[OwnerIn], file: File[UploadedFile] = None):
    """The SNS list file (multipart, `file`): .csv or .xlsx with a Username and/or Mobile column. Replaces last
    month's list; answers counts and row numbers only (never the values). Command Center only."""
    g = Gate(body, _on)
    pack._limit(g.account, pack.LINK_LIMIT)
    if file is None:
        raise ApiError("invalid_file", "Choose the SNS list file (.csv or .xlsx).", status=422)
    if file.size > jnt_import.FILE_MAX_BYTES:
        raise ApiError("invalid_file", "That file is too large.", status=422)
    return sns.upload(g.site, file.name, file.read())


@router.post("/overview/sns/list/")
def sns_list_owner(request, body: OwnerIn):
    return sns.listing(Gate(body, _on).site)


def overview_site(request):
    """The dash router's sign-in step: it finds the site before anything is read."""
    if not _on():
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.overview_site = _owner_site(request, site_id)
    return account


dash_router = Router(tags=["overview"], auth=overview_site)


@dash_router.get("/sites/{site_id}/overview/")
def overview_dash(request, site_id: str):
    return overview.payload(request.overview_site)


@dash_router.get("/sites/{site_id}/overview/sns/")
def overview_sns_dash(request, site_id: str):
    return sns.listing(request.overview_site)
