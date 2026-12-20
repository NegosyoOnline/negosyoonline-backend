"""The Affiliate Shop routes (Coach Ed, 2026-12-07, LEGACY-AFFILIATES-AND-AFFILIATE-SHOP part B),
mounted under /storefront/v1/member/shop/ by one line in apps/storefront/api.py.

    POST products/        {host, token, visitor_ip}                          -> {products, discount_pct}
    POST payment/         {host, token, visitor_ip}                          -> {methods, accounts}  (the seam: transfer + proof only)
    POST quote/           {host, token, visitor_ip, lines, address?}         -> the priced cart
    POST orders/place/    multipart: host, token, visitor_ip, lines (JSON), address (JSON), receiver_name,
                          receiver_mobile, contact_email, recipient_id?, fingerprint, submit_key
                                                                             -> {order_id, order_number, replay, invoice_url}
                          Payment is Xendit only: the client redirects to invoice_url; a proof is refused (422).
    POST orders/{order}/pay/  {host, token, visitor_ip}                     -> {invoice_url}  (Try again for an invoice-less order)
    POST recipients/      {host, token, visitor_ip}                          -> {recipients}
    POST recipients/add/  {..., name, mobile, email?, address}               -> the recipient
    POST recipients/{id}/archive/  {host, token, visitor_ip}                 -> {archived}
    POST orders/          {host, token, visitor_ip}                          -> {orders}  (the affiliate's own)
    POST orders/{order}/  {host, token, visitor_ip}                          -> the order

The gate: SHOP_ENABLED, then the site from the host, then a live session of that site, then the member
must be an affiliate. Anything else answers the plain 404 of a missing route (as the owner routes do).
Prices are SRP, less SHOP_AFFILIATE_DISCOUNT_PCT when set; the server alone works them out.
TWCinc source paths: app/commerce/views/order.py, app/commerce/views/ajax.py,
app/commerce/services/catalog.py (see docs/branch-notes/affiliate-shop-be.md)."""
import json

from django.conf import settings
from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile
from pydantic import ConfigDict

from apps.catalog import media, services as catalog
from apps.catalog.models import CatalogProduct
from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.members import sessions
from apps.members.api import _ip, _site
from apps.payments import services as payments
from apps.shop import affiliate, constants as C, placement, quote, recipients, xendit
from apps.shop.api_owner import fulfilment_status
from apps.shop.models import ShopOrder

router = Router()


class ShopIn(Schema):
    model_config = ConfigDict(extra="forbid")
    host: str = ""
    token: str = ""
    visitor_ip: str = ""


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def context(body):
    """(site, affiliate member) for this call, or the plain 404."""
    if not settings.SHOP_ENABLED:
        raise _not_found()
    site = _site(body.host)
    session = sessions.find_session(site, body.token)
    if session is None or not affiliate.is_affiliate(session.member):
        raise _not_found()
    return site, session.member


def _product_row(p):
    variant = getattr(p, "pic_variant", None)
    return {
        "id": p.public_id, "code": p.code, "name": p.name, "category": p.category,
        "short_description": p.short_description,
        "image_url": media.url_for(p.image_key),
        "variant_label": variant.variant_label if variant else "",
        "packaging": variant.packaging if variant else "",
        "srp_centavos": p.srp_centavos,
        "price_centavos": affiliate.unit_centavos(p.srp_centavos),
        "shipping_ready": p.volume_slot is not None and p.shipping_qty is not None and bool(p.weight_kg),
    }


@router.post("/shop/products/")
def products(request, body: ShopIn):
    site, _member = context(body)
    key = catalog.catalog_key_for(site)
    rows = (
        CatalogProduct.objects.filter(catalog__template_key=key, is_active=True)
        .select_related("pic_variant").order_by("code") if key else []
    )
    return {
        "products": [_product_row(p) for p in rows], "discount_pct": affiliate.discount_pct(),
        "currency": C.CURRENCY,
    }


@router.post("/shop/payment/")
def payment(request, body: ShopIn):
    """The payment seam: Xendit only for an affiliate (Coach Ed, 2026-12-07). `available` is whether the
    store has a working key; the page reads this list, so another method is a change here."""
    site, _member = context(body)
    return {"methods": [{"kind": "xendit", "needs_proof": False}], "available": bool(payments.api_key_for(site))}


class QuoteIn(ShopIn):
    lines: list[dict] = []
    address: dict | None = None


@router.post("/shop/quote/")
def quote_cart(request, body: QuoteIn):
    site, _member = context(body)
    hit(C.QUOTE_IP_LIMIT[0], _ip(body.visitor_ip) or "none", limit=C.QUOTE_IP_LIMIT[1], window=C.QUOTE_IP_LIMIT[2])
    answer = quote.quote(site, body.lines, member_token=body.token, address=body.address)
    for name in ("home_address", "home_address_source", "home_address_locked", "member_price"):
        answer.pop(name, None)  # only members use these
    return answer


class PlaceIn(ShopIn):
    lines: str = "[]"  # JSON: [{"id", "qty"}]
    address: str = "{}"  # JSON: line, barangay, city, province, zip, landmark
    receiver_name: str = ""
    receiver_mobile: str = ""
    contact_email: str = ""
    recipient_id: str = ""  # the saved receiver used: its email, when set, takes the order-update emails
    fingerprint: str = ""
    submit_key: str = ""


