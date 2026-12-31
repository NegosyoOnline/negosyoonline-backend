"""The sale campaigns (12.12, Christmas Gift, Year-End, January 2027; apps/shop/campaigns.py): eligibility, state, quote and placement (adapted from apps/shop/quote.py and placement.py).

The server alone prices: the browser sends bundle ids and quantities. Quote and placement both check the
campaign state, the buyer, the bundle ids and the aggregate component stock across the whole cart. With
`gifts_optional`, short free gifts are not a refusal: the cart is offered without any (quote field `gifts_out`).
Placement is one transaction: lock the stock rows, check, deduct, create the order and its lines; a refusal
writes nothing. Shipping is free, payment is Xendit, the commission is 0 (earnings_rate 0).

One clock reading (`at`) decides the state, the price and the gifts of a request; placement reads it again once
it holds its locks."""
import hashlib
import hmac
import json
import secrets
from contextlib import contextmanager
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from apps.billing import services as billing
from apps.catalog import media, services as catalog
from apps.catalog.models import CatalogProduct
from apps.common.errors import ApiError
from apps.members import sessions
from apps.members.models import DISTRIBUTOR_CLAIM, DISTRIBUTOR_TYPE, MEMBER_TYPE
from apps.members.types import is_affiliate
from apps.payments import services as payments
from apps.shop import campaigns, constants as C, placement, quote, sale_stock, xendit
from apps.shop.models import ShopOrder, ShopOrderLine
from apps.sites.models import Site

MSG_NOT_ELIGIBLE = "This promotion is exclusive to eligible Santé members and distributors."
MSG_BUNDLE_UPDATED = "This bundle has been updated. Refresh the page to see the new bundle."
MSG_SOLD_OUT = "Some bundles in your cart are sold out or short on stock. Review your cart."


def session_member(site, token):
    if not (token or "").strip() or not settings.MEMBERS_ENABLED:
        return None
    session = sessions.find_session(site, token)
    return session.member if session else None


def eligibility(site, token):
    """(member or None, reason or None). Reasons: signed_out, affiliate, not_member, no_benefits."""
    member = session_member(site, token)
    if member is None:
        return None, "signed_out"
    if is_affiliate(member):
        return member, "affiliate"
    if getattr(member, "membership_type", None) not in (MEMBER_TYPE, DISTRIBUTOR_TYPE):
        return member, "not_member"
    if member.source == DISTRIBUTOR_CLAIM and member.membership_type == DISTRIBUTOR_TYPE:
        return member, None  # SALE-1212-LEGACY-ELIGIBLE (Coach Ed, 2026-12-10): a legacy distributor needs no pack order
    benefits = False
    if settings.PACK_ENABLED:
        from apps.pack import interfaces

        benefits = interfaces.benefits_active(member)
    return member, (None if benefits else "no_benefits")


def _gate(cp, at):
    """The campaign state at `at` must be `during`; else 409."""
    state = cp.state(at)
    if state == campaigns.BEFORE:
        raise ApiError("sale_not_started", cp.msg_not_started, status=409)
    if state == campaigns.AFTER:
        raise ApiError("sale_ended", cp.msg_ended, status=409)


def _require_eligible(site, token):
    member, reason = eligibility(site, token)
    if reason:
        raise ApiError("not_eligible", MSG_NOT_ELIGIBLE, status=409, fields={"reason": [reason]})
    return member


def _bundles(cp, raw_lines, at):
    """[(Bundle, qty)] for the posted lines, priced at `at`; only the ids of bundles on sale are accepted. A retired id (an
    open page or cart from before the change) is refused, never swapped."""
    wanted = quote.clean_lines(raw_lines)
    gone = {b.id for b in cp.retired}
    if any(bundle_id in gone for bundle_id, _ in wanted):
        # No `fields`: the old page script would treat them as shown (and mark the bundle sold out), hiding the message.
        raise ApiError("bundle_updated", MSG_BUNDLE_UPDATED, status=409)
    on_sale = {b.id: b for b in cp.bundles_at(at)}
    out = []
    for bundle_id, qty in wanted:
        bundle = on_sale.get(bundle_id)
        if bundle is None:
            raise ApiError("invalid_line", C.MSG_BAD_LINE, status=422)
        out.append((bundle, qty))
    return out


