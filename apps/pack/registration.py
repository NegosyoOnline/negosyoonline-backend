"""Santé registration up to the member signing in (port of TWCinc's negosyoonline_sante_pack/
registration.py). Only the edges that end with the member's own sign-in are carried: T1 at
placement, T3 or T4 when the buyer gives their details (T13 when a later slice asks again), T8
when the Subscriber approves the payment, and T24 is listed so the table stays TWCinc's. Nothing
here reads another site's rows. The Subscriber's registration workflow is a later slice."""
import re

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.activation_cards import services as cards
from apps.billing import services as billing
from apps.common.errors import ApiError
from apps.common.phones import is_ph_mobile, normalise_mobile
from apps.members import contacts, referral, services as member_services, types as member_types
from apps.pack import address_zip, constants as C, notices, order_state, records, registration_rules as rules
from apps.pack.models import (
    PackAgreementAcceptance, PackOrder, PackRegisteredNotice, SanteRegistration, SanteRegistrationEvent,
)

READY = "ready_target"
EDGES = {  # edge: (from status or tuple, to status or READY)
    "T1": (None, "awaiting_buyer_details"),
    "T3": ("awaiting_buyer_details", "waiting_for_accept"),
    "T4": ("awaiting_buyer_details", "ready_to_register"),
    "T8": ("waiting_for_accept", "ready_to_register"),
    "T9": ("ready_to_register", "in_registration"),
    "T11+": ("in_registration", "registered"),
    "T13": ("needs_buyer_action", READY),
    "T24": (("waiting_for_accept", "ready_to_register", "in_registration", "retry_wait"), "needs_buyer_action"),
}
SYSTEM = ("system", None, "")

WRONG_STATUS_MESSAGE = "This action is not available for this registration now."
DELIVERY_NAME_ERROR = "Enter the receiver's full name."
DELIVERY_FIELD_ERRORS = {
    "line": "Enter the address.", "province": "Select the province.",
    "city": "Select the city or municipality.", "barangay": "Select the barangay.",
    "landmark": "Enter a landmark, like the barangay hall.",
}
TERMS_ERROR = "Please agree to the Santé Membership Terms to continue."
ZIP_UNCONFIRMED = (
    "We could not confirm the ZIP code for your delivery address. Please contact the store."
)


def past_deletion_point(site_id):
    """Whether the site's data is due for deletion: the registration is then closed to every
    action, whether or not the purge has run yet (ClickUp z8uq9mep8p). A read error counts as
    closed. A reactivated site has no point, so it is open again."""
    try:
        return billing.deletion_reached(site_id)
    except Exception:
        return True


def refuse_after_point(site_id):
    if past_deletion_point(site_id):
        raise ApiError("not_found", "Not found.", status=404)


def _wrong_status():
    return ApiError("wrong_status", WRONG_STATUS_MESSAGE, status=409)


def _event(reg, edge, from_status, to_status, *, actor, reason_code="", note=""):
    kind, ref, label = actor
    return SanteRegistrationEvent.objects.create(
        site_id=reg.site_id, registration=reg, edge=edge, from_status=from_status or "",
        to_status=to_status, reason_code=reason_code, note=note, actor_type=kind, actor_ref=ref,
        actor_label=label,
    )


def activate(order, now=None):
    """T1 at placement (direct, with its first proof). Idempotent."""
    now = now or timezone.now()
    reg, created = SanteRegistration.objects.get_or_create(
        site_id=order.site_id, member_id=order.member_id,
        defaults={"pack_order": order, "status": "awaiting_buyer_details", "status_entered_at": now},
    )
    if created:
        _event(reg, "T1", None, "awaiting_buyer_details", actor=SYSTEM)
    return reg


OPEN_STATUSES = ("awaiting_buyer_details", "needs_buyer_action")  # the buyer's details form is still open


