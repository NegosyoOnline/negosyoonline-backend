"""The Membership Pack checkout routes of the storefront surface (registered by one line in
apps/storefront/api.py):

    POST /storefront/v1/checkout/contact/  {host, visitor_ip, token?, full_name, mobile, email,
        delivery_address?, enrollment_authorized, and optionally agreement_version_id +
        agreement_accept from an older storefront; the terms are accepted at onboarding/details/}
        -> {token, expires_at}: `token` is the raw checkout token, answered once on the first
        call and "" afterwards; `expires_at` is the sliding expiry for the cookie.
    POST /storefront/v1/checkout/check/    {host, visitor_ip, mobile, email} -> {errors}
    POST /storefront/v1/checkout/place/    multipart: host, visitor_ip, token, submit_key,
        account_id, reference_number, amount_sent, sender_bank, sender_first_name,
        sender_last_name, sender_account_number, transferred_at, proof (the file)
        -> {order_number, replay, pay_url}
        `pay_method` is "direct" (the default; the proof fields and file are required) or "xendit"
        (no proof; `pay_url` is the Xendit hosted invoice, null when it could not be created yet).
    POST /storefront/v1/checkout/payment-status/  {host, visitor_ip, token, retry?, order_ref?, recheck?}
        -> {payment_status, order_number, pay_url, package, via, retry_ok, paid, funnel}: what the return page
        shows; the browser never marks an order paid. `order_ref` is the signed `o` of the return address:
        with no live token, or one for another order, it answers `via` "ref" with payment_status, package,
        `funnel` and `paid`, and with order_number "" and pay_url null. `funnel` is the order's own stored one.
        `paid` is null unless payment_status is "paid", and null for a paid order that is a bank transfer or
        that the Subscriber verified by hand from the payment-problem list; otherwise, by token and by reference alike,
        {package_name, amount_centavos, order_number, paid_at (ISO 8601 or null)} and no personal data.
        `recheck` asks Xendit now; `retry_ok` true means the invoice is confirmed gone unpaid.

Every call carries the storefronts server's credential (the surface checks it). The token travels
as data: Django sets no cookie. While PACK_ENABLED is off, and for an unknown, foreign or non-Santé
host, every route answers the same 404 before any pack table is read.
"""
import ipaddress
import logging

from django.utils import timezone

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile

from apps.common import private_files, throttle
from apps.common.errors import ApiError
from apps.pack import (
    access, address_zip, checkout, visits, constants as C, dashboard, interfaces, notices, onboarding, panels, placement, policies, portal, records,
    onboarding_resume, registration, registration_rules, return_ref, review, xendit,
)
from apps.members import promo, referral, sessions, types
from apps.pack.models import PackOrder, PackProofSubmission, SanteRegistration
from apps.storefront.services import served_sante_site

logger = logging.getLogger(__name__)
router = Router()


def _site(host):
    site = served_sante_site(host) if settings.PACK_ENABLED else None
    if site is None:
        raise ApiError("not_found", "Not found.", status=404, event="site_not_found", reason="missing")
    return site


def _ip(value):
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return ""


def _expired():
    return ApiError("checkout_expired", C.MSG_CHECKOUT_EXPIRED, status=409)


class ContactIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    token: str = ""
    full_name: str = ""
    mobile: str = ""
    email: str = ""
    delivery_address: dict | None = None
    agreement_version_id: str = ""
    agreement_accept: str = ""
    enrollment_authorized: str = ""
    member_token: str = ""  # the signed-in AFFILIATE's member session (AFF-UPGRADE-SAME-ACCOUNT); any other session is ignored


class ContactOut(Schema):
    token: str
    expires_at: str
    promo_sms_consent_enabled: bool | None = None  # PROMO-CONSENT: omitted while PROMO_SMS_CONSENT_ENABLED is off
    promo_sms_version: str | None = None
    promo_sms_text: str | None = None


@router.post("/checkout/contact/", response=ContactOut, exclude_unset=True)
def checkout_contact(request, body: ContactIn):
    site, ip = _site(body.host), _ip(body.visitor_ip)
    portal.require_sale_open()  # L45: no Pack sale without the buyer portal

    def extras(token):
        return {
            records.AGREEMENT_KEY: records.agreement_from_post(
                token, version_id=body.agreement_version_id, accept=body.agreement_accept
            ),
            records.ENROLLMENT_KEY: records.enrollment_from_post(body.enrollment_authorized),
        }

    data = {
        "full_name": body.full_name, "mobile": body.mobile, "email": body.email,
        "delivery_address": body.delivery_address,
    }
    token = checkout.current(site, body.token) if body.token else None
    affiliate = checkout.bound_member(site, body.member_token)
    if token is None:
        token, raw = checkout.start_checkout(site, data, extras=extras, ip=ip, member=affiliate)
    else:
        token, raw = checkout.save_contact(site, token, data, extras=extras, ip=ip, member=affiliate), ""
    token.refresh_from_db()
    out = {"token": raw, "expires_at": token.expires_at.isoformat()}
    if promo.enabled():
        out.update(promo.contact_fields(site))
    return out


class CheckIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    mobile: str = ""
    email: str = ""


class CheckOut(Schema):
    errors: dict[str, list[str]]


@router.post("/checkout/check/", response=CheckOut)
def checkout_check(request, body: CheckIn):
    site = _site(body.host)
    return {"errors": checkout.check_contact(site, body.mobile, body.email, ip=_ip(body.visitor_ip))}


class PlaceIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    token: str = ""
    submit_key: str = ""
    account_id: str = ""
    reference_number: str = ""
    amount_sent: str = ""
    sender_bank: str = ""
    sender_name: str = ""
    sender_first_name: str = ""
    sender_last_name: str = ""
    sender_account_number: str = ""
    transferred_at: str = ""
    meta_consent: str = ""  # "1" when the visitor accepted tracking; Meta identifiers below are read only then
    fbp: str = ""
    fbc: str = ""
    user_agent: str = ""
    source_url: str = ""
    visitor_ref: str = ""  # the visit this buyer came from, when the storefront has one
    pay_method: str = "direct"  # "direct" (proof) or "xendit" (hosted invoice, no proof)
    package: str = ""  # "regular" (default), "sale_a" or "sale_b" (Upgrade Sale); an unknown one is 422
    sante_member_id: str = ""  # optional: the buyer's existing Santé member ID
    member_token: str = ""  # the signed-in affiliate's member session; required when the contact step bound this checkout to one
    contents: str = ""  # what the buyer was shown, "boxes" or "canister_shaker"; not the offer now = 409 offer_changed
    funnel: str = ""  # the page the checkout was opened from: "pack_page" or "upgrade_sale"; anything else is ignored
    promo_sms_ok: str = ""  # "1" opts in to promotional texts; read only while PROMO_SMS_CONSENT_ENABLED is on


class PlaceOut(Schema):
    order_number: str
    replay: bool
    pay_url: str | None = None


@router.post("/checkout/place/", response=PlaceOut)
def checkout_place(request, body: Form[PlaceIn], proof: File[UploadedFile] = None):
    site = _site(body.host)
    token = checkout.current(site, body.token)
    if token is None:
        raise _expired()
    data = body.dict()
    meta = {
        "consent": body.meta_consent == "1", "host": body.host, "url": body.source_url, "fbp": body.fbp,
        "fbc": body.fbc, "user_agent": body.user_agent, "visitor_ref": body.visitor_ref,
    }
    for name in ("meta_consent", "fbp", "fbc", "user_agent", "source_url", "visitor_ref", "pay_method", "promo_sms_ok", "package", "sante_member_id", "member_token", "contents", "funnel"):  # not proof fields
        data.pop(name)
    for name in ("sender_name", "sender_first_name", "sender_last_name"):
        if name not in request.POST:  # an absent field is not an empty one (the name rule reads presence)
            data.pop(name)
    placed = placement.place_pack_order(
        site, token, body.token, submit_key=body.submit_key, data=data, upload=proof,
        ip=_ip(body.visitor_ip), meta=meta, pay_method=body.pay_method or C.PAYMENT_METHOD,
        promo_sms_ok=body.promo_sms_ok == "1" and promo.enabled(),
        package=body.package or C.REGULAR, sante_member_id=body.sante_member_id, member_token=body.member_token,
        contents=body.contents, funnel=body.funnel,
    )
    visits.link_order(site, body.visitor_ref, placed.order)
    _attach_referrer(placed.order)
    return {
        "order_number": placed.order.order_number, "replay": placed.replay,
        "pay_url": xendit.continue_url(placed.order),
    }


def _attach_referrer(order):
    """The referral link the buyer came by (z8uq9mnumq). The order is placed; this never fails it."""
    try:
        with transaction.atomic():
            referral.attach_referrer(order)
    except Exception:  # noqa: BLE001
        logger.exception("referral attach failed")


class PaymentStatusIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    token: str = ""
    retry: bool = False
    order_ref: str = ""  # the signed `o` of the return address; never logged
    recheck: bool = False


class PaidOut(Schema):
    package_name: str
    amount_centavos: int
    order_number: str
    paid_at: str | None


class PaymentStatusOut(Schema):
    payment_status: str
    order_number: str
    pay_url: str | None = None
    package: str = ""  # "" only when the token has no order
    via: str = "token"  # "token" | "ref"
    retry_ok: bool = False
    paid: PaidOut | None = None
    funnel: str = ""  # the order's own stored funnel ("", "pack_page", "upgrade_sale"), for "Try again"


