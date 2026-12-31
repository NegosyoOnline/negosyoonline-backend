"""Xendit hosted-invoice payment of an affiliate's shop order. Adapted from apps/pack/xendit.py (itself the
port of TWCinc's invoice steps), reduced to what a shop order needs: no member to create, no registration.

Every call uses the site's OWN key (apps.payments.services.api_key_for). Only the authenticated webhook
(apps.payments.webhooks) or a server-to-server read of the invoice (apps.payments.reconcile) reaches
`apply_state`; nothing the browser sends does. The amount is the order's frozen total (items plus shipping).
References are `sp-{site}-{24 hex}`; pack's are `np-...`, which is how the shared dispatch tells them apart.
Lock order: the Site row, then the order row. Logs carry site ids only."""
import logging
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common import throttle
from apps.common.errors import ApiError
from apps.payments import services as payments, xendit_client
from apps.shop import campaigns, constants as C, notices, sale_stock
from apps.shop.models import ShopOrder
from apps.sites.models import Site

logger = logging.getLogger(__name__)

CLAIM_SECONDS = 2 * (xendit_client.CONNECT_TIMEOUT + xendit_client.READ_TIMEOUT) + 30
WAIT_SECONDS, WAIT_STEP = 10, 0.5
# Closing an order's invoices makes a lookup, an expire per live invoice and a lookup again.
CLOSE_CLAIM_SECONDS = 4 * (xendit_client.CONNECT_TIMEOUT + xendit_client.READ_TIMEOUT) + 30
INVOICELESS_EXPIRY = timedelta(hours=2)
READ_GRACE = timedelta(hours=1)


def amount(order):
    """The order's own frozen total, in pesos."""
    return Decimal(order.total_centavos) / 100


def new_external_id(site):
    return f"{C.EXTERNAL_PREFIX}{site.pk}-{uuid.uuid4().hex[:24]}"


