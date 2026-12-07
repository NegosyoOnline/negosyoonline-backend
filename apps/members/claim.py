"""The distributor claim (ClickUp z8uq9mn1qg, BE-1). An invited TWC distributor gives the username and the
mobile number on their invite; only when both match an unclaimed invite of this site does a code go by SMS to
that mobile. Every other input gets the same neutral answer, a decoy challenge and the same limits and padded
timing (the API pads), so nothing says whether a username or a number is on the list.

Steps: `request` and `resend` (the OTP engine, purpose `claim`, SMS only), `verify` (a correct code returns a
short-lived ticket tied to the browser binding; nobody is signed in yet) and `finish` (the ticket, a confirmed
name and an email: the member is created, or an existing member of this site with that mobile is switched to
distributor, the invite is marked claimed, and a session opens, all in one transaction under the Site lock).
A (site, mobile) pair is on at most one invite, so the verified number finds the invite again.
"""
from datetime import timedelta

from django.core import signing
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.phones import is_ph_mobile
from apps.members import contacts, messaging, otp, referral, services, sessions, signin
from apps.members.models import (
    DISTRIBUTOR_TYPE, PENDING, VERIFIED, DistributorInvite, Member, MemberContactAudit, MemberOtpChallenge,
)
from apps.members.types import AFFILIATE
from apps.sites.models import Site

GENERIC = "If these details match an invited distributor, we sent a code to the mobile number."
REFUSED = "We could not finish this. Please check your details and try again, or contact the store."
TICKET_SALT = "members.claim.ticket"
TICKET_TTL = timedelta(minutes=15)
USERNAME_MAX = 80


def _clean(username, mobile):
    username = (username or "").strip()
    if not 1 <= len(username) <= USERNAME_MAX:
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"username": ["Enter your username."]})
    return username, contacts.clean_mobile(mobile, international=True)


def _requested(mobile):
    # Send limits key on this: one bucket per mobile, whatever username was typed, so guessing usernames for a
    # known number runs into the 3 per 10 minutes / 10 per day limit.
    return f"claim:{mobile}"


def _invite(site, mobile, username=None):
    rows = DistributorInvite.objects.filter(site=site, mobile=mobile, claimed_at__isnull=True)
    if username is not None:
        rows = rows.filter(username__iexact=username)
    return rows.first()


def _send(site, mobile, invite, *, binding_raw):
    """One challenge: real when `invite` is not None, else a decoy. The same rows and the same answer."""
    signin._mobile_prechecks(site, mobile)
    requested = _requested(mobile)
    if invite is None:
        otp.open_challenge(site, purpose="claim", channel="sms", target=mobile, requested=requested,
                           binding_raw=binding_raw, decoy=True)
        return
    ch, code = otp.open_challenge(site, purpose="claim", channel="sms", target=mobile, requested=requested,
                                  binding_raw=binding_raw, reuse_code=True)
    if code is None:  # the silent target bucket turned it into a decoy
        return
    outcome = messaging.deliver_code(ch, code, sms_category="otp_no_fallback")
    if outcome in ("paused", "refused_not_test_number"):
        raise messaging.outcome_error(outcome)


def request_code(site, username, mobile, *, binding_raw, ip=None):
    username, mobile = _clean(username, mobile)
    otp.throttle_signed_out(site, ip)
    otp.check_send_allowed(site, purpose="claim", requested=_requested(mobile), binding_raw=binding_raw)
    _send(site, mobile, _invite(site, mobile, username), binding_raw=binding_raw)
    return GENERIC