STATUS_NAMES = {
    C.AWAITING_XENDIT: "waiting", C.VERIFIED: "paid", C.XENDIT_EXPIRED: "expired",
    C.XENDIT_MISMATCH: "mismatch", C.XENDIT_CLOSED: "not_accepted", C.PENDING_REVIEW: "under_review", C.REJECTED: "needs_attention",
}


def status_name(order):
    """The return page's word for an order. A waiting order with no invoice yet is `no_invoice`."""
    if order.payment_status == C.AWAITING_XENDIT and not order.xendit_invoice_url:
        return "no_invoice"
    return STATUS_NAMES[order.payment_status]


PAID_PACKAGE_NAMES = {C.SALE_A: "Sante Membership Package A", C.SALE_B: "Sante Membership Package B"}


HAND_VERIFIED = (C.ACTION_ACCEPTED, C.ACTION_CONTACT_FIXED)  # the Subscriber verified it from the problem list


def paid_box(order):
    """What the "Payment successful" page shows, None until the order is paid. No personal data. Also None
    for a bank-transfer order (the amount the buyer sent can differ, and no payment time is recorded) and
    for an order the Subscriber verified by hand (HAND_VERIFIED): the amount really paid can differ from the
    price, and paid_at is when the store clicked. The amount is the order's own price. paid_at is Xendit's
    payment time, else None: when Xendit sends no usable one, xendit.confirm_paid stores our processing time in
    both paid_at and verified_at (the very same value), and the page must not show that as the payment time."""
    if order.payment_status != C.VERIFIED or order.payment_method != C.XENDIT:
        return None
    if order.payment_resolutions.filter(action__in=HAND_VERIFIED).exists():
        return None
    return {
        "package_name": PAID_PACKAGE_NAMES.get(order.package, "Sante Membership Package"),
        "amount_centavos": order.price_centavos, "order_number": order.order_number,
        "paid_at": order.paid_at.isoformat() if order.paid_at and order.paid_at != order.verified_at else None,
    }


@router.post("/checkout/payment-status/", response=PaymentStatusOut)
def checkout_payment_status(request, body: PaymentStatusIn):
    """The return page asks this. Reads the order the checkout token placed, or the one the return
    address's signed reference names; a waiting Xendit order may get ONE server-side read of its invoice at
    Xendit (at most one per ~5 s), applied through the same verified handler as the webhook. `recheck` makes
    that read a confirmation (xendit.recheck). `retry` (token only) tries to create a missing invoice (5 per
    hour per order). Nothing in the request can mark an order paid."""
    site = _site(body.host)
    token = checkout.current(site, body.token, slide=False)
    named = return_ref.read(site, body.order_ref)
    if body.order_ref and (token is None or (named is not None and named.pk != token.order_ref)):
        return _status_by_reference(body, named)
    if token is None:
        raise _expired()
    checkout.current(site, body.token)  # the token answers: this use slides it
    order = PackOrder.objects.select_related("site", "member").filter(site=site, pk=token.order_ref).first() if token.order_ref else None  # member is None until a Xendit order is paid
    if order is None:
        return {"payment_status": "none", "order_number": "", "pay_url": None}
    retry_ok = False
    if body.recheck:
        order, retry_ok = xendit.recheck(order)
    elif body.retry and order.payment_status == C.AWAITING_XENDIT and not order.xendit_invoice_url:
        try:
            order = xendit.retry_invoice(order)
        except ApiError as exc:
            if exc.code not in ("xendit_unavailable", "invoice_busy"):
                raise  # 429 (too many tries) and the like
            order.refresh_from_db()  # still no invoice: the page shows Try again again
    else:
        order = xendit.read_once(order)
    return {
        "payment_status": status_name(order), "order_number": order.order_number,
        "pay_url": xendit.continue_url(order), "package": order.package, "retry_ok": retry_ok,
        "paid": paid_box(order), "funnel": order.funnel,
    }


def _status_by_reference(body, order):
    """Payment status, package and funnel and, once paid, the `paid` box (package name, amount, order number, time
    paid). Nothing else: the top-level order_number stays "", and there is no pay link, name, contact,
    session or retry; the checkout token is neither slid nor made. Every unusable reference answers alike."""
    ip = _ip(body.visitor_ip)
    if ip:
        scope, limit, window = C.RETURN_REF_IP_LIMIT
        throttle.hit(scope, ip, limit=limit, window=window)
    if order is None:
        raise _expired()
    retry_ok = False
    if body.recheck:
        order, retry_ok = xendit.recheck(order)
    else:
        order = xendit.read_once(order)
    return {
        "payment_status": status_name(order), "order_number": "", "pay_url": None,
        "package": order.package, "via": "ref", "retry_ok": retry_ok, "paid": paid_box(order),
        "funnel": order.funnel,
    }


