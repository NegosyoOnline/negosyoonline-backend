"""The store owner's shop settings in the NegosyoOnline dashboard (Account session, site-scoped).

GET and PATCH /sites/{site_id}/shop-settings/ read and set the free-shipping minimum that applies
to every distributor's and affiliate's shop orders on the site (Coach Ed, 2026-12-08,
SHOP-SETTINGS-IN-NEGOSYO-DASH-1500). Like the other dash site routes, a site that is not the
caller's, or not a Santé site, answers 404; so does the route while SHOP_ENABLED is off. A site
limited to Billing answers 403 `billing_only`. The write reuses apps/shop/api_owner.set_settings
(validation, rate limit and audit).
"""
from django.conf import settings
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.accounts.api import signed_in
from apps.common.errors import ApiError
from apps.shop import api_owner
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for


def shop_site(request):
    """The router's sign-in step: it finds the caller's Santé site before any body is read."""
    if not settings.SHOP_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.shop_site = _owner_site(request, site_id)
    return account


router = Router(tags=["shop-settings"], auth=shop_site)


class ShopSettingsPatch(Schema):
    model_config = ConfigDict(extra="forbid")
    free_shipping_minimum_centavos: int | None = None


@router.get("/sites/{site_id}/shop-settings/")
def shop_settings_detail(request, site_id: str):
    return api_owner.settings_out(request.shop_site)


@router.patch("/sites/{site_id}/shop-settings/")
def shop_settings_update(request, site_id: str, payload: ShopSettingsPatch):
    if payload.free_shipping_minimum_centavos is None:
        raise ApiError(
            "invalid_request", "Some values are missing or invalid.", status=400,
            fields={"free_shipping_minimum_centavos": ["Field required"]},
        )
    return api_owner.set_settings(request.account, request.shop_site, payload.free_shipping_minimum_centavos)
