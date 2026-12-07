"""Member sign-in. Every well-formed input gets the same answer, the same limits, a challenge row (a
decoy when there is no match) and the same padded timing (the API pads). Whether the SMS channel
may be used is decided from the typed contact and the counters before any member lookup.

The channel rule: the code goes to the contact typed. An email matches only while it is verified or
pending (an unverified email is no channel) and gets an email; a mobile gets an SMS, with the verified
email offered only if the SMS fails. A member whose number is an unconfirmed onboarding one is never
texted: the verified email gets the code if there is one, else none. The SMS branch is the hook the SMS slice fills (hooks.register_sms_transport).
"""
import time
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.common.phones import is_ph_mobile
from apps.members import contacts, hooks, messaging, otp, sessions
from apps.members.models import Member, MemberContactAudit

GENERIC = "If this matches a member of this store, we sent a code."
OFFER_EMAIL = "We can email your code instead."
MIN_SECONDS = 1.5
_clock, _sleep = time.monotonic, time.sleep


@dataclass(frozen=True)
class Answer:
    step: str
    message: str
    offer_email: bool = False


def clock():
    return _clock()


def pad(started):
    remaining = MIN_SECONDS - (_clock() - started)
    if remaining > 0:
        _sleep(remaining)


def _mobile_prechecks(site, mobile):
    messaging.require_transport()
    precheck = hooks.sms_transport().get("precheck")
    if precheck:
        precheck(site, mobile)


def _sms_refused(site):
    """Would a sign-in text sent now be refused after the prechecks (the phone offline)? The same check
    for every input, read before any member lookup; nothing is sent to find out. Without the SMS slice's
    check it is False and the delivery outcome decides as before."""
    check = (hooks.sms_transport() or {}).get("would_refuse")
    return bool(check and check(site))


def _match(site, kind, value):
    """(member, channel, target, sms_category) or None. An unverified email is no channel."""
    if kind == "email":
        m = Member.objects.filter(site=site, email=value, email_state__in=("verified", "pending")).first()
        return (m, "email", m.email, None) if m else None
    m = Member.objects.filter(site=site, mobile=value).first()
    if m is None:
        return None
    if not is_ph_mobile(m.mobile) and m.email_state == "verified":
        # OVERSEAS mobile (not +63) with a verified email: the code ALWAYS goes to the verified email, even when the
        # mobile was typed (Coach Ed, 2026-12-07, AFFILIATES-INTL-MIGRATIONS-OK). The answer stays the neutral line.
        return m, "email", m.email, None
    if m.source == "onboarding" and m.mobile_state == "pending":
        # A typed, unconfirmed onboarding number is not texted (it may be mistyped and belong to someone else):
        # the verified email gets the code if there is one, else none; the buyer's way back is the secure link
        # in the after-payment email.
        return (m, "email", m.email, None) if m.email_state == "verified" else None
    # The contact typed is the channel: a mobile gets an SMS. A verified email stays the member's own
    # choice if the SMS fails (offer_email), never the default.
    return m, "sms", m.mobile, ("otp_email_fallback" if m.email_state == "verified" else "otp_no_fallback")


def _member_for(site, requested):
    """'Text me' and the accept-email step resolve the member afresh from the typed contact with
    the same rule, never from challenge.member (null when the target cap wrote a decoy)."""
    kind = "email" if "@" in requested else "mobile"
    match = _match(site, kind, requested)
    return match[0] if match else None


def _send_email_later(ch, code, defer):
    """A signed-out sign-in email is sent after the response work, so the request time never depends
    on the mail provider. The code lives only in this closure. Without a defer hook (service tests,
    callers outside a request) it is sent at once."""
    if defer is None:
        messaging.deliver_code(ch, code)
    else:
        defer(lambda: messaging.deliver_code(ch, code))


def _deliver_signed_out(ch, code, *, category, defer):
    if ch.channel == "email":
        _send_email_later(ch, code, defer)
        return "deferred"
    return messaging.deliver_code(ch, code, sms_category=category)


def _offer_without_sending(site, requested, match, binding_raw):
    """The text for this mobile request would be refused: answer the email offer for every input (a member
    with or without a verified email, an unknown number, a decoy). Nothing is sent; a real member's code row
    is written and held so it can never verify, and the email goes only if the offer is accepted."""
    if match is None:
        otp.open_challenge(site, purpose="signin", channel="sms", target=requested, requested=requested,
                           binding_raw=binding_raw, decoy=True)
    else:
        member, channel, target, _ = match
        ch, code = otp.open_challenge(site, purpose="signin", channel=channel, target=target, requested=requested,
                                      binding_raw=binding_raw, member=member, reuse_code=True)
        if code is not None:
            otp.mark_held(ch.pk)
    return Answer("code", OFFER_EMAIL, offer_email=True)


def request_code(site, raw, *, binding_raw, ip=None, defer=None):
    kind, value = contacts.parse_identifier(raw)
    otp.throttle_signed_out(site, ip)
    otp.check_send_allowed(site, purpose="signin", requested=value, binding_raw=binding_raw)
    refused = False
    if kind == "mobile":
        _mobile_prechecks(site, value)
        refused = _sms_refused(site)
    match = _match(site, kind, value)
    if refused:
        return _offer_without_sending(site, value, match, binding_raw)
    if match is None:
        otp.open_challenge(site, purpose="signin", channel="email" if kind == "email" else "sms", target=value,
                           requested=value, binding_raw=binding_raw, decoy=True)
        return Answer("code", GENERIC)
    member, channel, target, category = match
    ch, code = otp.open_challenge(site, purpose="signin", channel=channel, target=target, requested=value,
                                  binding_raw=binding_raw, member=member, reuse_code=True)
    if code is None:  # silent target bucket full: a decoy was written, same answer
        return Answer("code", GENERIC)
    outcome = _deliver_signed_out(ch, code, category=category or "otp_no_fallback", defer=defer)
    if outcome in ("paused", "refused_not_test_number"):  # a race past the pre-checks
        raise messaging.outcome_error(outcome)
    if outcome == "offer_email":  # the SMS could not be sent and the member has a verified email: their choice
        return Answer("code", OFFER_EMAIL, offer_email=True)
    return Answer("code", GENERIC)  # a mail failure on this signed-out step answers the same