# -- the Membership Pack page visitor (ClickUp z8uq9mfw14) -------------------------------------------
#
#    POST /storefront/v1/visit/          {host, visitor_ip, ref?}               -> {ref}
#    POST /storefront/v1/visit/event/    {host, visitor_ip, ref, event, percent?} -> {ok}
#        event: start | percent (25, 50, 75, 90, 100) | checkout
#    POST /storefront/v1/visit/contact/  {host, visitor_ip, ref, full_name, mobile, email} -> {ok}
#        saved when the buyer leaves a checkout field; kept only in the visit.
# Same gate as the checkout routes (PACK_ENABLED, a served Santé host); an unknown ref answers 404.


class VisitIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    ref: str = ""


class VisitBeginIn(VisitIn):
    referrer: str = ""  # the ?ref= username of the member whose link brought this visitor (first touch only)
    funnel: str = ""  # optional: "pack_page" or "upgrade_sale"; anything else (or missing) is "pack_page"


class VisitOut(Schema):
    ref: str


class VisitEventIn(VisitIn):
    event: str = ""
    percent: int | None = None


class VisitContactIn(VisitIn):
    full_name: str = ""
    mobile: str = ""
    email: str = ""


class OkOut(Schema):
    ok: bool


@router.post("/visit/", response=VisitOut)
def visit_begin(request, body: VisitBeginIn):
    site = _site(body.host)
    return {"ref": visits.begin(site, body.ref, ip=_ip(body.visitor_ip), referrer=body.referrer, funnel=body.funnel)}


@router.post("/visit/event/", response=OkOut)
def visit_event(request, body: VisitEventIn):
    site = _site(body.host)
    return {"ok": visits.note_event(site, body.ref, body.event, body.percent, ip=_ip(body.visitor_ip))}


@router.post("/visit/contact/", response=OkOut)
def visit_contact(request, body: VisitContactIn):
    site = _site(body.host)
    visits.save_contact(site, body.ref, body.full_name, body.mobile, body.email, ip=_ip(body.visitor_ip))
    return {"ok": True}


# -- the funnel after payment (checkout token -> its own placed order) ------------------------------

STEP_ORDER = ("address", "details", "done")


def _closed():
    return ApiError("checkout_closed", "Not signed in.", status=409)


def _funnel(host, raw):
    """(site, token, order, member) for a checkout token that has placed an order. A token that
    began before a recovery or a contact change of its member reaches nothing."""
    site = _site(host)
    token = checkout.current(site, raw)
    order = PackOrder.objects.select_related("member").filter(site=site, pk=token.order_ref).first() if token and token.order_ref else None
    if token is None or order is None:
        raise _closed()
    if order.member is None or (order.payment_method == C.XENDIT and order.payment_status in C.XENDIT_UNPAID):
        # Onboarding opens when Xendit confirms; a Xendit order has no member until then.
        raise ApiError("payment_pending", C.MSG_PAYMENT_PENDING, status=409)
    if access.contacts_replaced_since(order.member, token.created_at):
        raise ApiError("checkout_stale", C.MSG_CHECKOUT_EXPIRED, status=409)
    return site, token, order, order.member


def _step(member, order):
    """The first onboarding step still open: 1 delivery, 2 Santé form, then done (no code step; the first dashboard sign-in verifies the mobile)."""
    return onboarding_resume.step(member, order)


class FunnelIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    token: str = ""


class StateOut(Schema):
    step: str
    order_number: str
    buyer_first_name: str
    mobile_masked: str
    mobile: dict
    email: dict
    address: dict
    details_erased: bool
    registration_held: dict | None = None
    payment_method_label: str = ""
    payment_verified: bool = False
    expires_at: str
    # the order's own package, item line and frozen price (UPGRADE-SALE fix round 1), for the Order Summary
    package: str = C.REGULAR
    item: str = ""
    price_centavos: int = 0
    contents: str = "boxes"  # the order's own: "boxes" or "canister_shaker"


