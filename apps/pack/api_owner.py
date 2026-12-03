"""The Subscriber's Membership Pack order review (port of the pack-orders part of TWCinc's
negosyoonline_sante_pack/api.py), under /v1/sites/{site_id}/pack/orders/:

    GET  .../pack/orders/?filter=to_review|rejected|all   -> {orders: [row]} newest 200
    GET  .../pack/orders/{order_id}/                      -> detail with submissions, decisions
    GET  .../pack/orders/{order_id}/proofs/{proof_id}/    -> the proof file itself
    POST .../pack/orders/{order_id}/approve/  {state_version}
    POST .../pack/orders/{order_id}/reject/   {state_version, reason_code, other_text?}
    POST .../pack/orders/{order_id}/shipment/          {state_version, courier, courier_other_name?, tracking_number, shipped_on?}
    POST .../pack/orders/{order_id}/shipment/correct/  (same body)
    POST .../pack/orders/{order_id}/delivery/          {state_version, delivered_on?}

and the Subscriber's Santé registration work (ClickUp z8uq9meyqj), keyed by the member's public id:

    GET  .../pack/registrations/?filter=to_register|registered|all -> {registrations: [row]} newest 200
    POST .../pack/registrations/{member_id}/start/       {state_version}  (T9, ready_to_register -> in_registration)
    POST .../pack/registrations/{member_id}/registered/  {state_version, sante_member_id}
                                                         (T11+, in_registration -> registered; one email to the member)

The encoding details (date of birth, usernames, delivery address, mobile) are in a row only while
it is ready_to_register or in_registration. A registered row has the name, Santé member ID,
registered date and email status. No export of these fields exists.

The three shipment writes answer 404 while PACK_SHIPPING_ENABLED is off (filters ready_to_ship,
shipped and delivered and the read fields work regardless; `shipping_enabled` tells the dash).

Order ids are public ids; money is integer centavos. Every route is signed-in only and reaches its
site through site_for(account, site_id, template=SANTE), so a missing, removed, foreign or non-Santé
site answers 404; then the Billing-only rule (403 `billing_only`). While PACK_ENABLED is off every
route answers 404, signed in or not. A write with an old `state_version` answers 409 `stale`.
"""
from django.conf import settings
from django.http import HttpResponse
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.accounts.api import signed_in
from apps.common import private_files
from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.members.contacts import mask
from apps.pack import constants as C, fulfillment, registration, review
from apps.pack.models import PackOrder, SanteRegistration
from apps.pack.owner_visible import owner_visible
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

WRITE_LIMIT = ("pack-write-acct", 60, 600)  # TWCinc's numbers
LINK_LIMIT = ("pack-link-acct", 120, 600)
LIST_MAX = 200
VERIFIED_NOT_SHIPPED = {"payment_status": C.VERIFIED, "shipment_recorded_at__isnull": True}
FILTERS = {
    "to_review": {"payment_status": C.PENDING_REVIEW}, "rejected": {"payment_status": C.REJECTED},
    "ready_to_ship": VERIFIED_NOT_SHIPPED,
    "shipped": {"shipment_recorded_at__isnull": False, "delivery_confirmed_at__isnull": True},
    "delivered": {"delivery_confirmed_at__isnull": False},
}
PROOF_FILE_NAMES = {
    "image/jpeg": "proof.jpg", "image/png": "proof.png", "image/webp": "proof.webp",
    "application/pdf": "proof.pdf",
}


def pack_site(request):
    """The router's sign-in step. It finds the site before any body is read."""
    if not settings.PACK_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.pack_site = _owner_site(request, site_id)
    return account


router = Router(tags=["pack-orders"], auth=pack_site)


class VersionIn(Schema):
    model_config = ConfigDict(extra="forbid")
    state_version: int


class RejectIn(VersionIn):
    reason_code: str = ""
    other_text: str = ""


class ShipmentIn(VersionIn):
    courier: str = ""
    courier_other_name: str = ""
    tracking_number: str = ""
    shipped_on: str = ""


