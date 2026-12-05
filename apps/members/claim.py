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
from apps.members import contacts, messaging, otp, referral, services, sessions, signin
from apps.members.models import (
    DISTRIBUTOR_TYPE, PENDING, VERIFIED, DistributorInvite, Member, MemberContactAudit, MemberOtpChallenge,
)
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
    return username, contacts.clean_mobile(mobile)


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
    return {"ticket": ticket, "full_name": invite.full_name, "email": invite.email,
            "username": referral.prefill(site, existing, invite)}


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
            if existing is not None:
                member = _switch(site, existing, proof, now, ip)
            else:
                if services.contact_taken(site, "email", email):
                    raise _refused()
                member = services.create_member(
                    site, full_name=name, mobile=proof.target, email=email, source="distributor_claim",
                    claim_proof=proof, email_state=PENDING)
            if member.membership_type != invite.membership_type:  # the claim keeps the Type stored on the invite
                member.membership_type = invite.membership_type
                member.save(update_fields=["membership_type", "updated_at"])
            invite.claimed_at, invite.claimed_member = now, member
            invite.save(update_fields=["claimed_at", "claimed_member", "updated_at"])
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


def _switch(site, member, proof, now, ip):
    """An existing member of this site with that mobile becomes a distributor. Their name, email and orders stay
    as they are; the code just proved the number."""
    member.membership_type = DISTRIBUTOR_TYPE
    fields = ["membership_type", "updated_at"]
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
