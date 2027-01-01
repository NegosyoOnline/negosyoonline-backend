"""The Subscriber's tool for Xendit payment problems of a Membership Pack order (ClickUp z8uq9mbbkk,
Coach Ed 2026-12-06, "Billing admin plan OK").

A Xendit order that lands in `xendit_mismatch` (M1: Xendit reported another amount or currency; M2:
the right amount was paid but the buyer's contact belongs to someone else), and a late payment on an
order that was already replaced or closed (L: an `xendit_paid_superseded` event with no resolution),
are listed here for the Subscriber who owns the site. They stay out of the Orders list (ORDERS-ONLY-PAID).

Every action locks the Site row, then the order row, and checks `state_version`, like review.py. Each
writes one append-only PackPaymentResolution and one PackOrderEvent. This module never charges,
refunds or calls any Xendit write API: a refund is made by the Subscriber in their own Xendit
dashboard and only recorded here. The one Xendit call is the existing read of an invoice (recheck).
Nothing leaves `xendit_closed`; only this tool moves `xendit_mismatch` to `verified` (besides the
normal correct-amount webhook) or to `xendit_closed`. Closing an L case never changes the order.
An order with several unresolved late-payment events shows one L card per event; each is resolved once.
"""
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.common.errors import ApiError
from apps.members import contacts, services as members
from apps.members.models import MemberContactAudit
from apps.pack import buyer, constants as C, offer, xendit
from apps.pack.models import PackOrder, PackOrderEvent, PackPaymentResolution
from apps.pack.review import subscriber_actor
from apps.payments import services as payments, xendit_client
from apps.sites.models import Site

CARD_LIMIT = 200


def _wrong_status():
    return ApiError("wrong_status", C.MSG_PAYMENT_WRONG_STATUS, status=409)


def _wrong_case():
    return ApiError("wrong_case", C.MSG_PROBLEM_WRONG_CASE, status=409)


def clean_reason(reason):
    text = (reason or "").strip()
    if len(text) < C.PROBLEM_REASON_MIN or len(text) > C.PROBLEM_REASON_MAX:
        raise ApiError("reason_required", C.MSG_PROBLEM_REASON, status=400, fields={"reason": [C.MSG_PROBLEM_REASON]})
    return text


def clean_reference(reference):
    text = (reference or "").strip()
    if not text or len(text) > C.PROBLEM_REFERENCE_MAX:
        raise ApiError(
            "reference_required", C.MSG_PROBLEM_REFERENCE, status=400,
            fields={"xendit_reference": [C.MSG_PROBLEM_REFERENCE]},
        )
    return text


def _lock(site, order_id, state_version):
    """The Site row, then the order row; 404 for another site's order; 409 for an old state_version."""
    Site.objects.select_for_update().filter(pk=site.pk).first()
    order = PackOrder.objects.select_for_update().filter(site=site, public_id=order_id, payment_method=C.XENDIT).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404)
    if state_version != order.state_version:
        raise ApiError("stale", C.MSG_ORDER_STALE, status=409)
    return order


def _save(order, fields):
    order.state_version += 1
    order.save(update_fields=[*fields, "state_version", "updated_at"])


def _latest_mismatch(order):
    return order.events.filter(kind=C.EVENT_XENDIT_MISMATCH).order_by("-pk").first()


def case_of(order):
    """M1 or M2 for an order held in xendit_mismatch, else None. The latest mismatch event decides: the
    contact-problem one carries a `reason`, the amount one carries the amount."""
    if order.payment_status != C.XENDIT_MISMATCH:
        return None
    last = _latest_mismatch(order)
    return C.CASE_CONTACT if last is not None and "reason" in last.new else C.CASE_AMOUNT


def _centavos(value):
    try:
        return int((Decimal(str(value)) * 100).to_integral_value())
    except (InvalidOperation, ValueError, TypeError):
        return None


def reported(order, case, event=None):
    """What Xendit reported for the problem, as recorded on the order's events."""
    if case == C.CASE_LATE:
        return {"amount_centavos": None, "currency": "", "invoice_id": str((event.new or {}).get("invoice_id", ""))[:64]}
    if case == C.CASE_AMOUNT:
        last = _latest_mismatch(order)
        new = last.new if last is not None else {}
        return {"amount_centavos": _centavos(new.get("amount")), "currency": str(new.get("currency", ""))[:3],
                "invoice_id": order.xendit_invoice_id}
    return {"amount_centavos": order.price_centavos, "currency": order.currency or C.CURRENCY,
            "invoice_id": order.xendit_invoice_id}