def _state(site, token, order, member, *, with_held=False):
    from apps.members import contacts, otp
    now = timezone.now()
    open_email = otp.latest_recent(site, purpose="onboarding", binding_raw=onboarding.email_binding(member))
    open_sms = onboarding.usable_challenge(member, otp.latest_recent(
        site, purpose="onboarding", binding_raw=onboarding.member_binding(member)
    ))

    def resend_in(ch):
        return max(0, otp.RESEND_SECONDS - int((now - ch.created_at).total_seconds())) if ch is not None else 0

    def attempts_left(ch):
        return max(0, otp.MAX_GUESSES - ch.attempts) if ch is not None else otp.MAX_GUESSES

    reg = SanteRegistration.objects.filter(member=member).first()
    held = None
    if with_held and reg is not None and (panels.erased_hold(reg) or reg.status == "cancelled"):
        held = {"label": panels.MEMBER_REG_LABELS[reg.status], "line": panels.member_reg_line(reg)}
    token.refresh_from_db()
    held_address = order.delivery_address or registration.address_prefill(
        order, member, name=member.full_name, mobile=member.mobile)
    return {
        "step": _step(member, order), "order_number": order.order_number,
        "buyer_first_name": member.full_name.split(" ")[0],
        "mobile_masked": contacts.mask("mobile", member.mobile),
        "mobile": {**panels.mobile_check(member), "resend_in": resend_in(open_sms), "attempts_left": attempts_left(open_sms)},
        "email": {
            "verified": member.email_state == "verified", "email": member.email,
            "masked": contacts.mask("email", member.email), "code_sent": open_email is not None,
            "resend_in": resend_in(open_email), "attempts_left": attempts_left(open_email),
        },
        # the order's own address; with none, the held one (account or another order) only pre-fills the step
        "address": {"country": "Philippines", "receiver_name": member.full_name, **held_address,
                    "receiver_mobile": registration.ph_receiver_prefill(
                        held_address.get("receiver_mobile", member.mobile))},
        "details_erased": panels.details_erased(reg), "registration_held": held,
        "payment_method_label": panels.method_label(order),
        "payment_verified": order.payment_status == C.VERIFIED, "expires_at": token.expires_at.isoformat(),
        "package": order.package, "item": C.item_of(order.package, order.contents), "price_centavos": order.price_centavos,
        "contents": C.contents_word(order.contents),
    }


@router.post("/onboarding/state/", response=StateOut)
def onboarding_state(request, body: FunnelIn):
    """Every call slides the checkout token two hours (checkout.current does)."""
    site, token, order, member = _funnel(body.host, body.token)
    return _state(site, token, order, member, with_held=True)


class CodeIn(FunnelIn):
    code: str = ""
    mobile: str = ""


def _after(body, act):
    site, token, order, member = _funnel(body.host, body.token)
    act(site, token, order, member)
    member.refresh_from_db()
    order.refresh_from_db()
    return _state(site, token, order, member)


@router.post("/onboarding/mobile/send/", response=StateOut)
def onboarding_mobile_send(request, body: CodeIn):
    return _after(body, lambda site, token, order, member: onboarding.send_member_code(
        site, member, body.mobile or member.mobile, ip=_ip(body.visitor_ip)))


@router.post("/onboarding/mobile/verify/", response=StateOut)
def onboarding_mobile_verify(request, body: CodeIn):
    return _after(body, lambda site, token, order, member: onboarding.verify_member_code(
        site, member, body.code, ip=_ip(body.visitor_ip), token=token))


class AddressIn(FunnelIn):
    receiver_name: str = ""
    receiver_mobile: str = ""
    line: str = ""
    province: str = ""
    city: str = ""
    barangay: str = ""
    landmark: str = ""
    postal_code: str = ""
    zip: str = ""


@router.post("/onboarding/address/", response=StateOut)
def onboarding_address(request, body: AddressIn):
    keys = ("receiver_name", "receiver_mobile", "line", "province", "city", "barangay", "landmark", "postal_code", "zip")
    return _after(body, lambda site, token, order, member: registration.save_delivery(
        site, member, order, {k: getattr(body, k) for k in keys}))


class DetailsIn(FunnelIn):
    dob_year: str = ""
    dob_month: str = ""
    dob_day: str = ""
    desired_username: str = ""
    alternate_username: str = ""
    terms: bool = False
    agreement_version_id: str = ""  # the Membership Terms version the popup showed; needed while the order has no acceptance


@router.post("/onboarding/details/", response=StateOut)
def onboarding_details(request, body: DetailsIn):
    # ASCII digits only and short, so int() never sees "²" or a 5000-digit string
    parts = (body.dob_year, body.dob_month, body.dob_day)
    ok = all(p.isascii() and p.isdigit() and len(p) <= 4 for p in parts)
    dob = f"{body.dob_year}-{int(body.dob_month):02d}-{int(body.dob_day):02d}" if ok else ""
    return _after(body, lambda site, token, order, member: registration.submit_details(
        site, member, date_of_birth=dob, desired_username=body.desired_username,
        alternate_username=body.alternate_username, terms_accepted=body.terms,
        agreement_version_id=body.agreement_version_id))


class CompletedOut(Schema):
    result: str  # done | open
    session_token: str  # always "": onboarding issues no member session, the buyer signs in on the dashboard


@router.post("/onboarding/completed/", response=CompletedOut)
def onboarding_completed(request, body: FunnelIn):
    """No session is issued here any more (ClickUp z8uq9mt8kh): the buyer signs in on the dashboard, and the
    first SMS code verifies the mobile. Answers {"result": "done"|"open", "session_token": ""}."""
    site, token, order, member = _funnel(body.host, body.token)
    return {"result": "done" if _step(member, order) == "done" else "open", "session_token": ""}


