"""The distributor claim (ClickUp z8uq9mn1qg, BE-1). An invited TWC distributor gives the username and the
mobile number on their invite; only when both match an unclaimed invite of this site does a code go by SMS to
that mobile. Every other input gets the same neutral answer, a decoy challenge and the same limits and padded
timing (the API pads), so nothing says whether a username or a number is on the list.

Steps: the code is sent by `request_from_signin` (the sign-in username step; the old claim/request/ route is gone) and
`resend`, then `verify` (a correct code returns a
short-lived ticket tied to the browser binding; nobody is signed in yet) and `finish` (the ticket, a confirmed
name and an email: the member is created, or an existing member of this site with that mobile is switched to
distributor, the invite is marked claimed, and a session opens, all in one transaction under the Site lock).
A (site, mobile) pair is on at most one invite, so the verified number finds the invite again.
"""
import hashlib
from dataclasses import dataclass
from datetime import timedelta

from django.core import signing
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common import throttle
from apps.common.phones import is_ph_mobile
from apps.members import activation, contacts, messaging, otp, recovery, referral, services, sessions, signin, sns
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


def _requested(mobile):
    # Send limits key on this: one bucket per mobile, whatever username was typed, so guessing usernames for a
    # known number runs into the 3 per 10 minutes / 10 per day limit.
    return f"claim:{mobile}"


def _proof_mobile(ch):
    """The invite's mobile a claim challenge is for: requested_contact minus its "claim:" prefix. The target may be
    that mobile (an SMS code) or the invite's email (an emailed code), so it is never read as the mobile."""
    return ch.requested_contact.removeprefix("claim:")


def _invite(site, mobile, username=None):
    rows = DistributorInvite.objects.filter(site=site, mobile=mobile, claimed_at__isnull=True)
    if username is not None:
        rows = rows.filter(username__iexact=username)
    return rows.first()


def _email_moved(proof, invite):
    """An emailed code proves only the address it went to: once that is no longer the invite's email (corrected or
    removed), the claim it opened is dead. An SMS claim does not depend on the invite's email."""
    return proof.channel == "email" and proof.target != invite.email


def _past_member(site, member, channel, target):
    """A member holds this number: an emailed code proves only its address, so it counts only at that member's own
    email, and only when that email is verified or store staff typed it in the order popup (a referring member can
    set a pending one). A texted code proves the number itself."""
    return member is not None and channel == "email" and not (
        target == member.email and (member.email_state == VERIFIED or recovery.popup_email_signin(site, member)))


def _send_past_member(site, invite):
    """Would this invite's code be emailed past the member who holds its number?"""
    member = Member.objects.filter(site=site, mobile=invite.mobile).first()
    return _past_member(site, member, "sms" if is_ph_mobile(invite.mobile) else "email", invite.email)


def _send_decoy(site, mobile, channel, *, binding_raw):
    if channel == "sms":
        signin._mobile_prechecks(site, mobile)
    otp.open_challenge(site, purpose="claim", channel=channel, target=mobile, requested=_requested(mobile),
                       binding_raw=binding_raw, decoy=True)


def _send_invite(site, invite, *, binding_raw, defer=None):
    """One real claim code for this invite: +63 by SMS to its mobile, overseas by email to its email (nothing when
    it has none). The SMS outage prechecks apply only to an SMS send. Returns the channel used, or "" when nothing
    was sent."""
    mobile = invite.mobile
    sms = is_ph_mobile(mobile)
    if not sms and not invite.email:
        return ""
    if sms:
        signin._mobile_prechecks(site, mobile)
    channel, target = ("sms", mobile) if sms else ("email", invite.email)
    ch, code = otp.open_challenge(site, purpose="claim", channel=channel, target=target, requested=_requested(mobile),
                                  binding_raw=binding_raw, reuse_code=True)
    if code is None:  # the silent target bucket turned it into a decoy
        return channel
    if sms:
        outcome = messaging.deliver_code(ch, code, sms_category="otp_no_fallback")
        if outcome in ("paused", "refused_not_test_number"):
            raise messaging.outcome_error(outcome)
    else:
        signin._send_email_later(ch, code, defer)
    return channel


