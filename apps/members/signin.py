"""Member sign-in. Every well-formed input gets the same answer, the same limits, a challenge row (a
decoy when there is no match) and the same padded timing (the API pads). Whether the SMS channel
may be used is decided from the typed contact and the counters before any member lookup.

The channel rule: the code goes to the contact typed. An email matches only while it is verified or
pending (an unverified email is no channel) and gets an email; a mobile gets an SMS, with the verified
email offered only if the SMS fails. An onboarding member's unconfirmed number is texted too: the
first correct code verifies it. The SMS branch is the hook the SMS slice fills (hooks.register_sms_transport).

On the member sign-in only (member_flow), one pending email gets the code for an overseas mobile: the one store staff's
order "Update contact" popup set (recovery.popup_email_signin, z8uq9n2e0a). The pack buyer portal does not follow it.
"""
import time
from dataclasses import dataclass

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.common.masking import mask_email
from apps.common.phones import is_ph_mobile
from apps.common.errors import ApiError
from apps.members import contacts, hooks, messaging, otp, recovery, sessions
from apps.members.models import DistributorInvite, Member, MemberContactAudit, MemberOtpChallenge

GENERIC = "If this matches a member of this store, we sent a code."
OFFER_EMAIL = "We can email your code instead."
MOBILE_ONLY = "Enter your mobile number."
MIN_SECONDS = 1.5
_clock, _sleep = time.monotonic, time.sleep


@dataclass(frozen=True)
class Answer:
    step: str
    message: str
    offer_email: bool = False
    next: str = "code_sent"  # "username" | "not_found" when no member holds the contact (legacy claim)
    sent_to: str = ""  # the masked email this answer's code went to (member sign-in); "" for SMS and every no-send answer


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


def _member_by_mobile(site, value):
    """The member this typed mobile signs in: the Member holding it, else (a distributor whose invite was claimed and
    whose account mobile has since changed) the member who claimed the invite with that mobile. The code then goes
    to that member's own account contact, never to the invite's."""
    m = Member.objects.filter(site=site, mobile=value).first()
    invite = (DistributorInvite.objects.filter(site=site, mobile=value, claimed_member__isnull=False)
              .select_related("claimed_member").first())
    claimed = invite.claimed_member if invite and invite.claimed_member.site_id == site.pk else None
    if m is not None and claimed is not None and claimed.pk != m.pk and m.mobile_state == "pending" and claimed.mobile_state == "verified":
        return claimed  # an unconfirmed onboarding number never outranks a member who holds it verified
    return m if m is not None else claimed


def _match(site, kind, value, member_flow=False):
    """(member, channel, target, sms_category) or None. An unverified email is no channel, except the staff popup's
    pending email on the member sign-in (recovery.popup_email_signin)."""
    if kind == "email":
        m = Member.objects.filter(site=site, email=value, email_state__in=("verified", "pending")).first()
        return (m, "email", m.email, None) if m else None
    m = _member_by_mobile(site, value)
    if m is None:
        return None
    if not is_ph_mobile(m.mobile) and m.email_state == "verified":
        # OVERSEAS mobile (not +63) with a verified email: the code ALWAYS goes to the verified email, even when the
        # mobile was typed (Coach Ed, 2026-12-07, AFFILIATES-INTL-MIGRATIONS-OK). The answer stays the neutral line.
        return m, "email", m.email, None
    if member_flow and recovery.popup_email_signin(site, m):
        return m, "email", m.email, None
    # An onboarding member's pending mobile IS texted (ClickUp z8uq9mt8kh, Coach Ed 2026-12-12): onboarding has no
    # code step, so the first sign-in code proves the number (verify() flips pending to verified). One member holds a
    # mobile per site (unique), so no pending duplicate can exist; a verified holder (account or claimed invite) wins in
    # _member_by_mobile.
    # The contact typed is the channel: a mobile gets an SMS. A verified email stays the member's own
    # choice if the SMS fails (offer_email), never the default.
    return m, "sms", m.mobile, ("otp_email_fallback" if m.email_state == "verified" else "otp_no_fallback")


def _member_for(site, requested, member_flow=False):
    """'Text me' and the accept-email step resolve the member afresh from the typed contact with
    the same rule, never from challenge.member (null when the target cap wrote a decoy)."""
    kind = "email" if "@" in requested else "mobile"
    match = _match(site, kind, requested, member_flow)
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


def _email_on_file(match, *, sent=False):
    """The member behind this match has a verified email to fall back on (SMS first, then the email choice).
    sent=True: a code is on its way, so the choice is only for a code that went by SMS."""
    _, channel, _, category = match
    return category == "otp_email_fallback" or (channel == "email" and not sent)


