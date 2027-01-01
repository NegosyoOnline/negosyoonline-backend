"""The Subscriber's Membership Pack order review (port of the pack-orders part of TWCinc's
negosyoonline_sante_pack/api.py), under /v1/sites/{site_id}/pack/orders/:

    GET  .../pack/orders/?filter=to_review|needs_attention|ready_to_ship|shipped|delivered|rejected_rts|rejected|all   -> {orders: [row]} newest 200
    GET  .../pack/orders/{order_id}/                      -> detail with submissions, decisions
    GET  .../pack/orders/{order_id}/proofs/{proof_id}/    -> the proof file itself
    POST .../pack/orders/{order_id}/approve/  {state_version}
    POST .../pack/orders/{order_id}/reject/   {state_version, reason_code, other_text?}
    POST .../pack/orders/{order_id}/shipment/          {state_version, courier, courier_other_name?, tracking_number, shipped_on?}
    POST .../pack/orders/{order_id}/shipment/correct/  (same body)
    POST .../pack/orders/{order_id}/delivery/          {state_version, delivered_on?}
    POST .../pack/orders/{order_id}/return/            {state_version}  (returned to sender; one-way, shipped and not delivered)
    POST .../pack/orders/{order_id}/contact/           {new_email?, new_mobile?} (at least one)  (the store side updates the order member's
                                                       email and mobile so they can sign in; 200 {email, mobile, email_state, mobile_state,
                                                       saved_message}; 422 nothing_to_change | same_contact | invalid fields; 409
                                                       contact_in_use | member_closed | order_shipped (shipped, delivered or returned); 404 order with no member; see members/recovery.py)
    POST .../pack/orders/{order_id}/onboarding-link/   (no body; emails the buyer's current email the secure onboarding link; 200 {sent, sent_to};
                                                       409 not_paid | complete | no_email | mobile_confirmed | no_store_host; 429; see onboarding_resume.py)
    POST .../pack/orders/{order_id}/address/           {state_version, receiver_name, receiver_mobile, line, province, city,
                                                       barangay, landmark, postal_code?, zip?}  (shipping details for a buyer who
                                                       gave none or an incomplete one; 200 = the order detail, which carries address_prefill while the
                                                       details are missing; 409 stale | address_on_file (complete details) |
                                                       wrong_status; 422 invalid_address with fields; see shipping_details.py)

and the Subscriber's Santé registration work (ClickUp z8uq9meyqj), keyed by the member's public id:

    GET  .../pack/registrations/?filter=to_register|registered|all -> {registrations: [row]} newest 200
    POST .../pack/registrations/{member_id}/start/       {state_version}  (T9, ready_to_register -> in_registration)
    POST .../pack/registrations/{member_id}/registered/  {state_version, assigned_username: desired|alternate|other,
                                                         other_username?, sante_member_id? (optional, old clients)}
                                                         (T11+, in_registration -> registered; one email to the member)

The encoding details (date of birth, usernames, delivery address, mobile, temp_password) are in a row only while
it is ready_to_register or in_registration. A registered row has the name, registered date and email status
(and a Santé member ID only when one was stored). No export of these fields exists.

The three shipment writes answer 404 while PACK_SHIPPING_ENABLED is off (filters ready_to_ship,
shipped and delivered and the read fields work regardless; `shipping_enabled` tells the dash).

Order ids are public ids; money is integer centavos. Every route is signed-in only and reaches its
site through site_for(account, site_id, template=SANTE), so a missing, removed, foreign or non-Santé
site answers 404; then the Billing-only rule (403 `billing_only`). While PACK_ENABLED is off every
route answers 404, signed in or not. A write with an old `state_version` answers 409 `stale`.

Activation cards (ClickUp z8uq9n2uth, apps/activation_cards; 404 while ACTIVATION_CARDS_ENABLED is off):

    POST .../pack/registrations/{member_id}/card/              (hold a card; only in_registration with none held,
                                                                409 card_not_needed when the buyer needs none)
    POST .../pack/registrations/{member_id}/card/not-working/  {card_id, confirm: true}
    POST .../pack/registrations/{member_id}/card/put-back/     {card_id, confirm: true}
    GET  .../pack/activation-cards/                            -> {counts, held, not_working}; never a PIN
    POST .../pack/activation-cards/load/                       {csv, confirm, packages?}
    POST .../pack/activation-cards/{card_id}/restore/          {confirm: true}

With the switch on a registration row carries `activation_card`; `needed` says whether the buyer needs a card
(apps/activation_cards/services.py) and its `pin` is only in an answer about one registration, for a held card
of a row in registration; `pin_unreadable` is true there when it cannot be read. Mark registered takes the held
card's `card_id` (missing or different: 409 `stale`) and `without_card: true` when a card is needed and none
is held. 409 `card_unreadable`: Get a card, Mark registered with that card held, and load.
"""
from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.accounts.api import signed_in
from apps.accounts.sessions import client_ip
from apps.activation_cards import loading, services as cards
from apps.activation_cards.api_schemas import CardIn, ConfirmIn, LoadIn
from apps.common import private_files
from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.members.contacts import mask
from apps.pack import constants as C, fulfillment, onboarding_resume, order_state, registered_notice, registration, resolution, review, shipping_details
from apps.pack.models import PackOrder, SanteRegistration
from apps.pack.owner_visible import owner_visible
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

WRITE_LIMIT = ("pack-write-acct", 60, 600)  # TWCinc's numbers
LINK_LIMIT = ("pack-link-acct", 120, 600)
LIST_MAX = 200
# Registration still to do for the order's member (the owner's "to_register" set, below).


