"""SMS campaigns, mounted at /storefront/v1/fraternity/admin/ (so a path here is "sms/status/").
Test mode only: see sms_campaigns.py."""
from typing import Literal

from ninja import Field
from pydantic import StrictBool, StrictInt

from apps.fraternity import gates, sms_campaigns, web
from apps.fraternity.models import MODE_TEST, FraternitySmsCampaign, FraternitySmsRecipient

router = web.router()


class ComposeIn(web.Private):
    text: str = Field("", max_length=1000)
    audience: Literal["all", "batches"]
    batches: list[StrictInt] | None = Field(None, max_length=200)


class SendIn(ComposeIn):
    request_id: str = Field(min_length=1, max_length=64)
    expected_count: StrictInt = Field(ge=0)
    confirm: StrictBool = False


class OpenIn(web.ById):
    page: int = 1


def _composed(body):
    return sms_campaigns.clean_text(body.text), sms_campaigns.clean_batches(body.audience, body.batches)


@router.post("/sms/status/")
def status(request, body: web.Private):
    gates.admin_gate(body.host, body.token)
    return {"mode": MODE_TEST, "can_live": sms_campaigns.CAN_LIVE, "reason": sms_campaigns.CANNOT_LIVE_REASON}


@router.post("/sms/preview/")
def preview(request, body: ComposeIn):
    site = gates.admin_gate(body.host, body.token).site
    text, batches = _composed(body)
    chosen, left_out = sms_campaigns.select(site, body.audience, batches)
    return {"will_send": len(chosen), "left_out": left_out, "text": text, "length": len(text)}


@router.post("/sms/send/")
def send(request, body: SendIn):
    gate = gates.admin_gate(body.host, body.token)
    text, batches = _composed(body)
    if not body.confirm:
        raise web.invalid("confirm", "Confirm before sending.")
    campaign = sms_campaigns.send_test(
        gate.site, gate.profile, request_id=body.request_id, text=text, audience=body.audience,
        batches=batches, expected_count=body.expected_count)
    return {"campaign": sms_campaigns.campaign_out(campaign)}


@router.post("/sms/campaigns/")
def campaigns(request, body: web.Paged):
    site = gates.admin_gate(body.host, body.token).site
    rows = (FraternitySmsCampaign.objects.filter(site=site).select_related("author")
            .order_by("-created_at", "-pk"))
    return web.page(rows, body.page, sms_campaigns.campaign_out)


@router.post("/sms/campaigns/open/")
def campaign_open(request, body: OpenIn):
    site = gates.admin_gate(body.host, body.token).site
    campaign = gates.row(FraternitySmsCampaign, site, body.id)
    rows = (FraternitySmsRecipient.objects.filter(site=site, campaign=campaign).select_related("profile")
            .order_by("pk"))
    return {"campaign": sms_campaigns.campaign_out(campaign),
            "recipients": web.page(rows, body.page, sms_campaigns.recipient_out)}
