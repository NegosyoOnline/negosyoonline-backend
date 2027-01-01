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

    POST /storefront/v1/member/sales/{order_id}/address/   {state_version, receiver_name, receiver_mobile, line,
        province, city, barangay, landmark, postal_code?, zip?}  (Coach Ed ORDERS-ADD-SHIPPING-WHO, 2026-12-05: the
        referring member encodes shipping details for a buyer who gave none; the order is found only through
        _mine, else the plain 404.) 200 = the detail answer above; 409 `stale` | `address_on_file` | `wrong_status`;
        422 `invalid_address` {fields: {name: [message]}}. Audit actor: ("member", member.pk, masked mobile).

    POST /storefront/v1/member/sales/{order_id}/contact/   {new_email?, new_mobile?} (at least one; ORDERS-LOCAL-FEEDBACK-5: the
        credited member helps their new member sign in by setting the member's email and/or mobile; same who-can as the
        address route). 200 {email, mobile, email_state, mobile_state, saved_message}; 422 `nothing_to_change` |
        `same_contact` | invalid {fields}; 409 `contact_in_use` | `member_closed` | `order_shipped` (shipped, delivered or returned) | `member_signed_in` (the buyer has signed in; ORDERS-OPEN-ANSWERS (4): only a member who never signed in can be updated here; the owner routes are unaffected); the detail carries `contact_update_allowed`, false in all of these order or sign-in cases; 404 as above. The new value is pending
        until verified at the member's next sign-in; the member's sessions end and a 24-hour hold starts.

row = {id, number, placed_at, member_name, package, total (integer centavos), status, needs_attention, state_version,
missing_address (no shipping address stored on the order yet; the app shows the add action and sends state_version)}. `status` is one of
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
from django.db.models import Q
from ninja import Router
from pydantic import ConfigDict

from apps.common.errors import ApiError
from apps.pack import constants as C, order_state, shipping_details
from apps.pack.models import PackOrder
from apps.pack.owner_visible import owner_visible

from . import contacts, recovery
from .types import refuse_affiliate
from .api import AccountIn, _ip, _session, _site
from .services import ADDRESS_KEYS

router = Router()

PAGE_SIZE = 10
_PENDING = order_state.pending_exists()
STATUS_FILTERS = {
    "review": Q(payment_status=C.PENDING_REVIEW),
    "rejected": Q(payment_status=C.REJECTED),
    "verified": Q(payment_status=C.VERIFIED),
    "ready": order_state.ready_to_ship_q(),
    "shipped": Q(shipment_recorded_at__isnull=False, delivery_confirmed_at__isnull=True, returned_at__isnull=True),
    "delivered": Q(delivery_confirmed_at__isnull=False),
    # The owner's six cards, counted the same way (apps/pack/order_state.py): Ready (verified, registration
    # done, address given), Needs attention (registration pending, or unshipped with no address) and
    # Rejected / RTS (rejected payments or returned to sender).
    "needs_attention": order_state.needs_attention_q(),
    "rejected_rts": Q(payment_status=C.REJECTED) | Q(returned_at__isnull=False),
}
# The ONLY member details the detail answer carries: answer key -> how to read it from the Member.
MEMBER_FIELDS = {
    "name": lambda m: m.full_name,
    "username": lambda m: m.referral_username,
    "mobile": lambda m: m.mobile,
    "email": lambda m: m.email,
    "has_signed_in": lambda m: m.first_signed_in_at is not None,
    "mobile_state": lambda m: m.mobile_state,
    "email_state": lambda m: m.email_state,
    "city": lambda m: (m.delivery_address or {}).get("city", ""),
    "province": lambda m: (m.delivery_address or {}).get("province", ""),
}
# The shipping address keys the detail answer carries (the owner's order detail shows the same stored dict).
ADDRESS_FIELDS = (*ADDRESS_KEYS, "receiver_name", "receiver_mobile")


class AddressIn(AccountIn):
    model_config = ConfigDict(extra="forbid")
    state_version: int = 0  # 0 never matches an order (they start at 1), so a body without it answers 409 stale
    receiver_name: str = ""
    receiver_mobile: str = ""
    line: str = ""
    province: str = ""
    city: str = ""
    barangay: str = ""
    landmark: str = ""
    postal_code: str = ""
    zip: str = ""


class ContactIn(AccountIn):
    model_config = ConfigDict(extra="forbid")
    new_email: str = ""
    new_mobile: str = ""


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
        "package": order.package or None, "contents": C.contents_word(order.contents), "total": order.price_centavos, "status": _status(order),
        "needs_attention": order_state.needs_attention(order), "state_version": order.state_version,
        "missing_address": not shipping_details.on_file(order),
    }


def _mine(site, member):
    return (owner_visible(PackOrder.objects.select_related("member")).filter(site=site, referred_by=member)
            .annotate(registration_pending=_PENDING))


def _gate(body):
    if not settings.PACK_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    site = _site(body.host)
    return site, refuse_affiliate(_session(site, body.token).member)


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
    return _detail(order)


def _detail(order):
    buyer = order.member
    stored = order.delivery_address if isinstance(order.delivery_address, dict) else {}
    return {
        **_row(order), "contact_update_allowed": order_state.contact_update_allowed(order) and not (buyer is not None and buyer.first_signed_in_at is not None), "member": {k: (read(buyer) if buyer else "") for k, read in MEMBER_FIELDS.items()},
        "address": {k: str(stored.get(k) or "") for k in ADDRESS_FIELDS},
    }


@router.post("/sales/{order_id}/address/")
def sales_address(request, order_id: str, body: AddressIn):
    site, member = _gate(body)
    order = _mine(site, member).filter(public_id=order_id).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404)
    shipping_details.add_for_buyer(
        site, order, state_version=body.state_version, data={k: getattr(body, k) for k in shipping_details.FIELDS},
        actor_type="member", actor_ref=member.pk, actor_label=contacts.mask("mobile", member.mobile),
    )
    return _detail(_mine(site, member).get(pk=order.pk))


@router.post("/sales/{order_id}/contact/")
def sales_contact(request, order_id: str, body: ContactIn):
    site, member = _gate(body)
    order = _mine(site, member).filter(public_id=order_id).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404)
    return recovery.update_order_member_contact(
        site, order, new_mobile=body.new_mobile, new_email=body.new_email, actor_type="member", actor_ref=member.pk,
        actor_label=contacts.mask("mobile", member.mobile), ip=_ip(body.visitor_ip),
        only_never_signed_in=True)