FILTERS = {
    "to_review": Q(payment_status=C.PENDING_REVIEW), "rejected": Q(payment_status=C.REJECTED),
    "ready_to_ship": None,  # order_state.ready_to_ship_q(), built per call (it holds a subquery)
    "shipped": Q(shipment_recorded_at__isnull=False, delivery_confirmed_at__isnull=True, returned_at__isnull=True),
    "delivered": Q(delivery_confirmed_at__isnull=False),
    "needs_attention": None,  # order_state.needs_attention_q(), built per call
    # Rejected payments or orders returned to sender (RTS-ADDITIVE-GO).
    "rejected_rts": Q(payment_status=C.REJECTED) | Q(returned_at__isnull=False),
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


def card_site(request):
    """The activation card routes: 404 to everyone while the switch is off, then the Pack's own sign-in step."""
    if not cards.enabled():
        raise ApiError("not_found", "Not found.", status=404)
    return pack_site(request)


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


class ReturnIn(VersionIn):
    pass


class ContactIn(Schema):
    model_config = ConfigDict(extra="forbid")
    new_email: str = ""
    new_mobile: str = ""


class AddressIn(VersionIn):
    receiver_name: str = ""
    receiver_mobile: str = ""
    line: str = ""
    province: str = ""
    city: str = ""
    barangay: str = ""
    landmark: str = ""
    postal_code: str = ""
    zip: str = ""


class RegistrationEntryIn(Schema):
    model_config = ConfigDict(extra="forbid")
    date_of_birth: str = ""
    desired_username: str = ""
    alternate_username: str = ""
    delivery_address: dict | None = None
    state_version: int | None = None  # the registration's, from `registration_entry`; optional


def _shipping_on():
    if not settings.PACK_SHIPPING_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)


def _limit(account, scope):
    hit(scope[0], account.pk, limit=scope[1], window=scope[2])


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
        "item": C.item_of(order.package, order.contents), "contents": C.contents_word(order.contents),
        "sante_member_id": order.sante_member_id,
        "shipment_status": order.shipment_status,
        # The Needs attention card: verified, not returned, and registration pending or (not shipped, no address).
        "needs_attention": order_state.needs_attention(order),
        "registration_pending": order_state.registration_pending(order),
        "attention_reasons": order_state.attention_reasons(order),  # [{code: registration|address, label}]
        "missing_address": not order_state.has_delivery_details(order),
        "can_book": order_state.can_book(order),
        "returned_at": order.returned_at.isoformat() if order.returned_at else None,
        "shipping_enabled": settings.PACK_SHIPPING_ENABLED,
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
        "returned_at": order.returned_at.isoformat() if order.returned_at else None,
        "returned_by": order.returned_actor_label,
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


def _member_contact(order):
    m = order.member
    if m is None:
        return None
    return {"name": m.full_name, "email": m.email, "mobile": m.mobile, "email_state": m.email_state,
            "mobile_state": m.mobile_state,
            "has_signed_in": m.first_signed_in_at is not None,
            "can_update": order_state.contact_update_allowed(order)}


def detail(order):
    return {
        **row(order), "price_centavos": order.price_centavos, "currency": order.currency,
        "contact_mobile": order.contact_mobile,  # the buyer's full mobile, detail only (ORDERS-DIST-FULL-DETAILS); the list row keeps mobile_masked
        "contact_update_allowed": order_state.contact_update_allowed(order),  # false once shipped, delivered or returned (ORDERS-LOCAL-FEEDBACK-6)
        "member_contact": _member_contact(order),  # the member's full email and mobile now (ORDERS-LOCAL-FEEDBACK-5), None before a member exists
        "onboarding_link": onboarding_resume.availability(order),  # the "Email onboarding link" action (z8uq9mqc4b)
        "delivery_address": order.delivery_address,
        # What the Add shipping details form opens with, only while the order lacks complete details (z8uq9mt5z9).
        "address_prefill": (
            registration.address_prefill(order, order.member, name=order.buyer_name, mobile=order.contact_mobile)
            if not order_state.has_delivery_details(order) else {}
        ),
        # The "Fill in registration" entry (OWNER-REG-ENTRY, z8uq9mtbpw): None unless the owner may enter now.
        "registration_entry": registration.owner_entry(order),
        "rejection_lock_active": order.rejection_lock_active,
        "shipment": _shipment(order),
        "submissions": [_submission(s, order) for s in order.submissions.prefetch_related("decisions")],
        "events": [
            {
                "kind": e.kind, "old": e.old, "new": e.new, "actor_label": e.actor_label,
                "created_at": e.created_at.isoformat(),
            }
            for e in order.events.all()
        ],
        **_order_sponsor(order),  # {sponsor, source} (PACK-ORDER-SHOW-SPONSOR), detail only, never the list row
    }


