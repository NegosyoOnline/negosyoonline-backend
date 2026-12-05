"""A signed-in member's own closed sales (ClickUp z8uq9mq7zv, R-B2; Coach Ed ORDERS-OWNER-ONLY-ACTIONS,
2026-12-05): read-only, for any member of the site. The Membership Pack orders whose referral link was this
member's (PackOrder.referred_by), with the order's stage and the buyer's contact details. The owner's
actions (approve, reject, ship, register, recovery) stay in api_owner_orders.py behind the owner gate.

Like every member route these are POST with {host, token, visitor_ip} in the body (the member session
token travels in the body):

    POST /storefront/v1/member/sales/            {status?, q?, page?}
        -> {rows: [row], counts: {status: n}, shipping_enabled, page, has_more}
    POST /storefront/v1/member/sales/{order_id}/
        -> row + {member: {name, username, mobile, email, city, province}, address: {line, barangay, city, province, zip,
           landmark, receiver_name, receiver_mobile}}

row = {id, number, placed_at, member_name, package, total (integer centavos), status}. `status` is one of
review, rejected, ready, shipped, delivered, returned; the `status` filter and `counts` also know `needs_attention` (a verified order whose member's account registration is still pending; it may also be ready, shipped or delivered, and the row says so in `needs_attention`), `rejected_rts` (rejected payments and returned orders) and `verified`
(payment verified: ready + shipped + delivered). Counts ignore the filter and `q`. 10 rows to a page, newest
first. The visible set is the owner's (owner_visible: no unpaid Xendit drafts). Another member's order, another
site's order or an unknown id answers the plain 404. Never in an answer: birth date, payment
proof or files, audit or staff notes, action links. Coach Ed's ORDERS-DIST-FULL-DETAILS (2026-12-05): the distributor
sees the buyer's full name, mobile (unmasked), email, username and the full shipping address, the same
order.delivery_address the owner's order detail shows (street line included). Birth date and payment proof stay
out. The member's contact fields are the allow-list MEMBER_FIELDS and the address the allow-list ADDRESS_FIELDS below.
"""
from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from ninja import Router

from apps.common.errors import ApiError
from apps.pack import constants as C
from apps.pack.models import PackOrder, SanteRegistration
from apps.pack.owner_visible import owner_visible

from .api import AccountIn, _session, _site
from .services import ADDRESS_KEYS

router = Router()

PAGE_SIZE = 10
REGISTRATION_PENDING = ("ready_to_register", "in_registration")  # the owner's to_register set
_PENDING = Exists(SanteRegistration.objects.filter(
    site_id=OuterRef("site_id"), member_id=OuterRef("member_id"), status__in=REGISTRATION_PENDING))
STATUS_FILTERS = {
    "review": Q(payment_status=C.PENDING_REVIEW),
    "rejected": Q(payment_status=C.REJECTED),
    "verified": Q(payment_status=C.VERIFIED),
    "ready": Q(payment_status=C.VERIFIED, shipment_recorded_at__isnull=True),
    "shipped": Q(shipment_recorded_at__isnull=False, delivery_confirmed_at__isnull=True, returned_at__isnull=True),
    "delivered": Q(delivery_confirmed_at__isnull=False),
    # The owner's six cards: Needs attention (registration still pending; may overlap ready / shipped /
    # delivered) and Rejected / RTS (rejected payments or returned to sender).
    "needs_attention": Q(_PENDING, payment_status=C.VERIFIED, returned_at__isnull=True),
    "rejected_rts": Q(payment_status=C.REJECTED) | Q(returned_at__isnull=False),
}
# The ONLY member details the detail answer carries: answer key -> how to read it from the Member.
MEMBER_FIELDS = {
    "name": lambda m: m.full_name,
    "username": lambda m: m.referral_username,
    "mobile": lambda m: m.mobile,
    "email": lambda m: m.email,
    "city": lambda m: (m.delivery_address or {}).get("city", ""),
    "province": lambda m: (m.delivery_address or {}).get("province", ""),
}
# The shipping address keys the detail answer carries (the owner's order detail shows the same stored dict).
ADDRESS_FIELDS = (*ADDRESS_KEYS, "receiver_name", "receiver_mobile")


class SalesIn(AccountIn):
    status: str = ""
    q: str = ""
    page: int = 1


def _status(order):
    if order.returned_at is not None:
        return "returned"
    if order.delivery_confirmed_at is not None:
        return "delivered"
    if order.shipment_recorded_at is not None:
        return "shipped"
    return {C.PENDING_REVIEW: "review", C.REJECTED: "rejected"}.get(order.payment_status, "ready")


def _row(order):
    member = order.member
    return {
        "id": order.public_id, "number": order.order_number, "placed_at": order.created_at.isoformat(),
        "member_name": (member.full_name if member else "") or order.buyer_name,
        "package": order.package or None, "total": order.price_centavos, "status": _status(order),
        "needs_attention": bool(getattr(order, "registration_pending", False)
                                and order.payment_status == C.VERIFIED and order.returned_at is None),
    }


def _mine(site, member):
    return (owner_visible(PackOrder.objects.select_related("member")).filter(site=site, referred_by=member)
            .annotate(registration_pending=_PENDING))


def _gate(body):
    if not settings.PACK_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    site = _site(body.host)
    return site, _session(site, body.token).member


@router.post("/sales/")
def sales_list(request, body: SalesIn):
    site, member = _gate(body)
    if body.status and body.status not in STATUS_FILTERS:
        raise ApiError("invalid_request", "Some values are missing or invalid.", status=400,
                       fields={"status": ["Unknown status."]})
    base = _mine(site, member)
    counts = {key: base.filter(cond).count() for key, cond in STATUS_FILTERS.items()}
    orders = base.filter(STATUS_FILTERS[body.status]) if body.status else base
    term = (body.q or "").strip()[:120]
    if term:
        orders = orders.filter(Q(order_number__icontains=term) | Q(member__full_name__icontains=term)
                               | Q(buyer_name__icontains=term))
    page = max(body.page, 1)
    window = list(orders.order_by("-created_at", "-pk")[(page - 1) * PAGE_SIZE:page * PAGE_SIZE + 1])
    return {
        "rows": [_row(o) for o in window[:PAGE_SIZE]], "counts": counts,
        "shipping_enabled": settings.PACK_SHIPPING_ENABLED, "page": page, "has_more": len(window) > PAGE_SIZE,
    }


@router.post("/sales/{order_id}/")
def sales_detail(request, order_id: str, body: AccountIn):
    site, member = _gate(body)
    order = _mine(site, member).filter(public_id=order_id).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404)
    buyer = order.member
    stored = order.delivery_address if isinstance(order.delivery_address, dict) else {}
    return {
        **_row(order), "member": {k: (read(buyer) if buyer else "") for k, read in MEMBER_FIELDS.items()},
        "address": {k: str(stored.get(k) or "") for k in ADDRESS_FIELDS},
    }