def _check_stock(cp, left, lines):
    need = cp.required_components(lines)
    short = set(sale_stock.short_codes(left, need))
    if short:
        ids = [b.id for b, _ in lines if any(code in short for code, _ in (*b.components, *b.gifts))]
        raise ApiError("sold_out", MSG_SOLD_OUT, status=409, fields={"bundles": ids})
    return need


def _offered(cp, left, lines):
    """`lines` as `left` can serve them: with `gifts_optional`, a cart that cannot have all its free gifts gets
    none, at the same price. Returns `lines` itself when nothing is dropped."""
    if cp.gifts_optional:
        short = sale_stock.short_codes(left, cp.required_components(lines))
        if any(code in cp.gift_name for code in short):
            return [(b.without_gifts(), q) for b, q in lines]
    return lines


def _same(posted, offer):
    return hmac.compare_digest(str(posted or "").encode(), offer.encode())


def _check_offer(cp, left, lines, posted):
    """(lines to place, stock they take, fingerprint) of the offer the buyer was shown, against `left`. With
    `gifts_optional` the posted fingerprint may name the offer without gifts, which is then placed as it is even if
    gifts came back: the buyer's own unpaid order can hold the last one, so refusing would repeat for ever."""
    total = _totals(lines)[1]
    if cp.gifts_optional:
        bare = [(b.without_gifts(), q) for b, q in lines]
        if _same(posted, _fingerprint(cp, bare, total)):
            lines = bare
    offered = _offered(cp, left, lines)
    need = _check_stock(cp, left, offered)  # short components are sold out
    offer = _fingerprint(cp, lines, total)
    if offered is not lines or not _same(posted, offer):  # gifts shown but no longer there, or another offer
        raise ApiError("prices_changed", C.MSG_PRICES_CHANGED, status=409)
    return lines, need, offer


def _fingerprint(cp, lines, total):
    # A campaign with steps also prints the gifts, so a change of gifts alone is a changed offer.
    rows = [[b.id, b.price_centavos, qty, *([b.gifts] if cp.steps else [])] for b, qty in lines]
    payload = [rows, total]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _totals(lines):
    retail = sum(b.retail_centavos * q for b, q in lines)
    total = sum(b.price_centavos * q for b, q in lines)
    return retail, total


def _components_info(cp, site):
    key = catalog.catalog_key_for(site)
    rows = {
        p.code: p for p in CatalogProduct.objects.filter(
            catalog__template_key=key, code__in=cp.component_codes, is_active=True
        )
    } if key else {}
    return rows


def _gifts(cp, bundle):
    names = cp.gift_name
    return [{"code": code, "name": names.get(code, code), "qty": qty} for code, qty in bundle.gifts]


def state_view(cp, site, token):
    at = campaigns.now()
    member, reason = eligibility(site, token)
    left = sale_stock.units_left(site, cp)
    products = _components_info(cp, site)

    def component(code, qty):
        product = products.get(code)
        return {
            "code": code, "name": product.name if product else code, "qty": qty,
            "image_url": media.url_for(product.image_key) if product else "",
        }

    def bundle_view(b):
        [(shown, _)] = offered = _offered(cp, left, [(b, 1)])
        return {
            "id": b.id, "label": b.label, "name": b.name, "description": b.description,
            "components": [component(code, qty) for code, qty in b.components],
            "gifts": _gifts(cp, shown),
            "retail_centavos": b.retail_centavos, "price_centavos": b.price_centavos,
            "savings_centavos": b.savings_centavos,
            "sold_out": bool(sale_stock.short_codes(left, cp.required_components(offered))),
        }

    return {
        "campaign": cp.key, "title": cp.title,
        "state": cp.state(at), "starts_at": cp.starts_at.isoformat(), "ends_at": cp.ends_at.isoformat(),
        "server_now": at.isoformat(), "eligible": reason is None, "reason": reason,
        "bundles": [bundle_view(b) for b in cp.bundles_at(at)],
        "payment_methods": ["xendit"],
    }