class DeliveryIn(VersionIn):
    delivered_on: str = ""


def _shipping_on():
    if not settings.PACK_SHIPPING_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)


def _limit(request, scope):
    hit(scope[0], request.account.pk, limit=scope[1], window=scope[2])


def _order(site, order_id):
    order = owner_visible(PackOrder.objects.select_related("member")).filter(site=site, public_id=order_id).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
    return order


def row(order):
    return {
        "id": order.public_id, "order_number": order.order_number, "buyer_name": order.buyer_name,
        "mobile_masked": mask("mobile", order.contact_mobile), "method": order.payment_method,
        "payment_method_label": C.METHOD_LABELS.get(order.payment_method, ""),
        "payment_channel_label": C.payment_channel_label(order),
        "paid_at": order.paid_at.isoformat() if order.paid_at else None,
        "payment_status": order.payment_status, "created_at": order.created_at.isoformat(),
        "state_version": order.state_version, "price_centavos": order.price_centavos,
        "package": order.package, "package_label": dict(C.PACKAGE_CHOICES).get(order.package, ""),
        "item": C.item_of(order.package), "sante_member_id": order.sante_member_id,
        "shipment_status": order.shipment_status, "shipping_enabled": settings.PACK_SHIPPING_ENABLED,
        "courier": order.courier_name, "tracking_number": order.tracking_number,
        "shipped_on": order.shipped_on.isoformat() if order.shipped_on else None,
        "delivered_on": order.delivered_on.isoformat() if order.delivered_on else None,
    }


def _shipment(order):
    if order.shipment_recorded_at is None:
        return None
    return {
        "status": order.shipment_status, "courier": order.courier, "courier_label": order.courier_name,
        "courier_other_name": order.courier_other_name, "tracking_number": order.tracking_number,
        "shipped_on": order.shipped_on.isoformat(), "recorded_at": order.shipment_recorded_at.isoformat(),
        "recorded_by": order.shipment_actor_label,
        "delivered_on": order.delivered_on.isoformat() if order.delivered_on else None,
        "delivery_confirmed_at": order.delivery_confirmed_at.isoformat() if order.delivery_confirmed_at else None,
        "delivery_confirmed_by": order.delivery_actor_label,
    }


def _submission(sub, order):
    return {
        "id": sub.public_id, "seq": sub.seq, "account_kind": sub.account_kind,
        "account_provider_name": sub.account_provider_name, "account_name": sub.account_name,
        "account_number_last4": sub.account_number_last4, "reference_number": sub.reference_number,
        "amount_sent_centavos": sub.amount_sent_centavos, "sender_bank": sub.sender_bank,
        "sender_name": sub.sender_name, "sender_account_number": sub.sender_account_number,
        "transferred_at": sub.transferred_at.isoformat(), "submitted_at": sub.submitted_at.isoformat(),
        "content_type": sub.content_type,
        "decisions": [
            {
                "decision": d.decision, "reason_code": d.reason_code,
                "reason_label": C.reason_label(d.reason_code, order), "other_text": d.other_text,
                "actor_label": d.actor_label, "decided_at": d.decided_at.isoformat(),
            }
            for d in sub.decisions.all()
        ],
    }


def detail(order):
    return {
        **row(order), "price_centavos": order.price_centavos, "currency": order.currency,
        "delivery_address": order.delivery_address, "rejection_lock_active": order.rejection_lock_active,
        "shipment": _shipment(order),
        "submissions": [_submission(s, order) for s in order.submissions.prefetch_related("decisions")],
        "events": [
            {
                "kind": e.kind, "old": e.old, "new": e.new, "actor_label": e.actor_label,
                "created_at": e.created_at.isoformat(),
            }
            for e in order.events.all()
        ],
    }