def resend(site, *, binding_raw, ip=None):
    ch = otp.latest_recent(site, purpose="claim", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    otp.throttle_signed_out(site, ip)
    mobile = _proof_mobile(ch)
    otp.check_send_allowed(site, purpose="claim", requested=_requested(mobile), binding_raw=binding_raw)
    # A decoy stays a decoy: the username is not kept, so a wrong username never turns real on a resend.
    real = not ch.code_hash.startswith(otp.DECOY_PREFIX)
    invite = _invite(site, mobile) if real else None
    if invite is None or _send_past_member(site, invite) or _send_invite(site, invite, binding_raw=binding_raw) == "":
        _send_decoy(site, mobile, "sms" if ch.channel == "sms" else "email", binding_raw=binding_raw)
    return GENERIC


def verify(site, *, binding_raw, code, ip=None):
    """{ticket, full_name, email}: the ticket proves the code; full_name and email are the invite's, to prefill the
    finish step. A wrong or expired code is the engine's error."""
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose="claim", binding_raw=binding_raw, code=code)
    mobile = _proof_mobile(ch)
    invite = _invite(site, mobile)
    if invite is None or _email_moved(ch, invite):
        raise otp.error("expired")  # claimed, or its email changed, since the code was sent
    ticket = signing.dumps({"c": ch.pk, "b": otp.binding_hash(binding_raw)}, salt=TICKET_SALT)
    existing = Member.objects.filter(site=site, mobile=mobile).first()
    if _past_member(site, existing, ch.channel, ch.target):  # first: "inactive" is only for their address
        raise otp.error("expired")
    if invite.deactivated_at is not None or (existing is not None and existing.deactivated_at is not None):
        raise activation.refused()  # set inactive by the store owner: she proved the code, so say so plainly
    affiliate = invite.membership_type == AFFILIATE  # an affiliate has no Santé username to give (AFF-MORNING-ROUND1-FEEDBACK)
    return {"ticket": ticket, "full_name": invite.full_name, "email": invite.email,
            "username": "" if affiliate else referral.prefill(site, existing, invite),
            "username_step": not affiliate,
            "email_verified": ch.channel == "email",
            "email_proof_required": not is_ph_mobile(mobile) and ch.channel != "email"}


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
    if proof is None or is_ph_mobile(_proof_mobile(proof)):
        raise _refused()
    email = contacts.clean_email(email)
    otp.check_send_allowed(site, purpose="email_verify", requested=email, binding_raw=binding_raw)
    existing = Member.objects.filter(site=site, mobile=_proof_mobile(proof)).first()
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
            mobile = _proof_mobile(proof)
            invite = (DistributorInvite.objects.select_for_update()
                      .filter(site=site, mobile=mobile, claimed_at__isnull=True).first())
            if invite is None:
                raise _refused()  # claimed already (a row is claimed once), or gone
            if _email_moved(proof, invite):  # before any typed email: the old holder proving another one is refused too
                raise otp.error("expired")
            existing = Member.objects.select_for_update().filter(site=site, mobile=mobile).first()
            if _past_member(site, existing, proof.channel, proof.target):  # whatever address is typed or proved below
                raise otp.error("expired")
            if invite.deactivated_at is not None or (existing is not None and existing.deactivated_at is not None):
                raise activation.refused()
            email_proof = None
            # An emailed claim code already proved the invite's email: posting that same email needs no second code.
            email_by_claim = proof.channel == "email" and email == proof.target
            if not is_ph_mobile(mobile) and not email_by_claim:  # overseas: the email must be verified by its own code first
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
                    site, full_name=name, mobile=mobile, email=email, source="distributor_claim",
                    claim_proof=proof, email_state=PENDING)
            if existing is not None and invite.membership_type == AFFILIATE and existing.membership_type != AFFILIATE:
                # NEVER downgrade: an affiliate invite claimed by someone who already is a member or a distributor
                # keeps their type; the invite is still marked claimed and the answer says so (member.claim_kept_type).
                member.claim_kept_type = True
            elif member.membership_type != invite.membership_type:  # the claim keeps the Type stored on the invite
                member.membership_type = invite.membership_type
                member.save(update_fields=["membership_type", "updated_at"])
            if (email_proof is not None or email_by_claim) and member.email == email and member.email_state != VERIFIED:
                member.email_state = VERIFIED
                member.email_verified_at = (email_proof or proof).used_at
                member.save(update_fields=["email_state", "email_verified_at", "updated_at"])
            invite.claimed_at, invite.claimed_member = now, member
            invite.save(update_fields=["claimed_at", "claimed_member", "updated_at"])
            sns.attach_claimed(invite, member)  # SNS rows of the legacy invite move to the member (z8uq9mv645)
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
    if member.mobile_state == PENDING and proof.channel == "sms":  # an emailed code does not prove the number
        member.mobile_state, member.mobile_verified_at = VERIFIED, proof.used_at
        fields += ["mobile_state", "mobile_verified_at"]
        MemberContactAudit.objects.create(
            site=site, member=member, kind="first_verification", field="mobile",
            new_masked=contacts.mask("mobile", member.mobile), actor_type="member", actor_ref=member.pk,
            ip_advisory=(ip or "")[:45])
    member.save(update_fields=fields)
    MemberOtpChallenge.objects.filter(pk=proof.pk, member__isnull=True).update(member=member)
    return member