def resend(site, *, binding_raw, ip=None, defer=None):
    ch = otp.latest_recent(site, purpose="signin", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    return request_code(site, ch.requested_contact, binding_raw=binding_raw, ip=ip, defer=defer)


def text_instead(site, *, binding_raw, ip=None):
    """'Text me instead'. Uniform for every input: with the counter already full the answer is the
    pause for every input and nothing is sent. The email offer appears only from a real offer_email
    outcome. Needs the SMS channel."""
    ch = otp.latest_recent(site, purpose="signin", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    otp.throttle_signed_out(site, ip)
    messaging.require_transport()
    precheck = hooks.sms_transport().get("precheck")
    if precheck:
        precheck(site, ch.target)
    refused = _sms_refused(site)  # before any member lookup, the same for every input
    member = _member_for(site, ch.requested_contact)  # never ch.member
    answer = Answer("code", OFFER_EMAIL, offer_email=True) if refused else Answer("code", GENERIC)
    if member is not None and not is_ph_mobile(member.mobile) and member.email_state == "verified":
        # An overseas mobile is never texted: the code goes to the verified email, and the answer is the
        # one every other input gets here (the throttle above was counted once).
        new, code = otp.open_challenge(site, purpose="signin", channel="email", target=member.email,
                                       requested=ch.requested_contact, binding_raw=binding_raw, member=member,
                                       resend_wait=False, channel_wait=hooks.sign_in_sms_first(site), reuse_code=True)
        if code is not None:
            _send_email_later(new, code, None)
        return answer
    if member is None or member.mobile_state not in ("verified", "pending"):
        otp.open_challenge(site, purpose="signin", channel="sms", target=ch.target, requested=ch.requested_contact,
                           binding_raw=binding_raw, decoy=True, resend_wait=False,
                           channel_wait=hooks.sign_in_sms_first(site))
        return answer
    category = "otp_email_fallback" if member.email_state == "verified" else "otp_no_fallback"
    new, code = otp.open_challenge(site, purpose="signin", channel="sms", target=member.mobile,
                                   requested=ch.requested_contact, binding_raw=binding_raw, member=member,
                                   resend_wait=False, channel_wait=hooks.sign_in_sms_first(site), reuse_code=True)
    if code is None:
        return answer
    if refused:  # never texted: the row is held so its code can never verify, and the email waits for the offer
        otp.mark_held(new.pk)
        return answer
    outcome = messaging.deliver_code(new, code, sms_category=category)
    if outcome == "offer_email":
        return Answer("code", OFFER_EMAIL, offer_email=True)
    if outcome == "paused":
        raise messaging.outcome_error("paused")
    return Answer("code", GENERIC)  # refused_not_test_number answers like a decoy


def accept_email(site, *, binding_raw, ip=None, defer=None):
    """The email offer accepted: a fresh email challenge to the verified email (a decoy when there is none)."""
    ch = otp.latest_recent(site, purpose="signin", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    otp.throttle_signed_out(site, ip)
    member = _member_for(site, ch.requested_contact)  # never ch.member
    if member is not None and member.email_state == "verified":
        new, code = otp.open_challenge(site, purpose="signin", channel="email", target=member.email,
                                       requested=ch.requested_contact, binding_raw=binding_raw, member=member,
                                       resend_wait=False, channel_wait=hooks.sign_in_sms_first(site), reuse_code=True)
        if code is not None:
            _send_email_later(new, code, defer)  # a mail failure answers the neutral line
    else:
        otp.open_challenge(site, purpose="signin", channel="email", target=ch.target, requested=ch.requested_contact,
                           binding_raw=binding_raw, decoy=True, resend_wait=False,
                           channel_wait=hooks.sign_in_sms_first(site))
    return Answer("code", GENERIC)


def verify(site, *, binding_raw, code, ip=None):
    """(member, raw session token), or ApiError. A pending target's first code verifies it. The
    session row is created inside the member-locked transaction; the storefronts server only puts
    the token in its cookie. Never call it inside an atomic block: a wrong guess must stay counted."""
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose="signin", binding_raw=binding_raw, code=code)
    field = "email" if ch.channel == "email" else "mobile"
    now = timezone.now()
    with transaction.atomic():
        m = Member.objects.select_for_update().filter(pk=ch.member_id, site=site).first()
        if m is None or getattr(m, field) != ch.target:
            raise otp.error("expired")  # the contact changed after the code was sent
        state = getattr(m, f"{field}_state")
        if state == "pending":
            setattr(m, f"{field}_state", "verified")
            setattr(m, f"{field}_verified_at", now)
            m.save(update_fields=[f"{field}_state", f"{field}_verified_at", "updated_at"])
            MemberContactAudit.objects.create(site=site, member=m, kind="first_verification", field=field,
                                              new_masked=contacts.mask(field, ch.target), actor_type="member",
                                              actor_ref=m.pk, ip_advisory=(ip or "")[:45])
        elif state != "verified":
            raise otp.error("expired")
        _, raw = sessions.create_session(site, m, ip=ip, now=now)
    return m, raw