@router.get("/sites/{site_id}/pack/orders/")
def orders_list(request, site_id: str, filter: str = "all"):
    orders = (
        owner_visible(PackOrder.objects.select_related("member"))
        .filter(site=request.pack_site, **FILTERS.get(filter, {}))
        .order_by("-created_at", "-pk")[:LIST_MAX]
    )
    return {"orders": [row(o) for o in orders]}


@router.get("/sites/{site_id}/pack/orders/{order_id}/")
def order_detail(request, site_id: str, order_id: str):
    return detail(_order(request.pack_site, order_id))


@router.get("/sites/{site_id}/pack/orders/{order_id}/proofs/{proof_id}/")
def order_proof(request, site_id: str, order_id: str, proof_id: str):
    """The file itself, to the Subscriber it belongs to only. The submission is found first, under
    this site and this order, so no file is read for another id."""
    order = _order(request.pack_site, order_id)
    sub = order.submissions.filter(public_id=proof_id).first()
    if sub is None:
        raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
    _limit(request, LINK_LIMIT)
    response = HttpResponse(private_files.read(sub.file_key), content_type=sub.content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = f'inline; filename="{PROOF_FILE_NAMES.get(sub.content_type, "proof")}"'
    return response


@router.post("/sites/{site_id}/pack/orders/{order_id}/approve/")
def order_approve(request, site_id: str, order_id: str, payload: VersionIn):
    _limit(request, WRITE_LIMIT)
    order = _order(request.pack_site, order_id)
    review.approve(request.account, request.pack_site, order.pk, state_version=payload.state_version)
    return detail(_order(request.pack_site, order_id))


@router.post("/sites/{site_id}/pack/orders/{order_id}/reject/")
def order_reject(request, site_id: str, order_id: str, payload: RejectIn):
    _limit(request, WRITE_LIMIT)
    order = _order(request.pack_site, order_id)
    review.reject(
        request.account, request.pack_site, order.pk, state_version=payload.state_version,
        reason_code=payload.reason_code, other_text=payload.other_text,
    )
    return detail(_order(request.pack_site, order_id))


@router.post("/sites/{site_id}/pack/orders/{order_id}/shipment/")
def order_ship(request, site_id: str, order_id: str, payload: ShipmentIn):
    _shipping_on()
    _limit(request, WRITE_LIMIT)
    order = _order(request.pack_site, order_id)
    fulfillment.record_shipment(
        request.account, request.pack_site, order.pk, state_version=payload.state_version,
        courier=payload.courier, courier_other_name=payload.courier_other_name,
        tracking_number=payload.tracking_number, shipped_on=payload.shipped_on,
    )
    return detail(_order(request.pack_site, order_id))


@router.post("/sites/{site_id}/pack/orders/{order_id}/shipment/correct/")
def order_correct_shipment(request, site_id: str, order_id: str, payload: ShipmentIn):
    _shipping_on()
    _limit(request, WRITE_LIMIT)
    order = _order(request.pack_site, order_id)
    fulfillment.correct_shipment(
        request.account, request.pack_site, order.pk, state_version=payload.state_version,
        courier=payload.courier, courier_other_name=payload.courier_other_name,
        tracking_number=payload.tracking_number, shipped_on=payload.shipped_on,
    )
    return detail(_order(request.pack_site, order_id))


@router.post("/sites/{site_id}/pack/orders/{order_id}/delivery/")
def order_deliver(request, site_id: str, order_id: str, payload: DeliveryIn):
    _shipping_on()
    _limit(request, WRITE_LIMIT)
    order = _order(request.pack_site, order_id)
    fulfillment.confirm_delivery(
        request.account, request.pack_site, order.pk, state_version=payload.state_version,
        delivered_on=payload.delivered_on,
    )
    return detail(_order(request.pack_site, order_id))


# --- The Subscriber's Santé registration work (ClickUp z8uq9meyqj) -----------------------------

REG_FILTERS = {
    "to_register": ("ready_to_register", "in_registration"),
    "registered": ("registered",),
    "all": ("ready_to_register", "in_registration", "registered"),
}
ENCODING_STATUSES = ("ready_to_register", "in_registration")  # the only statuses that show the details
NOTICE_STATES = {  # the owner's words for the email's state
    C.NOTICE_PENDING: "sending", C.NOTICE_SENT: "sent", C.NOTICE_FAILED: "retrying",
    C.NOTICE_GAVE_UP: "gave_up",
}


class StartIn(VersionIn):
    pass


class RegisteredIn(VersionIn):
    sante_member_id: str = ""
    assigned_username: object = "desired"  # "desired" | "alternate": the Santé username the Subscriber assigned


def email_status(reg):
    """The "account created" email's state, or None before it exists."""
    notice = getattr(reg, "registered_notice", None)
    if notice is None:
        return None
    return {
        "state": NOTICE_STATES[notice.status], "attempts": notice.attempts,
        "last_error_code": notice.last_error_code,
        "sent_at": notice.sent_at.isoformat() if notice.sent_at else None,
        "gave_up_at": notice.gave_up_at.isoformat() if notice.gave_up_at else None,
    }


def _encoding_details(reg):
    """Date of birth, usernames, delivery address and mobile, as they are now. What the retention
    job erased stays empty: nothing is read back from anywhere else."""
    _, address = registration._held_address(reg.pack_order, reg.member)
    return {
        "date_of_birth": reg.date_of_birth.isoformat() if reg.date_of_birth else None,
        "desired_username": reg.desired_username, "alternate_username": reg.alternate_username,
        "mobile": reg.member.mobile, "delivery_address": address,
        "details_erased": reg.details_purged_at is not None,
    }


def registration_row(reg):
    """The registration as the Subscriber sees it. The data-minimisation rule is here: the
    encoding details are added only while the row is being worked on, never on a registered row."""
    out = {
        "id": reg.member.public_id, "name": reg.member.full_name, "status": reg.status,
        "order_number": reg.pack_order.order_number, "state_version": reg.state_version,
        "status_entered_at": reg.status_entered_at.isoformat(),
        "sante_member_id": reg.sante_member_id if reg.status == "registered" else "",
        "registered_at": reg.registered_at.isoformat() if reg.registered_at else None,
        "email": email_status(reg),
    }
    if reg.status in ENCODING_STATUSES:
        out["details"] = _encoding_details(reg)
    return out


def _registration(site, member_id):
    reg = (
        SanteRegistration.objects.select_related("member", "pack_order", "registered_notice")
        .filter(site=site, member__public_id=member_id, status__in=REG_FILTERS["all"]).first()
    )
    if reg is None:
        raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
    return reg


@router.get("/sites/{site_id}/pack/registrations/")
def registrations_list(request, site_id: str, filter: str = "to_register"):
    rows = (
        SanteRegistration.objects.select_related("member", "pack_order", "registered_notice")
        .filter(site=request.pack_site, status__in=REG_FILTERS.get(filter, REG_FILTERS["to_register"]))
        .order_by("-status_entered_at", "-pk")[:LIST_MAX]
    )
    return {"registrations": [registration_row(r) for r in rows]}


@router.post("/sites/{site_id}/pack/registrations/{member_id}/start/")
def registration_start(request, site_id: str, member_id: str, payload: StartIn):
    _limit(request, WRITE_LIMIT)
    registration.start(
        review.subscriber_actor(request.account), request.pack_site, member_id,
        state_version=payload.state_version,
    )
    return registration_row(_registration(request.pack_site, member_id))


@router.post("/sites/{site_id}/pack/registrations/{member_id}/registered/")
def registration_registered(request, site_id: str, member_id: str, payload: RegisteredIn):
    _limit(request, WRITE_LIMIT)
    registration.mark_registered(
        review.subscriber_actor(request.account), request.pack_site, member_id,
        state_version=payload.state_version, sante_member_id=payload.sante_member_id,
        assigned_username=payload.assigned_username,
    )
    return registration_row(_registration(request.pack_site, member_id))
