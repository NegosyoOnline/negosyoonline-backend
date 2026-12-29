"""Contact & Security: the Security check gate and the new-value send/verify for the member's mobile, email
and alternative email (ClickUp z8uq9mpqx9). Process adapted from TWCinc app/accounts/views/settings.py
(mobile_security_start / email_security_start / alt_email_security_start and the *_request_otp / *_verify
views, V:604-724, 1027-1233) and app/accounts/services/otp.py (3-minute resend, O:19), fitted to the
site-scoped member session. Santé has no password, so TWC's password branch becomes: a code to the same
contact when it is verified, else a sign-in by one-time code under 10 minutes ago, else "reauth_required".

The proof of the gate is a used challenge bound to the member session (the raw token), valid 10 minutes.
A change keeps the current session and signs out the member's other sessions."""
import math
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.common.errors import ApiError, error_body

from . import contacts, messaging, otp, sessions
from . import services as members
from .models import Member, MemberContactAudit, MemberOtpChallenge

KINDS = ("mobile", "email", "alt_email")
COOLDOWN = timedelta(minutes=3)
PROOF_WINDOW = timedelta(minutes=10)
GATE_PURPOSE = {"mobile": "current_proof", "email": "current_proof", "alt_email": "alt_email_security"}
GATE_FOR = {"mobile": "mobile", "email": "email", "alt_email": ""}  # replacement_for on the gate row
NEW_PURPOSE = {"mobile": "replacement_proof", "email": "replacement_proof", "alt_email": "alt_email"}
NEW_FOR = {"mobile": "mobile", "email": "email", "alt_email": ""}
REAUTH = "Sign out and sign back in to continue."
CURRENT_FIRST = "Please complete the security check first."
SAME = {"mobile": "This is already your mobile number.", "email": "This is already your email.",
        "alt_email": "This is already your alternative email."}
SAME_AS_EMAIL = "This is already your email."
SAME_AS_ALT = "This is already your alternative email."
ALT_IN_USE = "This email is already used by another member."


def check_kind(kind):
    if kind not in KINDS:
        raise ApiError("not_found", "Not found.", status=404)
    return kind


def _raise_for(outcome, field="value"):
    err = messaging.outcome_error(outcome, field=field)
    if err is not None:
        raise err


def _wait(seconds):
    message = f"Please wait {seconds} seconds before requesting a new code."
    body = error_body("rate_limited", message)
    body["error"]["retry_after"] = seconds
    return ApiError("rate_limited", message, status=429, body=body)


def _out(kind, *, step, channel="", masked="", resend=0, no_code=False, sent=False):
    return {"kind": kind, "step": step, "channel": channel, "masked_destination": masked,
            "resend_after_seconds": resend, "no_code_needed": no_code, "sent": sent}


def _mask_for(channel, value):
    return contacts.mask("mobile" if channel == "sms" else "email", value)


def _alt_verified(member):
    return bool(member.alt_email) and member.alt_email_verified_at is not None


def gate_target(member, kind):
    """(channel, destination) of the Security check code, or None. A DIFFERENT verified channel first, in
    TWCinc's order; then (no password here) the contact being changed, when it is verified."""
    email_ok, mobile_ok = member.email_state == "verified", member.mobile_state == "verified"
    if kind == "mobile":
        order = [("email", member.email)] if email_ok else []
        same = [("sms", member.mobile)] if mobile_ok else []
    elif kind == "email":
        order = ([("email", member.alt_email)] if _alt_verified(member) else []) + \
                ([("sms", member.mobile)] if mobile_ok else [])
        same = [("email", member.email)] if email_ok else []
    else:
        order = ([("email", member.email)] if email_ok else []) + ([("sms", member.mobile)] if mobile_ok else [])
        same = [("email", member.alt_email)] if _alt_verified(member) else []
    found = order + same
    return found[0] if found else None


def signed_in_by_code(site, member, session, now):
    """True when this session began with a one-time sign-in code less than 10 minutes ago."""
    if session.created_at <= now - PROOF_WINDOW:
        return False
    return MemberOtpChallenge.objects.filter(
        site=site, member=member, purpose="signin", used_at__isnull=False,
        used_at__gte=session.created_at - PROOF_WINDOW, used_at__lte=session.created_at + timedelta(seconds=5)).exists()


def _code_proof(site, member, raw, kind, now):
    return MemberOtpChallenge.objects.filter(
        site=site, member=member, purpose=GATE_PURPOSE[kind], replacement_for=GATE_FOR[kind],
        binding_hash=otp.binding_hash(raw), used_at__gte=now - PROOF_WINDOW, superseded_at__isnull=True).exists()


