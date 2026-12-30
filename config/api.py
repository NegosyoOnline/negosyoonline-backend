"""The one API of the backend. Routers from each app are added here in later slices."""
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from ninja import NinjaAPI

from apps.common.errors import error_body, register_error_handlers
from apps.accounts.api import router as accounts_router
from apps.accounts.api_connections import router as connections_router
from apps.accounts.api_facebook import router as facebook_router
from apps.billing.api import router as billing_router
from apps.catalog.api import router as catalog_router
from apps.domains.api_owner import router as domains_owner_router
from apps.inquiries.api_comment_rules import router as comment_rules_router
from apps.inquiries.api_comments import router as comments_router
from apps.inquiries.api_email_inbound import public as email_inbound_router
from apps.inquiries.api_broadcast import router as broadcast_router
from apps.inquiries.api_messenger import owner as messenger_owner_router, public as messenger_public_router
from apps.inbox.contacts_owner import router as store_contacts_router
from apps.inquiries.api_owner import router as inquiries_router
from apps.meta_ads.api_owner import router as meta_router
from apps.education.api_owner import router as education_owner_router
from apps.education.api_owner_pim import router as education_pim_router
from apps.members.api_distributors import router as member_distributors_router
from apps.members.api_notices import router as member_notices_router
from apps.members.api_owner import router as member_recovery_router
from apps.members.api_owner_link import router as member_owner_link_router
from apps.members.api_owner_overview import dash_router as overview_dash_router
from apps.pack.api_journey import router as pack_journey_router
from apps.pack.api_owner import router as pack_owner_router
from apps.notifications.api_email_bulk import public as email_unsubscribe_router, router as email_bulk_router
from apps.notifications.api_owner import router as sms_line_router
from apps.payments.api import router as payments_router
from apps.shop.api_dash import router as shop_settings_router
from apps.payments.api_xendit import public as xendit_public_router, router as xendit_router
from apps.training.api_owner import router as training_owner_router
from apps.sante.api_shared import router as sante_shared_router
from apps.media_library.api_owner import router as media_library_owner_router
from apps.sante.api import router as sante_router
from apps.sites.api import router as sites_router
from apps.sites.api_public import router as public_sites_router
from apps.statements.api import router as statements_router

api = NinjaAPI(
    title="NegosyoOnline API",
    version="1.0.0",
    urls_namespace="v1",
    openapi_url="/openapi.json",
    docs_url="/docs" if settings.DEBUG else None,
)
register_error_handlers(api)
api.add_router("", accounts_router)
api.add_router("", facebook_router)
api.add_router("", connections_router)
api.add_router("", sites_router)
api.add_router("", billing_router)
api.add_router("", statements_router)
api.add_router("", public_sites_router)
api.add_router("", sante_router)
api.add_router("", catalog_router)
api.add_router("", payments_router)
api.add_router("", shop_settings_router)
api.add_router("", xendit_router)
api.add_router("", xendit_public_router)
api.add_router("", pack_owner_router)
api.add_router("", pack_journey_router)
api.add_router("", member_distributors_router)
api.add_router("", member_recovery_router)
api.add_router("", member_owner_link_router)
api.add_router("", member_notices_router)
api.add_router("", training_owner_router)
api.add_router("", education_owner_router)
api.add_router("", education_pim_router)
api.add_router("", media_library_owner_router)
api.add_router("", sante_shared_router)
api.add_router("", meta_router)
api.add_router("", sms_line_router)
api.add_router("", email_bulk_router)
api.add_router("", email_unsubscribe_router)
api.add_router("", inquiries_router)
api.add_router("", store_contacts_router)
api.add_router("", comments_router)
api.add_router("", comment_rules_router)
api.add_router("", broadcast_router)
api.add_router("", messenger_owner_router)
api.add_router("", messenger_public_router)
api.add_router("", email_inbound_router)
api.add_router("", domains_owner_router)
api.add_router("", overview_dash_router)  # the Overview figures (apps/members/api_owner_overview.py)


@csrf_exempt  # so a write to an unknown path gets this JSON 404, not Django's HTML CSRF page
def api_not_found(request, *args, **kwargs):
    """Unknown /v1/ paths answer in the API's error shape, not Django's HTML 404."""
    return JsonResponse(error_body("not_found", "No such endpoint."), status=404)
