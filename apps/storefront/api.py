"""The storefront surface: the calls the storefronts server makes to draw a site's pages.

    GET /storefront/v1/site/?host=anas-store.negosyoonline.com
        Authorization: Bearer <STOREFRONT_SERVER_SECRET>

    POST /storefront/v1/contact/
        Authorization: Bearer <STOREFRONT_SERVER_SECRET>
        {"host": "...", "visitor_ip": "...", "name": "...", "email": "...", "subject": "...",
         "message": "...", "website": ""}

The second emails a visitor's "Send a Message" form to the store's own contact email and
answers {"status": "sent"}. `website` is the form's hidden field: filled, the answer is the
same and nothing is sent.

The website chat (POST /storefront/v1/chat/send/ and /chat/poll/) is documented in
apps/inquiries/api_storefront.py; it is off unless INQUIRY_WEBCHAT_ENABLED is on.

It is outside /v1/, so it is not in the published API and the browser Origin rules do not
apply to it. Every call carries the server credential (apps/storefront/auth.py) and the host
the visitor asked for. The host is untrusted and is only ever a lookup value. A host whose
site is not served right now answers 404, whatever the reason.

`urlpatterns` is the only way in: each route below, and every unknown path, is wrapped in the
credential check, so a route added later cannot be reached without it.
"""
from django.http import HttpResponse, JsonResponse
from django.urls import URLPattern, re_path
from ninja import NinjaAPI, Schema
from pydantic import model_serializer

from apps.accounts import reviewer
from apps.common.errors import ApiError, error_body, register_error_handlers
from apps.domains.storefront_api import router as domains_storefront_router
from apps.inquiries.api_member_sms import router as member_sms_router
from apps.inquiries.api_storefront import router as inquiries_storefront_router
from apps.members.api import router as members_router
from apps.members.api_account import router as member_account_router
from apps.members.api_content import router as member_content_router
from apps.members.api_member_sales import router as member_sales_router
from apps.shop.api_affiliate import router as shop_affiliate_router
from apps.shop.api_sale_1212 import (
    router as sale_1212_router,
    xmas_router as sale_xmas_router,
    year_end_router as sale_year_end_router,
)
from apps.members.api_owner_store import router as member_owner_router
from apps.members.api_owner_orders import router as member_owner_orders_router
from apps.members.api_owner_prospects import router as member_owner_prospects_router
from apps.members.api_owner_inbox import router as member_owner_inbox_router
from apps.members.api_owner_contacts import router as member_owner_contacts_router
from apps.members.api_owner_email_bulk import router as member_owner_email_bulk_router
from apps.members.api_owner_pim import router as member_owner_pim_router
from apps.members.api_owner_sms import router as member_owner_sms_router
from apps.members.api_owner_training import router as member_owner_training_router
from apps.members.api_owner_overview import router as member_owner_overview_router
from apps.members.api_owner_settings import router as member_owner_settings_router
from apps.members.api_owner_media import router as member_owner_media_router
from apps.members.api_owner_gateway import router as member_owner_gateway_router
from apps.members.api_partnership import router as member_partnership_router
from apps.meta_ads.api_storefront import router as meta_storefront_router
from apps.training.api import router as training_router
from apps.education.api import router as education_router
from apps.education.api_pic import router as education_pic_router
from apps.media_library.api import router as media_library_router
from apps.pack.api import router as pack_checkout_router
from apps.pack.api_portal import router as portal_router
from apps.sante import pack_api
from apps.sites import custom_hosts, seal
from apps.storefront import services
from apps.storefront.auth import server_only

api = NinjaAPI(
    title="NegosyoOnline storefront surface",
    urls_namespace="storefront",
    openapi_url=None,
    docs_url=None,
)
register_error_handlers(api)
api.add_router("/member/", members_router)
api.add_router("/member/", member_account_router)  # Account settings (apps/members/api_account.py)
api.add_router("/member/", member_content_router)  # notices and the bell (apps/members/api_content.py)
api.add_router("/member/", member_sales_router)  # a member's own closed sales, read-only (apps/members/api_member_sales.py)
api.add_router("/member/", shop_affiliate_router)  # the Affiliate Shop (apps/shop/api_affiliate.py)
api.add_router("/sale-1212/", sale_1212_router)  # the 12.12 Mega Sale (apps/shop/api_sale_1212.py)
api.add_router("/sale-xmas/", sale_xmas_router)  # the Christmas Wellness Gift Sale (same module, apps/shop/campaigns.py)
api.add_router("/sale-year-end/", sale_year_end_router)  # the Year-End Mega Clearance Sale (same module)
api.add_router("/member/owner/", member_owner_router)  # the store owner's Santé Dashboard (apps/members/api_owner_store.py)
api.add_router("/member/owner/", member_owner_orders_router)  # the owner's Orders there (apps/members/api_owner_orders.py)
api.add_router("/member/owner/", member_owner_prospects_router)  # the owner's Store Prospect List there (apps/members/api_owner_prospects.py)
# S3 (z8uq9mpu7f): the owner's Inbox there (apps/members/api_owner_inbox.py)
api.add_router("/member/owner/", member_owner_inbox_router)
api.add_router("/member/owner/", member_owner_contacts_router)  # the owner's Store Contacts there (apps/members/api_owner_contacts.py)
api.add_router("/member/owner/", member_owner_gateway_router)  # the owner's SMS Gateway there (apps/members/api_owner_gateway.py)
api.add_router("/member/owner/", member_owner_email_bulk_router)  # the owner's bulk and scheduled email (apps/members/api_owner_email_bulk.py)
api.add_router("/member/owner/", member_owner_media_router)  # the owner's Media Library (apps/members/api_owner_media.py)
api.add_router("/member/owner/", member_owner_sms_router)  # the owner's Store SMS there (apps/members/api_owner_sms.py)
api.add_router("/member/owner/", member_owner_training_router)  # the owner's Command Center Training editor (apps/members/api_owner_training.py)
api.add_router("/member/owner/", member_owner_overview_router)  # the owner's Overview figures (apps/members/api_owner_overview.py)
api.add_router("/member/owner/", member_owner_settings_router)  # Command Center step 2d: the owner's Store Settings (apps/members/api_owner_settings.py)
api.add_router("/member/owner/", member_owner_pim_router)  # Command Center 2f: the owner's Product Information (apps/members/api_owner_pim.py)
api.add_router("/member/", member_partnership_router)  # Partner HQ referrals (apps/members/api_partnership.py)
api.add_router("/member/", member_sms_router)  # a distributor's SMS Marketing (apps/inquiries/api_member_sms.py)
api.add_router("/member/", training_router)  # courses, lessons, live training (apps/training/api.py)
api.add_router("/member/", education_router)  # product education (apps/education/api.py)
api.add_router("/member/pic/", education_pic_router)  # Product Information Center (apps/education/api_pic.py)
api.add_router("/member/", media_library_router)  # the media library (apps/media_library/api.py)
api.add_router("/portal/", portal_router)  # the buyer portal for a site that is off (apps/pack/api_portal.py)