def quote_cart(cp, site, raw_lines, token):
    at = campaigns.now()
    _gate(cp, at)
    _require_eligible(site, token)
    wanted = _bundles(cp, raw_lines, at)
    left = sale_stock.units_left(site, cp)
    lines = _offered(cp, left, wanted)
    need = _check_stock(cp, left, lines)
    retail, total = _totals(lines)
    out = dict.fromkeys(code for b, _ in wanted for code, _ in b.gifts) if lines is not wanted else ()
    return {
        **({"gifts_out": [{"code": code, "name": cp.gift_name[code]} for code in out]} if out else {}),
        "lines": [{
            "id": b.id, "name": b.name, "description": b.description, "qty": q, "gifts": _gifts(cp, b),
            "unit_price_centavos": b.price_centavos, "line_retail_centavos": b.retail_centavos * q,
            "line_total_centavos": b.price_centavos * q,
        } for b, q in lines],
        "retail_total_centavos": retail, "discount_centavos": retail - total, "subtotal_centavos": total,
        "shipping_centavos": 0, "total_centavos": total, "components_required": need,
        "fingerprint": _fingerprint(cp, lines, total),
    }


def _member_key(cp, site, token, submit_key):
    """The key of one member's order, so another member on the same browser never meets it. Without a signed-in
    member there is the normal refusal; one whose benefits or sale have ended still has a key."""
    member = session_member(site, token)
    if member is None:
        _gate(cp, campaigns.now())
        _require_eligible(site, token)  # always refuses here
    return hashlib.sha256(f"shop-submit-member:{cp.key}:{member.pk}:{submit_key.strip()}".encode()).hexdigest()


def place(cp, site, *, lines, token, address, receiver, fingerprint, submit_key, ip=None):
    """Place one sale order. Returns placement.Placed. Raises ApiError. A repeat of `submit_key` answers the
    first order, unless the campaign `replaces_changed_retry`: there the key is the member's own (`_member_key`)
    and `_retry` decides."""
    key = placement.idempotency_key(submit_key)
    if cp.replaces_changed_retry:
        key = _member_key(cp, site, token, submit_key)
    posted = {"lines": lines, "token": token, "address": address, "receiver": receiver, "fingerprint": fingerprint}
    # More than one pass only when another request takes or moves the key while this one is working.
    for _ in range(3):
        first = placement._replay(site, key)
        if first is None:
            placed = _place_new(cp, site, key, **posted)
        elif cp.replaces_changed_retry:
            placed = _retry(cp, site, key, first, **posted)
        else:
            return placement.Placed(first, "", True)
        if placed is not None:
            break
    else:  # the key kept changing hands: answer what holds it now
        first = placement._replay(site, key)
        if first is None:
            raise ApiError("invoice_busy", C.MSG_INVOICE_BUSY, status=409)
        return _earlier(first, "open")
    if not placed.replay:  # the hosted invoice, after the commit; a failure leaves the order awaiting (Try again)
        try:
            order = xendit.ensure_invoice(placed.order.pk)
        except ApiError:
            order = placed.order
            order.refresh_from_db()
        placed = placement.Placed(order, placed.view_token, False)
    return placed


def _check_request(cp, site, *, lines, token, address, receiver):
    """(at, member, receiver, delivery address): the refusals that need no lock."""
    at = campaigns.now()  # the early refusals only; the order is priced by the reading under the locks
    _gate(cp, at)
    member = _require_eligible(site, token)
    _bundles(cp, lines, at)
    buyer = quote.Buyer(member, True)
    who = placement.clean_receiver(buyer, receiver or {})
    delivery = placement.clean_address(buyer, C.GUEST, address)
    if not payments.api_key_for(site):
        raise ApiError("method_unavailable", C.MSG_PAYMENT_UNAVAILABLE, status=409)
    return at, member, who, delivery


def _place_new(cp, site, key, *, lines, token, address, receiver, fingerprint):
    """The page's first order; None when another request placed one meanwhile."""
    _, _, who, delivery = _check_request(cp, site, lines=lines, token=token, address=address, receiver=receiver)
    with transaction.atomic():
        locked = Site.objects.select_for_update().get(pk=site.pk)
        if placement._replay(locked, key) is not None:
            return None
        return _create(cp, locked, key, lines=lines, token=token, who=who, delivery=delivery, fingerprint=fingerprint)