def gate_passed(site, member, session, raw, kind, now):
    """A verified Security check code in the last 10 minutes; or, when no verified channel exists to send one
    to, a sign-in by code under 10 minutes ago."""
    if _code_proof(site, member, raw, kind, now):
        return True
    return gate_target(member, kind) is None and signed_in_by_code(site, member, session, now)


def _cooldown_left(site, member, raw, purpose, channel, now, target=None, replacement_for=None):
    rows = MemberOtpChallenge.objects.filter(
        site=site, member=member, binding_hash=otp.binding_hash(raw), purpose=purpose, channel=channel,
        created_at__gt=now - COOLDOWN, created_at__lte=now).exclude(delivery__in=("failed", "held"))
    if target is not None:
        rows = rows.filter(target=target)
    if replacement_for is not None:  # the mobile and email gates share a purpose: the cooldown belongs to the kind
        rows = rows.filter(replacement_for=replacement_for)
    last = rows.order_by("-created_at", "-pk").first()
    if last is None:
        return 0
    return max(1, math.ceil((last.created_at + COOLDOWN - now).total_seconds()))


# -- the Security check ---------------------------------------------------------------------------


def gate_send(site, member, session, raw, kind, *, ip=None, resend=False, now=None):
    now = now or timezone.now()
    if _code_proof(site, member, raw, kind, now):
        return _out(kind, step="new_value", no_code=True)
    target = gate_target(member, kind)
    if target is None:
        if signed_in_by_code(site, member, session, now):
            return _out(kind, step="new_value", no_code=True)
        raise ApiError("reauth_required", REAUTH, status=403)
    channel, value = target
    purpose = GATE_PURPOSE[kind]
    masked = _mask_for(channel, value)
    left = _cooldown_left(site, member, raw, purpose, channel, now, target=value, replacement_for=GATE_FOR[kind])
    if left:
        if resend:
            raise _wait(left)
        return _out(kind, step="gate_code", channel=channel, masked=masked, resend=left)
    if channel == "sms":
        messaging.require_transport()
    otp.throttle_signed_in(member, ip)
    ch, code = otp.open_challenge(site, purpose=purpose, channel=channel, target=value, binding_raw=raw,
                                  member=member, replacement_for=GATE_FOR[kind], resend_wait=False, now=now)
    if code is None:
        raise otp.rate_limited()
    _raise_for(messaging.deliver_code(ch, code, sms_category="otp_no_fallback"), field="code")
    return _out(kind, step="gate_code", channel=channel, masked=masked, resend=int(COOLDOWN.total_seconds()), sent=True)


def gate_verify(site, member, raw, kind, *, code, ip=None):
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose=GATE_PURPOSE[kind], binding_raw=raw, code=code)
    if ch.member_id != member.pk or ch.replacement_for != GATE_FOR[kind]:
        raise otp.error("expired")
    return _out(kind, step="new_value")


# -- the new value --------------------------------------------------------------------------------


def _clean(kind, raw_value):
    clean = contacts.clean_mobile if kind == "mobile" else contacts.clean_email
    return clean(raw_value, "value")


def _same(member, kind, value):
    if kind == "alt_email":
        if value == member.email:
            return SAME_AS_EMAIL
        if value == member.alt_email and _alt_verified(member):
            return SAME[kind]
        return None
    if value == getattr(member, kind) and getattr(member, f"{kind}_state") == "verified":
        return SAME[kind]  # an unverified current contact may be re-entered: that is how it gets verified
    if kind == "email" and value == member.alt_email and _alt_verified(member):
        return SAME_AS_ALT
    return None


def _in_use(kind, site, member, value):
    if kind == "alt_email":
        from .account_settings import _alt_taken
        if _alt_taken(site, member, value):
            raise ApiError("contact_in_use", ALT_IN_USE, status=409, fields={"value": [ALT_IN_USE]})
        return
    field = kind
    if members.contact_taken(site, field, value, exclude=member):
        raise members.contact_in_use(field, "value")
    members.require_free_elsewhere(site, field, value, "value")


