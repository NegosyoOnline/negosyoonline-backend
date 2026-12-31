"""Checkout C2: the guest checkout token and the contact step (port of TWCinc's
negosyoonline_orders/checkout.py and negosyoonline_sante_pack/onboarding.py, steps 1-2).

The token is created only by the first valid contact call, after the per-IP limit, validation and
the duplicate check; never by a read. Only its SHA-256 is stored. The raw token is answered once,
to the storefronts server, which keeps it in the buyer's cookie. Every use pushes the expiry two
hours on (TWCinc's sliding cookie), never past TOKEN_MAX_AGE after the token was made. The IP is
advisory and comes from the server credential's call.

The mobile code send/verify of TWCinc's checkout is not here (PK2b/PK7); a returning buyer
still has to hold a used onboarding challenge for the number (see placement)."""
import hashlib
import secrets
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common import throttle
from apps.common.errors import ApiError
from apps.members import contacts, services as members, sessions, types
from apps.members.models import Member
from apps.pack import constants as C
from apps.pack.models import CheckoutToken, PackOrder

THROTTLE_MESSAGE_WINDOW = 3600


def token_hash(raw):
    return hashlib.sha256((raw or "").encode()).hexdigest()


def begin(site, *, now=None):
    now = now or timezone.now()
    raw = secrets.token_urlsafe(32)
    row = CheckoutToken.objects.create(
        site=site, token_hash=token_hash(raw), created_at=now,
        expires_at=now + timedelta(seconds=C.TOKEN_TTL_SECONDS),
    )
    return row, raw


def current(site, raw, *, lock=False, now=None, slide=True):
    """The live token this raw value names on this site, or None. A use slides its expiry, up to
    TOKEN_MAX_AGE after it was made; a token that old is not live whatever its expires_at says."""
    if not raw or not isinstance(raw, str):
        return None
    now = now or timezone.now()
    rows = CheckoutToken.objects.filter(
        site=site, token_hash=token_hash(raw), expires_at__gt=now, created_at__gt=now - C.TOKEN_MAX_AGE
    )
    row = (rows.select_for_update() if lock else rows).first()
    if row is not None and slide:
        row.expires_at = min(now + timedelta(seconds=C.TOKEN_TTL_SECONDS), row.created_at + C.TOKEN_MAX_AGE)
        CheckoutToken.objects.filter(pk=row.pk).update(expires_at=row.expires_at)
    return row


def purge_expired(site, now):
    """Expired tokens of this site: never needed after they expire."""
    return CheckoutToken.objects.filter(site=site, expires_at__lte=now).delete()[0]


def clean_contact(data):
    """The typed contact, normalised, or ApiError 422-shaped with every field's message."""
    data, errors = data or {}, {}
    name = (data.get("full_name") or "").strip()
    if not 1 <= len(name) <= 120:
        errors["full_name"] = [C.MSG_NAME]
    out = {"full_name": name}
    for field, fn in (("mobile", contacts.clean_mobile), ("email", contacts.clean_email)):
        try:
            out[field] = fn(data.get(field))
        except ApiError as exc:
            errors.update(exc.fields or {})
    address = data.get("delivery_address")
    out["delivery_address"] = {}
    if address and any(str(v or "").strip() for v in address.values()):  # collected after payment; checked if sent
        try:
            out["delivery_address"] = members.clean_address(address)
        except ApiError as exc:
            errors.update(exc.fields or {})
    if errors:
        raise ApiError("invalid_contact", C.MSG_CHECK_FIELDS, status=422, fields=errors)
    return out


def abandoned(member):
    """A checkout that ended without a paid order holds no contact ("Unpaid orders are never
    consulted"): an onboarding member whose mobile is still pending and who never ordered, or (a member
    the Xendit checkout made at placement before the member came only with the payment, hotfix
    z8uq9mgpt5) whose every order is an unpaid Xendit order with no benefits. A real paid member, or
    one with a bank-transfer order, is never abandoned."""
    if member.source != "onboarding":
        return False
    orders = PackOrder.objects.filter(member=member)
    if not orders.exists():
        return member.mobile_state == "pending"
    return not orders.exclude(
        payment_method=C.XENDIT, payment_status__in=C.XENDIT_UNPAID, benefits_active_at__isnull=True
    ).exists()


def live_order(member):
    return PackOrder.objects.filter(member=member, payment_status__in=C.LIVE_STATUSES).first()


def benefits_active(member):
    order = live_order(member)
    return bool(order is not None and order.benefits_active_at)