def _create(cp, locked, key, *, lines, token, who, delivery, fingerprint):
    """Under the Site row lock, inside the caller's transaction: every check, the stock and the order."""
    if locked.deleted_at or locked.operator_hold or not billing.position(locked).storefront_served:
        raise ApiError("not_found", "Not found.", status=404)
    name, mobile, email = who
    rows = sale_stock.lock_rows(locked, campaign=cp)
    at = campaigns.now()  # read after every lock: this one reading decides gate, prices, gifts and fingerprint
    _gate(cp, at)  # asked again under the locks
    member = _require_eligible(locked, token)
    wanted, need, offer = _check_offer(
        cp, {code: row.units_left for code, row in rows.items()}, _bundles(cp, lines, at), fingerprint)
    total = _totals(wanted)[1]
    raw = secrets.token_urlsafe(C.VIEW_TOKEN_BYTES)
    sale_stock.deduct(rows, need)
    order = ShopOrder.objects.create(
        site=locked, order_number=placement._next_number(locked), buyer_kind=C.MEMBER, member=member,
        ship_mode=C.GUEST, receiver_name=name, receiver_mobile=mobile, contact_email=email,
        delivery_address=delivery, payment_status=C.AWAITING_XENDIT, payment_method=C.XENDIT,
        xendit_external_id=xendit.new_external_id(locked), subtotal_centavos=total,
        shipping_charged_centavos=0, shipping_computed_centavos=None, shipping_policy=C.ZERO,
        total_centavos=total, quote_fingerprint=offer, idempotency_key=key,
        view_token_hash=placement.token_hash(raw), campaign=cp.key,
    )
    position = 0
    for bundle, qty in wanted:
        position += 1
        ShopOrderLine.objects.create(
            order=order, position=position, product_id=bundle.id, code=bundle.order_line_code,
            name=bundle.order_line_name,
            revision=1, srp_centavos=bundle.retail_centavos, earnings_rate=Decimal("0"), quantity=qty,
            line_srp_total_centavos=bundle.retail_centavos * qty, line_earnings_centavos=0,
            line_members_total_centavos=bundle.price_centavos * qty,
            line_charged_centavos=bundle.price_centavos * qty,
        )
        for gift in _gifts(cp, bundle):  # the free gifts follow their bundle, written at 0
            position += 1
            ShopOrderLine.objects.create(
                order=order, position=position, product_id=gift["code"], code=gift["code"],
                name=f"FREE {gift['name']}", revision=1, srp_centavos=0, earnings_rate=Decimal("0"),
                quantity=gift["qty"] * qty, line_srp_total_centavos=0, line_earnings_centavos=0,
                line_members_total_centavos=0, line_charged_centavos=0,
            )
    order.add_event(C.EVENT_PLACED, actor_type="buyer", actor_ref=member.pk)
    return placement.Placed(order, raw, False)


# -- the same page places again (FIX-A-CONTRACT) --------------------------------------------------

PAID = (C.VERIFIED, C.XENDIT_MISMATCH)  # money has arrived


def _earlier(order, word):
    return placement.Placed(order, "", True, word)


def _exact(first, address, receiver, fingerprint):
    """The posted request is the one that made `first`."""
    if not _same(fingerprint, first.quote_fingerprint):
        return False
    buyer = quote.Buyer(first.member, True)
    try:
        name, mobile, _ = placement.clean_receiver(buyer, receiver or {})
        delivery = placement.clean_address(buyer, C.GUEST, address)
    except ApiError:
        return False
    return (name, mobile, delivery) == (first.receiver_name, first.receiver_mobile, first.delivery_address)


