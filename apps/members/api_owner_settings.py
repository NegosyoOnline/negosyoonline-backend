"""The store owner's Store Settings in the Command Center (ClickUp z8uq9m92fv, step 2d), mounted under
/storefront/v1/member/owner/ next to the other owner routers.

Each route is the working dash route of apps/sites/api.py (Settings > Business) or apps/payments/api.py and
apps/payments/api_xendit.py (Settings > Payments) with the `sites/{site_id}/` part left out, called with POST because the
member session token travels in the body: {host, token, visitor_ip?} plus the dash's own fields. The site is the owner's own
store (the host), never a value the browser sends. The answers, status codes, field errors and audit events are the dash's:
the same services and response schemas build them.

    settings/site/                                  -> the site (dash GET /sites/{id}/)
    settings/site/update/                           the dash PATCH /sites/{id}/ fields -> the site
    settings/business-profile/                      -> the business profile
    settings/business-profile/update/               the dash PATCH fields -> the business profile
    settings/business-profile/seal/                 -> the BIR badge image (404 when none)
    settings/business-profile/seal/upload/          multipart {host, token, seal} -> the business profile
    settings/business-profile/seal/remove/          -> the business profile
    settings/payment-methods/                       -> the payment methods read
    settings/payment-methods/update/                {direct_enabled?, xendit_enabled?} -> the read
    settings/payment-methods/accounts/add/          multipart {host, token, kind, account_type, provider_name, account_name, account_number, qr?} -> 201 account
    settings/payment-methods/accounts/{id}/update/  the same multipart -> account
    settings/payment-methods/accounts/{id}/remove/  -> {removed: true}
    settings/payment-methods/xendit/save/           {api_key, webhook_token} -> the read (write-only keys, never answered)
    settings/payment-methods/xendit/remove/         -> the read and awaiting_xendit_orders
    settings/sante/                                 -> {sponsor_id, registration_ready, catalog_owner} (the Santé Username row)
    settings/sante/update/                          {sponsor_id} -> the same read
    settings/shop/                                  -> {free_shipping_minimum_centavos} (the Shop settings card)
    settings/shop/update/                           {free_shipping_minimum_centavos} -> the same read

The gate is the S0 owner check (404 for anything else, see api_owner_store.py), the dash's Billing-only rule (403
`billing_only`), and for Payments the dash's own PAYMENT_METHODS_ENABLED switch (404 while off). Writes run as the site's
Account (the audit events are the dash's). Every answer is Cache-Control: no-store.
"""
from django.conf import settings as django_settings
from django.http import HttpResponse
from ninja import Form, Router

from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.payments import services as payments
from apps.payments.api import MethodsPatch, WRITE_LIMIT, WRITE_WINDOW
from apps.sante import services as sante
from apps.sante.api import WRITE_LIMIT as SANTE_WRITE_LIMIT, WRITE_WINDOW as SANTE_WRITE_WINDOW
from apps.shop import api_owner as shop
from apps.sites import seal, services as site_services, templates
from apps.sites.api import (
    BusinessProfileOut, BusinessProfilePatch, SEAL_WRITE_LIMIT, SEAL_WRITE_WINDOW, SiteOut, SitePatch, site_out,
)

from .api_owner_orders import Gate, need
from .api_owner_store import OwnerIn

router = Router()


def _always():
    return True


def _site_gate(body):
    return Gate(body, _always)


def _pay_gate(body):
    return Gate(body, payments.enabled)


def _pay_write(body):
    g = _pay_gate(body)
    hit("payment-methods-write", g.account.pk, limit=WRITE_LIMIT, window=WRITE_WINDOW)
    return g


def _api_base(request):
    return request.build_absolute_uri("/")


# --- Settings > Business -----------------------------------------------------------------------

class SiteUpdateIn(OwnerIn, SitePatch):
    pass


class ProfileUpdateIn(OwnerIn, BusinessProfilePatch):
    pass


def _fields(body, schema):
    """The dash's own keys of a write: only what the dash schema declares and the caller set."""
    return body.dict(exclude_unset=True, include=set(schema.model_fields))


@router.post("/settings/site/", response=SiteOut)
def settings_site(request, body: OwnerIn):
    return site_out(_site_gate(body).site)


@router.post("/settings/site/update/", response=SiteOut)
def settings_site_update(request, body: SiteUpdateIn):
    g = _site_gate(body)
    return site_out(site_services.update_site(g.account, g.site, _fields(body, SitePatch)))


@router.post("/settings/business-profile/", response=BusinessProfileOut)
def settings_profile(request, body: OwnerIn):
    return _site_gate(body).site.business_profile


@router.post("/settings/business-profile/update/", response=BusinessProfileOut)
def settings_profile_update(request, body: ProfileUpdateIn):
    g = _site_gate(body)
    return site_services.update_business_profile(g.account, g.site, _fields(body, BusinessProfilePatch))


@router.post("/settings/business-profile/seal/")
def settings_seal_image(request, body: OwnerIn):
    """The owner's own badge, for the preview. 404 when none is uploaded."""
    found = seal.image_of(_site_gate(body).site)
    if found is None:
        raise ApiError("not_found", "Not found.", status=404)
    response = HttpResponse(found[0], content_type=found[1])
    response["Cache-Control"] = "private, no-cache"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@router.post("/settings/business-profile/seal/upload/", response=BusinessProfileOut)