class BusinessOut(Schema):
    registered_name: str
    tin: str
    dti_business_number: str
    contact_email: str
    contact_mobile: str
    has_seal: bool


class DistributorOut(Schema):
    name: str
    mobile: str
    has_photo: bool


class PolicyLinkOut(Schema):
    label: str
    path: str


class SiteOut(Schema):
    id: str
    template: str
    display_name: str
    accent_color: str
    facebook_url: str
    instagram_url: str
    tiktok_url: str
    business: BusinessOut
    distributor: DistributorOut
    policy_links: list[PolicyLinkOut]
    free_shipping_banner: bool
    meta_pixel_id: str = ""
    owner_username: str = ""
    custom_host: str = ""
    # Present (true) only on the one configured test store while its number sign-in is on: its signed-out
    # store-inbox link goes to sign-in (z8uq9myu18). Every other answer has no such key.
    inbox_signin: bool | None = None

    @model_serializer(mode="wrap")
    def _without_unset_flag(self, handler):
        data = handler(self)
        if data.get("inbox_signin") is None:
            data.pop("inbox_signin", None)
        return data


def _site(host):
    site = services.served_sante_site(host)
    if site is None:
        raise ApiError("not_found", "Not found.", status=404, event="site_not_found", reason="missing")
    return site


@api.get("/site/", response=SiteOut)
def site(request, host: str = ""):
    found = _site(host)
    return {
        **services.site_chrome(found),
        "custom_host": custom_hosts.custom_host_if_asked(found, host),
        **({"inbox_signin": True} if reviewer.open_for(found.public_id) else {}),
    }


@api.get("/seal/")
def seal_image(request, host: str = ""):
    """The store's BIR registration badge, as the owner uploaded it. 404 when none is, as for an unknown host."""
    found = seal.image_of(_site(host))
    if found is None:
        raise ApiError("not_found", "Not found.", status=404)
    response = HttpResponse(found[0], content_type=found[1])
    response["Cache-Control"] = "private, no-cache"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = 'inline; filename="business-seal"'
    return response


class ContactIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    name: str = ""
    email: str = ""
    subject: str = ""
    message: str = ""
    website: str = ""


class ContactOut(Schema):
    status: str


@api.post("/contact/", response=ContactOut)
def contact(request, body: ContactIn):
    services.send_contact_message(_site(body.host), body.dict(), body.visitor_ip)
    return {"status": "sent"}


api.add_router("", pack_checkout_router)  # the Membership Pack checkout (apps/pack/api.py)
api.add_router("", pack_api.router)  # the Membership Pack reads (apps/sante/pack_api.py)
api.add_router("", meta_storefront_router)  # the Meta Conversions API events (apps/meta_ads)
api.add_router("", domains_storefront_router)  # the custom-domain probe (apps/domains/storefront_api.py)
api.add_router("", inquiries_storefront_router)  # the website chat (apps/inquiries/api_storefront.py)


def _no_such_endpoint(request):
    return JsonResponse(error_body("not_found", "No such endpoint."), status=404)


def _closed(patterns):
    closed = []
    for pattern in patterns:
        if not isinstance(pattern, URLPattern):  # an include would slip past the check
            raise TypeError("The storefront surface takes plain routes only.")
        if pattern.name == "api-root":  # ninja's own page; the surface's 404 answers there
            continue
        closed.append(
            URLPattern(
                pattern.pattern, server_only(pattern.callback), pattern.default_args,
                pattern.name,
            )
        )
    return closed


_routes, _app_name, namespace = api.urls
urlpatterns = (
    [*_closed(_routes), re_path(r"", server_only(_no_such_endpoint))],
    _app_name,
)