def _retry(cp, site, key, first, **posted):
    """The member's key already names an order. The exact request again answers by that order's state: awaiting
    payment, the same order; paid, "paid"; anything else is a new request. A changed request closes the unpaid order
    and places the new one. None when the key or the order moved meanwhile (look again)."""
    exact = _exact(first, posted["address"], posted["receiver"], posted["fingerprint"])
    if first.payment_status in PAID:
        return _earlier(first, "paid")
    if exact and first.payment_status == C.AWAITING_XENDIT:
        if cache.get(xendit.close_note_key(first.pk)) is None:
            return placement.Placed(first, "", True)
        return _half_closed(key, first)
    try:  # the new request must be good before the first order is touched
        new = _checked(cp, site, first, **posted)
    except ApiError:
        if ShopOrder.objects.filter(pk=first.pk, idempotency_key=key).exists():
            raise
        return None  # a twin request placed the new order meanwhile
    if first.payment_status != C.AWAITING_XENDIT:  # already expired: nothing to close at Xendit
        return _replace(cp, site, key, first.pk, claim=None, **new)
    with _claimed(first.pk) as claim:
        if claim is None:
            return _earlier(first, "open")
        first = ShopOrder.objects.select_related("site").get(pk=first.pk)
        if first.idempotency_key != key:
            return None
        if first.payment_status == C.AWAITING_XENDIT:
            outcome = xendit.close_invoices(first)
            if outcome != "closed":
                return _earlier(first, outcome)
        return _replace(cp, site, key, first.pk, claim=claim, **new)


def _checked(cp, site, first, *, lines, token, address, receiver, fingerprint):
    """Every check of a new request that needs no lock, the first order's held units counted as available.
    Returns what `_create` takes."""
    at, _, who, delivery = _check_request(
        cp, site, lines=lines, token=token, address=address, receiver=receiver)
    wanted = _bundles(cp, lines, at)
    left = sale_stock.units_left(site, cp)
    if sale_stock.holds_stock(first):  # the first order's units come back when it closes
        for code, units in sale_stock.order_need(first, cp).items():
            left[code] = left.get(code, 0) + units
    _check_offer(cp, left, wanted, fingerprint)
    return {"lines": lines, "token": token, "who": who, "delivery": delivery, "fingerprint": fingerprint}


@contextmanager
def _claimed(order_pk):
    """The order's invoice claim, as (key, ours); None when another request holds it."""
    claim, mine = xendit.claim_key(order_pk), secrets.token_hex(16)
    if not cache.add(claim, mine, xendit.CLOSE_CLAIM_SECONDS):
        yield None
        return
    try:
        yield claim, mine
    finally:
        if cache.get(claim) == mine:
            cache.delete(claim)


def _half_closed(key, first):
    """A close was started and never confirmed, so the stored link may be dead: ask Xendit before handing it out.
    Still payable: the same order. No longer payable: closed here, and the next look places the new one."""
    with _claimed(first.pk) as claim:
        if claim is None:
            return _earlier(first, "open")
        first = ShopOrder.objects.select_related("site").get(pk=first.pk)
        if first.idempotency_key != key or first.payment_status != C.AWAITING_XENDIT:
            return None
        outcome = xendit.invoice_outcome(first)
        if outcome == "payable":
            cache.delete(xendit.close_note_key(first.pk))
            return placement.Placed(first, "", True)
        if outcome != "closed":
            return _earlier(first, outcome)
        with transaction.atomic():
            Site.objects.select_for_update().get(pk=first.site_id)
            first = ShopOrder.objects.select_for_update().select_related("site").get(pk=first.pk)
            if cache.get(claim[0]) != claim[1]:
                return _earlier(first, "open")  # our claim ran out
            xendit.expire_replaced(first)
        return None


def _replace(cp, site, key, first_pk, *, claim, **new):
    """One transaction: the first order closed (its invoices already are) with its key moved aside, and the new
    order under that key. A refusal of the new order leaves an order closed here closed; one that was closed before
    this request (no claim) is left as it was, key and all."""
    refused = None
    with transaction.atomic():
        locked = Site.objects.select_for_update().get(pk=site.pk)
        first = ShopOrder.objects.select_for_update().select_related("site").get(pk=first_pk)
        if first.idempotency_key != key:
            return None
        if first.payment_status in PAID:
            return _earlier(first, "paid")
        if first.payment_status == C.AWAITING_XENDIT and (claim is None or cache.get(claim[0]) != claim[1]):
            return _earlier(first, "open")  # not confirmed closed, or our claim ran out
        xendit.expire_replaced(first)
        xendit.move_key(first, hashlib.sha256(f"shop-replaced:{first.pk}:{key}".encode()).hexdigest())
        try:
            with transaction.atomic():
                placed = _create(cp, locked, key, **new)
        except ApiError as exc:
            if claim is None:
                raise  # rolls the whole transaction back
            refused = exc
    if refused:
        raise refused
    return placed