def _sent_answer(match, member_flow):
    """The answer once the code is on its way: when the member has a verified email, the page may offer 'send to my
    email' after the resend countdown (offer_email), never otherwise. The message is the same neutral line."""
    sent_to = mask_email(match[2]) if member_flow and match[1] == "email" else ""
    return Answer("code", GENERIC, offer_email=member_flow and _email_on_file(match, sent=True), sent_to=sent_to)


def _offer_without_sending(site, requested, match, binding_raw, member_flow=False):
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
    if member_flow:  # nothing was sent: next says so, and the email is offered only when one is on file
        return Answer("code", OFFER_EMAIL, offer_email=match is not None and _email_on_file(match), next="sms_down")
    return Answer("code", OFFER_EMAIL, offer_email=True)


def _member_holds(site, kind, value):
    return Member.objects.filter(site=site, **{kind: value}).exists()


def _legacy_answer(site, kind, value, binding_raw):
    """No member of this site holds the contact (Coach Ed's order: check the registered mobile, then legacy). A
    decoy challenge is written for every answer so the send limits still count and the username step has the
    typed contact (stored server side, never taken from the browser again)."""
    otp.open_challenge(site, purpose="signin", channel="email" if kind == "email" else "sms", target=value,
                       requested=value, binding_raw=binding_raw, decoy=True)
    invites = DistributorInvite.objects.filter(site=site, mobile=value)  # by mobile only (SIGNIN-MOBILE-ONLY-EMAIL-FALLBACK)
    if settings.DISTRIBUTOR_CLAIM_ENABLED and invites.filter(claimed_at__isnull=True).exists():
        return Answer("username", messaging.CLAIM_USERNAME_PROMPT, next="username")
    return Answer("contact", messaging.NOT_FOUND_MOBILE, next="not_found")


def _no_email_answer(site, value, binding_raw):
    """An overseas member whose account has no verified email has no way to get a code: nothing is sent, a decoy
    challenge keeps the limits counting, and the answer is the visible no_email message."""
    otp.open_challenge(site, purpose="signin", channel="sms", target=value, requested=value, binding_raw=binding_raw,
                       decoy=True)
    return Answer("contact", messaging.CLAIM_NO_EMAIL, next="no_email")


def email_refused(kind):
    """The member sign-in takes a mobile number only, for everyone including the store owner (a Member with their own
    mobile). Tests of other flows replace this one seam (apps/members/tests/base.py)."""
    return kind == "email"


def request_code(site, raw, *, binding_raw, ip=None, defer=None, member_flow=False):
    """member_flow is the Santé member sign-in (mobile only, the legacy claim check, no_email, the email choice
    only when an email is on file). The pack buyer portal shares this function and keeps the old behaviour."""
    kind, value = contacts.parse_identifier(raw)
    otp.throttle_signed_out(site, ip)
    if member_flow and email_refused(kind):
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"contact": [MOBILE_ONLY]})
    otp.check_send_allowed(site, purpose="signin", requested=value, binding_raw=binding_raw)
    refused = False
    # The channel rules (PH texted, overseas emailed) follow the account's own mobile: for a mobile that only a claimed
    # invite holds, that is the claiming member's mobile, not the typed one.
    account_mobile = value
    if kind == "mobile":
        holder = _member_by_mobile(site, value)
        account_mobile = holder.mobile if holder is not None else value
    if kind == "mobile" and not (member_flow and not is_ph_mobile(account_mobile)):
        # An overseas number on the member sign-in is never texted (its code goes by email, or nothing is sent), so
        # an SMS outage must not block it.
        _mobile_prechecks(site, value)
        refused = _sms_refused(site)
    match = _match(site, kind, value, member_flow)
    if member_flow and match is None and not _member_holds(site, kind, value):
        return _legacy_answer(site, kind, value, binding_raw)
    if member_flow and kind == "mobile" and not is_ph_mobile(account_mobile) and (match is None or match[1] != "email"):
        return _no_email_answer(site, value, binding_raw)  # an overseas member with no verified email
    if refused:
        return _offer_without_sending(site, value, match, binding_raw, member_flow)
    if match is None:
        otp.open_challenge(site, purpose="signin", channel="email" if kind == "email" else "sms", target=value,
                           requested=value, binding_raw=binding_raw, decoy=True)
        return Answer("code", GENERIC)
    member, channel, target, category = match
    ch, code = otp.open_challenge(site, purpose="signin", channel=channel, target=target, requested=value,
                                  binding_raw=binding_raw, member=member, reuse_code=True)
    if code is None:  # silent target bucket full: a decoy was written, same answer
        return _sent_answer(match, member_flow)
    outcome = _deliver_signed_out(ch, code, category=category or "otp_no_fallback", defer=defer)
    if outcome in ("paused", "refused_not_test_number"):  # a race past the pre-checks
        raise messaging.outcome_error(outcome)
    if outcome == "offer_email":  # the SMS could not be sent and the member has a verified email: their choice
        return Answer("code", OFFER_EMAIL, offer_email=True, next="sms_down" if member_flow else "code_sent")
    return _sent_answer(match, member_flow)  # a mail failure on this signed-out step answers the same