# -- a returning buyer's code step in the checkout --------------------------------------------------

class StatusOut(Schema):
    status: str


class CheckoutStateOut(Schema):
    needs_code: bool
    mobile: str
    verified: bool
    expires_at: str


@router.post("/checkout/state/", response=CheckoutStateOut)
def checkout_state(request, body: FunnelIn):
    site = _site(body.host)
    token = checkout.current(site, body.token)
    if token is None:
        raise _expired()
    token.refresh_from_db()
    return {
        "needs_code": onboarding.needs_code(site, token) if token.pending_contact else False,
        "mobile": token.requested_mobile, "verified": bool(token.verified_mobile),
        "expires_at": token.expires_at.isoformat(),
    }


@router.post("/checkout/code/send/", response=StatusOut)
def checkout_code_send(request, body: FunnelIn):
    site = _site(body.host)
    token = checkout.current(site, body.token)
    if token is None:
        raise _expired()
    return {"status": onboarding.send_code(site, token, body.token, ip=_ip(body.visitor_ip))}


@router.post("/checkout/code/verify/", response=StatusOut)
def checkout_code_verify(request, body: CodeIn):
    site = _site(body.host)
    token = checkout.current(site, body.token)
    if token is None:
        raise _expired()
    onboarding.verify_code(site, token, body.token, body.code, ip=_ip(body.visitor_ip))
    return {"status": "verified"}


# -- the secure order-access link -------------------------------------------------------------------

class AccessIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    link: str = ""


class AccessOut(Schema):
    link_open: bool
    renewable: bool


def _link(host, link):
    site = _site(host)
    row = access.read(site, link)
    if row is None:
        raise ApiError("not_found", "Not found.", status=404)
    return site, row


@router.post("/access/read/", response=AccessOut)
def access_read(request, body: AccessIn):
    """A GET-like read: changes nothing, so a mail scanner's visit spends nothing."""
    _, row = _link(body.host, body.link)
    return {"link_open": access.is_open(row), "renewable": access.applies(row.member)}


class AccessRenewOut(Schema):
    sent: bool
    link_open: bool
    renewable: bool


def _access_throttle(ip):
    if ip:
        scope, limit, window = C.ACCESS_IP_LIMIT
        throttle.hit(scope, ip, limit=limit, window=window)


@router.post("/access/renew/", response=AccessRenewOut)
def access_renew(request, body: AccessIn):
    _, row = _link(body.host, body.link)
    _access_throttle(_ip(body.visitor_ip))
    sent = False
    if access.applies(row.member):
        notices.access_link(row.member)
        sent = True
    row.refresh_from_db()
    return {"sent": sent, "link_open": access.is_open(row), "renewable": access.applies(row.member)}


class RedeemOut(Schema):
    redeemed: bool
    token: str
    expires_at: str


@router.post("/access/redeem/", response=RedeemOut)
def access_redeem(request, body: AccessIn):
    """Spends the link once and answers a fresh checkout token for the member's latest order:
    the link opens the onboarding step, never a session, and proves nothing about the email (the
    typed address may be someone else's). The email is verified only by the code on the dashboard
    after sign-in. The session comes only from the Completed step."""
    site, row = _link(body.host, body.link)
    _access_throttle(_ip(body.visitor_ip))
    if access.redeem(row) is None:
        return {"redeemed": False, "token": "", "expires_at": ""}
    order = PackOrder.objects.filter(site=site, member=row.member).order_by("-created_at", "-pk").first()
    token, raw = checkout.begin(site)
    token.order_ref = order.pk if order is not None else None
    token.save(update_fields=["order_ref"])
    return {"redeemed": True, "token": raw, "expires_at": token.expires_at.isoformat()}


# -- the delivery address's ZIP, from the vendored dataset ------------------------------------------

class ZipIn(Schema):
    host: str = ""
    province: str = ""
    city: str = ""
    barangay: str = ""
    postal_code: str = ""


class ZipOut(Schema):
    ok: bool
    zip_code: str
    zip_precision: str
    error_field: str
    error_message: str


@router.post("/address/zip/", response=ZipOut)
def address_zip_lookup(request, body: ZipIn):
    _site(body.host)
    d = address_zip.derive_address_fields(body.province, body.city, body.barangay, body.postal_code)
    return {
        "ok": d.ok, "zip_code": d.zip_code or "", "zip_precision": d.zip_precision or "",
        "error_field": d.error_field or "", "error_message": d.error_message,
    }


# -- the member's own payment card, proof and new proof (the member session token) -------------------

class MemberIn(Schema):
    host: str = ""
    token: str = ""