def _write(order, actor, *, case, action, event_kind, reason, old_status, rep, reference="", source_event=None, extra=None):
    kind, ref, label = actor
    PackPaymentResolution.objects.create(
        site_id=order.site_id, order=order, source_event=source_event, case=case, action=action,
        result_status=order.payment_status, reason=reason, xendit_reference=reference,
        reported_amount_centavos=rep["amount_centavos"], reported_currency=rep["currency"],
        reported_invoice_id=rep["invoice_id"], price_centavos=order.price_centavos,
        actor_type=kind, actor_ref=ref, actor_label=label,
    )
    new = {"payment_status": order.payment_status, "case": case, "reason": reason, **(extra or {})}
    if reference:
        new["xendit_reference"] = reference
    if source_event is not None:
        new["source_event"] = source_event.pk
    order.add_event(
        event_kind, old={"payment_status": old_status}, new=new, actor_type=kind, actor_ref=ref, actor_label=label,
    )


def _paid_state(rep):
    """What the shared "paid" path needs when the Subscriber, not Xendit, decides: no method or channel is
    known, and the paid time is now."""
    return SimpleNamespace(invoice_id=rep["invoice_id"], paid_at=None, payment_method="", payment_channel="")


# ---- the list ----

def _late_events(site):
    return (
        PackOrderEvent.objects.filter(site=site, kind=C.EVENT_XENDIT_SUPERSEDED)
        .filter(~Exists(PackPaymentResolution.objects.filter(source_event_id=OuterRef("pk"))))
        .order_by("-created_at", "-pk")
    )


def _history(order):
    return [
        {"kind": e.kind, "old": e.old, "new": e.new, "actor_label": e.actor_label, "created_at": e.created_at.isoformat()}
        for e in order.events.all()
    ]


def _problem_text(case, order, rep):
    price = C.peso_text(order.price_centavos)
    if case == C.CASE_AMOUNT:
        got = rep["amount_centavos"]
        paid = C.peso_text(got) if got is not None else "another amount"
        if rep["currency"] and rep["currency"] != C.CURRENCY:
            paid = f"{paid} in {rep['currency']}"
        return f"Paid {paid}, the price is {price}."
    if case == C.CASE_CONTACT:
        return "Paid in full, but the buyer's mobile or email is already used by another member."
    return "A payment arrived on an order that was already replaced or closed."


def _card(order, case, event=None):
    rep = reported(order, case, event)
    late = case == C.CASE_LATE
    return {
        "id": order.public_id, "order_number": order.order_number, "case": case,
        "event_id": event.pk if late else None,
        "state_version": order.state_version, "payment_status": order.payment_status,
        "placed_at": order.created_at.isoformat(),
        "buyer_name": order.buyer_name, "buyer_mobile": order.contact_mobile, "buyer_email": order.contact_email,
        "has_member": order.member_id is not None,
        "price_centavos": order.price_centavos, "currency": order.currency,
        "reported": {**rep, "payment_method": order.xendit_paid_method, "payment_channel": order.xendit_paid_channel},
        "problem": _problem_text(case, order, rep),
        "actions": ["close"] if late else (
            ["recheck", "accept", "close"] if case == C.CASE_AMOUNT else ["recheck", "contact", "close"]
        ),
        "close_outcomes": ["refunded"] if late else ["refunded", "not_collected"],
        "events": _history(order),
    }


def list_problems(site):
    """{count, cards}: M1 and M2 orders (xendit_mismatch) and one L card per unresolved late-payment event,
    newest first. Only this site's Xendit orders; an order of the Orders list is never in it."""
    mismatched = (
        PackOrder.objects.select_related("member")
        .filter(site=site, payment_method=C.XENDIT, payment_status=C.XENDIT_MISMATCH).order_by("-created_at", "-pk")[:CARD_LIMIT]
    )
    cards = [(o.created_at, _card(o, case_of(o))) for o in mismatched]
    for event in _late_events(site)[:CARD_LIMIT]:
        order = PackOrder.objects.select_related("member").get(pk=event.order_id)
        cards.append((event.created_at, _card(order, C.CASE_LATE, event)))
    cards.sort(key=lambda pair: pair[0], reverse=True)
    out = [c for _, c in cards]
    return {"count": len(out), "cards": out}


# ---- the actions ----

def _outcome(order, action, case, **extra):
    return {"action": action, "case": case, "order_id": order.public_id, "payment_status": order.payment_status,
            "resolved": order.payment_status != C.XENDIT_MISMATCH, **extra}


