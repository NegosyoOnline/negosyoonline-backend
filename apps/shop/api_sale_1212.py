"""The 12.12 Mega Sale routes, mounted under /storefront/v1/sale-1212/ (Coach Ed, 2026-12-08, SALE-1212-BUILD).

    POST state/           {host, token?, visitor_ip}                  -> the campaign, buyer eligibility, bundles
    POST quote/           {host, token, visitor_ip, lines}            -> the priced cart
    POST orders/place/    multipart: host, token, visitor_ip, lines (JSON), address (JSON), receiver_name,
                          receiver_mobile, contact_email, fingerprint, submit_key
                                                                      -> {order_id, order_number, replay, invoice_url}
    POST orders/{order}/pay/  {host, token, visitor_ip}               -> {invoice_url}

The gate: SHOP_ENABLED, the site from the host, the site in SALE_1212_SITE_PUBLIC_IDS; anything else is the plain 404.
Adapted from apps/shop/api_affiliate.py (see docs/branch-notes/sale-1212-be.md)."""
from django.conf import settings
from ninja import Form, Router

from apps.common.throttle import hit
from apps.members.api import _ip, _site
from apps.shop import constants as C, sale_1212, sale_order, xendit
from apps.shop.api_affiliate import PlaceIn, ShopIn, _json, _not_found
from apps.shop.models import ShopOrder

router = Router()


def context(body):
    if not settings.SHOP_ENABLED:
        raise _not_found()
    site = _site(body.host)
    if not sale_1212.site_enabled(site):
        raise _not_found()
    return site


@router.post("/state/")
def state(request, body: ShopIn):
    site = context(body)
    return sale_order.state_view(site, body.token)


class QuoteIn(ShopIn):
    lines: list[dict] = []


@router.post("/quote/")
def quote_cart(request, body: QuoteIn):
    site = context(body)
    hit(C.QUOTE_IP_LIMIT[0], _ip(body.visitor_ip) or "none", limit=C.QUOTE_IP_LIMIT[1], window=C.QUOTE_IP_LIMIT[2])
    return sale_order.quote_cart(site, body.lines, body.token)


@router.post("/orders/place/")
def place(request, body: Form[PlaceIn]):
    site = context(body)
    ip = _ip(body.visitor_ip)
    hit(C.PLACE_IP_LIMIT[0], ip or "none", limit=C.PLACE_IP_LIMIT[1], window=C.PLACE_IP_LIMIT[2])
    placed = sale_order.place(
        site, lines=_json(body.lines, list), token=body.token, address=_json(body.address, dict),
        receiver={
            "receiver_name": body.receiver_name, "receiver_mobile": body.receiver_mobile,
            "contact_email": body.contact_email,
        },
        fingerprint=body.fingerprint, submit_key=body.submit_key, ip=ip,
    )
    return {
        "order_id": placed.order.public_id, "order_number": placed.order.order_number,
        "replay": placed.replay, "invoice_url": xendit.continue_url(placed.order),
    }


@router.post("/orders/{order_id}/pay/")
def order_pay(request, order_id: str, body: ShopIn):
    site = context(body)
    member = sale_order.session_member(site, body.token)
    order = ShopOrder.objects.filter(
        site=site, member=member, public_id=order_id, campaign=sale_1212.CAMPAIGN
    ).first() if member is not None else None
    if order is None:
        raise _not_found()
    if xendit.continue_url(order) is None and not order.xendit_invoice_url:
        order = xendit.retry_invoice(order)
    return {"invoice_url": xendit.continue_url(order)}