def resend(site, *, binding_raw, ip=None):
    ch = otp.latest_recent(site, purpose="claim", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    otp.throttle_signed_out(site, ip)
    mobile = ch.target
    otp.check_send_allowed(site, purpose="claim", requested=_requested(mobile), binding_raw=binding_raw)
    # A decoy stays a decoy: the username is not kept, so a wrong username never turns real on a resend.
    real = not ch.code_hash.startswith(otp.DECOY_PREFIX)
    _send(site, mobile, _invite(site, mobile) if real else None, binding_raw=binding_raw)
    return GENERIC


def verify(site, *, binding_raw, code, ip=None):
    """{ticket, full_name, email}: the ticket proves the code; full_name and email are the invite's, to prefill the
    finish step. A wrong or expired code is the engine's error."""
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose="claim", binding_raw=binding_raw, code=code)
    invite = _invite(site, ch.target)
    if invite is None:
        raise otp.error("expired")  # claimed since the code was sent
    ticket = signing.dumps({"c": ch.pk, "b": otp.binding_hash(binding_raw)}, salt=TICKET_SALT)
    existing = Member.objects.filter(site=site, mobile=ch.target).first()
    affiliate = invite.membership_type == AFFILIATE  # an affiliate has no Santé username to give (AFF-MORNING-ROUND1-FEEDBACK)
    return {"ticket": ticket, "full_name": invite.full_name, "email": invite.email,
            "username": "" if affiliate else referral.prefill(site, existing, invite),
            "username_step": not affiliate,
            "email_proof_required": not is_ph_mobile(ch.target)}


EMAIL_SENT = "If this email can be used, we sent a code to it."


def _claim_proof(site, pk, binding_raw):
    return MemberOtpChallenge.objects.filter(
        pk=pk, site=site, purpose="claim", binding_hash=otp.binding_hash(binding_raw), used_at__isnull=False).first()


def request_email_code(site, *, ticket, email, binding_raw, ip=None):
    """Overseas mobile only (not +63): the claim also needs a verified email. Sends a code to `email` (the engine's
    email_verify purpose, this browser binding). One neutral answer: an email another member of this site holds, or any
    other refusal, gets a decoy and the same line."""
    otp.throttle_signed_out(site, ip)
    pk = _open_ticket(site, ticket, binding_raw)
    proof = _claim_proof(site, pk, binding_raw)
    if proof is None or is_ph_mobile(proof.target):
        raise _refused()
    email = contacts.clean_email(email)
    otp.check_send_allowed(site, purpose="email_verify", requested=email, binding_raw=binding_raw)
    existing = Member.objects.filter(site=site, mobile=proof.target).first()
    taken = services.contact_taken(site, "email", email) and not (existing is not None and existing.email == email)
    ch, code = otp.open_challenge(site, purpose="email_verify", channel="email", target=email, requested=email,
                                  binding_raw=binding_raw, decoy=taken, reuse_code=True)
    if code is not None:
        messaging.deliver_code(ch, code)
    return EMAIL_SENT


def verify_email_code(site, *, ticket, code, binding_raw, ip=None):
    """The emailed code of request_email_code. A wrong or expired code is the engine's error."""
    otp.throttle_verify(ip)
    pk = _open_ticket(site, ticket, binding_raw)
    if _claim_proof(site, pk, binding_raw) is None:
        raise otp.error("expired")
    otp.verify_challenge(site, purpose="email_verify", binding_raw=binding_raw, code=code)
    return "verified"


def _refused():
    return ApiError("claim_refused", REFUSED, status=422)


def _open_ticket(site, ticket, binding_raw):
    try:
        data = signing.loads(ticket or "", salt=TICKET_SALT, max_age=int(TICKET_TTL.total_seconds()))
        pk, bhash = int(data["c"]), data["b"]
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        raise otp.error("expired") from None
    if bhash != otp.binding_hash(binding_raw):
        raise otp.error("expired")
    return pk