def _order_sponsor(order):
    """The open order's Sponsor and Source, by the registration card's own rules, with or without a registration or
    a member (an unpaid order). Store side only, like the buyer's contact beside it. A member of another site is
    never a sponsor here."""
    from types import SimpleNamespace

    from apps.members import owner_link

    site = order.site
    buyer = order.member or SimpleNamespace(
        pk=-1, mobile=order.buyer_mobile, diamond_username="", referred_by=None, referred_by_id=None)
    legacy = buyer_legacy_rows(site, [buyer])
    source = order_source(order, order.member, owner_link.owner_of(site), legacy.get(buyer.pk), site=site)
    info = sponsor_diamonds(site, [buyer], {buyer.pk: source["sponsor"]}, legacy=legacy)[buyer.pk]
    username, name = info["sponsor_username"], info["sponsor_name"]
    member = source["sponsor"]
    if member is None and source["kind"] == "legacy_list" and username:
        member = _only_member_named(site, username)
    sponsor = None
    if username or name or member:
        sponsor = {"username": username, "name": name,
                   "mobile": (member.mobile or None) if member else None,
                   "email": (member.email or None) if member else None}
    return {"sponsor": sponsor, "source": _source_out(source, info)}


def _only_member_named(site, username):
    """The one member of this site the username belongs to (their claimed Legacy invite, or their referral
    username), or None when there is none or more than one: never a guess."""
    from apps.members.models import Member

    found = list(Member.objects.filter(
        Q(referral_username__iexact=username)
        | Q(distributor_invites__site=site, distributor_invites__username__iexact=username),
        site=site,
    ).distinct()[:2])
    return found[0] if len(found) == 1 else None


# The work of each route, shared with the owner's Santé Dashboard (apps/members/api_owner_orders.py):
# `account` is the Subscriber's Account, `actor_label` the audit label that replaces its email there.

def order_filter(name):
    """The Q of one filter key; an unknown key shows everything (as before)."""
    if name == "needs_attention":
        return order_state.needs_attention_q()
    if name == "ready_to_ship":
        return order_state.ready_to_ship_q()
    return FILTERS.get(name) or Q()


def list_orders(site, filter="all"):
    orders = (
        owner_visible(PackOrder.objects.select_related("member"))
        .filter(order_filter(filter), site=site)
        .annotate(registration_pending=order_state.pending_exists(),
                  registration_details_on_record=order_state.details_on_record_exists())
        .order_by("-created_at", "-pk")[:LIST_MAX]
    )
    return {"orders": [row(o) for o in orders]}


def order_out(site, order_id):
    order = _order(site, order_id)
    return {**detail(order), "registration": _order_registration(site, order)}


