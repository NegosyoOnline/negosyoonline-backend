"""The sale campaign routes (apps/shop/campaigns.py), one router per campaign: 12.12 under
/storefront/v1/sale-1212/ (Coach Ed, 2026-12-08, SALE-1212-BUILD), Christmas Gift under /storefront/v1/sale-xmas/
(Coach Ed, 2026-12-15, XMAS-GIFT), Year-End Clearance under /storefront/v1/sale-year-end/
(Coach Ed, 2026-12-26, YEAR-END-CLEARANCE-BUILD), January 2027 under /storefront/v1/sale-january/
(Coach Ed, 2026-12-31, z8uq9mywgt). The routes below are the same for each.

    POST state/           {host, token?, visitor_ip}                  -> the campaign, buyer eligibility, bundles
    POST quote/           {host, token, visitor_ip, lines}            -> the priced cart
                          January only: "gifts_out": [{code, name}] when the free shakers cannot cover the cart
    POST orders/place/    multipart: host, token, visitor_ip, lines (JSON), address (JSON), receiver_name,
                          receiver_mobile, contact_email, fingerprint, submit_key
                                                                      -> {order_id, order_number, replay, invoice_url}
                          January only: "earlier": "paid" | "open" when the page's first order stands (sale_order._retry)
    POST orders/{order}/pay/  {host, token, visitor_ip}               -> {invoice_url}
    POST orders/          {host, token, visitor_ip}                   -> {orders}  (the member's own sale orders)
    POST orders/{order}/  {host, token, visitor_ip}                   -> the order (also after the sale has ended)

The gate: SHOP_ENABLED, the site from the host, the site in SALE_1212_SITE_PUBLIC_IDS (shared by all campaigns); anything else is the plain 404.
Adapted from apps/shop/api_affiliate.py (see docs/branch-notes/sale-1212-be.md)."""
from django.conf import settings
from ninja import Form, Router

from apps.common.throttle import hit
from apps.members.api import _ip, _site
from apps.shop import campaigns, constants as C, sale_order, xendit
from apps.members.models import DISTRIBUTOR_TYPE, MEMBER_TYPE
from apps.shop.api_affiliate import PlaceIn, ShopIn, _day, _json, _not_found, _row
from apps.shop.models import ShopOrder


def context(body):
    if not settings.SHOP_ENABLED:
        raise _not_found()
    site = _site(body.host)
    if not campaigns.site_enabled(site):
        raise _not_found()
    return site


class QuoteIn(ShopIn):
    lines: list[dict] = []


def make_router(cp):
    router = Router()

    @router.post("/state/", operation_id=f"{cp.slug}_state")
    def state(request, body: ShopIn):
        site = context(body)
        return sale_order.state_view(cp, site, body.token)

    @router.post("/quote/", operation_id=f"{cp.slug}_quote_cart")
    def quote_cart(request, body: QuoteIn):
        site = context(body)
        hit(C.QUOTE_IP_LIMIT[0], _ip(body.visitor_ip) or "none", limit=C.QUOTE_IP_LIMIT[1], window=C.QUOTE_IP_LIMIT[2])
        return sale_order.quote_cart(cp, site, body.lines, body.token)

    @router.post("/orders/place/", operation_id=f"{cp.slug}_place")
    def place(request, body: Form[PlaceIn]):
        site = context(body)
        ip = _ip(body.visitor_ip)
        hit(C.PLACE_IP_LIMIT[0], ip or "none", limit=C.PLACE_IP_LIMIT[1], window=C.PLACE_IP_LIMIT[2])
        placed = sale_order.place(
            cp, site, lines=_json(body.lines, list), token=body.token, address=_json(body.address, dict),
            receiver={
                "receiver_name": body.receiver_name, "receiver_mobile": body.receiver_mobile,
                "contact_email": body.contact_email,
            },
            fingerprint=body.fingerprint, submit_key=body.submit_key, ip=ip,
        )
        return {
            "order_id": placed.order.public_id, "order_number": placed.order.order_number,
            "replay": placed.replay, "invoice_url": None if placed.earlier else xendit.continue_url(placed.order),
            **({"earlier": placed.earlier} if placed.earlier else {}),
        }

    @router.post("/orders/{order_id}/pay/", operation_id=f"{cp.slug}_order_pay")
    def order_pay(request, order_id: str, body: ShopIn):
        site = context(body)
        member = sale_order.session_member(site, body.token)
        order = ShopOrder.objects.filter(
            site=site, member=member, public_id=order_id, campaign=cp.key
        ).first() if member is not None else None
        if order is None:
            raise _not_found()
        if xendit.continue_url(order) is None and not order.xendit_invoice_url:
            order = xendit.retry_invoice(order)
        return {"invoice_url": xendit.continue_url(order)}

    # -- the member's own sale orders (the return page and My Orders); they answer after the sale has ended ----

    def _own_member(site, token):
        """The member or distributor of a live session of this site (benefits not needed: they still see what they
        paid for). An affiliate or anyone else gets the plain 404."""
        member = sale_order.session_member(site, token)
        if member is None or getattr(member, "membership_type", None) not in (MEMBER_TYPE, DISTRIBUTOR_TYPE):
            raise _not_found()
        return member

    def _own(site, member):
        return ShopOrder.objects.filter(site=site, member=member, campaign=cp.key)

    @router.post("/orders/", operation_id=f"{cp.slug}_orders")
    def orders(request, body: ShopIn):
        site = context(body)
        member = _own_member(site, body.token)
        hit(C.MEMBER_LIST_LIMIT[0], member.pk, limit=C.MEMBER_LIST_LIMIT[1], window=C.MEMBER_LIST_LIMIT[2])
        rows = _own(site, member).order_by("-created_at", "-pk")[:C.OWNER_LIST_MAX]
        return {"orders": [_row(o) for o in rows]}

    @router.post("/orders/{order_id}/", operation_id=f"{cp.slug}_order_detail")
    def order_detail(request, order_id: str, body: ShopIn):
        site = context(body)
        member = _own_member(site, body.token)
        order = _own(site, member).filter(public_id=order_id).first()
        if order is None:
            raise _not_found()
        order = xendit.read_once(order)  # the return page: ask Xendit itself, never the browser
        return {
            **_row(order),
            "invoice_url": xendit.continue_url(order),
            "can_pay_again": False,  # an expired sale order is placed again, not paid again
            "payment_method": order.payment_method,
            "receiver_name": order.receiver_name, "receiver_mobile": order.receiver_mobile,
            "delivery_address": order.delivery_address,
            "courier": order.courier, "tracking_no": order.tracking_no,
            "shipped_on": _day(order.shipped_on), "delivered_on": _day(order.delivered_on),
            "returned": order.returned_at is not None,
            "cancel_note": order.cancel_note,
            "lines": [
                {"code": cp.public_code(l.code), "name": l.name, "quantity": l.quantity, "srp_centavos": l.srp_centavos,
                 "line_srp_total_centavos": l.line_srp_total_centavos,
                 "line_charged_centavos": l.line_charged_centavos}
                for l in order.lines.all()
            ],
        }

    return router


router = make_router(campaigns.SALE_1212)
xmas_router = make_router(campaigns.XMAS_GIFT_2026)
year_end_router = make_router(campaigns.YEAR_END_2026)
january_router = make_router(campaigns.JANUARY_2027)