def _qualifying_orders(member):
    """The member's paid (C.PAYMENT_OK, so never rejected), not returned orders whose registration is not done:
    no SanteRegistration row, or one still open. Shipping state does not matter (ClickUp z8uq9mt9yx). One query."""
    not_open = SanteRegistration.objects.filter(
        site_id=OuterRef("site_id"), member_id=OuterRef("member_id")
    ).exclude(status__in=OPEN_STATUSES)
    return PackOrder.objects.filter(
        site_id=member.site_id, member=member, payment_status__in=C.PAYMENT_OK, returned_at__isnull=True,
    ).exclude(Exists(not_open))


def registration_required(member):
    """The one rule for "this member must fill the Santé form right after signing in" (ClickUp z8uq9mt9yx):
    not an affiliate, a paid Membership Pack or Upgrade Sale order that is not returned, the site not past its
    deletion point, and the registration not done. False for a member with no such order (a non-Santé site
    has none). One query for the common case; the deletion point is read only when an order qualifies."""
    if member is None or member_types.is_affiliate(member):
        return False
    return _qualifying_orders(member).exists() and not past_deletion_point(member.site_id)


def ensure_registration(member):
    """On-demand T1 for a qualifying paid order that has no registration row (older, shipped or otherwise
    row-less orders such as SMP00020): `activate` on the member's earliest such order. Idempotent: it never
    makes a second row or event. Returns the member's row, or None when the member needs none."""
    if member is None or member_types.is_affiliate(member):
        return None
    reg = SanteRegistration.objects.filter(site_id=member.site_id, member=member).select_related("pack_order").first()
    if reg is not None:
        return reg
    order = _qualifying_orders(member).order_by("created_at", "pk").first()
    if order is None or past_deletion_point(order.site_id):
        return None
    with transaction.atomic():
        return activate(order)


def _payment_ok(reg):
    return reg.pack_order.payment_status in C.PAYMENT_OK


def _from_ok(edge, status):
    src = EDGES[edge][0]
    return status in src if isinstance(src, tuple) else status == src


def _transition(reg, edge, *, actor, reason_code="", note="", now=None):
    if not _from_ok(edge, reg.status):
        raise _wrong_status()
    now, old, to = now or timezone.now(), reg.status, EDGES[edge][1]
    if to == READY:
        if reg.details_purged_at is not None and reg.details_confirmed_at is None:
            to = "needs_buyer_action"  # ready needs details; the edge and reason are kept
        else:
            to = "ready_to_register" if _payment_ok(reg) else "waiting_for_accept"
    if to != old:
        reg.status, reg.status_entered_at = to, now
    reg.state_version += 1
    reg.save()
    return _event(reg, edge, old, to, actor=actor, reason_code=reason_code, note=note)


def _require_open_details(reg):
    if reg.status not in ("awaiting_buyer_details", "needs_buyer_action"):
        raise _wrong_status()


def _apply_details(reg, cleaned, *, actor, reason_code, note=""):
    _require_open_details(reg)
    reg.date_of_birth, reg.desired_username = cleaned["date_of_birth"], cleaned["desired_username"]
    reg.alternate_username, reg.details_confirmed_at = cleaned["alternate_username"], timezone.now()
    edge = "T13" if reg.status == "needs_buyer_action" else ("T4" if _payment_ok(reg) else "T3")
    return _transition(reg, edge, actor=actor, reason_code=reason_code, note=note)


def clean_delivery(data):
    """The funnel's delivery step: who receives the pack, their mobile, and where. Stored with the
    five address keys the rest of the app reads, plus the receiver and the country."""
    data, errors = data or {}, {}
    out = {k: str(data.get(k) or "").strip()[:200] for k in ("line", "barangay", "city", "province", "landmark")}
    out["country"] = "Philippines"  # shown, never typed
    out["zip"] = ""
    for key, message in DELIVERY_FIELD_ERRORS.items():
        if not out[key]:
            errors[key] = message
    if not errors.keys() & {"province", "city", "barangay"}:
        # The ZIP is derived on the server from the chosen barangay; a typed one counts only when
        # the lookup cannot say.
        derived = address_zip.derive_address_fields(
            out["province"], out["city"], out["barangay"], data.get("postal_code") or data.get("zip") or ""
        )
        if derived.ok:
            out["zip"] = derived.zip_code or ""
        else:
            errors[derived.error_field] = derived.error_message
    out["receiver_name"] = str(data.get("receiver_name") or "").strip()
    if not 1 <= len(out["receiver_name"]) <= 120:
        errors["receiver_name"] = DELIVERY_NAME_ERROR
    try:
        out["receiver_mobile"] = contacts.clean_mobile(data.get("receiver_mobile"))
    except ApiError as exc:
        errors["receiver_mobile"] = ((exc.fields or {}).get("mobile") or ["Enter the receiver's mobile number."])[0]
    if errors:
        raise ApiError(
            "invalid_address", C.MSG_CHECK_FIELDS, status=422, fields={k: [v] for k, v in errors.items()}
        )
    return out


