"""Shipping details added for a buyer who did not give them (ClickUp z8uq9mq7zv; Coach Ed
ORDERS-ADD-SHIPPING-DETAILS and ORDERS-ADD-SHIPPING-WHO, 2026-12-05).

The store owner, or the member the order is credited to (PackOrder.referred_by: a distributor or a referring
member), PMs the new member and encodes the receiver and address for them. Same cleaner as the buyer's own
onboarding address (registration.clean_delivery); the address lives on the order only, never on the member's
account. Never overwrites complete delivery details (order_state.has_delivery_details): an incomplete address, such as a
copy without a receiver or landmark, may be completed (ClickUp z8uq9mt5z9; the form opens pre-filled from the held
address). Refused unless the payment is verified, and once the order is shipped or returned. The order then follows the usual rules (Ready to ship when registration is not pending).
"""
from django.db import transaction

from apps.common.errors import ApiError
from apps.pack import address_zip, constants as C, order_state
from apps.pack.models import PackOrder
from apps.pack.registration import clean_delivery, refuse_after_point

MSG_ADDRESS_ON_FILE = "This order already has shipping details."
MSG_NOT_ADDABLE = "Shipping details cannot be added to this order now."
FIELDS = ("receiver_name", "receiver_mobile", "line", "province", "city", "barangay", "landmark", "postal_code", "zip")


def on_file(order):
    """Complete delivery details are on the order (an incomplete address does not count)."""
    return order_state.has_delivery_details(order)


def has_any(order):
    address = order.delivery_address
    return isinstance(address, dict) and any(str(v or "").strip() for v in address.values())


def add_for_buyer(site, order, *, state_version, data, actor_type, actor_ref, actor_label):
    """`order` is a PackOrder or its pk, already found under `site` by the caller's own visibility rule.
    Returns the saved order."""
    refuse_after_point(site.pk)
    pk = getattr(order, "pk", order)
    cleaned = clean_delivery(data)  # 422 invalid_address with {field: [message]}
    with transaction.atomic():
        locked = PackOrder.objects.select_for_update().filter(site=site, pk=pk).first()
        if locked is None:
            raise ApiError("not_found", "Not found.", status=404)
        if state_version != locked.state_version:
            raise ApiError("stale", C.MSG_ORDER_STALE, status=409)
        if on_file(locked):
            raise ApiError("address_on_file", MSG_ADDRESS_ON_FILE, status=409)
        if (locked.shipment_recorded_at is not None or locked.returned_at is not None
                or locked.payment_status != C.VERIFIED):
            raise ApiError("wrong_status", MSG_NOT_ADDABLE, status=409)
        replaced = has_any(locked)
        locked.delivery_address = cleaned
        locked.state_version += 1
        locked.save(update_fields=["delivery_address", "state_version", "updated_at"])
        locked.add_event(
            C.EVENT_ADDRESS_ADDED, old={"incomplete": True} if replaced else None,
            new={"ready": order_state.has_delivery_details(locked)},
            actor_type=actor_type, actor_ref=actor_ref, actor_label=(actor_label or "")[:254],
        )
    address_zip.learn_saved_address(cleaned, "onboarding")  # after the save; never fails it
    return locked