def new_send(site, member, session, raw, kind, *, raw_value, ip=None, now=None):
    now = now or timezone.now()
    if not gate_passed(site, member, session, raw, kind, now):
        raise ApiError("current_proof_required", CURRENT_FIRST, status=403)
    value = _clean(kind, raw_value)
    problem = _same(member, kind, value)
    if problem:
        raise ApiError("same_contact", problem, fields={"value": [problem]})
    channel = "sms" if kind == "mobile" else "email"
    purpose = NEW_PURPOSE[kind]
    left = _cooldown_left(site, member, raw, purpose, channel, now, target=value, replacement_for=NEW_FOR[kind])
    if left:
        raise _wait(left)
    otp.throttle_signed_in(member, ip)  # the in-use probe spends the member budget like a send
    _in_use(kind, site, member, value)
    if channel == "sms":
        messaging.require_transport()
    ch, code = otp.open_challenge(site, purpose=purpose, channel=channel, target=value, binding_raw=raw,
                                  member=member, replacement_for=NEW_FOR[kind], resend_wait=False, now=now)
    if code is None:
        raise otp.rate_limited()
    _raise_for(messaging.deliver_code(ch, code, sms_category="otp_no_fallback"))
    return _out(kind, step="new_code", channel=channel, masked=_mask_for(channel, value),
                resend=int(COOLDOWN.total_seconds()), sent=True)


def _signed_out():
    return ApiError("signed_out", "Please sign in again.", status=401)


def new_verify(site, member, session, raw, kind, *, code, ip=None):
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose=NEW_PURPOSE[kind], binding_raw=raw, code=code)
    if ch.member_id != member.pk or ch.replacement_for != NEW_FOR[kind]:
        raise otp.error("expired")
    now = timezone.now()
    if not gate_passed(site, member, session, raw, kind, now):
        raise ApiError("current_proof_required", CURRENT_FIRST, status=403)
    signed_out_others, notice = 0, None
    try:
        with transaction.atomic():
            # Lock order: member, challenges, sessions. A gate resend holds its code rows and then needs a key share on
            # the member, so: NO KEY here, and take the rows before a save of the mobile or email raises the lock.
            m = Member.objects.select_for_update(no_key=True).get(pk=member.pk, site=site)
            gate_rows = MemberOtpChallenge.objects.filter(
                site=site, member=m, purpose=GATE_PURPOSE[kind], replacement_for=GATE_FOR[kind],
                binding_hash=otp.binding_hash(raw), superseded_at__isnull=True)
            list(gate_rows.select_for_update().order_by("pk").values_list("pk", flat=True))
            if not sessions.recheck(session.pk, m.pk, now=now):
                raise _signed_out()
            if kind == "alt_email":
                from .account_settings import _alt_taken
                if ch.target == m.email or _alt_taken(site, m, ch.target):
                    raise ApiError("contact_in_use", ALT_IN_USE, status=409, fields={"value": [ALT_IN_USE]})
                notice = ("alt", "changed" if m.alt_email else "added")
                m.alt_email, m.alt_email_verified_at = ch.target, now
                m.save(update_fields=["alt_email", "alt_email_verified_at", "updated_at"])
            else:
                prior, old = members.verified_contacts(m), getattr(m, kind)
                setattr(m, kind, ch.target)
                setattr(m, f"{kind}_state", "verified")
                setattr(m, f"{kind}_verified_at", now)
                with transaction.atomic():
                    m.save(update_fields=[kind, f"{kind}_state", f"{kind}_verified_at", "updated_at"])
                if old == ch.target:  # verifying the same unverified contact: no change, no sign-out, no notice
                    MemberContactAudit.objects.create(
                        site=site, member=m, kind="first_verification", field=kind,
                        new_masked=contacts.mask(kind, ch.target), actor_type="member", actor_ref=m.pk,
                        ip_advisory=(ip or "")[:45])
                else:
                    audit = MemberContactAudit.objects.create(
                        site=site, member=m, kind="self_service", field=kind, old_masked=contacts.mask(kind, old),
                        new_masked=contacts.mask(kind, ch.target), actor_type="member", actor_ref=m.pk,
                        ip_advisory=(ip or "")[:45])
                    signed_out_others = sessions.revoke_other_sessions(m, session.pk, "contact_change", now=now)
                    notice = ("contact", audit, prior)
                    if kind == "mobile":
                        members._auto_groups(m, old)
            gate_rows.update(superseded_at=now)
    except IntegrityError as exc:
        err = members.in_use_error(exc, "value")
        if err is not None:
            raise err from None
        raise
    if notice and notice[0] == "alt":
        messaging.send_alt_email_notice(site, m, notice[1])
    elif notice:
        messaging.send_contact_notice(site, notice[1], kind="change", field=kind, prior_verified=notice[2])
    value = getattr(m, kind)
    return {"kind": kind, "changed": True, "masked_value": contacts.mask("mobile" if kind == "mobile" else "email", value),
            "verified": True, "other_sessions_signed_out": signed_out_others}
