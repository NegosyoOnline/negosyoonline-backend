"""POST /v1/webhooks/email/inbound/ (z8uq9mrxeg): the provider-agnostic inbound mail endpoint. Today the
adapter is Resend's `email.received` webhook (Svix-signed). Unauthenticated by session; the signature is
the gate. 404 while EMAIL_MARKETING_ENABLED is off; 401 for a missing or bad signature; 503 when the mail
body could not be fetched (Resend retries). The body is never logged."""
import json

from django.conf import settings
from django.http import HttpResponse
from ninja import Router

from apps.inquiries import email_inbound
from apps.inquiries.switch import email_marketing_on

public = Router(tags=["inquiries"], auth=None)
WEBHOOK_MAX_BYTES = 1_000_000


def _text(status, body=""):
    return HttpResponse(body, status=status, content_type="text/plain")


@public.post("/webhooks/email/inbound/")
def inbound(request):
    if not email_marketing_on():
        return _text(404, "Not found")
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > WEBHOOK_MAX_BYTES:
        return _text(413, "Too large")
    body = request.body
    if len(body) > WEBHOOK_MAX_BYTES:
        return _text(413, "Too large")
    headers = {
        "svix-id": request.META.get("HTTP_SVIX_ID", ""),
        "svix-timestamp": request.META.get("HTTP_SVIX_TIMESTAMP", ""),
        "svix-signature": request.META.get("HTTP_SVIX_SIGNATURE", ""),
    }
    if not email_inbound.svix_valid(body, headers, settings.EMAIL_MARKETING_WEBHOOK_SECRET):
        return _text(401, "Unauthorized")
    try:
        event = json.loads(body)
    except ValueError:
        return _text(400, "Bad request")
    if email_inbound.handle_resend_event(event) == "retry":
        return _text(503, "Try again")
    return _text(200, "OK")