def save_delivery(site, member, order, data):
    """Keeps the cleaned delivery details on the order being shipped, and only there: the
    receiver may not be the subscriber, so neither the receiver nor the address goes onto the
    member's account."""
    refuse_after_point(site.pk)
    cleaned = clean_delivery(data)
    with transaction.atomic():
        locked = PackOrder.objects.select_for_update().get(pk=order.pk, site=site)
        locked.delivery_address = cleaned
        locked.state_version += 1  # the owner's open order view goes stale, as for every other write
        locked.save(update_fields=["delivery_address", "state_version", "updated_at"])
    order.delivery_address, order.state_version = locked.delivery_address, locked.state_version
    address_zip.learn_saved_address(cleaned, "onboarding")  # after the save; never fails it
    return cleaned


PREFILL_KEYS = ("line", "barangay", "city", "province", "landmark", "zip")


def ph_receiver_prefill(number):
    """`number` when it is a Philippine mobile, else "". The delivery forms keep the last ten digits after +63, so an
    overseas number would become somebody else's Philippine one (ClickUp z8uq9n2dy1)."""
    try:
        return number if is_ph_mobile(normalise_mobile(number)) else ""
    except ValueError:
        return ""


def address_prefill(order, member, *, name="", mobile=""):
    """What the delivery form opens with (ClickUp z8uq9mt5z9): the address held for the order (the
    order's own, else the account's, else another order's) under the receiver's name and mobile, which
    default to `name` and `mobile` (the member's, or the order's buyer) where the held address has none.
    The receiver's mobile is filled only when it is a Philippine one. It only pre-fills; it never counts
    as delivery details."""
    _, held = _held_address(order, member) if member is not None else (None, order.delivery_address or {})
    held = held if isinstance(held, dict) else {}
    out = {
        "receiver_name": str(held.get("receiver_name") or name or "").strip(),
        "receiver_mobile": ph_receiver_prefill(str(held.get("receiver_mobile") or mobile or "").strip()),
    }
    for key in PREFILL_KEYS:
        out[key] = str(held.get(key) or "").strip()
    return out


HOME_PROVINCE_ERROR = "Enter the full province name, for example Camarines Sur."


def _held_address(order, member):
    """(holder, address) of the address on file: the order first, then the member's account,
    then another of the member's orders."""
    if order.delivery_address:
        return order, order.delivery_address
    if member.delivery_address:
        return member, member.delivery_address
    for other in PackOrder.objects.filter(member=member).exclude(pk=order.pk).order_by("-pk"):
        if other.delivery_address:
            return other, other.delivery_address
    return None, {}


def _confirm_stored_zip(order):
    """The order's own delivery address reaches Santé with a derived or valid ZIP too, by the delivery
    step's rules: a ZIP the dataset can say wins over a differing held one, which is corrected; a
    held 4-digit ZIP the dataset cannot say stands; a blank or malformed one is derived again, and
    when nothing can give one the submission is refused. It never looks at the member's account or at
    another order. With no address on the order the "address required" refusal holds."""
    held = order.delivery_address if isinstance(order.delivery_address, dict) else {}
    if not held:
        raise ApiError(
            "invalid_address", C.MSG_CHECK_FIELDS, status=422, fields={"line": [DELIVERY_FIELD_ERRORS["line"]]}
        )
    derived = address_zip.derive_address_fields(held.get("province"), held.get("city"), held.get("barangay"), "")
    held_zip = str(held.get("zip") or "").strip()
    if derived.ok and derived.zip_precision in address_zip.AUTHORITATIVE:
        if held_zip == derived.zip_code:
            return
        new_zip = derived.zip_code  # the dataset wins over a differing held ZIP
    elif address_zip.is_valid_zip(held_zip):
        return
    elif derived.ok:
        new_zip = derived.zip_code
    else:
        raise ApiError("zip_unconfirmed", ZIP_UNCONFIRMED, status=422)
    locked = PackOrder.objects.select_for_update().get(pk=order.pk)
    locked.delivery_address = {**held, "zip": new_zip}
    locked.state_version += 1
    locked.save(update_fields=["delivery_address", "state_version", "updated_at"])
    order.delivery_address, order.state_version = locked.delivery_address, locked.state_version


