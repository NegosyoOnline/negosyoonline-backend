"""The sale campaigns (12.12, Christmas Gift, Year-End; apps/shop/campaigns.py): eligibility, state, quote and placement (adapted from apps/shop/quote.py and placement.py).

The server alone prices: the browser sends bundle ids and quantities. Quote and placement both check the
campaign state, the buyer, the bundle ids and the aggregate component stock across the whole cart.
Placement is one transaction: lock the stock rows, check, deduct, create the order and its lines; a refusal
writes nothing. Shipping is free, payment is Xendit, the commission is 0 (earnings_rate 0)."""
import hashlib
import hmac
import json
import secrets
from decimal import Decimal

from django.conf import settings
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


def _gate(cp):
    """The campaign state must be `during`; else 409."""
    state = cp.state()
    if state == campaigns.BEFORE:
        raise ApiError("sale_not_started", cp.msg_not_started, status=409)
    if state == campaigns.AFTER:
        raise ApiError("sale_ended", cp.msg_ended, status=409)


def _require_eligible(site, token):
    member, reason = eligibility(site, token)
    if reason:
        raise ApiError("not_eligible", MSG_NOT_ELIGIBLE, status=409, fields={"reason": [reason]})
    return member


def _bundles(cp, raw_lines):
    """[(Bundle, qty)] for the posted lines; only the ids of bundles on sale are accepted. A retired id (an
    open page or cart from before the change) is refused, never swapped."""
    wanted = quote.clean_lines(raw_lines)
    gone = {b.id for b in cp.retired}
    if any(bundle_id in gone for bundle_id, _ in wanted):
        # No `fields`: the old page script would treat them as shown (and mark the bundle sold out), hiding the message.
        raise ApiError("bundle_updated", MSG_BUNDLE_UPDATED, status=409)
    out = []
    for bundle_id, qty in wanted:
        bundle = cp.by_id.get(bundle_id)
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


def _fingerprint(lines, total):
    payload = [[[b.id, b.price_centavos, qty] for b, qty in lines], total]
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
    member, reason = eligibility(site, token)
    left = sale_stock.units_left(site, cp)
    products = _components_info(cp, site)

    def component(code, qty):
        product = products.get(code)
        return {
            "code": code, "name": product.name if product else code, "qty": qty,
            "image_url": media.url_for(product.image_key) if product else "",
        }

    at = campaigns.now()
    return {
        "campaign": cp.key, "title": cp.title,
        "state": cp.state(at), "starts_at": cp.starts_at.isoformat(), "ends_at": cp.ends_at.isoformat(),
        "server_now": at.isoformat(), "eligible": reason is None, "reason": reason,
        "bundles": [{
            "id": b.id, "label": b.label, "name": b.name, "description": b.description,
            "components": [component(code, qty) for code, qty in b.components],
            "gifts": _gifts(cp, b),
            "retail_centavos": b.retail_centavos, "price_centavos": b.price_centavos,
            "savings_centavos": b.savings_centavos,
            "sold_out": bool(sale_stock.short_codes(left, cp.required_components([(b, 1)]))),
        } for b in cp.bundles],
        "payment_methods": ["xendit"],
    }


def quote_cart(cp, site, raw_lines, token):
    _gate(cp)
    _require_eligible(site, token)
    lines = _bundles(cp, raw_lines)
    need = _check_stock(cp, sale_stock.units_left(site, cp), lines)
    retail, total = _totals(lines)
    return {
        "lines": [{
            "id": b.id, "name": b.name, "description": b.description, "qty": q, "gifts": _gifts(cp, b),
            "unit_price_centavos": b.price_centavos, "line_retail_centavos": b.retail_centavos * q,
            "line_total_centavos": b.price_centavos * q,
        } for b, q in lines],
        "retail_total_centavos": retail, "discount_centavos": retail - total, "subtotal_centavos": total,
        "shipping_centavos": 0, "total_centavos": total, "components_required": need,
        "fingerprint": _fingerprint(lines, total),
    }


def place(cp, site, *, lines, token, address, receiver, fingerprint, submit_key, ip=None):
    """Place one sale order. Returns placement.Placed. Raises ApiError."""
    key = placement.idempotency_key(submit_key)
    first = placement._replay(site, key)
    if first is not None:
        return placement.Placed(first, "", True)
    _gate(cp)
    member = _require_eligible(site, token)
    wanted = _bundles(cp, lines)
    buyer = quote.Buyer(member, True)
    name, mobile, email = placement.clean_receiver(buyer, receiver or {})
    delivery = placement.clean_address(buyer, C.GUEST, address)
    if not payments.api_key_for(site):
        raise ApiError("method_unavailable", C.MSG_PAYMENT_UNAVAILABLE, status=409)
    raw = secrets.token_urlsafe(C.VIEW_TOKEN_BYTES)
    with transaction.atomic():
        locked = Site.objects.select_for_update().get(pk=site.pk)
        again = placement._replay(locked, key)
        if again is not None:
            return placement.Placed(again, "", True)
        if locked.deleted_at or locked.operator_hold or not billing.position(locked).storefront_served:
            raise ApiError("not_found", "Not found.", status=404)
        _gate(cp)  # asked again under the lock
        member = _require_eligible(locked, token)
        rows = sale_stock.lock_rows(locked, campaign=cp)
        need = _check_stock(cp, {code: row.units_left for code, row in rows.items()}, wanted)
        retail, total = _totals(wanted)
        if not hmac.compare_digest(str(fingerprint or ""), _fingerprint(wanted, total)):
            raise ApiError("prices_changed", C.MSG_PRICES_CHANGED, status=409)
        sale_stock.deduct(rows, need)
        order = ShopOrder.objects.create(
            site=locked, order_number=placement._next_number(locked), buyer_kind=C.MEMBER, member=member,
            ship_mode=C.GUEST, receiver_name=name, receiver_mobile=mobile, contact_email=email,
            delivery_address=delivery, payment_status=C.AWAITING_XENDIT, payment_method=C.XENDIT,
            xendit_external_id=xendit.new_external_id(locked), subtotal_centavos=total,
            shipping_charged_centavos=0, shipping_computed_centavos=None, shipping_policy=C.ZERO,
            total_centavos=total, quote_fingerprint=_fingerprint(wanted, total), idempotency_key=key,
            view_token_hash=placement.token_hash(raw), campaign=cp.key,
        )
        position = 0
        for bundle, qty in wanted:
            position += 1
            ShopOrderLine.objects.create(
                order=order, position=position, product_id=bundle.id, code=bundle.id, name=bundle.order_line_name,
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
    try:  # the hosted invoice, after the commit; a failure leaves the order awaiting (Try again)
        order = xendit.ensure_invoice(order.pk)
    except ApiError:
        order.refresh_from_db()
    return placement.Placed(order, raw, False)
