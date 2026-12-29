"""Asking to be let in. The details wait in the server cache, tied to the browser binding, until a
code proves the email; only then is there a claim an admin can see. The password is hashed before
anything is kept, so the cache and the claim hold only the hash. No step looks up a member, so no
answer can tell whether a contact is known. Nothing is approved here."""
import hashlib
import logging

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.fraternity import fields, limits, matching, passwords, web
from apps.fraternity.models import PENDING, PROVED_EMAIL, FraternityClaim
from apps.members import contacts, messaging, otp
from apps.members.models import MemberOtpChallenge
from apps.notifications.services import EmailNotSent
from apps.notifications.store_email import send_store_email
from apps.sites.models import Site

logger = logging.getLogger(__name__)

PURPOSE = "fraternity_claim"  # its own, so its codes are counted apart (otp.COUNTED_APART)
WORDS = "onboarding"  # the email says what the platform's "confirm your email" code says
KEPT_SECONDS = 60 * 60  # how long typed details wait for their code


def _key(site, binding):
    return f"fraternity:claim:{site.pk}:{hashlib.sha256(binding.encode()).hexdigest()}"


def _details(first_name, last_name, batch, email, mobile, note):
    return {
        "first_name": fields.name("first_name", first_name),
        "last_name": fields.name("last_name", last_name),
        "batch": fields.batch(batch),
        "email": contacts.clean_email(email),
        "mobile": contacts.clean_mobile(mobile, international=True),
        "note": fields.text("note", note, 500),
    }


def _mail(site, challenge, code):
    """Whether the code email went out."""
    subject, body = messaging.otp_email(site, code, WORDS)
    rows = MemberOtpChallenge.objects.filter(pk=challenge.pk, delivery="sending")
    try:
        send_store_email(site, to=challenge.target, category="fraternity_claim", subject=subject, body=body,
                         code=code)
    except (EmailNotSent, ValueError):
        logger.warning("claim code email not sent, site %s", site.public_id)
        rows.update(delivery="failed")
        return False
    rows.update(delivery="sent")
    return True


def _send(site, details, *, binding):
    """The caller has already counted the call against the address limits."""
    target = details["email"]
    challenge, code = otp.open_challenge(
        site, purpose=PURPOSE, channel="email", target=target, binding_raw=binding, reuse_code=True)
    cache.set(_key(site, binding), details, KEPT_SECONDS)
    # None: the silent per-target cap; answered like a send
    if code is not None and not _mail(site, challenge, code):
        raise messaging.outcome_error("mail_failed")
    return {"step": "code", "channel": "email", "masked": contacts.mask("email", target),
            "resend_after_seconds": otp.RESEND_SECONDS}


def start(site, *, binding, ip, password, **typed):
    details = _details(**typed)
    passwords.validate("password", password, first_name=details["first_name"], last_name=details["last_name"],
                       email=details["email"])
    # A send that would be refused anyway must not use up the address's own count.
    otp.check_send_allowed(site, purpose=PURPOSE, requested=details["email"], binding_raw=binding)
    # Each limit is checked before the other counts, so a refused try uses up neither.
    limits.check_code_send(site, PURPOSE, details["email"], ip)
    otp.throttle_signed_out(site, ip)
    limits.count_code_send(site, PURPOSE, details["email"], ip)  # before hashing: a refused call must cost no hash
    details["password"] = passwords.hashed(password)
    return _send(site, details, binding=binding)


def _waiting(site, binding):
    details = cache.get(_key(site, binding))
    if details is None:
        raise otp.error("expired")
    return details


def resend(site, *, binding, ip):
    details = _waiting(site, binding)
    otp.check_send_allowed(site, purpose=PURPOSE, requested=details["email"], binding_raw=binding)
    limits.check_code_send(site, PURPOSE, details["email"], ip)
    otp.throttle_signed_out(site, ip)
    limits.count_code_send(site, PURPOSE, details["email"], ip)
    return _send(site, details, binding=binding)


def finish(site, *, binding, code, ip):
    """Writes the claim. Never call it inside a transaction: a wrong guess must stay counted."""
    details = _waiting(site, binding)
    otp.throttle_verify(ip)
    challenge = otp.verify_challenge(site, purpose=PURPOSE, binding_raw=binding, code=code)
    if challenge.target != details["email"]:
        raise otp.error("expired")
    values = {key: details[key] for key in ("first_name", "last_name", "batch", "email", "mobile", "note", "password")}
    values.update(proved_channel=PROVED_EMAIL, proved_at=challenge.used_at or timezone.now())
    with transaction.atomic():
        Site.objects.select_for_update().get(pk=site.pk)
        claim = FraternityClaim.objects.filter(site=site, email=values["email"], state=PENDING).first()
        if claim is None:
            claim = FraternityClaim(site=site)
        else:
            # A new id, so an approve or reject from a screen that still shows the old details is a 404.
            claim.public_id = FraternityClaim._meta.get_field("public_id").get_default()
        for key, value in values.items():
            setattr(claim, key, value)
        claim.match = matching.find(claim)
        claim.save()
    cache.delete(_key(site, binding))
    return {"received": True}
