"""The life of a card: free > held > used (or not working). Every function takes the site and reads
no other site's rows. Lock order everywhere: the registration, then the card."""
from datetime import datetime

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.activation_cards.models import FREE, HELD, NOT_WORKING, STATUSES, USED, ActivationCard, ActivationCardEvent
from apps.common.errors import ApiError
from apps.pack import constants as C, registration
from apps.pack.models import PackOrderEvent, SanteRegistration
from apps.payments import crypto

STALE_MESSAGE = "This card has changed. Reload and try again."
IN_REGISTRATION = "in_registration"
UNREADABLE_MESSAGE = "The card PINs cannot be read right now. Tell support."
HELD_UNNAMED_MESSAGE = "A card is held for this buyer. Mark this buyer as registered in the Santé Dashboard."


def enabled():
    return settings.ACTIVATION_CARDS_ENABLED


def pack_live_at():
    """G, when the canister pack went live (ACTIVATION_CARDS_PACK_LIVE_AT). None when the setting is
    missing, unreadable or has no zone."""
    try:
        moment = datetime.fromisoformat(str(settings.ACTIVATION_CARDS_PACK_LIVE_AT or "").strip())
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _paid_at(order):
    """Xendit: when it was paid. A bank transfer: when the order was placed (the proof comes with it)."""
    if order.payment_method == C.XENDIT:
        return order.paid_at or order.verified_at
    return order.created_at


def _needed(regs):
    """{registration pk: whether its buyer needs a card} for one site's registrations, with their
    orders loaded; one query for any number of rows. Rulings CARD-NOT-FOR-2-BOX-AFTER-256 and
    PACK-COUNT-PAID-UNREGISTERED-YES: a canister order always; any other order only when paid before G,
    money held for review before G (xendit_mismatch) counting as paid then. No usable G: everyone. A
    returned order: never."""
    live = pack_live_at()
    out, later = {}, []
    for reg in regs:
        order = reg.pack_order
        if order.returned_at is not None:
            out[reg.pk] = False
            continue
        paid = _paid_at(order) if live else None
        out[reg.pk] = (
            live is None or order.contents == C.CONTENTS_CANISTER or (paid is not None and paid < live)
        )
        if not out[reg.pk]:
            later.append(reg)
    if later:
        held = set(
            PackOrderEvent.objects.filter(
                site_id=later[0].site_id, order_id__in=[r.pack_order_id for r in later],
                kind=C.EVENT_XENDIT_MISMATCH, created_at__lt=live,
            ).values_list("order_id", flat=True)
        )
        out.update({r.pk: r.pack_order_id in held for r in later})
    return out


def needs_card(reg):
    """Whether this buyer needs a card: Start holds one, "Get a card" and "does not work" give one and
    Mark registered asks about it. A card already held or used is shown and used whatever this answers."""
    return _needed([reg])[reg.pk]


def free_count(site):
    return ActivationCard.objects.filter(site=site, status=FREE).count()


def _event(card, change, actor, reason=""):
    actor_type, actor_ref, actor_label = actor
    ActivationCardEvent.objects.create(
        site_id=card.site_id, card=card, change=change, actor_type=actor_type, actor_ref=actor_ref,
        actor_label=actor_label, reason=reason,
    )


def _held(reg):
    return ActivationCard.objects.select_for_update().filter(site_id=reg.site_id, registration=reg, status=HELD).first()


@sensitive_variables()
def _hold_next(reg, actor, reason):
    """Hold the next free card in list order, under its row lock: a second caller waits for the first
    and then reads past the card it took. False when that card's PIN cannot be read, so it was not
    held; True otherwise, no free card included."""
    card = (
        ActivationCard.objects.select_for_update()
        .filter(site_id=reg.site_id, status=FREE).order_by("list_order", "pk").first()
    )
    if card is None:
        return True
    if _pin(card) is None:
        return False
    card.status, card.registration, card.held_at, card.held_by = HELD, reg, timezone.now(), actor[2]
    card.save(update_fields=["status", "registration", "held_at", "held_by"])
    _event(card, "held", actor, reason)
    return True


def _unreadable(message=UNREADABLE_MESSAGE):
    raise ApiError("card_unreadable", message, status=409)


def on_start(reg, *, actor):
    """Inside Start's transaction, after the registration lock."""
    if needs_card(reg) and _held(reg) is None:
        _hold_next(reg, actor, "start")


@sensitive_variables()
def on_registered(reg, *, actor, without_card, card_id=""):
    """Inside Mark registered's transaction, after the registration lock. `card_id` is the card the
    staff member's screen showed: only that card is ever used."""
    card = _held(reg)
    if card is None:
        if card_id:
            raise ApiError("stale", STALE_MESSAGE, status=409)
        if without_card or not needs_card(reg):
            return
        _refuse_without_card("No card is held for this buyer. Confirm that you registered without a card from the list.")
    if card_id != card.public_id:
        raise ApiError("stale", STALE_MESSAGE if card_id else HELD_UNNAMED_MESSAGE, status=409)
    if without_card:
        _refuse_without_card("A card is held for this buyer. Put it back first.")
    if _pin(card) is None:
        _unreadable("The PIN of this card cannot be read. If this card was already typed at Santé, press "
                    "This card does not work. If not, press Put this card back.")
    card.status, card.used_at, card.used_by = USED, timezone.now(), actor[2]
    card.save(update_fields=["status", "used_at", "used_by"])
    _event(card, "used", actor, "registered")


def _refuse_without_card(message):
    # The words are the main message too: apps/dash shows only that.
    raise ApiError("invalid_success", message, status=422, fields={"without_card": [message]})