def recheck(account, site, order_id, *, state_version, reason, actor_label=None):
    """Read the invoice at Xendit again (the existing server-to-server read, the site's own key) and
    apply it by the normal rules: a correct amount now verifies the order. Nothing is written to Xendit."""
    text = clean_reason(reason)
    actor = subscriber_actor(account, actor_label)
    order = PackOrder.objects.filter(site=site, public_id=order_id, payment_method=C.XENDIT).first()
    if order is None:
        raise ApiError("not_found", "Not found.", status=404)
    if state_version != order.state_version:
        raise ApiError("stale", C.MSG_ORDER_STALE, status=409)
    if case_of(order) is None:
        raise _wrong_status()
    key = payments.api_key_for(site) if settings.XENDIT_ENABLED else None
    if not key or not order.xendit_invoice_id:
        raise ApiError("xendit_unavailable", C.MSG_XENDIT_UNAVAILABLE, status=503)
    try:  # the read happens outside every lock
        state = xendit_client.parse_invoice(xendit_client.get_invoice(key, order.xendit_invoice_id))
    except (xendit_client.XenditError, AttributeError, TypeError, ValueError):
        raise ApiError("xendit_unavailable", C.MSG_XENDIT_UNAVAILABLE, status=503) from None
    if state.external_id != order.xendit_external_id:
        raise ApiError("xendit_unavailable", C.MSG_XENDIT_UNAVAILABLE, status=503)
    with transaction.atomic():
        order = _lock(site, order_id, state_version)
        case = case_of(order)
        if case is None:
            raise _wrong_status()
        old, rep = order.payment_status, reported(order, case)
        outcome, _ = xendit.apply_state(site, state)
        order.refresh_from_db()
        _write(
            order, actor, case=case, action=C.ACTION_RECHECKED, event_kind=C.EVENT_PROBLEM_RECHECKED, reason=text,
            old_status=old, rep=rep, extra={"xendit_status": state.status, "outcome": outcome},
        )
    return _outcome(order, C.ACTION_RECHECKED, case, outcome=outcome)


def accept(account, site, order_id, *, state_version, reason, actor_label=None):
    """M1 only: the Subscriber keeps the amount received (short or over) as full payment. The order is
    verified by the same path as a normal Xendit payment; if no member can be made it becomes M2."""
    text = clean_reason(reason)
    actor = subscriber_actor(account, actor_label)
    with transaction.atomic():
        order = _lock(site, order_id, state_version)
        case = case_of(order)
        if case is None:
            raise _wrong_status()
        if case != C.CASE_AMOUNT:
            raise _wrong_case()
        old, rep = order.payment_status, reported(order, case)
        outcome, _ = xendit.confirm_paid(order, _paid_state(rep), timezone.now())
        if outcome == "applied":
            order.refresh_from_db()
            _write(order, actor, case=case, action=C.ACTION_ACCEPTED, event_kind=C.EVENT_PROBLEM_ACCEPTED,
                    reason=text, old_status=old, rep=rep)
            return _outcome(order, C.ACTION_ACCEPTED, case)
    # No member could be made: the order is now an M2 (the hold event stays, committed above).
    raise ApiError("contact_conflict", C.MSG_PROBLEM_STILL_CONFLICT, status=409)


def _fix_released_member(site, member, mobile, email, actor):
    """A member whose contacts were released needs both new ones; each is checked as checkout does."""
    kind, ref, label = actor
    for field, value in (("mobile", mobile), ("email", email)):
        if members.contact_taken(site, field, value, exclude=member):
            raise members.contact_in_use(field, f"new_{field}")
        members.require_free_elsewhere(site, field, value, f"new_{field}")
    olds = {"mobile": member.mobile, "email": member.email}
    member.mobile, member.email = mobile, email
    member.mobile_state, member.mobile_verified_at = "pending", None
    member.email_state, member.email_verified_at = "unverified", None
    member.save(update_fields=["mobile", "email", "mobile_state", "mobile_verified_at", "email_state",
                               "email_verified_at", "updated_at"])
    for field, value in (("mobile", mobile), ("email", email)):
        MemberContactAudit.objects.create(
            site=site, member=member, kind="subscriber_recovery", field=field,
            old_masked=contacts.mask(field, olds[field]), new_masked=contacts.mask(field, value),
            actor_type=kind, actor_ref=ref, actor_label=(label or "")[:254],
        )