def _member(host, token):
    """(site, member) for a live member session of this site, or 401 `member_session_invalid`."""
    site = _site(host)
    session = sessions.find_session(site, token)
    if session is None:
        raise ApiError("member_session_invalid", "Not signed in.", status=401)
    return site, session.member


def _member_only(host, token):
    """_member for the member-only pages (pack, dashboard tiles, registration, proofs): an affiliate gets 403
    `affiliate_not_allowed`. My Orders alone keeps `_member`."""
    site, member = _member(host, token)
    types.refuse_affiliate(member)
    return site, member


def _member_pack_access(host, token):
    """_member_only, except that an affiliate whose upgrade order the owner rejected (the account went back to affiliate,
    AFF-MORNING-ROUND1-FEEDBACK) still sees that order's payment card and may send a new proof."""
    site, member = _member(host, token)
    if types.is_affiliate(member):
        order = checkout.live_order(member)
        if order is None or order.payment_status != C.REJECTED:
            types.refuse_affiliate(member)
    return site, member


class MemberPackOut(Schema):
    pack: dict | None
    registration: dict | None


@router.post("/member/pack/", response=MemberPackOut)
def member_pack(request, body: MemberIn):
    """The payment card, the rejection reason (only here, after sign-in) and the member's own
    proofs. The registration card is shown while benefits are on (TWCinc AC-68) and for a bank-transfer buyer awaiting the verify."""
    _, member = _member_pack_access(body.host, body.token)
    required = registration.registration_required(member)
    if required:
        registration.ensure_registration(member)  # a paid order with no row gets its T1 on demand (z8uq9mt9yx)
    return {
        "pack": panels.pack_panel(member),
        "registration": (
            panels.registration_panel(member)
            if required or interfaces.benefits_active(member) or interfaces.bank_order_placed(member) else None
        ),
    }


class HomeOut(Schema):
    summary: dict
    order_monitor: dict


class OrdersOut(Schema):
    cards: list[dict]


@router.post("/member/home/", response=HomeOut)
def member_home(request, body: MemberIn):
    """The Dashboard tiles (`summary`) and Order Monitoring card over the member's pack orders."""
    _, member = _member_only(body.host, body.token)
    return dashboard.home(member)


@router.post("/member/orders/", response=OrdersOut)
def member_orders(request, body: MemberIn):
    """My Orders: one card per pack order, newest first."""
    _, member = _member(body.host, body.token)
    return dashboard.my_orders(member)


class MemberProofIn(MemberIn):
    proof_id: str = ""


