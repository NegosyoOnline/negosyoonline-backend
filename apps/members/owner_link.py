"""The verified link between a store's owner Account and the owner's Santé member (ClickUp z8uq9mpr5g, S0).

`Site.owner_member` is set only here, by a one-time code that proves control of both sides: the signed-in
owner Account (dash) types the email of a member of THEIR store; a code goes to that member's verified email;
typing it links them. There is no email-matching shortcut. Everything is scoped to the one site. Audit lines carry
ids only, never an email or a mobile. The `owner_link` code purpose is not in MemberOtpChallenge.OTP_PURPOSES on
purpose: choices are not enforced in the database, and changing them would need a members migration.
"""
import logging

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.common import throttle
from apps.common.errors import ApiError

from . import contacts, messaging, otp
from .models import Member

logger = logging.getLogger(__name__)

PURPOSE = "owner_link"
GENERIC = "If this matches a verified member of this store, we sent a code."
SEND_LIMIT = ("owner-link-send-acct", 10, 3600)
VERIFY_LIMIT = ("owner-link-verify-acct", 20, 3600)
AUDIT_LABEL = "(Santé Dashboard)"


def _binding(site, account):
    return f"owner-link:{site.pk}:{account.pk}"


def _linkable(site, email):
    """The member of THIS site holding this verified email (not erased), or None."""
    return (Member.objects.filter(site=site, email=email, email_state="verified").exclude(full_name="").first())


def status(site):
    member = site.owner_member
    linked = member is not None and member.site_id == site.pk
    return {"linked": linked, "member_email_masked": contacts.mask("email", member.email) if linked else None,
            "linked_at": site.owner_member_linked_at.isoformat() if linked and site.owner_member_linked_at else None}


def send_code(site, account, raw_email, *, ip=None, defer=None):
    """The same answer whether or not the email names a verified member of this site. `defer` collects the
    email send so the response time does not tell (the router pads it)."""
    email = contacts.clean_email(raw_email, "email")
    throttle.hit(SEND_LIMIT[0], account.pk, limit=SEND_LIMIT[1], window=SEND_LIMIT[2])
    binding = _binding(site, account)
    otp.check_send_allowed(site, purpose=PURPOSE, requested=email, binding_raw=binding)
    member = _linkable(site, email)
    if member is None:
        otp.open_challenge(site, purpose=PURPOSE, channel="email", target=email, requested=email,
                           binding_raw=binding, decoy=True)
        return GENERIC
    ch, code = otp.open_challenge(site, purpose=PURPOSE, channel="email", target=member.email, requested=email,
                                  binding_raw=binding, member=member)
    if code is not None:
        if defer is None:
            messaging.deliver_code(ch, code)
        else:
            defer(lambda: messaging.deliver_code(ch, code))
    return GENERIC


def _note(site, account, event, member):
    AccountAuditEvent.objects.create(
        account=account, event=event, detail={"site": site.public_id, "member": member.public_id})
    logger.info("%s, site %s, member %s, account %s", event, site.public_id, member.public_id, account.public_id)


def verify_code(site, account, raw_email, code, *, ip=None):
    email = contacts.clean_email(raw_email, "email")
    throttle.hit(VERIFY_LIMIT[0], account.pk, limit=VERIFY_LIMIT[1], window=VERIFY_LIMIT[2])
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose=PURPOSE, binding_raw=_binding(site, account), code=code)
    if ch.member_id is None or ch.target != email:
        raise otp.error("wrong")
    now = timezone.now()
    with transaction.atomic():
        member = Member.objects.select_for_update().filter(pk=ch.member_id, site=site).first()
        if member is None or member.email != ch.target or member.email_state != "verified" or not member.full_name:
            raise otp.error("expired")
        site.owner_member, site.owner_member_linked_at = member, now
        site.save(update_fields=["owner_member", "owner_member_linked_at"])
        _note(site, account, "owner_link_set", member)
    return status(site)


def unlink(site, account):
    """Stops new direct attribution and owner access. Rows already attributed keep their referrer (first touch)."""
    member = site.owner_member
    if member is not None:
        with transaction.atomic():
            site.owner_member, site.owner_member_linked_at = None, None
            site.save(update_fields=["owner_member", "owner_member_linked_at"])
            _note(site, account, "owner_link_removed", member)
    return status(site)


def owner_of(site):
    """The site's linked owner member, or None. Never trusts a member of another site."""
    member = site.owner_member
    return member if member is not None and member.site_id == site.pk else None


def is_owner(site, member):
    owner = owner_of(site)
    return owner is not None and member is not None and owner.pk == member.pk


def owner_actor(site):
    """(actor, audit label) for the owner's writes from the Santé Dashboard: the site's Account, labelled
    "<owner name> (Santé Dashboard)". A helper only; the owner routes of later slices use it."""
    account = site.account
    name = (account.name or "").strip() or (owner_of(site).full_name if owner_of(site) else "") or "Owner"
    return account, f"{name} {AUDIT_LABEL}"


def require_owner(site, member):
    if not is_owner(site, member):
        raise ApiError("not_found", "Not found.", status=404)
    return member
