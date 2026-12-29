"""Asking to be let in. The details wait in the server cache, tied to the browser binding, until a
code proves the email or the mobile; only then is there a claim an admin can see. No step looks up a
member, so no answer can tell whether a contact is known. Nothing is approved here."""
import hashlib

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.common.phones import is_ph_mobile
from apps.fraternity import fields, matching, web
from apps.fraternity.models import PENDING, PROVED_EMAIL, PROVED_MOBILE, FraternityClaim
from apps.members import contacts, hooks, messaging, otp
from apps.sites.models import Site

PURPOSE = "onboarding"  # the platform's "confirm your email/mobile" code; its wording is neutral
KEPT_SECONDS = 60 * 60  # how long typed details wait for their code
OVERSEAS = "We can only text a Philippine number. Confirm your email address instead."


def _key(site, binding):
    return f"fraternity:claim:{site.pk}:{hashlib.sha256(binding.encode()).hexdigest()}"


def _details(first_name, last_name, batch, email, mobile, note, prove):
    if prove not in (PROVED_EMAIL, PROVED_MOBILE):
        raise web.invalid("prove", "Choose email or mobile.")
    details = {
        "first_name": fields.name("first_name", first_name),
        "last_name": fields.name("last_name", last_name),
        "batch": fields.batch(batch),
        "email": contacts.clean_email(email),
        "mobile": contacts.clean_mobile(mobile, international=True),
        "note": fields.text("note", note, 500),
        "prove": prove,
    }
    if prove == PROVED_MOBILE and not is_ph_mobile(details["mobile"]):
        raise web.invalid("prove", OVERSEAS)
    return details


def _target(details):
    return ("email", details["email"]) if details["prove"] == PROVED_EMAIL else ("sms", details["mobile"])


def _send(site, details, *, binding, ip):
    channel, target = _target(details)
    if channel == "sms":
        messaging.require_transport()
        transport = hooks.sms_transport()
        if transport.get("precheck"):
            transport["precheck"](site, target)
        if transport.get("would_refuse") and transport["would_refuse"](site):
            raise messaging.outcome_error("sms_unavailable")
    otp.throttle_signed_out(site, ip)
    challenge, code = otp.open_challenge(
        site, purpose=PURPOSE, channel=channel, target=target, binding_raw=binding, reuse_code=True)
    cache.set(_key(site, binding), details, KEPT_SECONDS)
    if code is not None:  # None: the silent per-target cap; answered like a send
        error = messaging.outcome_error(messaging.deliver_code(challenge, code), field="code")
        if error is not None:
            raise error
    return {"step": "code", "channel": channel, "masked": contacts.mask("mobile" if channel == "sms" else "email", target),
            "resend_after_seconds": otp.RESEND_SECONDS}


def start(site, *, binding, ip, **typed):
    return _send(site, _details(**typed), binding=binding, ip=ip)


def _waiting(site, binding):
    details = cache.get(_key(site, binding))
    if details is None:
        raise otp.error("expired")
    return details


def resend(site, *, binding, ip):
    return _send(site, _waiting(site, binding), binding=binding, ip=ip)


def finish(site, *, binding, code, ip):
    """Writes the claim. Never call it inside a transaction: a wrong guess must stay counted."""
    details = _waiting(site, binding)
    otp.throttle_verify(ip)
    challenge = otp.verify_challenge(site, purpose=PURPOSE, binding_raw=binding, code=code)
    if challenge.target != _target(details)[1]:
        raise otp.error("expired")
    values = {key: details[key] for key in ("first_name", "last_name", "batch", "email", "mobile", "note")}
    values.update(proved_channel=details["prove"], proved_at=challenge.used_at or timezone.now())
    with transaction.atomic():
        Site.objects.select_for_update().get(pk=site.pk)
        claim = FraternityClaim.objects.filter(site=site, email=values["email"], state=PENDING).first()
        if claim is None:
            claim = FraternityClaim(site=site)
        elif not (values["proved_channel"] == PROVED_EMAIL
                  or (claim.proved_channel == PROVED_MOBILE and claim.mobile == values["mobile"])):
            # Someone who has not proved this email never replaces what is waiting under it.
            claim = None
        else:
            # A new id, so an approve or reject from a screen that still shows the old details is a 404.
            claim.public_id = FraternityClaim._meta.get_field("public_id").get_default()
        if claim is not None:
            for key, value in values.items():
                setattr(claim, key, value)
            claim.match = matching.find(claim)
            claim.save()
    cache.delete(_key(site, binding))
    return {"received": True}