@router.post("/member/pack/proof/")
def member_pack_proof(request, body: MemberProofIn):
    """The member's own proof file. Another member's id answers the same 404."""
    site, member = _member_only(body.host, body.token)
    sub = PackProofSubmission.objects.filter(
        site=site, public_id=body.proof_id, order__member=member
    ).first()
    if sub is None:
        raise ApiError("not_found", "Not found.", status=404)
    response = HttpResponse(private_files.read(sub.file_key), content_type=sub.content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = 'inline; filename="proof"'
    return response


class ResubmitIn(PlaceIn):
    pass


@router.post("/member/pack/resubmit/", response=MemberPackOut)
def member_pack_resubmit(request, body: Form[ResubmitIn], proof: File[UploadedFile] = None):
    """Multipart, like the checkout proof, plus `token` (the member session). Only from `rejected`:
    409 `not_rejected` otherwise. The lock stays until the Subscriber approves."""
    site, member = _member_pack_access(body.host, body.token)
    data = body.dict()
    for name in ("sender_name", "sender_first_name", "sender_last_name"):
        if name not in request.POST:
            data.pop(name)
    throttle.hit("pack-resubmit", member.pk, limit=10, window=3600)
    review.resubmit(site, member, data=data, upload=proof, ip=_ip(body.visitor_ip))
    return {"pack": panels.pack_panel(member), "registration": None}


# -- the store policy pages' data -------------------------------------------------------------------

@router.get("/policies/{slug}/")
def policy_page(request, slug: str, host: str = ""):
    """GET /storefront/v1/policies/{slug}/?host=... -> {slug, title, version, effective_date,
    business, shipping, privacy, links}. 404 (the one shape) until the store has filled every value
    the page prints, for an unknown slug, an unknown, foreign or non-Santé host, and while PACK_ENABLED
    is off. The storefronts server renders the page from this data."""
    data = policies.page(_site(host), slug)
    if data is None:
        raise ApiError("not_found", "Not found.", status=404)
    return data


# -- the member dashboard's Santé registration card (TWCinc dashboard/registration/*), by member session

class MemberRegIn(MemberIn):
    visitor_ip: str = ""
    mobile: str = ""
    code: str = ""
    dob_year: str = ""
    dob_month: str = ""
    dob_day: str = ""
    desired_username: str = ""
    alternate_username: str = ""
    terms: bool | None = None  # the card's tick; needed only while panels.registration_panel says terms_required
    agreement_version_id: str = ""  # the version the card showed; ignored when the order already has an acceptance
    date_of_birth: str = ""  # the dashboard form's one date field, YYYY-MM-DD
    delivery_address: dict | None = None  # receiver_name, receiver_mobile, line, barangay, city, province, landmark, zip (or postal_code)


class MemberRegOut(Schema):
    registration: dict | None
    mobile: dict


def _reg_out(member):
    member.refresh_from_db()
    return {"registration": panels.registration_panel(member), "mobile": panels.mobile_check(member)}


class MemberEmailIn(MemberIn):
    visitor_ip: str = ""
    code: str = ""
    new_email: str = ""


class MemberEmailOut(Schema):
    email: str  # masked
    verified: bool
    code_sent: bool
    resend_in: int
    attempts_left: int
    required: bool
    can_change: bool
    pending_email: str  # masked address the open code went to when it is not the email on file


def _email_card(member):
    """The dashboard's email-confirm card state, shaped like the onboarding state's `email` dict (masked address)."""
    from apps.members import contacts, otp
    member.refresh_from_db()
    ch = otp.latest_recent(member.site, purpose="onboarding", binding_raw=onboarding.email_binding(member))
    now = timezone.now()
    return {
        "email": contacts.mask("email", member.email), "verified": member.email_state == "verified",
        "code_sent": ch is not None,
        "resend_in": max(0, otp.RESEND_SECONDS - int((now - ch.created_at).total_seconds())) if ch is not None else 0,
        "attempts_left": max(0, otp.MAX_GUESSES - ch.attempts) if ch is not None else otp.MAX_GUESSES,
        "required": member.email_state != "verified", "can_change": onboarding.can_change_email(member),
        "pending_email": contacts.mask("email", ch.target) if ch is not None and ch.target != member.email else "",
    }


@router.post("/member/email/", response=MemberEmailOut)
def member_email(request, body: MemberEmailIn):
    _, member = _member(body.host, body.token)
    return _email_card(member)


@router.post("/member/email/send/", response=MemberEmailOut)
def member_email_send(request, body: MemberEmailIn):
    """Mails a code to the email on file or to
    `new_email` when the mobile is verified and the email is not (the verified code then replaces the email)."""
    site, member = _member(body.host, body.token)
    onboarding.send_member_email_code(site, member, ip=_ip(body.visitor_ip), new_email=body.new_email)
    return _email_card(member)


@router.post("/member/email/verify/", response=MemberEmailOut)
def member_email_verify(request, body: MemberEmailIn):
    site, member = _member(body.host, body.token)
    onboarding.verify_member_email_code(site, member, body.code, ip=_ip(body.visitor_ip))
    return _email_card(member)


@router.post("/member/registration/", response=MemberRegOut)
def member_registration(request, body: MemberRegIn):
    _, member = _member_only(body.host, body.token)
    return _reg_out(member)


@router.post("/member/registration/mobile/send/", response=MemberRegOut)
def member_mobile_send(request, body: MemberRegIn):
    site, member = _member_only(body.host, body.token)
    onboarding.send_member_code(site, member, body.mobile or member.mobile, ip=_ip(body.visitor_ip))
    return _reg_out(member)


@router.post("/member/registration/mobile/verify/", response=MemberRegOut)
def member_mobile_verify(request, body: MemberRegIn):
    site, member = _member_only(body.host, body.token)
    onboarding.verify_member_code(site, member, body.code, ip=_ip(body.visitor_ip))
    return _reg_out(member)


@router.post("/member/registration/details/", response=MemberRegOut)
def member_details(request, body: MemberRegIn):
    """The dashboard details form, as TWCinc's: one `date_of_birth` field, a terms tick plus
    `agreement_version_id` only while `registration.terms_required` (the order has no acceptance;
    the note names the version on record or just accepted), and a delivery address block (required, saved on the order
    only) while the order has no delivery details. The three dob_* parts still work when `date_of_birth` is empty."""
    site, member = _member_only(body.host, body.token)
    dob = body.date_of_birth
    if not dob:
        parts = (body.dob_year, body.dob_month, body.dob_day)
        ok = all(p.isascii() and p.isdigit() and len(p) <= 4 for p in parts)
        dob = f"{body.dob_year}-{int(body.dob_month):02d}-{int(body.dob_day):02d}" if ok else ""
    registration.submit_details(
        site, member, date_of_birth=dob, desired_username=body.desired_username,
        alternate_username=body.alternate_username, delivery_address=body.delivery_address,
        terms_accepted=body.terms, agreement_version_id=body.agreement_version_id,
    )
    return _reg_out(member)
