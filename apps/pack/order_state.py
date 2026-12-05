"""One definition of the Orders page's work states (ClickUp z8uq9m92fv, ORDERS-LOCAL-FEEDBACK-4), shared by the
owner's order list (api_owner), the distributor's read-only sales cards (members/api_member_sales) and the
booking refusal (fulfillment.record_shipment).

- delivery details: order.delivery_address has a non-blank receiver_name, line, city, province and landmark
  (ADDRESS_REQUIRED of members/services.py, plus the receiver the onboarding `_step` asks for).
- registration pending: the member's SanteRegistration is ready_to_register or in_registration (no row = fine).
- Needs attention: payment verified, not returned, and (registration pending, or not shipped and no delivery details).
- Ready to ship: verified, not shipped, not returned, registration not pending, delivery details present.
"""
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Length, Trim
from django.db.models.lookups import Exact, GreaterThan

from apps.pack import constants as C
from apps.pack.models import SanteRegistration

REGISTRATION_PENDING = ("ready_to_register", "in_registration")
ADDRESS_REQUIRED_KEYS = ("receiver_name", "line", "city", "province", "landmark")


def has_delivery_details(order):
    address = order.delivery_address
    return isinstance(address, dict) and all(str(address.get(k) or "").strip() for k in ADDRESS_REQUIRED_KEYS)


def registration_pending(order):
    """The annotated flag when the list query set it, else one query."""
    flag = getattr(order, "registration_pending", None)
    if flag is not None:
        return bool(flag)
    return SanteRegistration.objects.filter(
        site_id=order.site_id, member_id=order.member_id, status__in=REGISTRATION_PENDING,
    ).exists()


def contact_update_allowed(order):
    """ORDERS-LOCAL-FEEDBACK-6 rule 5: the buyer's contact Update closes once the order is shipped (shipped, delivered
    or returned; a delivery or return implies a recorded shipment, and returned_at is checked on its own too)."""
    return (order.shipment_recorded_at is None and order.delivery_confirmed_at is None
            and order.returned_at is None)


def can_book(order):
    return (order.payment_status == C.VERIFIED and order.shipment_recorded_at is None
            and order.returned_at is None and not registration_pending(order) and has_delivery_details(order))


def pending_exists():
    return Exists(SanteRegistration.objects.filter(
        site_id=OuterRef("site_id"), member_id=OuterRef("member_id"), status__in=REGISTRATION_PENDING,
    ))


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