# -- the legacy claim through sign-in (z8uq9mrr6p): the username step -----------------------------------------------

USERNAME_ATTEMPTS = (5, 600)  # guesses per site and contact per 10 minutes


@dataclass(frozen=True)
class UsernameAnswer:
    next: str
    message: str
    channel: str = ""
    sent_to: str = ""


def _contact_invites(site, contact):
    return DistributorInvite.objects.filter(site=site, mobile=contact)  # by mobile only


def request_from_signin(site, username, *, binding_raw, ip=None, defer=None):
    """After sign-in answered "username": the contact is the one the sign-in challenge stored, never one the browser
    sends. A matching unclaimed invite gets its claim code (+63 by SMS to the invite's mobile, overseas by email to
    the invite's email); the proof is the ordinary claim challenge, so verify, resend and finish are unchanged.
    Nothing here logs the username or the mobile."""
    otp.throttle_signed_out(site, ip)
    username = (username or "").strip()
    if not 1 <= len(username) <= USERNAME_MAX:
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"username": ["Enter your username."]})
    ch = otp.latest_recent(site, purpose="signin", binding_raw=binding_raw)
    if ch is None:
        raise otp.error("expired")
    contact = ch.requested_contact
    throttle.hit("member-claim-username", hashlib.sha256(f"{site.pk}|{contact}".encode()).hexdigest(),
                 limit=USERNAME_ATTEMPTS[0], window=USERNAME_ATTEMPTS[1])
    rows = _contact_invites(site, contact)
    invite = rows.filter(claimed_at__isnull=True, username__iexact=username).first()
    if invite is None:
        return UsernameAnswer("username_mismatch", messaging.CLAIM_MISMATCH)
    if not is_ph_mobile(invite.mobile) and not invite.email:
        return UsernameAnswer("no_email", messaging.CLAIM_NO_EMAIL)
    if _send_past_member(site, invite):  # the wrong-username answer, before the send limit: it names no member
        return UsernameAnswer("username_mismatch", messaging.CLAIM_MISMATCH)
    otp.check_send_allowed(site, purpose="claim", requested=_requested(invite.mobile), binding_raw=binding_raw)
    channel = _send_invite(site, invite, binding_raw=binding_raw, defer=defer)
    if channel == "email":
        return UsernameAnswer("code_sent", messaging.CLAIM_SENT_EMAIL.format(masked=contacts.mask("email", invite.email)),
                              "email", contacts.mask("email", invite.email))
    return UsernameAnswer("code_sent", messaging.CLAIM_SENT_SMS, "sms", "")
