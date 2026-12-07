"""The per-site Xendit webhook (spec v1.12 7.1: a webhook verified for one site can never mark a
payment on another site). Adapted from TWCinc negosyoonline_orders/webhooks.py.

    POST /v1/webhooks/xendit/{webhook_key}/    header x-callback-token

The path names the site's random webhook key; the token is compared (constant time) with that
site's own decrypted token; only that site's orders can match. Auth is none: the token is the
authority. Answers 404 while XENDIT_ENABLED is off, for an unknown key, a deleted site or a site
that is not a Santé site. A duplicate event answers 200 and changes nothing. Never logs a header
value or a body; logs carry site ids only.
"""
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.common.errors import ApiError
from apps.payments import crypto, services as payments, xendit_client
from apps.payments.models import SiteXenditCredential, XenditEvent
from apps.sites import templates

logger = logging.getLogger(__name__)
MAX_BODY = 65536
EVENT_UNIQUE = "payments_xendit_event_uniq"


REREAD_STATUSES = ("PAID", "SETTLED")
UNVERIFIED = "unverified"
UNVERIFIED_SUFFIX = ":unverified"


class DuplicateEvent(Exception):
    pass


class XenditUnreachable(Exception):
    """Xendit could not answer the re-read: nothing is written and the webhook answers 500."""


def _reread(site, posted):
    """A PAID or SETTLED delivery is only a hint: Xendit's own answer for that invoice, read with the
    site's own key, is what is applied. Returns that answer as an InvoiceState, or None when it
    cannot be trusted (no key or invoice id, Xendit refuses the key or does not know the invoice, a
    different reference, a status that is not PAID or SETTLED, an unreadable body): nothing is
    applied and retrying cannot help. Raises XenditUnreachable when Xendit cannot be reached. Runs
    before any transaction or lock, so no row is held while Xendit is slow."""
    key = payments.api_key_for(site)
    if not key or not posted.invoice_id:
        return None
    try:
        doc = xendit_client.get_invoice(key, posted.invoice_id)
    except xendit_client.XenditError as exc:
        if exc.kind == "unavailable":
            raise XenditUnreachable() from None
        return None  # unauthorized or invalid: the invoice is not readable with this site's key
    except Exception:  # noqa: BLE001 - never trust or crash on an odd read
        raise XenditUnreachable() from None
    if not isinstance(doc, dict):
        return None
    try:
        fetched = xendit_client.parse_invoice(doc)
    except (AttributeError, TypeError, ValueError):
        return None
    if fetched.external_id != posted.external_id or fetched.status not in REREAD_STATUSES:
        return None
    if fetched.invoice_id != posted.invoice_id:
        return None
    return fetched


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def _dispatch(site, state):
    """(outcome, order pk) from the app whose order the reference names, else no_match."""
    from apps.pack import xendit as pack_xendit
    from apps.shop import xendit as shop_xendit  # an affiliate shop order: reference sp-...
    return pack_xendit.handle(site, state) or shop_xendit.handle(site, state) or ("no_match", None)


def record_unverified(site, state, *, event_id, event_type, body_sha256, source):
    """Record a PAID or SETTLED delivery that Xendit's own answer did not confirm, with nothing
    applied. The id carries a suffix so it never blocks the real event of that invoice (a later
    delivery or the reconcile run); the same unverified delivery twice is a duplicate."""
    try:
        with transaction.atomic():
            XenditEvent.objects.create(
                site=site, provider_event_id=(event_id[:128 - len(UNVERIFIED_SUFFIX)] + UNVERIFIED_SUFFIX),
                event_type=event_type[:64], external_id=state.external_id, invoice_id=state.invoice_id,
                body_sha256=body_sha256, outcome=UNVERIFIED, order_ref=None, source=source,
            )
    except IntegrityError as exc:
        if EVENT_UNIQUE in str(exc) or "provider_event_id" in str(exc):
            raise DuplicateEvent() from exc
        raise
    logger.warning("xendit webhook unverified site=%s", site.pk)


