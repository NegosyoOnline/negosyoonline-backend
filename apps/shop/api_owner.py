"""The Subscriber's product order review helpers (functions and schemas only).

The /sites/{site_id}/shop/* routes were unmounted (ROPD BE-1); apps/members/api_owner_orders.py
imports these helpers for the Santé Dashboard Orders. Money is integer centavos.
"""
from datetime import date

from django.http import HttpResponse
from ninja import Schema
from pydantic import ConfigDict

from apps.common import private_files
from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.members.contacts import mask
from apps.shop import campaigns, constants as C, review
from apps.shop.models import ShopOrder
from apps.shop.owner_visible import owner_visible

PROOF_FILE_NAMES = {
    "image/jpeg": "proof.jpg", "image/png": "proof.png", "image/webp": "proof.webp",
    "application/pdf": "proof.pdf",
}
FILTERS = {
    "to_review": {"payment_status": C.PENDING_REVIEW},
    "to_ship": {"payment_status": C.VERIFIED, "shipped_on__isnull": True},
    "shipped": {"shipped_on__isnull": False},
    "cancelled": {"payment_status": C.CANCELLED},
}


class VersionIn(Schema):
    model_config = ConfigDict(extra="forbid")
    state_version: int


class CancelIn(VersionIn):
    note: str = ""


class ShipIn(VersionIn):
    courier: str = ""  # a code of the shared courier list (apps/pack/constants.py COURIERS)
    courier_other_name: str = ""  # for courier "other"
    tracking_no: str = ""
    shipped_on: date | None = None


class DeliverIn(VersionIn):
    delivered_on: date | None = None


def _limit(account, scope):
    hit(scope[0], account.pk, limit=scope[1], window=scope[2])


def _order(site, order_id):
    order = owner_visible(ShopOrder.objects.select_related("member")).filter(site=site, public_id=order_id).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404)
    return order


def fulfilment_status(order):
    """The buyer's tracker step: placed, confirmed, shipped, delivered or cancelled."""
    if order.payment_status == C.CANCELLED:
        return "cancelled"
    if order.returned_at is not None:
        return "returned"
    if order.delivered_on is not None:
        return "delivered"
    if order.shipped_on is not None:
        return "shipped"
    return "confirmed" if order.payment_status == C.VERIFIED else "placed"


def _day(value):
    return value.isoformat() if value else None


def row(order):
    return {
        "id": order.public_id, "order_number": order.order_number,
        "receiver_name": order.receiver_name, "mobile_masked": mask("mobile", order.receiver_mobile) if order.receiver_mobile else "",
        "buyer_kind": order.buyer_kind, "ship_mode": order.ship_mode,
        "payment_status": order.payment_status, "status": fulfilment_status(order),
        "subtotal_centavos": order.subtotal_centavos,
        "shipping_charged_centavos": order.shipping_charged_centavos,
        "total_centavos": order.total_centavos, "currency": order.currency,
        "created_at": order.created_at.isoformat(), "state_version": order.state_version,
        "payment_method": order.payment_method,
    }


def courier_code(stored):
    """(code, other_name) for the stored courier text: the label of the shared list maps back to its code
    (what ship/ and shipment/correct/ accept); any other text was typed under "other"."""
    from apps.pack import constants as P

    if not stored:
        return "", ""
    for code, label in P.COURIERS:
        if code != P.COURIER_OTHER and stored.strip().lower() == label.lower():
            return code, ""
    return P.COURIER_OTHER, stored


def detail(order):
    code, other_name = courier_code(order.courier)
    sale = campaigns.get(order.campaign)
    proof = getattr(order, "proof", None) if hasattr(order, "proof") else None
    return {
        **row(order),
        "contact_email": order.contact_email or (order.member.email if order.member_id else ""),
        "receiver_mobile": order.receiver_mobile, "delivery_address": order.delivery_address,
        "shipping_policy": order.shipping_policy,
        "shipping_computed_centavos": order.shipping_computed_centavos,
        "courier": code, "courier_other_name": other_name, "courier_label": order.courier,
        "tracking_no": order.tracking_no,
        "shipped_on": _day(order.shipped_on), "delivered_on": _day(order.delivered_on),
        "shipment_recorded_at": order.shipment_recorded_at.isoformat() if order.shipment_recorded_at else None,
        "returned_at": order.returned_at.isoformat() if order.returned_at else None,
        "verified_at": order.verified_at.isoformat() if order.verified_at else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
        "cancel_note": order.cancel_note,
        "lines": [
            {
                "code": sale.public_code(l.code) if sale else l.code, "name": l.name, "quantity": l.quantity,
                "srp_centavos": l.srp_centavos, "line_srp_total_centavos": l.line_srp_total_centavos,
                "line_members_total_centavos": l.line_members_total_centavos,
                "line_charged_centavos": l.line_charged_centavos,
            }
            for l in order.lines.all()
        ],
        "proof": None if proof is None else {
            "id": proof.public_id, "account_kind": proof.account_kind,
            "account_provider_name": proof.account_provider_name, "account_name": proof.account_name,
            "account_number_last4": proof.account_number_last4,
            "reference_number": proof.reference_number,
            "amount_sent_centavos": proof.amount_sent_centavos, "content_type": proof.content_type,
            "submitted_at": proof.submitted_at.isoformat(),
        },
        "events": [
            {
                "kind": e.kind, "note": e.note, "actor_type": e.actor_type,
                "actor_label": e.actor_label, "created_at": e.created_at.isoformat(),
            }
            for e in order.events.all()
        ],
    }