def finish(site, *, ticket, full_name, email, username, binding_raw, ip=None):
    """(member, raw session token) or ApiError (400 invalid_request fields.username for a missing, badly formed or taken
    username). Never says which of the mobile or the email was the problem."""
    otp.throttle_verify(ip)
    pk = _open_ticket(site, ticket, binding_raw)
    name = (full_name or "").strip()
    if not 1 <= len(name) <= 120:
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"full_name": [services.NAME_ERROR]})
    email = contacts.clean_email(email)
    now = timezone.now()
    try:
        with transaction.atomic():
            if Site.objects.select_for_update().filter(pk=site.pk, deleted_at__isnull=True).first() is None:
                raise ApiError("not_found", "Not found.", status=404)
            proof = MemberOtpChallenge.objects.filter(
                pk=pk, site=site, purpose="claim", binding_hash=otp.binding_hash(binding_raw),
                used_at__isnull=False).first()
            if proof is None:
                raise otp.error("expired")
            invite = (DistributorInvite.objects.select_for_update()
                      .filter(site=site, mobile=proof.target, claimed_at__isnull=True).first())
            if invite is None:
                raise _refused()  # claimed already (a row is claimed once), or gone
            existing = Member.objects.select_for_update().filter(site=site, mobile=proof.target).first()
            email_proof = None
            if not is_ph_mobile(proof.target):  # an overseas mobile: the email must be verified by its own code first
                email_proof = MemberOtpChallenge.objects.filter(
                    site=site, purpose="email_verify", channel="email", target=email, used_at__isnull=False,
                    used_at__gte=proof.used_at, binding_hash=otp.binding_hash(binding_raw)).first()
                if email_proof is None:
                    raise _refused()
            if existing is not None:
                member = _switch(site, existing, proof, now, ip, keep_type=invite.membership_type == AFFILIATE)
            else:
                if services.contact_taken(site, "email", email):
                    raise _refused()
                member = services.create_member(
                    site, full_name=name, mobile=proof.target, email=email, source="distributor_claim",
                    claim_proof=proof, email_state=PENDING)
            if existing is not None and invite.membership_type == AFFILIATE and existing.membership_type != AFFILIATE:
                # NEVER downgrade: an affiliate invite claimed by someone who already is a member or a distributor
                # keeps their type; the invite is still marked claimed and the answer says so (member.claim_kept_type).
                member.claim_kept_type = True
            elif member.membership_type != invite.membership_type:  # the claim keeps the Type stored on the invite
                member.membership_type = invite.membership_type
                member.save(update_fields=["membership_type", "updated_at"])
            if email_proof is not None and member.email == email and member.email_state != VERIFIED:
                member.email_state, member.email_verified_at = VERIFIED, email_proof.used_at
                member.save(update_fields=["email_state", "email_verified_at", "updated_at"])
            invite.claimed_at, invite.claimed_member = now, member
            invite.save(update_fields=["claimed_at", "claimed_member", "updated_at"])
            if invite.membership_type == AFFILIATE:
                # No username step for an affiliate (AFF-MORNING-ROUND1-FEEDBACK): any typed value is ignored and the
                # referral handle is assigned from the invite, never shown. Someone who kept their own type keeps
                # their handle untouched.
                if not getattr(member, "claim_kept_type", False):
                    referral.assign_internal(site, member, invite)
            else:
                # The username is final here (USERNAME-FINAL-AT-ONBOARDING): the member's own choice, prefilled from the
                # invite; the invite's username is left as imported.
                referral.confirm(site, member, username, via="claim", invite=invite)
            _, raw = sessions.create_session(site, member, ip=ip, now=now)
            from apps.inbox import auto_groups  # AUTO-GROUPS (z8uq9mn888): the new distributor joins their group

            auto_groups.member_changed(member)
    except ApiError as error:
        if error.code == "contact_in_use":
            raise _refused() from None
        raise
    return member, raw


def _switch(site, member, proof, now, ip, keep_type=False):
    """An existing member of this site with that mobile becomes a distributor. Their name, email and orders stay
    as they are; the code just proved the number."""
    fields = ["updated_at"]
    if not keep_type:  # an affiliate invite never changes the type of someone already on the site
        member.membership_type = DISTRIBUTOR_TYPE
        fields.append("membership_type")
    if member.mobile_state == PENDING:
        member.mobile_state, member.mobile_verified_at = VERIFIED, proof.used_at
        fields += ["mobile_state", "mobile_verified_at"]
        MemberContactAudit.objects.create(
            site=site, member=member, kind="first_verification", field="mobile",
            new_masked=contacts.mask("mobile", member.mobile), actor_type="member", actor_ref=member.pk,
            ip_advisory=(ip or "")[:45])
    member.save(update_fields=fields)
    MemberOtpChallenge.objects.filter(pk=proof.pk, member__isnull=True).update(member=member)
    return member
