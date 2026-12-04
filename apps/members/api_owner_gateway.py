"""The store owner's SMS Gateway (their own SMS phone) in the Santé Dashboard (PARTNER-UI-UPDATE-1-FIX-2, F6),
mounted under /storefront/v1/member/owner/ next to the other owner routers.

Each route is the working dash route of apps/notifications/api_owner.py with the `sites/{site_id}/` part left out,
called with POST because the member session token travels in the body: {host, token, visitor_ip?} plus the dash's
own field. The answers, status codes (201 on register) and errors (409 `phone_exists`, `phone_disabled`, `no_phone`;
429 `rate_limited`; 400/403 `step_up_required`) are the dash's (the same functions build them).

    sms-gateway/            -> {server_address, device | null, step_up: {channels, email_masked, mobile_masked}}
    sms-gateway/register/   -> 201 {server_address, device, token}   (the token, once)
    sms-gateway/rotate/     {step_up_code} -> {server_address, device, token}
    sms-gateway/disable/    -> {server_address, device}
    sms-gateway/step-up/    {channel, purpose: "sms_line_rotate"} -> {sent: true}   (the dash POST /account/step-up/)

The gate is the S0 owner check (404 for anything else), then the dash's switches and its line rule (404 while the
line is not open for the store, never 403), then its Billing-only rule (403 `billing_only`). Writes run as the
site's Account (the audit events are the dash's). The step-up code goes to that Account's own email or verified
mobile, exactly as the dash sends it; only the purpose `sms_line_rotate` is accepted here. The token is never
logged or audited. Every answer is Cache-Control: no-store.
"""
import json

from ninja import Router

from apps.accounts import mobile as account_mobile, services as accounts
from apps.common.errors import ApiError
from apps.common.masking import mask_email
from apps.common.throttle import hit
from apps.notifications import api_owner as dash, devices, sms

from .api_owner_orders import Gate
from .api_owner_store import OwnerIn

router = Router()


def _on():
    return sms.gateway_on() and sms.site_lines_on()


def _gate(body):
    g = Gate(body, _on)
    if not sms.site_has_line(g.site):  # the dash's own rule: no line now -> 404, never 403
        raise ApiError("not_found", "Not found.", status=404)
    return g


def _write(body):
    g = _gate(body)
    hit("sms-line-write", g.account.pk, limit=dash.WRITE_LIMIT, window=dash.WINDOW)
    return g


class RotateIn(OwnerIn):
    step_up_code: str = ""


class StepUpIn(OwnerIn):
    channel: str = ""
    purpose: str = ""


def _step_up(account):
    held = account_mobile.mobile_out(account)
    return {
        "channels": accounts.step_up_channels(account),
        "email_masked": mask_email(account.email),
        "mobile_masked": held["mobile_masked"] if held.get("verified") else "",
    }


@router.post("/sms-gateway/")
def line_status(request, body: OwnerIn):
    g = _gate(body)
    response = dash._json(request, devices.site_phone(g.site))
    data = json.loads(response.content)
    data["step_up"] = _step_up(g.account)
    response.content = json.dumps(data)
    return response


@router.post("/sms-gateway/register/")
def line_register(request, body: OwnerIn):
    g = _write(body)
    try:
        device, token = devices.register_site(g.account, g.site)
    except devices.DeviceError as error:
        raise dash._refuse(error) from None
    return dash._json(request, device, token, status=201)


@router.post("/sms-gateway/rotate/")
def line_rotate(request, body: RotateIn):
    g = _write(body)
    if len(body.step_up_code) > 20:
        raise ApiError("invalid_request", "Some values are missing or invalid.", status=400)
    accounts.require_step_up(g.account, body.step_up_code.strip(), dash.PURPOSE)
    try:
        device, token = devices.rotate_site(g.account, g.site)
    except devices.DeviceError as error:
        raise dash._refuse(error) from None
    accounts.clear_step_up(g.account, dash.PURPOSE)
    return dash._json(request, device, token)


@router.post("/sms-gateway/disable/")
def line_disable(request, body: OwnerIn):
    g = _write(body)
    try:
        device = devices.disable_site(g.account, g.site)
    except devices.DeviceError as error:
        raise dash._refuse(error) from None
    return dash._json(request, device)


@router.post("/sms-gateway/step-up/")
def line_step_up(request, body: StepUpIn):
    g = _gate(body)
    if body.purpose != dash.PURPOSE:  # never the email or mobile change purposes from here
        raise ApiError("invalid_request", "Some values are missing or invalid.", status=400)
    accounts.send_step_up(g.account, g.ip or "", body.channel, body.purpose)
    return {"sent": True}
