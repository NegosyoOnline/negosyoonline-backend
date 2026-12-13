"""One definition of the Orders page's work states (ClickUp z8uq9m92fv, ORDERS-LOCAL-FEEDBACK-4), shared by the
owner's order list (api_owner), the distributor's read-only sales cards (members/api_member_sales) and the
booking refusal (fulfillment.record_shipment).

- delivery details: order.delivery_address has a non-blank receiver_name, line, city, province and landmark
  (ADDRESS_REQUIRED of members/services.py, plus the receiver the onboarding `_step` asks for).
- registration pending ("For user registration"): the member's SanteRegistration is not `registered`: no row, or any other
  status (awaiting the buyer's form, ready_to_register, in_registration, ...). Coach Ed, 2026-12-12: no form row means
  the registration is not done, so such an order never shows as Ready to ship.
- "No User Details" (STATUS-NO-USER-DETAILS, z8uq9mtbr3): the same registration reason (code "registration") is labelled
  "No User Details" when the member has no SanteRegistration row on the order's site, or the row is still in
  OPEN_STATUSES (the buyer's details form is open), so the owner has nothing to register yet. Every other pending
  status keeps "For user registration". Only the label changes; membership of Needs attention, Ready to ship and
  booking are untouched.
- Needs attention: payment verified, not returned, and (registration pending, whatever the shipping state, or not
  shipped and no delivery details "No delivery address").
- Ready to ship: verified, not shipped, not returned, registered, delivery details present.
"""
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Length, Trim
from django.db.models.lookups import Exact, GreaterThan

from apps.pack import constants as C
from apps.pack.models import SanteRegistration

REGISTRATION_DONE = "registered"
REGISTRATION_PENDING = ("ready_to_register", "in_registration")  # the two statuses the Subscriber still has to work
# Mirror of registration.OPEN_STATUSES (that module imports this one, so it cannot be imported here).
OPEN_STATUSES = ("awaiting_buyer_details", "needs_buyer_action")
REASON_REGISTRATION = ("registration", "For user registration")
REASON_NO_DETAILS = ("registration", "No User Details")
REASON_ADDRESS = ("address", "No delivery address")
ADDRESS_REQUIRED_KEYS = ("receiver_name", "line", "city", "province", "landmark")


def has_delivery_details(order):
    address = order.delivery_address
    return isinstance(address, dict) and all(str(address.get(k) or "").strip() for k in ADDRESS_REQUIRED_KEYS)


def registration_pending(order):
    """The annotated flag when the list query set it, else one query."""
    flag = getattr(order, "registration_pending", None)
    if flag is not None:
        return bool(flag)
    return not SanteRegistration.objects.filter(
        site_id=order.site_id, member_id=order.member_id, status=REGISTRATION_DONE,
    ).exists()


def details_on_record(order):
    """True when the member has a registration row past the open-form statuses. The annotated flag when the list
    query set it, else one query."""
    flag = getattr(order, "registration_details_on_record", None)
    if flag is not None:
        return bool(flag)
    return SanteRegistration.objects.filter(
        site_id=order.site_id, member_id=order.member_id).exclude(status__in=OPEN_STATUSES).exists()


def attention_reasons(order):
    """[{code, label}] for the Needs attention card: registration not done, and/or (not shipped) no delivery address."""
    if not needs_attention(order):
        return []
    out = []
    if registration_pending(order):
        out.append(REASON_REGISTRATION if details_on_record(order) else REASON_NO_DETAILS)
    if order.shipment_recorded_at is None and not has_delivery_details(order):
        out.append(REASON_ADDRESS)
    return [{"code": c, "label": t} for c, t in out]


def contact_update_allowed(order):
    """ORDERS-LOCAL-FEEDBACK-6 rule 5: the buyer's contact Update closes once the order is shipped (shipped, delivered
    or returned; a delivery or return implies a recorded shipment, and returned_at is checked on its own too)."""
    return (order.shipment_recorded_at is None and order.delivery_confirmed_at is None
            and order.returned_at is None)


def can_book(order):
    return (order.payment_status == C.VERIFIED and order.shipment_recorded_at is None
            and order.returned_at is None and not registration_pending(order) and has_delivery_details(order))


def pending_exists():
    """True when the member has no `registered` registration row (the name is kept: it is the "pending" flag)."""
    return ~Exists(SanteRegistration.objects.filter(
        site_id=OuterRef("site_id"), member_id=OuterRef("member_id"), status=REGISTRATION_DONE,
    ))


def details_on_record_exists():
    """True when the member has a registration row whose status is not an open-form status."""
    return Exists(SanteRegistration.objects.filter(
        site_id=OuterRef("site_id"), member_id=OuterRef("member_id")).exclude(status__in=OPEN_STATUSES))


def _length(key):
    # Blank, absent and whitespace-only all give 0; never NULL, so a negation stays correct on both databases.
    return Length(Trim(Coalesce(KeyTextTransform(key, "delivery_address"), Value(""))))


def has_details_q():
    q = Q()
    for key in ADDRESS_REQUIRED_KEYS:
        q &= Q(GreaterThan(_length(key), 0))
    return q


def missing_details_q():
    q = Q()
    for key in ADDRESS_REQUIRED_KEYS:
        q |= Q(Exact(_length(key), 0))
    return q


def needs_attention_q():
    return Q(payment_status=C.VERIFIED, returned_at__isnull=True) & (
        Q(pending_exists()) | (Q(shipment_recorded_at__isnull=True) & missing_details_q())
    )


def ready_to_ship_q():
    return Q(payment_status=C.VERIFIED, shipment_recorded_at__isnull=True, returned_at__isnull=True) & ~Q(
        pending_exists()) & has_details_q()


def needs_attention(order):
    return (order.payment_status == C.VERIFIED and order.returned_at is None and (
        registration_pending(order) or (order.shipment_recorded_at is None and not has_delivery_details(order))))
