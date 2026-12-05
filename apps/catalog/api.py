"""Shared catalog endpoint: only the owner product list (GET /sites/{site_id}/catalog/products/, the dash
product picker's read) stays mounted; the editor writes were unmounted in ROPD BE-1.
Shapes here are the frontend's contract.

Every endpoint is signed-in only and reaches its site through
site_for(account, site_id, template=templates.SANTE), so a missing site, a removed site,
another account's site and a site that is not a Santé site all answer the same 404. While
the catalog is switched off every route answers that 404 too, signed in or not.

These are owner functions, so they follow Billing's rule (plan D11) through the sites API's
own check: once the site's subscription is suspended or ended they answer 403 `billing_only`,
after the 404 check.

Both checks run in the router's sign-in step, which comes before the body is read: a body
sent to a site that is not the caller's is never looked at.

Amounts are whole centavos, as JSON integers. The earnings rate, the weight, the volume slot
and the sizes are fixed-format text. A product is named by its public id; no row number
appears in a route or a response.
"""
from datetime import datetime

from ninja import Router, Schema

from apps.accounts.api import signed_in
from apps.catalog import services
from apps.common.errors import ApiError
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for


def catalog_site(request):
    """The router's sign-in check. It also finds the caller's Santé site, before any body is
    read, and leaves it on the request."""
    if not services.enabled():
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.catalog_site = _owner_site(request, site_id)
    return account


router = Router(tags=["catalog"], auth=catalog_site)


class FaqItem(Schema):
    q: str
    a: str


class IngredientItem(Schema):
    name: str
    line: str
    photo_slot: int | None
    photo_url: str | None  # the photo it points at; null where that slot is empty


class ProductValues(Schema):
    code: str
    name: str
    short_description: str
    long_description: str
    features: str
    specifications: str
    advantages: str
    benefits: str
    servings_per_pack: int | None
    faq: list[FaqItem]
    ingredients: list[IngredientItem]
    category: str
    features_image_url: str | None  # What's Inside image; null when unset
    advantages_image_url: str | None  # Why It Stands Out image
    benefits_image_url: str | None  # What You Get From It image
    image_url: str | None  # photo slot 1
    image_urls: list[str | None]  # always 5: slots 1 to 5, null where empty
    weight_kg: str
    srp_centavos: int
    earnings_rate: str
    volume_slot: str | None
    shipping_qty: int | None
    length_cm: str | None
    width_cm: str | None
    height_cm: str | None
    is_active: bool
    revision: int


class ProductOut(ProductValues):
    id: str
    unit_members_price_centavos: int
    updated_at: datetime


class ProductListOut(Schema):
    can_edit: bool
    products: list[ProductOut]


@router.get("/sites/{site_id}/catalog/products/", response=ProductListOut)
def product_list(request, site_id: str):
    return services.list_for(request.catalog_site)