# The work of each route, shared with the owner's Santé Dashboard (apps/members/api_owner_orders.py):
# `account` is the Subscriber's Account, `actor_label` the audit label that replaces its email there.

def list_row(order):
    """A list row: the row plus what the one Orders table shows without opening the order (ClickUp z8uq9mqquh):
    the product names and quantities, the courier and tracking number and the ship and delivery days."""
    return {
        **row(order),
        "lines": [{"name": l.name, "quantity": l.quantity} for l in order.lines.all()],
        "courier_label": order.courier, "tracking_no": order.tracking_no,
        "shipped_on": _day(order.shipped_on), "delivered_on": _day(order.delivered_on),
    }


def list_orders(site, filter="all"):
    orders = (
        owner_visible(ShopOrder.objects.select_related("member").prefetch_related("lines")).filter(site=site, **FILTERS.get(filter, {}))
        .order_by("-created_at", "-pk")[:C.OWNER_LIST_MAX]
    )
    return {"orders": [list_row(o) for o in orders]}


def order_out(site, order_id):
    return detail(_order(site, order_id))


def proof_file(account, site, order_id, proof_id):
    """The file itself, to the Subscriber it belongs to only. The proof is found first, under
    this site and this order, so no file is read for another id."""
    order = _order(site, order_id)
    proof = getattr(order, "proof", None) if hasattr(order, "proof") else None
    if proof is None or proof.public_id != proof_id or not proof.file_key:
        raise ApiError("not_found", "Not found.", status=404)
    _limit(account, C.OWNER_LINK_LIMIT)
    response = HttpResponse(private_files.read(proof.file_key), content_type=proof.content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = f'inline; filename="{PROOF_FILE_NAMES.get(proof.content_type, "proof")}"'
    return response


def confirm_order(account, site, order_id, state_version, actor_label=None):
    _limit(account, C.OWNER_WRITE_LIMIT)
    order = _order(site, order_id)
    review.confirm_receipt(account, site, order.pk, state_version=state_version, actor_label=actor_label)
    return detail(_order(site, order_id))


def cancel_order(account, site, order_id, state_version, note, actor_label=None):
    _limit(account, C.OWNER_WRITE_LIMIT)
    order = _order(site, order_id)
    review.cancel(account, site, order.pk, state_version=state_version, note=note, actor_label=actor_label)
    return detail(_order(site, order_id))


def ship_order(account, site, order_id, state_version, courier, tracking_no, shipped_on, actor_label=None,
               courier_other_name=""):
    _limit(account, C.OWNER_WRITE_LIMIT)
    order = _order(site, order_id)
    review.ship(
        account, site, order.pk, state_version=state_version, courier=courier, tracking_no=tracking_no,
        shipped_on=shipped_on, actor_label=actor_label, courier_other_name=courier_other_name,
    )
    return detail(_order(site, order_id))


def deliver_order(account, site, order_id, state_version, delivered_on, actor_label=None):
    _limit(account, C.OWNER_WRITE_LIMIT)
    order = _order(site, order_id)
    review.deliver(
        account, site, order.pk, state_version=state_version, delivered_on=delivered_on, actor_label=actor_label,
    )
    return detail(_order(site, order_id))


def correct_order_shipment(account, site, order_id, state_version, courier, tracking_no, shipped_on, actor_label=None,
                           courier_other_name=""):
    _limit(account, C.OWNER_WRITE_LIMIT)
    order = _order(site, order_id)
    review.correct_shipment(
        account, site, order.pk, state_version=state_version, courier=courier, tracking_no=tracking_no,
        shipped_on=shipped_on, actor_label=actor_label, courier_other_name=courier_other_name,
    )
    return detail(_order(site, order_id))


def return_order(account, site, order_id, state_version, actor_label=None):
    _limit(account, C.OWNER_WRITE_LIMIT)
    order = _order(site, order_id)
    review.mark_returned(account, site, order.pk, state_version=state_version, actor_label=actor_label)
    return detail(_order(site, order_id))


# The store's shop settings: the free-shipping minimum an affiliate's order must reach to ship free.

def settings_out(site):
    from apps.shop import quote

    return {"free_shipping_minimum_centavos": quote.free_shipping_min(site)}


def set_settings(account, site, minimum_centavos, actor_label=None):
    """Set the free-shipping minimum (0 = always free). Audited on the Account like other owner writes."""
    from apps.accounts.services import record_event
    from apps.shop import quote
    from apps.shop.models import ShopSettings

    _limit(account, C.SETTINGS_WRITE_LIMIT)
    if isinstance(minimum_centavos, bool) or not isinstance(minimum_centavos, int) or not 0 <= minimum_centavos <= 100_000_000:
        raise ApiError(
            "invalid_minimum", "Enter an amount from 0 to 1,000,000 pesos.", status=422,
            fields={"free_shipping_minimum_centavos": ["Enter an amount from 0 to 1,000,000 pesos."]},
        )
    before = quote.free_shipping_min(site)
    ShopSettings.objects.update_or_create(site=site, defaults={"free_shipping_min_centavos": minimum_centavos})
    record_event(
        account, "shop_free_shipping_minimum_set", site=site.public_id, old=before, new=minimum_centavos,
        actor=actor_label or account.email,
    )
    return settings_out(site)