def fix_contact(account, site, order_id, *, state_version, reason, new_mobile="", new_email="", actor_label=None):
    """M2 only: the Subscriber gives the buyer's new mobile and/or email (the same format and uniqueness
    checks as checkout), the system retries making the member, and on success the order is verified. A
    refusal changes nothing."""
    text = clean_reason(reason)
    actor = subscriber_actor(account, actor_label)
    mobile, email = (new_mobile or "").strip(), (new_email or "").strip()
    if not mobile and not email:
        raise ApiError("nothing_to_change", "Enter the buyer's new mobile or email.", status=422)
    errors, clean = {}, {}
    for field, raw, fn in (("mobile", mobile, contacts.clean_mobile), ("email", email, contacts.clean_email)):
        if not raw:
            continue
        try:
            clean[field] = fn(raw, f"new_{field}")
        except ApiError as exc:
            errors.update(exc.fields or {})
    if errors:
        raise ApiError("invalid_contact", C.MSG_CHECK_FIELDS, status=422, fields=errors)
    with transaction.atomic():
        order = _lock(site, order_id, state_version)
        case = case_of(order)
        if case is None:
            raise _wrong_status()
        if case != C.CASE_CONTACT:
            raise _wrong_case()
        old, rep = order.payment_status, reported(order, case)
        if order.member_id is None:
            if "mobile" in clean:
                order.buyer_mobile = clean["mobile"]
            if "email" in clean:
                order.buyer_email = clean["email"]
            member, refusal = buyer.attach_member(order)  # saves only on success
            if member is None:
                raise refusal
        elif members.contacts_released(order.member):
            if not ("mobile" in clean and "email" in clean):
                raise ApiError(
                    "invalid_contact", C.MSG_CHECK_FIELDS, status=422,
                    fields={f"new_{f}": ["Enter the buyer's new contact."] for f in ("mobile", "email") if f not in clean},
                )
            _fix_released_member(site, order.member, clean["mobile"], clean["email"], actor)
            order.refresh_from_db()
        else:
            raise _wrong_case()  # the member has working contacts: nothing here to retry
        outcome, _ = xendit.confirm_paid(order, _paid_state(rep), timezone.now())
        if outcome != "applied":
            raise ApiError("contact_conflict", C.MSG_PROBLEM_STILL_CONFLICT, status=409)
        order.refresh_from_db()
        _write(order, actor, case=case, action=C.ACTION_CONTACT_FIXED, event_kind=C.EVENT_PROBLEM_CONTACT_FIXED,
                reason=text, old_status=old, rep=rep, extra={"changed": sorted(clean)})
    return _outcome(order, C.ACTION_CONTACT_FIXED, case)


def close(account, site, order_id, *, state_version, outcome, xendit_reference, reason, event_id=None, actor_label=None):
    """Record that the Subscriber refunded the buyer in Xendit (`refunded`) or that Xendit shows the money
    was not collected (`not_collected`). M1 and M2: the order becomes xendit_closed (terminal). L (an
    `event_id`): only `refunded`; the resolution is recorded and the order is NOT changed."""
    if outcome not in C.CLOSE_OUTCOMES:
        raise ApiError("invalid_outcome", "Choose refunded or not collected.", status=400,
                       fields={"outcome": ["Choose refunded or not collected."]})
    text = clean_reason(reason)
    reference = clean_reference(xendit_reference)
    actor = subscriber_actor(account, actor_label)
    with transaction.atomic():
        order = _lock(site, order_id, state_version)
        if event_id is not None:
            if outcome != "refunded":
                raise ApiError("invalid_outcome", "A late payment can only be closed as refunded.", status=400,
                               fields={"outcome": ["A late payment can only be closed as refunded."]})
            event = order.events.filter(pk=event_id, kind=C.EVENT_XENDIT_SUPERSEDED).first()
            if event is None:
                raise ApiError("not_found", "Not found.", status=404)
            if event.resolutions.exists():
                raise _wrong_status()
            _write(order, actor, case=C.CASE_LATE, action=C.ACTION_LATE_REFUNDED, event_kind=C.EVENT_PROBLEM_LATE_REFUNDED,
                    reason=text, reference=reference, old_status=order.payment_status,
                    rep=reported(order, C.CASE_LATE, event), source_event=event)
            return _outcome(order, C.ACTION_LATE_REFUNDED, C.CASE_LATE, resolved=True)
        case = case_of(order)
        if case is None:
            raise _wrong_status()
        old, rep = order.payment_status, reported(order, case)
        order.payment_status = C.XENDIT_CLOSED
        _save(order, ["payment_status"])
        _write(order, actor, case=case, action=C.CLOSE_OUTCOMES[outcome], event_kind=C.EVENT_PROBLEM_CLOSED,
                reason=text, reference=reference, old_status=old, rep=rep)
        offer.give_back(order)  # closed as not accepted: the order will not be filled
    return _outcome(order, C.CLOSE_OUTCOMES[outcome], case)