def _json(raw, kind):
    try:
        value = json.loads(raw or "")
    except ValueError:
        value = None
    if not isinstance(value, kind):
        raise ApiError("invalid_request", C.MSG_CHECK_FIELDS, status=422)
    return value


@router.post("/shop/orders/place/")
def place(request, body: Form[PlaceIn], proof: File[UploadedFile] = None):
    site, member = context(body)
    ip = _ip(body.visitor_ip)
    hit(C.PLACE_IP_LIMIT[0], ip or "none", limit=C.PLACE_IP_LIMIT[1], window=C.PLACE_IP_LIMIT[2])
    placed = placement.place(
        site, lines=_json(body.lines, list), member_token=body.token, ship_mode="",
        address=_json(body.address, dict), fingerprint=body.fingerprint, submit_key=body.submit_key,
        receiver={
            "receiver_name": body.receiver_name, "receiver_mobile": body.receiver_mobile,
            "contact_email": recipients.email_for(site, member, body.recipient_id) or body.contact_email,
        },
        data={}, upload=proof, ip=ip,
    )
    return {
        "order_id": placed.order.public_id, "order_number": placed.order.order_number,
        "replay": placed.replay, "invoice_url": xendit.continue_url(placed.order),
    }


@router.post("/shop/orders/{order_id}/pay/")
def order_pay(request, order_id: str, body: ShopIn):
    site, member = context(body)
    order = _own(site, member).filter(public_id=order_id).first()
    if order is None:
        raise _not_found()
    if xendit.can_pay_again(order):
        order = xendit.pay_again(order)
    elif xendit.continue_url(order) is None and not order.xendit_invoice_url:
        order = xendit.retry_invoice(order)
    return {"invoice_url": xendit.continue_url(order)}


def _own(site, member):
    return ShopOrder.objects.filter(site=site, member=member)


# The four values the page reads (raw payment_status stays next to it).
PAYMENT_STATE = {
    C.AWAITING_XENDIT: "awaiting_payment", C.XENDIT_MISMATCH: "awaiting_payment",
    C.VERIFIED: "verified", C.XENDIT_EXPIRED: "expired", C.XENDIT_CLOSED: "expired",
    C.CANCELLED: "cancelled", C.PENDING_REVIEW: "awaiting_payment",
}


def _row(order):
    return {
        "id": order.public_id, "order_number": order.order_number,
        "status": fulfilment_status(order), "payment_status": order.payment_status,
        "payment_state": PAYMENT_STATE.get(order.payment_status, "awaiting_payment"),
        "subtotal_centavos": order.subtotal_centavos,
        "shipping_charged_centavos": order.shipping_charged_centavos,
        "total_centavos": order.total_centavos, "currency": order.currency,
        "created_at": order.created_at.isoformat(),
    }


@router.post("/shop/orders/")
def orders(request, body: ShopIn):
    site, member = context(body)
    hit(C.MEMBER_LIST_LIMIT[0], member.pk, limit=C.MEMBER_LIST_LIMIT[1], window=C.MEMBER_LIST_LIMIT[2])
    rows = _own(site, member).order_by("-created_at", "-pk")[:C.OWNER_LIST_MAX]
    return {"orders": [_row(o) for o in rows]}


def _day(value):
    return value.isoformat() if value else None


@router.post("/shop/orders/{order_id}/")
def order_detail(request, order_id: str, body: ShopIn):
    site, member = context(body)
    order = _own(site, member).filter(public_id=order_id).first()
    if order is None:
        raise _not_found()
    order = xendit.read_once(order)  # the return page: ask Xendit itself, never the browser
    return {
        **_row(order),
        "invoice_url": xendit.continue_url(order),
        "can_pay_again": xendit.can_pay_again(order),
        "payment_method": order.payment_method,
        "receiver_name": order.receiver_name, "receiver_mobile": order.receiver_mobile,
        "delivery_address": order.delivery_address,
        "courier": order.courier, "tracking_no": order.tracking_no,
        "shipped_on": _day(order.shipped_on), "delivered_on": _day(order.delivered_on),
        "returned": order.returned_at is not None,
        "cancel_note": order.cancel_note,
        "lines": [
            {"code": l.code, "name": l.name, "quantity": l.quantity, "srp_centavos": l.srp_centavos,
             "line_srp_total_centavos": l.line_srp_total_centavos,
             "line_charged_centavos": l.line_charged_centavos}
            for l in order.lines.all()
        ],
    }


# -- the saved recipients (TWCinc's recipient book): the affiliate's own, this site only -------------------

class RecipientIn(ShopIn):
    name: str = ""
    mobile: str = ""
    email: str = ""
    address: dict = {}


@router.post("/shop/recipients/")
def recipients_list(request, body: ShopIn):
    site, member = context(body)
    return {"recipients": [recipients.row(r) for r in recipients.active(site, member)]}


@router.post("/shop/recipients/add/")
def recipients_add(request, body: RecipientIn):
    site, member = context(body)
    hit(C.RECIPIENT_LIMIT[0], member.pk, limit=C.RECIPIENT_LIMIT[1], window=C.RECIPIENT_LIMIT[2])
    return recipients.row(recipients.add(site, member, body.name, body.mobile, body.address, body.email))


@router.post("/shop/recipients/{recipient_id}/archive/")
def recipients_archive(request, recipient_id: str, body: ShopIn):
    site, member = context(body)
    recipients.archive(site, member, recipient_id)
    return {"archived": True}