def _terms_note(order):
    """What the buyer agreed to, from the acceptance record (written at checkout by an older
    storefront, or at this step just before), never from a bare tick. Refuses when there is none."""
    row = PackAgreementAcceptance.objects.select_related("version").filter(order=order).first()
    if row is None:
        raise ApiError("terms_not_on_record", C.MSG_TERMS_NOT_ON_RECORD, status=409)
    accepted_on = timezone.localtime(row.accepted_at)  # the buyer's (Manila) calendar date
    return (
        f"Santé Membership Terms {row.version.version_label} accepted on "
        f"{accepted_on:%Y-%m-%d} (version {row.version_id}, sha256 {row.sha256[:12]})"
    )


def _derive_home_address(raw):
    """The dashboard card's five-key address, its ZIP derived on the server from the barangay
    through the pack's own dataset, as the funnel's delivery step does it: a typed ZIP counts only
    where the dataset cannot say. Refuses a missing line, city or province, an unknown province
    and a ZIP nothing can give."""
    cleaned = member_services.clean_address(raw or {})
    derived = address_zip.derive_address_fields(
        cleaned["province"], cleaned["city"], cleaned["barangay"], cleaned["zip"]
    )
    if not derived.ok:
        field = "zip" if derived.error_field == "postal_code" else derived.error_field
        message = HOME_PROVINCE_ERROR if field == "province" else derived.error_message
        raise ApiError("invalid_address", message, status=422, fields={field: [message]})
    return {**cleaned, "zip": derived.zip_code}


def needs_address(order):
    """Whether the details form must ask for the order's delivery address: only while it has none and has not been
    shipped. A shipped order's parcel is already out, so its form asks the Santé details and the terms tick only."""
    return order.shipment_recorded_at is None and not order_state.has_delivery_details(order)


def _clean_form(wants_address, delivery_address, date_of_birth, desired_username, alternate_username, *,
                terms_accepted=None):
    """The shared validation of the details form, for the member and for the owner's entry: the delivery
    address (only when asked), the Santé details, and an explicit refusal of the tick. One 422 with every
    field error merged. Returns (cleaned details, cleaned address or None)."""
    address, fields, address_error = None, {}, None
    if wants_address:
        try:
            address = clean_delivery(delivery_address)
        except ApiError as exc:
            address_error = exc
    try:
        cleaned = rules.clean_details(
            date_of_birth=date_of_birth, desired_username=desired_username,
            alternate_username=alternate_username,
        )
    except ApiError as exc:
        cleaned, fields = None, dict(exc.fields or {})
    if terms_accepted is False:
        fields["terms"] = [TERMS_ERROR]
    if address_error is not None and not fields:
        raise address_error
    if address_error is not None:
        fields = {**(address_error.fields or {}), **fields}
    if fields:
        raise ApiError("invalid_details", C.MSG_CHECK_FIELDS, status=422, fields=fields)
    return cleaned, address


def _store_order_address(order, address, delivery_address):
    """The address step inside the registration lock, shared by the member and the owner: a shipped order
    keeps its delivery details as they are, one with details gets its ZIP confirmed, otherwise the cleaned
    address is saved on the order only. Returns the address saved (for the learned-ZIP step), else None."""
    if order.shipment_recorded_at is not None:
        return None  # shipped: the delivery details stay as they are (or stay absent); nothing is asked or changed
    if order_state.has_delivery_details(order):
        _confirm_stored_zip(order)
        return None
    if address is None:  # the order lost its details between the check and the lock
        address = clean_delivery(delivery_address)
    order.delivery_address = address
    order.state_version += 1  # the owner's open order view goes stale, as for every other write
    order.save(update_fields=["delivery_address", "state_version", "updated_at"])
    return address