def record_event(site, state, *, event_id, event_type, body_sha256, source):
    """One outer transaction: the handler decides and applies (it locks the site row, then the
    order row); then the event row is inserted in its own savepoint. Only an IntegrityError from the
    (site, provider_event_id) constraint is a duplicate: it rolls back the whole outer transaction
    and raises DuplicateEvent. Any other exception propagates and rolls everything back."""
    with transaction.atomic():
        outcome, ref = _dispatch(site, state)
        try:
            with transaction.atomic():
                XenditEvent.objects.create(
                    site=site, provider_event_id=event_id, event_type=event_type[:64],
                    external_id=state.external_id, invoice_id=state.invoice_id,
                    body_sha256=body_sha256, outcome=outcome, order_ref=ref, source=source,
                )
        except IntegrityError as exc:
            if EVENT_UNIQUE in str(exc) or "provider_event_id" in str(exc):
                raise DuplicateEvent() from exc
            raise
    return outcome, ref


def handle(webhook_key, request):
    """Process one delivery; returns the JSON body to answer with, or raises ApiError."""
    if not settings.XENDIT_ENABLED:
        raise _not_found()
    cred = (
        SiteXenditCredential.objects.select_related("site").filter(webhook_key=webhook_key)
        .exclude(webhook_token_ciphertext="").first()
    )
    if cred is None or cred.site.deleted_at is not None or cred.site.template != templates.SANTE:
        raise _not_found()
    site = cred.site
    try:
        expected = crypto.decrypt(cred.webhook_token_ciphertext)
    except crypto.SecretKeyError:
        raise ApiError("payments_unavailable", "Payments are not available right now.", status=503) from None
    supplied = request.headers.get("x-callback-token") or ""
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        logger.warning("xendit webhook refused site=%s code=invalid_token", site.pk)
        raise ApiError("invalid_token", "Invalid token.", status=401)
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY:
        raise ApiError("payload_too_large", "Payload too large.", status=413)
    body = request.body
    if len(body) > MAX_BODY:
        raise ApiError("payload_too_large", "Payload too large.", status=413)
    try:
        doc = json.loads(body)
        state = xendit_client.parse_invoice(doc)
    except (ValueError, TypeError, AttributeError):
        raise ApiError("invalid_payload", "Invalid payload.", status=400) from None
    if not state.external_id or not state.status:
        raise ApiError("invalid_payload", "Invalid payload.", status=400)
    event_id = (request.headers.get("webhook-id") or f"{state.invoice_id}:{state.status}")[:128]
    if XenditEvent.objects.filter(site=site, provider_event_id=event_id).exists():
        return {"received": True}
    event_type, body_sha256 = str(doc.get("event") or "invoice"), hashlib.sha256(body).hexdigest()
    unverified = False
    if state.status in REREAD_STATUSES:
        try:
            fetched = _reread(site, state)
        except XenditUnreachable:
            logger.warning("xendit webhook reread unavailable site=%s", site.pk)
            raise ApiError("processing_failed", "Processing failed.", status=500) from None
        if fetched is None:
            unverified = True
        else:
            state = fetched  # Xendit's answer, never the posted body
    try:
        if unverified:
            record_unverified(
                site, state, event_id=event_id, event_type=event_type, body_sha256=body_sha256, source="webhook",
            )
        else:
            record_event(
                site, state, event_id=event_id, event_type=event_type, body_sha256=body_sha256, source="webhook",
            )
    except DuplicateEvent:
        return {"received": True}  # a concurrent delivery of this event won; everything rolled back
    except Exception:  # noqa: BLE001 - not a duplicate: Xendit must redeliver
        logger.exception("xendit webhook failed site=%s", site.pk)
        raise ApiError("processing_failed", "Processing failed.", status=500) from None
    return {"received": True}