def _lock_registration(site, member_id):
    registration.refuse_after_point(site.pk)
    reg = (
        SanteRegistration.objects.select_for_update().select_related("member")
        .filter(site=site, member__public_id=member_id).first()
    )
    if reg is None:
        raise ApiError("not_found", "Not found.", status=404)
    return reg


def _require_in_registration(reg):
    if reg.status != IN_REGISTRATION:
        raise ApiError("wrong_status", registration.WRONG_STATUS_MESSAGE, status=409)


def _require_confirm(confirm):
    if confirm is not True:
        raise ApiError("invalid_confirm", C.MSG_CHECK_FIELDS, status=422, fields={"confirm": ["Confirm this action."]})


def _the_held_card(reg, card_id):
    card = _held(reg)
    if card is None or card.public_id != card_id:
        raise ApiError("stale", STALE_MESSAGE, status=409)
    return card


def _free(card):
    card.status, card.registration = FREE, None
    card.held_at, card.held_by, card.set_aside_at, card.set_aside_by = None, "", None, ""
    card.save(update_fields=["status", "registration", "held_at", "held_by", "set_aside_at", "set_aside_by"])


def get_card(actor, site, member_id):
    with transaction.atomic():
        reg = _lock_registration(site, member_id)
        _require_in_registration(reg)
        if _held(reg) is not None:
            raise ApiError("card_held", "A card is already held for this buyer.", status=409)
        if not needs_card(reg):
            raise ApiError("card_not_needed", "No activation card is needed for this buyer.", status=409)
        if not _hold_next(reg, actor, "get_a_card"):
            _unreadable()
    return reg


def not_working(actor, site, member_id, card_id, confirm):
    """Set the held card aside, and hold the next free one for the same buyer only if they need a card."""
    _require_confirm(confirm)
    with transaction.atomic():
        reg = _lock_registration(site, member_id)
        card = _the_held_card(reg, card_id)
        _require_in_registration(reg)
        card.status, card.set_aside_at, card.set_aside_by = NOT_WORKING, timezone.now(), actor[2]
        card.save(update_fields=["status", "set_aside_at", "set_aside_by"])
        _event(card, "not_working", actor)
        if needs_card(reg):
            _hold_next(reg, actor, "replacement")
    return reg


def put_back(actor, site, member_id, card_id, confirm):
    """Free the held card again, whatever the registration's status. Staff confirm it was not typed at Santé."""
    _require_confirm(confirm)
    with transaction.atomic():
        reg = _lock_registration(site, member_id)
        card = _the_held_card(reg, card_id)
        _free(card)
        _event(card, "put_back", actor, "confirmed_not_typed")
    return reg


def restore(actor, site, card_id, confirm):
    """A not-working card back to free."""
    _require_confirm(confirm)
    with transaction.atomic():
        card = ActivationCard.objects.select_for_update().filter(site=site, public_id=card_id).first()
        if card is None:
            raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
        if card.status != NOT_WORKING:
            raise ApiError("stale", STALE_MESSAGE, status=409)
        _free(card)
        _event(card, "restored", actor)


@sensitive_variables()
def _pin(card):
    try:
        return crypto.decrypt(card.pin_encrypted)
    except crypto.SecretKeyError:
        return None


@sensitive_variables()
def blocks(site, regs, *, with_pin=False):
    """{registration pk: the `activation_card` block of its row}. `with_pin` only for an answer about
    ONE registration; the PIN is then sent only for a held card of a row in registration."""
    free = free_count(site)
    needed = _needed(regs)
    cards = {}
    rows = ActivationCard.objects.filter(site=site, registration__in=[r.pk for r in regs], status__in=(HELD, USED))
    for card in rows.order_by("status"):  # "held" sorts before "used", so a held card wins
        cards.setdefault(card.registration_id, card)
    out = {}
    for reg in regs:
        card = cards.get(reg.pk)
        state = card.status if card else "none"
        block = {
            "state": state, "card_id": card.public_id if state == HELD else None,
            "id_number": card.id_number if card else None, "free_left": free, "needed": needed[reg.pk],
            "pin_unreadable": False,
        }
        if with_pin and state == HELD and reg.status == IN_REGISTRATION:
            block["pin"] = _pin(card)
            block["pin_unreadable"] = block["pin"] is None
        out[reg.pk] = block
    return out


def _item(card, *, needs_decision):
    reg = card.registration
    since = card.set_aside_at if card.status == NOT_WORKING else card.held_at
    return {
        "card_id": card.public_id, "id_number": card.id_number,
        "member_id": reg.member.public_id if reg else None,
        "buyer_name": reg.member.full_name if reg else None,
        "order_number": reg.pack_order.order_number if reg else None,
        "since": since.isoformat() if since else None, "needs_decision": needs_decision,
    }


def summary(site):
    """The counts and the held and not-working cards. Never a PIN."""
    cards = ActivationCard.objects.filter(site=site)
    counts = {status: cards.filter(status=status).count() for status in STATUSES}
    related = cards.select_related("registration__member", "registration__pack_order").order_by("list_order", "pk")
    return {
        "counts": counts,
        "held": [
            _item(card, needs_decision=card.registration.status != IN_REGISTRATION
                  or card.registration.pack_order.returned_at is not None)
            for card in related.filter(status=HELD)
        ],
        "not_working": [_item(card, needs_decision=False) for card in related.filter(status=NOT_WORKING)],
    }


def has_card(order_ids):
    return ActivationCard.objects.filter(registration__pack_order_id__in=order_ids).exists()


def delete_site_cards(site_id):
    """The day-90 purge of a site: its cards and their history go. The history refuses deletes; the
    purge is the sanctioned exception, through the plain base manager. Returns the cards deleted."""
    ActivationCardEvent._base_manager.filter(site_id=site_id).delete()
    return ActivationCard.objects.filter(site_id=site_id).delete()[0]