def _expiry(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return timezone.now() + timedelta(seconds=C.INVOICE_SECONDS)


def _save(order, fields):
    order.state_version += 1
    order.save(update_fields=[*fields, "state_version", "updated_at"])


def _problem(order, kind):
    logger.warning("shop xendit payment needs attention site=%s order=%s kind=%s", order.site_id, order.pk, kind)


# ---- the invoice step ----

def store_invoice(order, inv):
    order.xendit_invoice_id = str(inv.get("id") or "")[:64]
    order.xendit_invoice_url = str(inv.get("invoice_url") or "")[:500]
    order.xendit_expires_at = _expiry(inv.get("expiry_date"))
    _save(order, ["xendit_invoice_id", "xendit_invoice_url", "xendit_expires_at"])
    return order


def return_url(order):
    """Where Xendit sends the buyer back (success and failure alike): the site's public host, never the
    request's, plus this order's id so the page can read its state. "" when the site has no host."""
    from apps.sites import custom_hosts

    base = custom_hosts.public_base_url(order.site)
    sale = campaigns.get(order.campaign)
    path = sale.return_path if sale else C.RETURN_PATH
    return f"{base}{path}?order={order.public_id}" if base else ""


def claim_key(order_pk):
    """Held by whoever is creating or closing an order's invoice at Xendit."""
    return f"shop-invoice-claim:{order_pk}"


def close_note_key(order_pk):
    """Set while a close of this order was started: its stored invoice link may already be dead."""
    return f"shop-invoice-closing:{order_pk}"


def ensure_invoice(order_pk):
    """Create or adopt the site's Xendit invoice for this order, outside any order lock (read, call, then
    lock to store). A cache claim and a lookup by our reference before every create keep a retry from
    making a second invoice. No key or an unreachable Xendit: 503 `xendit_unavailable`; the order stays
    awaiting_xendit and the page offers Try again."""
    order = ShopOrder.objects.select_related("site").get(pk=order_pk)
    if order.xendit_invoice_url or order.payment_status != C.AWAITING_XENDIT:
        return order
    api_key = payments.api_key_for(order.site)
    back = return_url(order)
    sale = campaigns.get(order.campaign)
    if not api_key or not back:
        raise ApiError("xendit_unavailable", C.MSG_PAYMENT_UNAVAILABLE_XENDIT, status=503)
    claim = claim_key(order.pk)
    if not cache.add(claim, 1, CLAIM_SECONDS):
        return wait_for_invoice(order.pk)
    try:
        # Read again now that the claim is ours: the order may have been closed since the read above.
        order = ShopOrder.objects.select_related("site").get(pk=order_pk)
        if order.xendit_invoice_url or order.payment_status != C.AWAITING_XENDIT:
            return order
        try:
            found = xendit_client.find_invoices(api_key, order.xendit_external_id)
            if len(found) > 1:
                _problem(order, "several_invoices")
            inv = xendit_client.newest_unexpired(found) or xendit_client.create_invoice(
                api_key, external_id=order.xendit_external_id, amount=amount(order),
                description=f"Order {order.order_number}", duration_seconds=sale.invoice_seconds if sale else C.INVOICE_SECONDS,
                success_url=back, failure_url=back,
            )
        except xendit_client.XenditError as exc:
            if exc.kind == "unauthorized":
                try:
                    payments.mark_key_failed(order.site)
                except Exception:  # noqa: BLE001
                    logger.exception("shop xendit mark_key_failed failed site=%s", order.site_id)
            raise ApiError("xendit_unavailable", C.MSG_PAYMENT_UNAVAILABLE_XENDIT, status=503) from None
        with transaction.atomic():
            order = ShopOrder.objects.select_for_update().select_related("site").get(pk=order_pk)
            if order.xendit_invoice_url or order.payment_status != C.AWAITING_XENDIT:
                return order
            store_invoice(order, inv)
    finally:
        cache.delete(claim)
    return order


# ---- closing an order that a changed one replaces ----

def _our_invoices(api_key, order):
    docs = xendit_client.find_invoices(api_key, order.xendit_external_id, strict=True)
    if order.xendit_invoice_id and all(str(d.get("id") or "") != order.xendit_invoice_id for d in docs):
        raise xendit_client.XenditError("unavailable")  # the invoice we stored is missing: no answer
    return docs


def _status(doc):
    return str(doc.get("status") or "").upper()


def _mark_unauthorized(order, exc):
    if exc.kind == "unauthorized":
        try:
            payments.mark_key_failed(order.site)
        except Exception:  # noqa: BLE001
            logger.exception("shop xendit mark_key_failed failed site=%s", order.site_id)


def _record_paid(order, docs):
    """True when one of them is paid, and that is now recorded."""
    paid = next((d for d in docs if _status(d) in ("PAID", "SETTLED")), None)
    if paid is None:
        return False
    from apps.payments import reconcile

    reconcile.apply_invoice(order.site, order.xendit_external_id, paid)
    return True


def invoice_outcome(order):
    """One lookup, nothing expired. Call with the order's invoice claim held and no lock. "payable": the invoice we
    link to can be paid. "closed": Xendit confirms none can. "paid": one is, and that is now recorded. "open": no
    clear answer."""
    api_key = payments.api_key_for(order.site)
    if not api_key:
        return "open"
    try:
        docs = _our_invoices(api_key, order)
    except xendit_client.XenditError as exc:
        _mark_unauthorized(order, exc)
        return "open"
    if _record_paid(order, docs):
        return "paid"
    if all(_status(d) == "EXPIRED" for d in docs):
        return "closed"
    stored = order.xendit_invoice_id
    if any(_status(d) == "PENDING" and (not stored or str(d.get("id")) == stored) for d in docs):
        return "payable"
    return "open"


def close_invoices(order):
    """Make sure no invoice of this order can be paid. Call with the order's invoice claim held and no lock.
    "closed": Xendit confirms none is payable. "paid": one is paid, and that is now recorded. "open": no clear
    answer, so nothing may be released."""
    api_key = payments.api_key_for(order.site)
    if not api_key:
        return "open"
    try:
        docs = _our_invoices(api_key, order)
        live = [d for d in docs if _status(d) != "EXPIRED"]
        if live and not any(_status(d) in ("PAID", "SETTLED") for d in live):
            sale = campaigns.get(order.campaign)  # noted before the first expire, for as long as an invoice lives
            life = sale.invoice_seconds if sale else C.INVOICE_SECONDS
            cache.set(close_note_key(order.pk), 1, life + int(READ_GRACE.total_seconds()))
            for doc in live:
                try:
                    xendit_client.expire_invoice(api_key, doc.get("id"))
                except xendit_client.XenditError:
                    # It may have been paid this moment, or this key may not be allowed to expire: the lookup below
                    # decides, and only a lookup answering unauthorized marks the key as failed.
                    pass
            docs = _our_invoices(api_key, order)
    except xendit_client.XenditError as exc:
        _mark_unauthorized(order, exc)
        return "open"
    if _record_paid(order, docs):
        return "paid"
    return "closed" if all(_status(d) == "EXPIRED" for d in docs) else "open"


def expire_replaced(order):
    """After `close_invoices` answered "closed", under the Site and order row locks: expired, stock back once."""
    if order.payment_status != C.AWAITING_XENDIT:
        return
    order.payment_status = C.XENDIT_EXPIRED
    _save(order, ["payment_status"])
    order.add_event(C.EVENT_XENDIT_EXPIRED, note="replaced by a changed order")
    sale_stock.release(order)


def move_key(order, key):
    order.idempotency_key = key
    _save(order, ["idempotency_key"])


def _sleep(seconds):
    time.sleep(seconds)  # replaced in tests


def wait_for_invoice(order_pk):
    waited = 0.0
    while True:
        order = ShopOrder.objects.select_related("site").get(pk=order_pk)
        if order.xendit_invoice_url or order.payment_status != C.AWAITING_XENDIT:
            return order
        if waited >= WAIT_SECONDS:
            raise ApiError("invoice_busy", C.MSG_INVOICE_BUSY, status=409)
        _sleep(WAIT_STEP)
        waited += WAIT_STEP


def continue_url(order):
    """The order's OWN stored invoice URL while awaiting_xendit and unexpired, else None."""
    if order is None or order.payment_status != C.AWAITING_XENDIT or not order.xendit_invoice_url:
        return None
    if order.xendit_expires_at and order.xendit_expires_at <= timezone.now():
        return None
    return order.xendit_invoice_url


def retry_invoice(order):
    """Try again for an invoice-less awaiting order: the same order; 5 per hour per order."""
    if order.payment_status != C.AWAITING_XENDIT or order.xendit_invoice_url:
        raise ApiError("nothing_to_retry", C.MSG_WRONG_STATUS, status=409)
    scope, limit, window = C.INVOICE_RETRY_LIMIT
    throttle.hit(scope, order.pk, limit=limit, window=window)
    return ensure_invoice(order.pk)


def can_pay_again(order):
    """An expired Xendit order may get a fresh invoice (same order, new reference)."""
    # A 12.12 sale order gave its stock back when it expired: it is placed again, not paid again.
    return order.payment_method == C.XENDIT and order.payment_status == C.XENDIT_EXPIRED and not order.campaign


def pay_again(order):
    """A fresh invoice for an expired order: the same order, a new external id, back to awaiting_xendit.
    The old invoice has expired at Xendit, so a payment can no longer arrive on the old reference."""
    scope, limit, window = C.INVOICE_RETRY_LIMIT
    throttle.hit(scope, order.pk, limit=limit, window=window)
    with transaction.atomic():
        order = ShopOrder.objects.select_for_update().select_related("site").get(pk=order.pk)
        if not can_pay_again(order):
            raise ApiError("nothing_to_retry", C.MSG_WRONG_STATUS, status=409)
        old = order.xendit_external_id
        order.xendit_external_id = new_external_id(order.site)
        order.xendit_invoice_id, order.xendit_invoice_url, order.xendit_expires_at = "", "", None
        order.payment_status = C.AWAITING_XENDIT
        _save(order, ["xendit_external_id", "xendit_invoice_id", "xendit_invoice_url", "xendit_expires_at", "payment_status"])
        order.add_event(C.EVENT_PLACED, note=f"pay again; was {old}"[:C.NOTE_MAX], actor_type="buyer")
    return ensure_invoice(order.pk)


def read_once(order, every=5):
    """Ask Xendit itself for the invoice of a waiting order (at most one read per order every few
    seconds), so the return page shows a payment without waiting for the webhook. Never fails."""
    if order.payment_status != C.AWAITING_XENDIT or not order.xendit_invoice_id:
        return order
    if cache.add(f"shop-verify:{order.pk}", 1, every):
        from apps.payments import reconcile

        reconcile.verify_invoice(order.site, order.xendit_invoice_id, order.xendit_external_id)
        order.refresh_from_db()
    return order


# ---- the outcome of an event (webhook or server-side read) ----

def apply_state(site, state, *, now=None):
    """Apply one verified invoice state to the order it names, inside the caller's transaction.
    Returns (outcome, order pk or None)."""
    Site.objects.select_for_update().filter(pk=site.pk).first()
    order = ShopOrder.objects.select_for_update().filter(site=site, xendit_external_id=state.external_id).first()
    if order is None:
        return "no_match", None
    now = now or timezone.now()
    paid_like = state.status in ("PAID", "SETTLED")
    other_invoice = bool(order.xendit_invoice_id and state.invoice_id and state.invoice_id != order.xendit_invoice_id)
    if order.payment_status == C.VERIFIED:
        if paid_like and other_invoice:
            order.add_event(C.EVENT_XENDIT_LATE, note=f"second invoice {state.invoice_id}"[:C.NOTE_MAX])
            _problem(order, "second_invoice")
            return "superseded", order.pk
        if paid_like and not (order.xendit_paid_method and order.xendit_paid_channel):
            _fill_channel(order, state)
        return ("duplicate_state" if paid_like else "ignored"), order.pk
    if state.status == "EXPIRED":
        if order.payment_status == C.AWAITING_XENDIT and not other_invoice:
            order.payment_status = C.XENDIT_EXPIRED
            _save(order, ["payment_status"])
            order.add_event(C.EVENT_XENDIT_EXPIRED, note=state.invoice_id[:C.NOTE_MAX])
            sale_stock.release(order)
            return "applied", order.pk
        return "ignored", order.pk
    if not paid_like:
        return "ignored", order.pk
    if order.payment_status in (C.XENDIT_CLOSED, C.CANCELLED):
        order.add_event(C.EVENT_XENDIT_LATE, note="order closed")
        _problem(order, "closed_order_paid")
        return "superseded", order.pk
    if other_invoice:
        _problem(order, "other_invoice")
    if state.amount != amount(order) or state.currency != C.CURRENCY:
        if order.payment_status != C.XENDIT_MISMATCH:
            old = order.payment_status
            order.payment_status = C.XENDIT_MISMATCH
            _save(order, ["payment_status"])
            order.add_event(
                C.EVENT_XENDIT_MISMATCH, note=f"was {old}; paid {state.amount} {state.currency}"[:C.NOTE_MAX],
            )
        _problem(order, "amount_mismatch")
        return "amount_mismatch", order.pk
    return confirm_paid(order, state, now)


def confirm_paid(order, state, now):
    """The correct amount, from awaiting_xendit, xendit_expired or xendit_mismatch: paid. The owner gets
    "new order" now (not at placement) and the buyer the payment-confirmed email."""
    order.payment_status = C.VERIFIED
    order.verified_at = now
    order.xendit_invoice_id = state.invoice_id or order.xendit_invoice_id
    order.xendit_paid_method = state.payment_method
    order.xendit_paid_channel = state.payment_channel
    _save(order, ["payment_status", "verified_at", "xendit_invoice_id", "xendit_paid_method", "xendit_paid_channel"])
    order.add_event(C.EVENT_XENDIT_PAID, note=state.invoice_id[:C.NOTE_MAX])
    sale_stock.reclaim(order)  # a sale order paid after its units went back
    notices.after_commit(notices.payment_verified, order.pk)
    notices.after_commit(notices.new_order, order.pk)
    return "applied", order.pk


def _fill_channel(order, state):
    fields = []
    for field, value in (("xendit_paid_method", state.payment_method), ("xendit_paid_channel", state.payment_channel)):
        if value and not getattr(order, field):
            setattr(order, field, value)
            fields.append(field)
    if fields:
        _save(order, fields)


def handle(site, state):
    """The hook of the webhook and reconcile: None when the reference is not a shop order's."""
    if not state.external_id.startswith(C.EXTERNAL_PREFIX):
        return None
    return apply_state(site, state)


def handle_invoiceless(site, external_id, doc):
    """Reconcile, for an awaiting order with no stored invoice two hours after placement: an invoice
    found is adopted, none sets xendit_expired. True when this app owns the id."""
    if not external_id.startswith(C.EXTERNAL_PREFIX):
        return False
    with transaction.atomic():
        Site.objects.select_for_update().filter(pk=site.pk).first()
        order = ShopOrder.objects.select_for_update().filter(
            site=site, xendit_external_id=external_id, payment_status=C.AWAITING_XENDIT, xendit_invoice_id=""
        ).first()
        if order is None:
            return True
        if doc:
            store_invoice(order, doc)
        else:
            order.payment_status = C.XENDIT_EXPIRED
            _save(order, ["payment_status"])
            order.add_event(C.EVENT_XENDIT_EXPIRED, note="no invoice")
            sale_stock.release(order)
            _problem(order, "invoiceless_expired")
    return True


# ---- what reconcile reads ----

def awaiting_count(site):
    return ShopOrder.objects.filter(site=site, payment_status=C.AWAITING_XENDIT).count()


def pending(now):
    """(site id, invoice id, external id, invoiceless_due) of awaiting orders older than 15 minutes."""
    rows = (
        ShopOrder.objects.filter(payment_status=C.AWAITING_XENDIT, created_at__lte=now - timedelta(minutes=15))
        .filter(Q(xendit_expires_at__isnull=True) | Q(xendit_expires_at__gte=now - READ_GRACE))
        .values_list("site_id", "xendit_invoice_id", "xendit_external_id", "created_at")
    )
    for site_id, invoice_id, external_id, created_at in rows.iterator():
        yield site_id, invoice_id, external_id, (not invoice_id and created_at <= now - INVOICELESS_EXPIRY)


def _past_window(now):
    return (
        Q(xendit_expires_at__lt=now - READ_GRACE)
        | Q(xendit_expires_at__isnull=True, created_at__lt=now - (INVOICELESS_EXPIRY + READ_GRACE))
    )


def overdue(now):
    rows = (
        ShopOrder.objects.filter(payment_status=C.AWAITING_XENDIT).filter(_past_window(now))
        .values_list("site_id", "xendit_external_id")
    )
    yield from rows.iterator()


def expire_overdue(site, external_id, now):
    if not external_id.startswith(C.EXTERNAL_PREFIX):
        return False
    with transaction.atomic():
        Site.objects.select_for_update().filter(pk=site.pk).first()
        order = (
            ShopOrder.objects.select_for_update()
            .filter(site=site, xendit_external_id=external_id, payment_status=C.AWAITING_XENDIT)
            .filter(_past_window(now)).first()
        )
        if order is None:
            return True
        order.payment_status = C.XENDIT_EXPIRED
        _save(order, ["payment_status"])
        order.add_event(C.EVENT_XENDIT_EXPIRED, note="window passed")
        sale_stock.release(order)
        _problem(order, "window_expired" if order.xendit_invoice_id else "invoiceless_expired")
    return True