def settings_seal_upload(request, body: Form[OwnerIn]):
    g = _site_gate(body)
    hit("business-seal-write", g.account.pk, limit=SEAL_WRITE_LIMIT, window=SEAL_WRITE_WINDOW)
    return seal.set_seal(g.account, g.site, request.FILES.get("seal"))


@router.post("/settings/business-profile/seal/remove/", response=BusinessProfileOut)
def settings_seal_remove(request, body: OwnerIn):
    g = _site_gate(body)
    hit("business-seal-write", g.account.pk, limit=SEAL_WRITE_LIMIT, window=SEAL_WRITE_WINDOW)
    return seal.remove_seal(g.account, g.site)


# --- Settings > Payments -----------------------------------------------------------------------

class MethodsUpdateIn(OwnerIn, MethodsPatch):
    pass


class XenditSaveIn(OwnerIn):
    api_key: str | None = None  # required by the dash schema (XenditPut); checked after the gate so a non-owner gets the gate's 404
    webhook_token: str | None = None


class AccountFormIn(OwnerIn):
    kind: str = ""
    account_type: str = ""
    provider_name: str = ""
    account_name: str = ""
    account_number: str = ""


@router.post("/settings/payment-methods/")
def settings_methods(request, body: OwnerIn):
    return payments.settings_out(_pay_gate(body).site, _api_base(request))


@router.post("/settings/payment-methods/update/")
def settings_methods_update(request, body: MethodsUpdateIn):
    g = _pay_write(body)
    payments.set_enabled(g.account, g.site, direct=body.direct_enabled, xendit=body.xendit_enabled)
    return payments.settings_out(g.site, _api_base(request))


@router.post("/settings/payment-methods/accounts/add/", response={201: dict})
def settings_account_add(request, body: Form[AccountFormIn]):
    g = _pay_write(body)
    row = payments.add_account(g.account, g.site, request.POST, request.FILES)
    return 201, payments.account_out(row)


@router.post("/settings/payment-methods/accounts/{account_id}/update/")
def settings_account_update(request, account_id: str, body: Form[AccountFormIn]):
    g = _pay_write(body)
    row = payments.update_account(g.account, g.site, account_id, request.POST, request.FILES)
    return payments.account_out(row)


@router.post("/settings/payment-methods/accounts/{account_id}/remove/")
def settings_account_remove(request, account_id: str, body: OwnerIn):
    g = _pay_write(body)
    payments.remove_account(g.account, g.site, account_id)
    return {"removed": True}


@router.post("/settings/payment-methods/xendit/save/")
def settings_xendit_save(request, body: XenditSaveIn):
    g = _pay_gate(body)
    need(api_key=body.api_key, webhook_token=body.webhook_token)
    payments.require_offered(g.site)
    hit("payment-methods-write", g.account.pk, limit=WRITE_LIMIT, window=WRITE_WINDOW)
    payments.save_xendit(g.account, g.site, api_key=body.api_key, webhook_token=body.webhook_token)
    return payments.settings_out(g.site, _api_base(request))


@router.post("/settings/payment-methods/xendit/remove/")
def settings_xendit_remove(request, body: OwnerIn):
    g = _pay_gate(body)
    payments.require_offered(g.site)
    hit("payment-methods-write", g.account.pk, limit=WRITE_LIMIT, window=WRITE_WINDOW)
    waiting = payments.clear_xendit(g.account, g.site)
    return {**payments.settings_out(g.site, _api_base(request)), "awaiting_xendit_orders": waiting}


# --- Settings > Business: the Santé Username row and the Shop settings card ---------------------
# The dash's GET and PATCH /sites/{id}/sante/settings/ (apps/sante/api.py) and /sites/{id}/shop-settings/
# (apps/shop/api_dash.py). Both answer 404 while their switch is off and for a site that is not a Santé site.

class SanteUpdateIn(OwnerIn):
    sponsor_id: str | None = None  # the dash's SanteSettingsPatch: the one key; an unknown key is refused (extra=forbid)


class ShopUpdateIn(OwnerIn):
    free_shipping_minimum_centavos: int | None = None


def _sante_only(g):
    if g.site.template != templates.SANTE:
        raise ApiError("not_found", "Not found.", status=404)
    return g


def _sante_gate(body):
    return _sante_only(Gate(body, sante.enabled))


def _shop_gate(body):
    return _sante_only(Gate(body, lambda: django_settings.SHOP_ENABLED))


@router.post("/settings/sante/")
def settings_sante(request, body: OwnerIn):
    return sante.settings_out(_sante_gate(body).site)


@router.post("/settings/sante/update/")
def settings_sante_update(request, body: SanteUpdateIn):
    g = _sante_gate(body)
    hit("sante-settings-write", g.account.pk, limit=SANTE_WRITE_LIMIT, window=SANTE_WRITE_WINDOW)
    site = sante.update_settings(g.account, g.site, body.dict(exclude_unset=True, include={"sponsor_id"}))
    return sante.settings_out(site)


@router.post("/settings/shop/")
def settings_shop(request, body: OwnerIn):
    return shop.settings_out(_shop_gate(body).site)


@router.post("/settings/shop/update/")
def settings_shop_update(request, body: ShopUpdateIn):
    g = _shop_gate(body)
    need(free_shipping_minimum_centavos=body.free_shipping_minimum_centavos)
    return shop.set_settings(g.account, g.site, body.free_shipping_minimum_centavos)