def match_existing(site, mobile, email):
    """None for a new buyer; the returning member (same mobile AND same email, no benefits, no
    live order); or ApiError contact_in_use, for this site or another live store."""
    by_mobile = Member.objects.filter(site=site, mobile=mobile).first()
    by_email = Member.objects.filter(site=site, email=email).first()
    by_mobile = None if by_mobile is not None and abandoned(by_mobile) else by_mobile
    by_email = None if by_email is not None and abandoned(by_email) else by_email
    if any(m is not None and types.is_affiliate(m) for m in (by_mobile, by_email)):  # by mobile OR email, live order or not
        # AFF-UPGRADE-SAME-ACCOUNT: typed contacts that match an affiliate are never a buyer. An affiliate becomes a
        # member only from their signed-in session (bound_member), on the same account, so typed contacts cannot pay
        # for a pack that would leave them an affiliate.
        raise ApiError(
            "affiliate_sign_in", C.MSG_AFFILIATE_SIGN_IN, status=409,
            fields={"mobile": [C.MSG_AFFILIATE_SIGN_IN], "email": [C.MSG_AFFILIATE_SIGN_IN]},
        )
    if (by_mobile is not None or by_email is not None) and not (
        by_mobile is not None and by_email is not None and by_mobile.pk == by_email.pk
        and not benefits_active(by_mobile) and live_order(by_mobile) is None
    ):
        raise members.contact_in_use("mobile" if by_mobile is not None else "email")
    members.require_free_elsewhere(site, "mobile", mobile)
    members.require_free_elsewhere(site, "email", email)
    return by_mobile


def bound_member(site, member_token):
    """The signed-in affiliate this member session names, or None (no session, a dead one, or a member or a
    distributor: those keep the anonymous checkout exactly as before). AFF-UPGRADE-SAME-ACCOUNT."""
    session = sessions.find_session(site, member_token) if member_token else None
    member = session.member if session is not None else None
    return member if types.is_affiliate(member) else None


def require_no_live_order(member):
    """One live pack order per member: a second is refused, never merged (the order they have is under Orders)."""
    if live_order(member) is not None:
        raise ApiError("order_in_progress", C.MSG_ORDER_IN_PROGRESS, status=409)


def bound_contact(member, data):
    """The contact of a signed-in affiliate: their own name, mobile and email, whatever was typed (the page locks them).
    Only the delivery address, collected after payment, is read from the post."""
    address, fields = {}, {}
    given = (data or {}).get("delivery_address")
    if given and any(str(v or "").strip() for v in given.values()):
        try:
            address = members.clean_address(given)
        except ApiError as exc:
            fields = exc.fields or {}
    if fields:
        raise ApiError("invalid_contact", C.MSG_CHECK_FIELDS, status=422, fields=fields)
    return {
        "full_name": member.full_name, "mobile": member.mobile, "email": member.email,
        "delivery_address": address, "member_id": member.pk,
    }


def bound_for_place(site, token, member_token):
    """Under the site lock at placement: None for an anonymous checkout; for one the contact step bound to an
    affiliate, that affiliate (row locked) only while the SAME member session is presented and they are still an
    affiliate with no live pack order. Anything else is the expired checkout, never a second account."""
    member_id = (token.pending_contact or {}).get("member_id")
    if not member_id:
        return None
    member = bound_member(site, member_token)
    if member is None or member.pk != member_id:
        session = sessions.find_session(site, member_token) if member_token else None
        owner = session.member if session is not None else None
        if owner is not None and owner.pk == member_id and live_order(owner) is not None:
            # their first order already switched them to a member (a bank transfer upgrades at placement): a second is refused as such
            raise ApiError("order_in_progress", C.MSG_ORDER_IN_PROGRESS, status=409)
        raise ApiError("checkout_expired", C.MSG_CHECKOUT_EXPIRED, status=409)
    member = Member.objects.select_for_update().filter(pk=member.pk, site=site).first()
    if member is None or not types.is_affiliate(member):
        raise ApiError("checkout_expired", C.MSG_CHECKOUT_EXPIRED, status=409)
    require_no_live_order(member)
    return member


def release_abandoned(site, mobile, email):
    """Under the caller's site row lock, just before a new member takes these contacts."""
    for member in Member.objects.filter(Q(mobile=mobile) | Q(email=email), site=site):
        if abandoned(member):
            members.release_contacts(site, member)