def proof_file(account, site, order_id, proof_id):
    """The file itself, to the Subscriber it belongs to only. The submission is found first, under
    this site and this order, so no file is read for another id."""
    order = _order(site, order_id)
    sub = order.submissions.filter(public_id=proof_id).first()
    if sub is None:
        raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
    _limit(account, LINK_LIMIT)
    response = HttpResponse(private_files.read(sub.file_key), content_type=sub.content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = f'inline; filename="{PROOF_FILE_NAMES.get(sub.content_type, "proof")}"'
    return response


def approve_order(account, site, order_id, state_version, actor_label=None):
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    review.approve(account, site, order.pk, state_version=state_version, actor_label=actor_label)
    return detail(_order(site, order_id))


def reject_order(account, site, order_id, state_version, reason_code, other_text, actor_label=None):
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    review.reject(
        account, site, order.pk, state_version=state_version, reason_code=reason_code,
        other_text=other_text, actor_label=actor_label,
    )
    return detail(_order(site, order_id))


def ship_order(account, site, order_id, payload, actor_label=None):
    _shipping_on()
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    fulfillment.record_shipment(
        account, site, order.pk, state_version=payload.state_version,
        courier=payload.courier, courier_other_name=payload.courier_other_name,
        tracking_number=payload.tracking_number, shipped_on=payload.shipped_on, actor_label=actor_label,
    )
    return detail(_order(site, order_id))


def correct_order_shipment(account, site, order_id, payload, actor_label=None):
    _shipping_on()
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    fulfillment.correct_shipment(
        account, site, order.pk, state_version=payload.state_version,
        courier=payload.courier, courier_other_name=payload.courier_other_name,
        tracking_number=payload.tracking_number, shipped_on=payload.shipped_on, actor_label=actor_label,
    )
    return detail(_order(site, order_id))


def deliver_order(account, site, order_id, state_version, delivered_on, actor_label=None):
    _shipping_on()
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    fulfillment.confirm_delivery(
        account, site, order.pk, state_version=state_version, delivered_on=delivered_on, actor_label=actor_label,
    )
    return detail(_order(site, order_id))


def return_order(account, site, order_id, state_version, actor_label=None):
    _shipping_on()
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    fulfillment.mark_returned(account, site, order.pk, state_version=state_version, actor_label=actor_label)
    return detail(_order(site, order_id))


def add_order_address(account, site, order_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    kind, ref, label = review.subscriber_actor(account, actor_label)
    shipping_details.add_for_buyer(
        site, order, state_version=payload.state_version, data={k: getattr(payload, k) for k in shipping_details.FIELDS},
        actor_type=kind, actor_ref=ref, actor_label=label,
    )
    return detail(_order(site, order_id))


def update_order_contact(account, site, order_id, payload, actor_label=None, ip=None):
    """The member's email and mobile, set by the store side (ORDERS-LOCAL-FEEDBACK-5); see members/recovery.py."""
    from apps.members import recovery

    order = _order(site, order_id)
    kind, ref, label = review.subscriber_actor(account, actor_label)
    return recovery.update_order_member_contact(
        site, order, new_mobile=payload.new_mobile, new_email=payload.new_email,
        actor_type=kind, actor_ref=ref, actor_label=label, ip=ip)


def enter_registration(account, site, order_id, payload, actor_label=None):
    """The owner types in the Santé details a member sent them (OWNER-REG-ENTRY); see registration.submit_owner_details."""
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    registration.submit_owner_details(
        site, order, actor=review.subscriber_actor(account, actor_label),
        date_of_birth=payload.date_of_birth, desired_username=payload.desired_username,
        alternate_username=payload.alternate_username, delivery_address=payload.delivery_address,
        state_version=payload.state_version,
    )
    return order_out(site, order_id)


def send_onboarding_link(account, site, order_id, actor_label=None):
    """Emails the buyer the secure onboarding link for this paid order (z8uq9mqc4b); see onboarding_resume.py."""
    _limit(account, WRITE_LIMIT)
    order = _order(site, order_id)
    kind, ref, label = review.subscriber_actor(account, actor_label)
    return onboarding_resume.send_for_owner(site, order, actor_type=kind, actor_ref=ref, actor_label=label)


@router.get("/sites/{site_id}/pack/orders/")
def orders_list(request, site_id: str, filter: str = "all"):
    return list_orders(request.pack_site, filter)


@router.get("/sites/{site_id}/pack/orders/{order_id}/")
def order_detail(request, site_id: str, order_id: str):
    return order_out(request.pack_site, order_id)


@router.get("/sites/{site_id}/pack/orders/{order_id}/proofs/{proof_id}/")
def order_proof(request, site_id: str, order_id: str, proof_id: str):
    return proof_file(request.account, request.pack_site, order_id, proof_id)


@router.post("/sites/{site_id}/pack/orders/{order_id}/approve/")
def order_approve(request, site_id: str, order_id: str, payload: VersionIn):
    return approve_order(request.account, request.pack_site, order_id, payload.state_version)


@router.post("/sites/{site_id}/pack/orders/{order_id}/reject/")
def order_reject(request, site_id: str, order_id: str, payload: RejectIn):
    return reject_order(
        request.account, request.pack_site, order_id, payload.state_version, payload.reason_code, payload.other_text,
    )


@router.post("/sites/{site_id}/pack/orders/{order_id}/shipment/")
def order_ship(request, site_id: str, order_id: str, payload: ShipmentIn):
    return ship_order(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/orders/{order_id}/shipment/correct/")
def order_correct_shipment(request, site_id: str, order_id: str, payload: ShipmentIn):
    return correct_order_shipment(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/orders/{order_id}/return/")
def order_return(request, site_id: str, order_id: str, payload: ReturnIn):
    return return_order(request.account, request.pack_site, order_id, payload.state_version)


@router.post("/sites/{site_id}/pack/orders/{order_id}/address/")
def order_address(request, site_id: str, order_id: str, payload: AddressIn):
    return add_order_address(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/orders/{order_id}/contact/")
def order_contact(request, site_id: str, order_id: str, payload: ContactIn):
    return update_order_contact(request.account, request.pack_site, order_id, payload, ip=client_ip(request))


@router.post("/sites/{site_id}/pack/orders/{order_id}/onboarding-link/")
def order_onboarding_link(request, site_id: str, order_id: str):
    return send_onboarding_link(request.account, request.pack_site, order_id)


@router.post("/sites/{site_id}/pack/orders/{order_id}/registration-entry/")
def order_registration_entry(request, site_id: str, order_id: str, payload: RegistrationEntryIn):
    return enter_registration(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/orders/{order_id}/delivery/")
def order_deliver(request, site_id: str, order_id: str, payload: DeliveryIn):
    return deliver_order(request.account, request.pack_site, order_id, payload.state_version, payload.delivered_on)


# --- The Subscriber's Xendit payment problems (ClickUp z8uq9mbbkk) ------------------------------
#
#    GET  .../pack/payment-problems/ -> {count, cards: [card]}  (xendit_mismatch orders and unresolved late payments)
#    POST .../pack/payment-problems/{order_id}/recheck/ {state_version, reason}
#    POST .../pack/payment-problems/{order_id}/accept/  {state_version, reason}               (wrong amount only)
#    POST .../pack/payment-problems/{order_id}/contact/ {state_version, reason, new_mobile?, new_email?}  (contact only)
#    POST .../pack/payment-problems/{order_id}/close/   {state_version, reason, outcome: refunded|not_collected,
#                                                        xendit_reference, event_id?}  (event_id: a late payment, refunded only)
# Each action answers {action, case, order_id, payment_status, resolved, count} (recheck adds `outcome`).
# 404 other site / unknown; 409 stale | wrong_status | wrong_case | contact_conflict | contact_in_use;
# 400 reason_required | reference_required | invalid_outcome; 422 invalid_contact | nothing_to_change; 503 xendit_unavailable.

class ProblemIn(VersionIn):
    reason: str = ""


class ProblemContactIn(ProblemIn):
    new_mobile: str = ""
    new_email: str = ""


class ProblemCloseIn(ProblemIn):
    outcome: str = ""
    xendit_reference: str = ""
    event_id: int | None = None


def _problem_answer(site, result):
    return {**result, "count": resolution.list_problems(site)["count"]}


# The work of each route, shared with the owner's Santé Dashboard (apps/members/api_owner_orders.py).

def problem_recheck(account, site, order_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    return _problem_answer(site, resolution.recheck(
        account, site, order_id, state_version=payload.state_version, reason=payload.reason, actor_label=actor_label,
    ))


def problem_accept(account, site, order_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    return _problem_answer(site, resolution.accept(
        account, site, order_id, state_version=payload.state_version, reason=payload.reason, actor_label=actor_label,
    ))


def problem_contact(account, site, order_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    return _problem_answer(site, resolution.fix_contact(
        account, site, order_id, state_version=payload.state_version, reason=payload.reason,
        new_mobile=payload.new_mobile, new_email=payload.new_email, actor_label=actor_label,
    ))


def problem_close(account, site, order_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    return _problem_answer(site, resolution.close(
        account, site, order_id, state_version=payload.state_version, reason=payload.reason,
        outcome=payload.outcome, xendit_reference=payload.xendit_reference, event_id=payload.event_id,
        actor_label=actor_label,
    ))


@router.get("/sites/{site_id}/pack/payment-problems/")
def payment_problems(request, site_id: str):
    return resolution.list_problems(request.pack_site)


@router.post("/sites/{site_id}/pack/payment-problems/{order_id}/recheck/")
def payment_problem_recheck(request, site_id: str, order_id: str, payload: ProblemIn):
    return problem_recheck(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/payment-problems/{order_id}/accept/")
def payment_problem_accept(request, site_id: str, order_id: str, payload: ProblemIn):
    return problem_accept(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/payment-problems/{order_id}/contact/")
def payment_problem_contact(request, site_id: str, order_id: str, payload: ProblemContactIn):
    return problem_contact(request.account, request.pack_site, order_id, payload)


@router.post("/sites/{site_id}/pack/payment-problems/{order_id}/close/")
def payment_problem_close(request, site_id: str, order_id: str, payload: ProblemCloseIn):
    return problem_close(request.account, request.pack_site, order_id, payload)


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
    assigned_username: object = "desired"  # "desired" | "alternate" | "other": the Santé username the Subscriber assigned
    other_username: object = ""  # the name typed for "other" only
    without_card: bool = False  # "Registered without a card from the list" (activation cards)
    card_id: str | None = None  # the activation card the screen shows, when one is held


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
    """Date of birth, usernames, delivery address, mobile and the temporary password (the mobile in the
    email's format, registered_notice.format_mobile: ClickUp z8uq9mrmcz), as they are now. What the retention
    job erased stays empty: nothing is read back from anywhere else."""
    _, address = registration._held_address(reg.pack_order, reg.member)
    return {
        "date_of_birth": reg.date_of_birth.isoformat() if reg.date_of_birth else None,
        "desired_username": reg.desired_username, "alternate_username": reg.alternate_username,
        "mobile": reg.member.mobile, "temp_password": registered_notice.format_mobile(reg.member.mobile),
        "delivery_address": address,
        "details_erased": reg.details_purged_at is not None,
    }


_NO_DIAMOND = {"sponsor_username": None, "sponsor_name": None, "diamond_username": None, "diamond_name": None}


def buyer_legacy_rows(site, members):
    """{member pk: the buyer's OWN legacy DistributorInvite on this site} (ClickUp z8uq9mrbmj, ruling
    LEGACY-DIAMOND-FROM-SUBSCRIBER-LIST). First the row claimed by the buyer, else the unclaimed row with the buyer's
    E.164 mobile (site+mobile is unique: at most one). Rank and type never filter; a name is never matched. Two
    queries for the whole list."""
    from apps.members.models import DistributorInvite

    members = list(members)
    out = {}
    if not members:
        return out
    for i in DistributorInvite.objects.filter(site=site, claimed_member_id__in=[m.pk for m in members]).order_by("pk"):
        out[i.claimed_member_id] = i
    by_mobile = {m.mobile: m for m in members if m.mobile and m.pk not in out}
    if by_mobile:
        for i in DistributorInvite.objects.filter(site=site, claimed_member__isnull=True, mobile__in=list(by_mobile)):
            out[by_mobile[i.mobile].pk] = i
    return out


def sponsor_diamonds(site, members, sponsors=None, legacy=None, blank_diamond=()):
    """{member pk: {sponsor_username, sponsor_name, diamond_username, diamond_name}} for the registration
    cards (ClickUp z8uq9mqwt1). Sponsor = the buyer's referred_by. If the sponsor's own Legacy invite has rank
    diamond_ed the sponsor is the Diamond; else the invite's diamond_username, its name looked up as
    api_distributors._names does (invite full_name by lower username, same site). Unknown stays None: never
    guessed. A fixed number of queries for the whole list. `sponsors` ({member pk: sponsor Member or None}) replaces
    the buyer's referred_by: a funnel order's sponsor is the funnel's (ORDER-REG-SHOW-SOURCE, source_of).
    `legacy` ({member pk: the buyer's own invite}, buyer_legacy_rows) wins over the sponsor: its sponsor_username and
    diamond_username are the card's. `blank_diamond` (member pks) = the store-owner fallback: no Diamond."""
    from django.db.models.functions import Lower

    from apps.members.models import DistributorInvite

    if sponsors is None:
        sponsors = {m.pk: m.referred_by for m in members if m.referred_by_id}
    legacy = legacy or {}
    sponsors = {pk: sp for pk, sp in sponsors.items() if sp is not None and pk not in legacy}
    out = {m.pk: dict(_NO_DIAMOND) for m in members}
    if legacy:
        wanted_legacy = set()
        for i in legacy.values():
            wanted_legacy.update(u.lower() for u in (i.sponsor_username, i.diamond_username) if u)
            if i.rank == "diamond_ed":
                wanted_legacy.add(i.username.lower())
        lnames = {}
        if wanted_legacy:
            found = DistributorInvite.objects.annotate(low=Lower("username")).filter(site=site, low__in=wanted_legacy)
            lnames = dict(found.values_list("low", "full_name"))
        for pk, i in legacy.items():
            info = out[pk]
            if i.sponsor_username:
                info["sponsor_username"] = i.sponsor_username
                info["sponsor_name"] = lnames.get(i.sponsor_username.lower()) or None
            diamond = i.diamond_username or (i.username if i.rank == "diamond_ed" else "")
            if diamond:
                info["diamond_username"] = diamond
                info["diamond_name"] = lnames.get(diamond.lower()) or None
    if not sponsors:
        for pk in blank_diamond:
            out[pk]["diamond_username"] = out[pk]["diamond_name"] = None
        _own_diamonds(site, members, legacy, out)
        return out
    sponsor_pks = {s.pk for s in sponsors.values()}
    invites = {
        i.claimed_member_id: i
        for i in DistributorInvite.objects.filter(site=site, claimed_member_id__in=sponsor_pks).order_by("-pk")
    }
    wanted = {i.diamond_username.lower() for i in invites.values() if i.diamond_username and i.rank != "diamond_ed"}
    names = {}
    if wanted:
        found = DistributorInvite.objects.annotate(low=Lower("username")).filter(site=site, low__in=wanted)
        names = dict(found.values_list("low", "full_name"))
    for pk, sponsor in sponsors.items():
        invite = invites.get(sponsor.pk)
        info = out[pk]
        info["sponsor_username"] = (invite.username if invite else None) or sponsor.referral_username or None
        info["sponsor_name"] = (invite.full_name if invite else "") or sponsor.full_name or None
        if invite is None:
            continue
        if invite.rank == "diamond_ed":
            info["diamond_username"] = invite.username
            info["diamond_name"] = info["sponsor_name"]
        elif invite.diamond_username:
            info["diamond_username"] = invite.diamond_username
            info["diamond_name"] = names.get(invite.diamond_username.lower()) or None
    for pk in blank_diamond:
        out[pk]["diamond_username"] = out[pk]["diamond_name"] = None
    _own_diamonds(site, members, legacy, out)
    return out


def _own_diamonds(site, members, legacy, out):
    """A buyer's own Member.diamond_username (the owner set it, z8uq9mtbrq) is the card's Diamond, before the derived one. A buyer
    with a Legacy invite keeps the invite's values. One more query, only when a buyer has one set."""
    from django.db.models.functions import Lower

    from apps.members.models import DistributorInvite

    own = {m.pk: m.diamond_username for m in members if m.diamond_username and m.pk not in legacy}
    if not own:
        return
    low = {u.lower() for u in own.values()}
    names = dict(DistributorInvite.objects.annotate(low=Lower("username")).filter(site=site, low__in=low).values_list("low", "full_name"))
    for pk, username in own.items():
        out[pk]["diamond_username"] = username
        out[pk]["diamond_name"] = names.get(username.lower()) or None


_SWITCH_KINDS = (C.EVENT_AFFILIATE_UPGRADED, C.EVENT_AFFILIATE_UPGRADE_REVERTED)


def registration_queryset():
    """The registrations with everything the card needs, a fixed number of queries for any list: the order's
    funnel visits (first touch first) with their referrer, and the order's affiliate-upgrade events."""
    from django.db.models import Prefetch

    from apps.pack.models import PackOrderEvent, PackVisit

    return SanteRegistration.objects.select_related(
        "member__referred_by", "pack_order__referred_by", "registered_notice"
    ).prefetch_related(
        Prefetch("pack_order__visits", queryset=PackVisit.objects.select_related("referrer").order_by("pk"), to_attr="source_visits"),
        Prefetch("pack_order__events", queryset=PackOrderEvent.objects.filter(kind__in=_SWITCH_KINDS), to_attr="source_switches"),
    )


def source_of(reg, owner=None, legacy=None):
    """Where this registration's order came from, and whose sponsor it counts (ORDER-REG-SHOW-SOURCE). Only what
    the data records, never a guess:
    - an order with a linked PackVisit came through a funnel (the Membership Pack page or the Upgrade Sale); the
      funnel sponsor is PackOrder.referred_by (first-touch ref copied from the visit), else that visit's referrer;
      no sponsor = the store's own link. The funnel sponsor drives the Distributor username and the Diamond.
    - else an upgrade event on the order (apps/pack/upgrade.py) records that a signed-in affiliate placed it:
      "Logged-in member"; the buyer's own referred_by sponsors it.
      The funnel named is the order's own, else Upgrade Sale for package A or B, else the visit's (C.funnel_key).
    - with no linked visit, an order that carries its funnel names it ("Funnel, <name>", or after "Logged-in
      member"); the sponsor is the buyer's referred_by.
    - else "Source not recorded"; the buyer's referred_by stays the sponsor.
    - the buyer's own legacy subscriber row (`legacy`, ClickUp z8uq9mrbmj) wins over all of these: "Legacy subscriber list".
    - with no such row, a sponsor that is only the store-owner fallback (`owner`: the sponsor is the site's owner,
      no visit has a referrer, no upgrade event) is "Store owner (no referral link)", no Diamond; the owner's own
      ?ref= link (a visit whose referrer is the owner) is not the fallback.
    Returns {kind, label, funnel, sponsor (Member or None, internal)}."""
    return order_source(reg.pack_order, reg.member, owner, legacy)


def order_source(order, member, owner=None, legacy=None, site=None):
    """source_of for an order, with or without a registration. `member` None (an unpaid order) has no sponsor of
    their own, so the order's referred_by stands in. `site`, when given, drops a sponsor of another site."""
    if legacy is not None:
        return {"kind": "legacy_list", "funnel": "", "sponsor": None, "label": "Legacy subscriber list"}
    src = _source_of(order, member, site)
    if owner is not None and src["sponsor"] is not None and src["sponsor"].pk == owner.pk and src["kind"] in ("not_recorded", "funnel", "funnel_link"):
        visits = getattr(order, "source_visits", None)
        if visits is None:
            visits = list(order.visits.all())
        if not any(v.referrer_id for v in visits):
            return {"kind": "store_owner", "funnel": src["funnel"], "sponsor": src["sponsor"], "label": "Store owner (no referral link)"}
    return src


def _source_of(order, member, site=None):
    def ours(sponsor):
        return sponsor if sponsor is None or site is None or sponsor.site_id == site.pk else None

    names = dict(C.FUNNEL_CHOICES)
    visits = getattr(order, "source_visits", None)
    visits = list(order.visits.order_by("pk").select_related("referrer")) if visits is None else visits
    if visits:
        first = visits[0]
        sponsor = ours(order.referred_by) or next((ours(v.referrer) for v in visits if v.referrer_id), None)
        funnel = names[C.funnel_key(order.funnel, order.package, first.funnel)]
        if sponsor is None:
            return {"kind": "funnel_store", "funnel": funnel, "sponsor": None, "label": "Funnel (store link)" + (f", {funnel}" if funnel else "")}
        return {"kind": "funnel_link", "funnel": funnel, "sponsor": sponsor, "label": None}  # the label names the sponsor as the card shows it
    own = ours(member.referred_by if member is not None else order.referred_by)
    switches = getattr(order, "source_switches", None)
    if switches is None:
        switches = list(order.events.filter(kind__in=_SWITCH_KINDS))
    funnel = names.get(order.funnel, "")  # the funnel the order itself carries, with no visit linked to it
    if switches:
        label = "Logged-in member" + (f", {funnel}" if funnel else "")
        return {"kind": "logged_in", "funnel": funnel, "sponsor": own, "label": label}
    if funnel:
        return {"kind": "funnel", "funnel": funnel, "sponsor": own, "label": f"Funnel, {funnel}"}
    return {"kind": "not_recorded", "funnel": "", "sponsor": own, "label": "Source not recorded"}


def split_name(full_name):
    """(first, last) of the one full name the member gave (the data holds no separate fields): the last word is the
    last name, everything before it the first name; one word is a first name only."""
    parts = (full_name or "").split()
    return (" ".join(parts[:-1]), parts[-1]) if len(parts) > 1 else (parts[0] if parts else "", "")


def _source_out(source, info):
    """The source as shown, `info` being the sponsor_diamonds entry of the same buyer."""
    label = source["label"]
    if label is None:  # a funnel order with a sponsor: "Funnel (link of <username> - <name>)", the names as the Distributor username row has them
        who = " - ".join(v for v in (info["sponsor_username"], info["sponsor_name"]) if v)
        label = f"Funnel (link of {who})" + (f", {source['funnel']}" if source["funnel"] else "")
    return {"kind": source["kind"], "label": label, "funnel": source["funnel"]}


def registration_row(reg, diamonds=None, source=None, card=None):
    """The registration as the Subscriber sees it. The data-minimisation rule is here: the
    encoding details are added only while the row is being worked on, never on a registered row."""
    legacy = None
    if source is None:
        from apps.members import owner_link

        legacy = buyer_legacy_rows(reg.site, [reg.member])
        source = source_of(reg, owner_link.owner_of(reg.site), legacy.get(reg.member_id))
    if diamonds is None:
        diamonds = sponsor_diamonds(
            reg.site, [reg.member], {reg.member_id: source["sponsor"]}, legacy=legacy,
            blank_diamond=[reg.member_id] if source["kind"] == "store_owner" else ())
    first, last = split_name(reg.member.full_name)
    out = {
        **diamonds.get(reg.member_id, _NO_DIAMOND), "first_name": first, "last_name": last,
        "id": reg.member.public_id, "name": reg.member.full_name, "status": reg.status,
        "order_number": reg.pack_order.order_number, "state_version": reg.state_version,
        "status_entered_at": reg.status_entered_at.isoformat(),
        "sante_member_id": reg.sante_member_id if reg.status == "registered" else "",
        "registered_at": reg.registered_at.isoformat() if reg.registered_at else None,
        "email": email_status(reg),
        # Display only (ClickUp z8uq9mt8kh): the form is submitted before the codes, so a row may be for a buyer who has
        # not verified yet. Start stays allowed either way. mobile_verified has step()'s meaning: state is not "pending".
        "email_verified": reg.member.email_state == "verified",
        "mobile_verified": reg.member.mobile_state != "pending",
        "source": _source_out(source, diamonds.get(reg.member_id, _NO_DIAMOND)),
    }
    if reg.status in ENCODING_STATUSES:
        out["details"] = _encoding_details(reg)
        out["buyer_email"] = reg.member.email or reg.pack_order.buyer_email or None  # personal data: only while the row is worked on, like the details
    if card is not None:
        out["activation_card"] = card
    return out


@sensitive_variables()
def _one_row(reg):
    """registration_row for an answer about ONE registration: the only one that may carry a card's PIN."""
    card = cards.blocks(reg.site, [reg], with_pin=True)[reg.pk] if cards.enabled() else None
    return registration_row(reg, card=card)


def _order_registration(site, order):
    """This order's registration as registration_row shows it (same data-minimisation), or None."""
    reg = (
        registration_queryset()
        .filter(site=site, pack_order=order, status__in=REG_FILTERS["all"]).order_by("-pk").first()
    )
    return _one_row(reg) if reg is not None else None


def _registration(site, member_id):
    reg = (
        registration_queryset()
        .filter(site=site, member__public_id=member_id, status__in=REG_FILTERS["all"]).first()
    )
    if reg is None:
        raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
    return reg


def list_registrations(site, filter="to_register"):
    rows = (
        registration_queryset()
        .filter(site=site, status__in=REG_FILTERS.get(filter, REG_FILTERS["to_register"]))
        .order_by("-status_entered_at", "-pk")[:LIST_MAX]
    )
    rows = list(rows)
    from apps.members import owner_link

    owner = owner_link.owner_of(site)
    legacy = buyer_legacy_rows(site, [r.member for r in rows])
    sources = {r.member_id: source_of(r, owner, legacy.get(r.member_id)) for r in rows}
    diamonds = sponsor_diamonds(
        site, [r.member for r in rows], {pk: src["sponsor"] for pk, src in sources.items()}, legacy=legacy,
        blank_diamond=[pk for pk, src in sources.items() if src["kind"] == "store_owner"])
    blocks = cards.blocks(site, rows) if cards.enabled() else {}  # no PIN in a list
    return {"registrations": [
        registration_row(r, diamonds, sources[r.member_id], card=blocks.get(r.pk)) for r in rows
    ]}


def start_registration(account, site, member_id, state_version, actor_label=None):
    _limit(account, WRITE_LIMIT)
    registration.start(
        review.subscriber_actor(account, actor_label), site, member_id, state_version=state_version,
    )
    return _one_row(_registration(site, member_id))


def finish_registration(account, site, member_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    registration.mark_registered(
        review.subscriber_actor(account, actor_label), site, member_id,
        state_version=payload.state_version, sante_member_id=payload.sante_member_id,
        assigned_username=payload.assigned_username, other_username=payload.other_username,
        without_card=payload.without_card, card_id=payload.card_id or "",
    )
    return _one_row(_registration(site, member_id))


# --- Activation cards (ClickUp z8uq9n2uth) ------------------------------------------------------

def _card_row(reg):
    """The answer of a card route: the registration's row, whatever its status."""
    return _one_row(registration_queryset().get(pk=reg.pk))


def get_card(account, site, member_id, actor_label=None):
    _limit(account, WRITE_LIMIT)
    return _card_row(cards.get_card(review.subscriber_actor(account, actor_label), site, member_id))


def card_not_working(account, site, member_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    actor = review.subscriber_actor(account, actor_label)
    return _card_row(cards.not_working(actor, site, member_id, payload.card_id, payload.confirm))


def card_put_back(account, site, member_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    actor = review.subscriber_actor(account, actor_label)
    return _card_row(cards.put_back(actor, site, member_id, payload.card_id, payload.confirm))


@sensitive_variables()
def load_cards(account, site, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    return loading.load(
        site, payload.csv, confirm=payload.confirm, packages=payload.packages,
        actor=review.subscriber_actor(account, actor_label),
    )


def restore_card(account, site, card_id, payload, actor_label=None):
    _limit(account, WRITE_LIMIT)
    cards.restore(review.subscriber_actor(account, actor_label), site, card_id, payload.confirm)
    return cards.summary(site)


@router.get("/sites/{site_id}/pack/registrations/")
def registrations_list(request, site_id: str, filter: str = "to_register"):
    return list_registrations(request.pack_site, filter)


@router.post("/sites/{site_id}/pack/registrations/{member_id}/start/")
def registration_start(request, site_id: str, member_id: str, payload: StartIn):
    return start_registration(request.account, request.pack_site, member_id, payload.state_version)


@router.post("/sites/{site_id}/pack/registrations/{member_id}/registered/")
def registration_registered(request, site_id: str, member_id: str, payload: RegisteredIn):
    return finish_registration(request.account, request.pack_site, member_id, payload)


@router.post("/sites/{site_id}/pack/registrations/{member_id}/card/", auth=card_site)
def registration_card(request, site_id: str, member_id: str):
    return get_card(request.account, request.pack_site, member_id)


@router.post("/sites/{site_id}/pack/registrations/{member_id}/card/not-working/", auth=card_site)
def registration_card_not_working(request, site_id: str, member_id: str, payload: CardIn):
    return card_not_working(request.account, request.pack_site, member_id, payload)


@router.post("/sites/{site_id}/pack/registrations/{member_id}/card/put-back/", auth=card_site)
def registration_card_put_back(request, site_id: str, member_id: str, payload: CardIn):
    return card_put_back(request.account, request.pack_site, member_id, payload)


@router.get("/sites/{site_id}/pack/activation-cards/", auth=card_site)
def activation_cards(request, site_id: str):
    return cards.summary(request.pack_site)


@router.post("/sites/{site_id}/pack/activation-cards/load/", auth=card_site)
@sensitive_post_parameters()
@sensitive_variables()
def activation_cards_load(request, site_id: str, payload: LoadIn):
    return load_cards(request.account, request.pack_site, payload)


@router.post("/sites/{site_id}/pack/activation-cards/{card_id}/restore/", auth=card_site)
def activation_cards_restore(request, site_id: str, card_id: str, payload: ConfirmIn):
    return restore_card(request.account, request.pack_site, card_id, payload)