def submit_details(site, member, *, date_of_birth, desired_username, alternate_username="",
                   delivery_address=None, terms_accepted=None, agreement_version_id=""):
    """The Santé details form. It does not wait for the contacts to be verified (ClickUp z8uq9mt8kh: address, form, done; the first
    dashboard sign-in verifies the mobile). `terms_accepted` is the buyer's tick,
    from the funnel's form or the dashboard card; it is needed only while the order has no acceptance
    (the card learns that from `terms_required`), and an explicit False is always refused. While the order has no acceptance on record, the funnel form also posts the version id
    its popup showed and the acceptance is written here, in the same transaction, before the note;
    an order that already has one (placed by an older storefront) writes no second row and needs no
    tick. The dashboard card works the same way. The note names the Membership Terms version the buyer agreed to, read from the acceptance record.

    The delivery details are the order's own and are always explicit (ClickUp z8uq9mt5z9): while the
    order lacks them (order_state.has_delivery_details) a posted `delivery_address` is required and is
    cleaned by clean_delivery, the funnel's cleaner (receiver, mobile, address, landmark; the ZIP derived
    on the server). It is saved on the order only, never on the member's account, which may only pre-fill
    the form. A missing or invalid address is a 422 with field errors, merged with the details errors, and
    the registration does not move. Once the order has its details, the order's own address gets its ZIP
    confirmed instead and a posted address is ignored."""
    refuse_after_point(site.pk)
    current = ensure_registration(member)  # a paid order with no row gets its T1 here (z8uq9mt9yx)
    cleaned, address = _clean_form(
        current is None or needs_address(current.pack_order), delivery_address, date_of_birth,
        desired_username, alternate_username, terms_accepted=terms_accepted,
    )
    saved = None
    with transaction.atomic():
        order_id = (
            SanteRegistration.objects.filter(site=site, member=member)
            .values_list("pack_order_id", flat=True).first()
        )
        if order_id is None:
            raise ApiError("not_found", "Not found.", status=404)
        PackOrder.objects.select_for_update().filter(pk=order_id).first()  # order, then registration
        reg = (
            SanteRegistration.objects.select_for_update().select_related("pack_order")
            .filter(site=site, member=member).first()
        )
        if reg is None:
            raise ApiError("not_found", "Not found.", status=404)
        _require_open_details(reg)  # a wrong status answers first
        order = reg.pack_order
        if not PackAgreementAcceptance.objects.filter(order=order).exists():
            if terms_accepted is not True:  # the tick is needed while nothing is on record (funnel and card alike)
                raise ApiError(
                    "invalid_details", C.MSG_CHECK_FIELDS, status=422, fields={"terms": [TERMS_ERROR]}
                )
            records.accept_at_details(order, agreement_version_id)
        note = _terms_note(order)
        saved = _store_order_address(order, address, delivery_address)
        _apply_details(
            reg, cleaned, actor=("member", member.pk, contacts.mask("mobile", member.mobile)),
            reason_code="buyer", note=note,
        )
    if saved is not None:
        address_zip.learn_saved_address(saved, "onboarding")  # after the commit; never fails the save
    return reg


OWNER_ENTRY_NOTE = "The store owner entered the registration details for the member. "
OWNER_ENTRY_NO_TERMS_NOTE = (
    OWNER_ENTRY_NOTE + "The member has not accepted the Membership Agreement yet; "
    "they accept it in Account settings."
)


