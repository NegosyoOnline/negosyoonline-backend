"""Asking to be let in. The details wait in the server cache, tied to the browser binding, until a
code proves the email; only then is there a claim an admin can see. The password is hashed before
anything is kept, so the cache and the claim hold only the hash. No step looks up a member, so no
answer can tell whether a contact is known. Nothing is approved here."""
import hashlib

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.fraternity import fields, matching, passwords, web
from apps.fraternity.models import PENDING, PROVED_EMAIL, FraternityClaim
from apps.members import contacts, messaging, otp
from apps.sites.models import Site

PURPOSE = "onboarding"  # the platform's "confirm your email/mobile" code; its wording is neutral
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


def _send(site, details, *, binding):
    """The caller has already counted the call against the address limit."""
    target = details["email"]
    challenge, code = otp.open_challenge(
        site, purpose=PURPOSE, channel="email", target=target, binding_raw=binding, reuse_code=True)
    cache.set(_key(site, binding), details, KEPT_SECONDS)
    if code is not None:  # None: the silent per-target cap; answered like a send
        error = messaging.outcome_error(messaging.deliver_code(challenge, code), field="code")
        if error is not None:
            raise error
    return {"step": "code", "channel": "email", "masked": contacts.mask("email", target),
            "resend_after_seconds": otp.RESEND_SECONDS}


def start(site, *, binding, ip, password, **typed):
    details = _details(**typed)
    passwords.validate("password", password, first_name=details["first_name"], last_name=details["last_name"],
                       email=details["email"])
    otp.throttle_signed_out(site, ip)  # before hashing: a refused call must cost no hash
    details["password"] = passwords.hashed(password)
    return _send(site, details, binding=binding)


def _waiting(site, binding):
    details = cache.get(_key(site, binding))
    if details is None:
        raise otp.error("expired")
    return details


def resend(site, *, binding, ip):
    details = _waiting(site, binding)
    otp.throttle_signed_out(site, ip)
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