def throttle_contact(token, ip):
    """Answered BEFORE validation and the duplicate check, so a 429 reveals no membership."""
    if ip:
        scope, limit, window = C.CONTACT_IP_LIMIT
        throttle.hit(scope, ip, limit=limit, window=window)
    if token is not None:
        scope, limit, window = C.CONTACT_TOKEN_LIMIT
        throttle.hit(scope, token.pk, limit=limit, window=window)


def check_contact(site, mobile, email, *, ip=None):
    """The checkout marks a contact as the buyer finishes typing it. Saves nothing and creates no
    token; returns {field: [message]}. Each contact is judged on its own (unique per member); one
    held by a member with benefits or a live order is refused alone, and any other is told apart
    from a returning buyer only by the pair. When the pair is the same returning member (no
    benefits, no live order), neither contact is marked, exactly as contact/ accepts it; a contact
    of a different member still is. A malformed email gets the refusal Continue would give; a
    partial mobile is not judged. Placement still decides."""
    if ip:
        scope, limit, window = C.CHECK_IP_LIMIT
        throttle.hit(scope, ip, limit=limit, window=window)
    values, errors = {}, {}
    for field, raw, clean in (
        ("mobile", mobile, contacts.clean_mobile), ("email", email, contacts.clean_email),
    ):
        try:
            values[field] = clean(raw) if raw else None
        except ApiError as exc:
            values[field] = None
            if field == "email":
                errors.update(exc.fields or {})
    paired = bool(values["mobile"] and values["email"])
    returning = None
    if paired:
        try:
            returning = match_existing(site, values["mobile"], values["email"])
        except ApiError as exc:
            errors.update(exc.fields or {})
    for field, value in values.items():
        if not value or field in errors:
            continue
        member = Member.objects.filter(site=site, **{field: value}).first()
        if member is not None and types.is_affiliate(member):
            # AFF-MORNING-ROUND1-FEEDBACK: a claimed affiliate's mobile or email is a field error on its own (a mobile
            # typed before the email, or alone), the same sign-in message the Continue step gives. Their order, if
            # any, does not matter.
            errors[field] = [C.MSG_AFFILIATE_SIGN_IN]
            continue
        if member is not None and not abandoned(member):
            # Each contact is unique, so each is judged on its own. One held by a member who has
            # benefits or a live order can never be taken again; any other may be a returning
            # buyer, told apart only by the pair, so it is marked only once the pair is judged. The
            # returning member match_existing accepted is not marked on either contact.
            is_returning = returning is not None and member.pk == returning.pk
            if not is_returning and (
                paired or benefits_active(member) or live_order(member) is not None
            ):
                errors.update(members.contact_in_use(field).fields)
                continue
        try:
            members.require_free_elsewhere(site, field, value)
        except ApiError as exc:
            errors.update(exc.fields or {})
    return errors


def start_checkout(site, data, *, extras=None, ip=None, member=None):
    """Returns (token, raw). `extras(token)` returns the agreement and enrollment acceptance the
    call keeps (it runs after the limit, before the contact is judged); a token without them
    cannot place."""
    throttle_contact(None, ip)
    kept = extras(None) if extras else None
    if member is not None:  # a signed-in affiliate (bound_member): their own contacts, no match against themselves
        require_no_live_order(member)
        c = bound_contact(member, data)
    else:
        c = clean_contact(data)
        match_existing(site, c["mobile"], c["email"])
    token, raw = begin(site)
    return _store_contact(site, token, c, kept), raw


def save_contact(site, token, data, *, extras=None, ip=None, member=None):
    throttle_contact(token, ip)
    kept = extras(token) if extras else None
    if member is not None:
        require_no_live_order(member)
        c = bound_contact(member, data)
    else:
        c = clean_contact(data)
        match_existing(site, c["mobile"], c["email"])
    return _store_contact(site, token, c, kept)


def _store_contact(site, token, c, extras=None):
    with transaction.atomic():
        t = CheckoutToken.objects.select_for_update().get(pk=token.pk, site=site)
        if t.order_ref:
            raise ApiError("checkout_used", C.MSG_CHECKOUT_EXPIRED, status=409)
        if t.requested_mobile != c["mobile"]:
            t.onboarding_challenge_id, t.verified_mobile = None, ""
        t.pending_contact = {
            "full_name": c["full_name"], "mobile": c["mobile"], "email": c["email"],
            "delivery_address": c["delivery_address"], **({"member_id": c["member_id"]} if c.get("member_id") else {}),
            **(extras or {}),
        }
        t.save(update_fields=["pending_contact", "onboarding_challenge_id", "verified_mobile"])
    return t