def owner_entry_target(order):
    """(registration or None, order the details belong to) for the owner's entry on `order`, or (None, None)
    when it is not allowed (OWNER-REG-ENTRY, z8uq9mtbpw): the member's registration is still open (no row, or
    awaiting_buyer_details / needs_buyer_action), the order is paid and not returned, the member is not an
    affiliate, and the site is not past its deletion point. Writes nothing. The details go with the registration's
    own order, as for the member's form."""
    member = order.member
    if (
        member is None or member_types.is_affiliate(member) or order.payment_status not in C.PAYMENT_OK
        or order.returned_at is not None or past_deletion_point(order.site_id)
    ):
        return None, None
    reg = SanteRegistration.objects.filter(site_id=order.site_id, member=member).select_related("pack_order").first()
    if reg is not None:
        return (reg, reg.pack_order) if reg.status in OPEN_STATUSES else (None, None)
    target = _qualifying_orders(member).order_by("created_at", "pk").first()
    return (None, target) if target is not None else (None, None)


def owner_entry(order):
    """The owner order detail's `registration_entry`: None unless the owner may enter the details now."""
    reg, target = owner_entry_target(order)
    if target is None:
        return None
    wants_address = needs_address(target)
    member = order.member
    return {
        "terms_on_record": PackAgreementAcceptance.objects.filter(order=target).exists(),
        "needs_address": wants_address,
        "state_version": reg.state_version if reg is not None else None,
        "prefill": {
            "date_of_birth": member.birth_date.isoformat() if member.birth_date else "",
            "delivery_address": (
                address_prefill(target, member, name=order.buyer_name, mobile=order.contact_mobile)
                if wants_address else None
            ),
        },
    }


def submit_owner_details(site, order, *, actor, date_of_birth, desired_username, alternate_username="",
                         delivery_address=None, state_version=None):
    """The store owner types in the details a member sent them (OWNER-REG-ENTRY). The same core as the member's
    form (clean_details, the address step, _apply_details, T4 or T13) with the owner as the audit actor and
    reason_code owner_entry. The owner never accepts the Membership Terms for the member and the save does not wait
    for the member's acceptance (OWNER-REG-TERMS-IN-ACCOUNT): the audit note says so when none is on record, and
    the member accepts in Account settings. 409 wrong_status when the owner may not enter details for this order, 409
    stale when `state_version` is given and the registration has moved on."""
    reg, target = owner_entry_target(order)
    if target is None:
        raise _wrong_status()
    if reg is not None and state_version is not None and state_version != reg.state_version:
        raise ApiError("stale", STALE_MESSAGE, status=409)
    cleaned, address = _clean_form(
        needs_address(target), delivery_address, date_of_birth, desired_username, alternate_username,
    )
    member, saved = order.member, None
    with transaction.atomic():
        reg = ensure_registration(member)  # a paid order with no row gets its T1 here, as for the member
        if reg is None:
            raise _wrong_status()
        PackOrder.objects.select_for_update().filter(pk=reg.pack_order_id).first()  # order, then registration
        reg = SanteRegistration.objects.select_for_update().select_related("pack_order").get(pk=reg.pk)
        _require_open_details(reg)
        if state_version is not None and state_version != reg.state_version:
            raise ApiError("stale", STALE_MESSAGE, status=409)
        locked_order = reg.pack_order
        if PackAgreementAcceptance.objects.filter(order=locked_order).exists():
            note = OWNER_ENTRY_NOTE + _terms_note(locked_order)
        else:
            note = OWNER_ENTRY_NO_TERMS_NOTE
        saved = _store_order_address(locked_order, address, delivery_address)
        _apply_details(reg, cleaned, actor=actor, reason_code="owner_entry", note=note)
    if saved is not None:
        address_zip.learn_saved_address(saved, "onboarding")
    return reg


def on_payment_verified(order):
    """T8: an approval moves a waiting registration to ready_to_register. Inside the approval
    transaction, after the order row lock (lock order: order, then registration)."""
    reg = (
        SanteRegistration.objects.select_for_update().select_related("pack_order")
        .filter(pack_order=order).first()
    )
    if reg is not None and reg.status == "waiting_for_accept" and not past_deletion_point(reg.site_id):
        _transition(reg, "T8", actor=SYSTEM)


STALE_MESSAGE = "This registration changed. Reload and try again."
SANTE_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,32}$")  # TWCinc's shape of a Santé member ID
SANTE_ID_ERROR = "Enter the Santé member ID."