def resend(site, *, binding_raw, ip=None, defer=None, member_flow=False):
    ch = otp.latest_recent(site, purpose="signin", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    return request_code(site, ch.requested_contact, binding_raw=binding_raw, ip=ip, defer=defer, member_flow=member_flow)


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
    answer = Answer("code", OFFER_EMAIL, offer_email=True, next="sms_down") if refused else Answer("code", GENERIC)
    if member is not None and not is_ph_mobile(member.mobile) and (
            member.email_state == "verified" or recovery.popup_email_signin(site, member)):
        # An overseas mobile is never texted: the code goes to the email, and the answer is the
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


def accept_email(site, *, binding_raw, ip=None, defer=None, member_flow=False):
    """The email offer accepted: a fresh email challenge to the verified email (a decoy when there is none). On the
    member sign-in the staff popup's pending email counts too (recovery.popup_email_signin)."""
    ch = otp.latest_recent(site, purpose="signin", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    otp.throttle_signed_out(site, ip)
    member = _member_for(site, ch.requested_contact, member_flow)  # never ch.member
    if member is not None and (member.email_state == "verified"
                               or (member_flow and recovery.popup_email_signin(site, member))):
        new, code = otp.open_challenge(site, purpose="signin", channel="email", target=member.email,
                                       requested=ch.requested_contact, binding_raw=binding_raw, member=member,
                                       resend_wait=False, channel_wait=hooks.sign_in_sms_first(site), reuse_code=True)
        if code is not None:
            _send_email_later(new, code, defer)  # a mail failure answers the neutral line
        return Answer("code", GENERIC, sent_to=mask_email(member.email))
    else:
        otp.open_challenge(site, purpose="signin", channel="email", target=ch.target, requested=ch.requested_contact,
                           binding_raw=binding_raw, decoy=True, resend_wait=False,
                           channel_wait=hooks.sign_in_sms_first(site))
    return Answer("code", GENERIC)


def verify(site, *, binding_raw, code, ip=None, member_flow=False):
    """(member, raw session token), or ApiError. A pending target's first code verifies it (an onboarding member's
    first SMS sign-in marks the mobile verified; the code alone is enough). The
    session row is created inside the member-locked transaction; the storefronts server only puts
    the token in its cookie. Never call it inside an atomic block: a wrong guess must stay counted.

    On the member sign-in, a code emailed for a typed MOBILE to a still-pending email is the staff popup
    rule's, so the rule is asked again here: if it no longer holds (email changed, mobile now Philippine) the code signs
    nobody in."""
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose="signin", binding_raw=binding_raw, code=code)
    field = "email" if ch.channel == "email" else "mobile"
    now = timezone.now()
    with transaction.atomic():
        m = Member.objects.select_for_update().filter(pk=ch.member_id, site=site).first()
        if m is None:
            raise otp.error("expired")
        # A resend or channel switch keeps the code (one series: same binding, typed contact, member and expiry), so
        # every contact it went to must still be the member's, not only the newest row's (this row is in the series).
        series = MemberOtpChallenge.objects.filter(
            site=site, purpose="signin", binding_hash=ch.binding_hash, requested_contact=ch.requested_contact,
            member=m, expires_at=ch.expires_at).exclude(code_hash__startswith=otp.DECOY_PREFIX)
        if any(target != (m.email if channel == "email" else m.mobile)
               for channel, target in series.values_list("channel", "target")):
            raise otp.error("expired")  # a contact changed after the code was sent
        if m.deactivated_at is not None:  # set inactive by the store owner: she proved the code, so say so plainly
            from apps.members import activation
            raise activation.refused()
        state = getattr(m, f"{field}_state")
        if (member_flow and field == "email" and state == "pending" and "@" not in ch.requested_contact
                and not recovery.popup_email_signin(site, m)):
            raise otp.error("expired")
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