def _lock_for_owner(site, member_public_id, state_version):
    """The site's registration for one member, under its row lock; a stale `state_version` is 409.
    The site is part of the query: another site's member is a 404."""
    refuse_after_point(site.pk)
    reg = (
        SanteRegistration.objects.select_for_update().select_related("member")
        .filter(site=site, member__public_id=member_public_id).first()
    )
    if reg is None:
        raise ApiError("not_found", "Not found.", status=404)
    if state_version != reg.state_version:
        raise ApiError("stale", STALE_MESSAGE, status=409)
    return reg


def start(actor, site, member_public_id, *, state_version):
    """T9 (port of TWCinc registration.start): the Subscriber starts encoding the member in Santé.
    Only from ready_to_register; any other status is 409 wrong_status."""
    with transaction.atomic():
        reg = _lock_for_owner(site, member_public_id, state_version)
        _transition(reg, "T9", actor=actor)
        if cards.enabled():
            cards.on_start(reg, actor=actor)
    return reg


def mark_registered(actor, site, member_public_id, *, state_version, sante_member_id="", assigned_username="desired",
                    other_username="", without_card=False, card_id=""):
    """T11+ (port of TWCinc registration.record_success, without the screenshot): the Subscriber
    marks the member registered; the Santé ID is optional (an old client may still send one). Only from in_registration; any other status, a second "Mark
    registered" included, is 409 wrong_status. The once-only notice row is written in the same
    transaction and the email goes after commit, so nothing is sent for a change that did not
    commit, and a repeat sends nothing. `assigned_username` ("desired", "alternate" or "other") is the
    username the Subscriber used in Santé; "other" carries `other_username` (lowercased, same rules as a
    registration username, kept as the event note, no migration): the member's referral handle becomes exactly that name; a name
    another member already holds leaves the handle blank and the registration still succeeds."""
    if assigned_username not in ("desired", "alternate", "other"):
        raise ApiError(
            "invalid_success", C.MSG_CHECK_FIELDS, status=422,
            fields={"assigned_username": ["Choose the desired username, the alternate username or another username."]},
        )
    other = ""
    if assigned_username == "other":
        other = other_username.strip().lower() if isinstance(other_username, str) else ""
        error = rules.USERNAME_REQUIRED_ERROR if not other else rules._username_error(other)
        if error:
            raise ApiError("invalid_success", C.MSG_CHECK_FIELDS, status=422, fields={"other_username": [error]})
    sid = sante_member_id.strip() if isinstance(sante_member_id, str) else ("" if sante_member_id is None else None)
    if sid is None or (sid and not SANTE_ID_RE.fullmatch(sid)):
        raise ApiError(
            "invalid_success", C.MSG_CHECK_FIELDS, status=422, fields={"sante_member_id": [SANTE_ID_ERROR]}
        )
    with transaction.atomic():
        reg = _lock_for_owner(site, member_public_id, state_version)
        if reg.status != "in_registration":
            raise _wrong_status()
        chosen = {"alternate": reg.alternate_username, "other": other}.get(assigned_username, reg.desired_username)
        if assigned_username == "alternate" and not referral.clean(chosen):
            raise ApiError(
                "invalid_success", C.MSG_CHECK_FIELDS, status=422,
                fields={"assigned_username": ["This registration has no alternate username."]},
            )
        if cards.enabled():  # the held activation card is used in this same transaction
            cards.on_registered(reg, actor=actor, without_card=without_card, card_id=card_id)
        now = timezone.now()
        reg.registered_at = now
        if sid:  # optional: the new Santé dashboard needs only the username; a stored ID is never blanked
            reg.sante_member_id = sid
        _transition(reg, "T11+", actor=actor, now=now, reason_code=f"assigned_{assigned_username}",
                    note=other)
        referral.assign_chosen(reg.member, chosen)  # the referral link handle (z8uq9mnumq, z8uq9mph5q)
        notice, created = PackRegisteredNotice.objects.get_or_create(registration=reg, defaults={"site": site})
        if created:
            from apps.pack import registered_notice  # sends after commit; imports this module

            notices.after_commit(registered_notice.send, notice.pk)
    return reg
