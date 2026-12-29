"""What a signed-in member changes about themselves. The session has already proved who they are;
nothing here takes a person from the request."""
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import audit, fields, web
from apps.fraternity.models import PENDING, FraternityBatchChange, FraternityProfile
from apps.members.models import Member

BATCH_PENDING = "You already asked for a batch change. Wait for the answer or cancel it."


def clean_person(data):
    """The name and profile fields present in `data`, cleaned."""
    cleaned = {}
    for key, value in data.items():
        if key in fields.NAME_LIMITS:
            cleaned[key] = fields.name(key, value)
        elif key in fields.TEXT_LIMITS:
            cleaned[key] = fields.text(key, value)
        elif key == "link":
            cleaned[key] = fields.link(value)
        elif key == "batch":
            cleaned[key] = fields.batch(value)
    return cleaned


def save_person(profile, cleaned):
    """Save the profile fields; the Member's name follows. Call inside a transaction."""
    if not cleaned:
        return
    for key, value in cleaned.items():
        setattr(profile, key, value)
    profile.save(update_fields=[*cleaned, "updated_at"])
    if "first_name" in cleaned or "last_name" in cleaned:
        Member.objects.filter(pk=profile.member_id, site_id=profile.site_id).update(
            full_name=profile.full_name, updated_at=timezone.now())
        profile.member.full_name = profile.full_name


@transaction.atomic
def update(gate, data):
    save_person(gate.profile, clean_person(data))


@transaction.atomic
def preferences(gate, data):
    profile = FraternityProfile.objects.select_for_update().get(pk=gate.profile.pk)
    changed = []
    for key in ("share_contact", "sms_opt_in"):
        value = data.get(key)
        if value is None or value == getattr(profile, key):
            continue
        setattr(profile, key, value)
        changed.append(key)
        if key == "sms_opt_in":
            profile.sms_opt_in_at = timezone.now()
            changed.append("sms_opt_in_at")
    if changed:
        profile.save(update_fields=[*changed, "updated_at"])
    # The answer is read from the locked row: another request may have saved between the gate and here.
    for key in ("share_contact", "sms_opt_in", "sms_opt_in_at"):
        setattr(gate.profile, key, getattr(profile, key))


@transaction.atomic
def ask_batch(gate, batch):
    batch = fields.batch(batch)
    profile = FraternityProfile.objects.select_for_update().get(pk=gate.profile.pk)
    if FraternityBatchChange.objects.filter(profile=profile, state=PENDING).exists():
        raise ApiError("batch_pending", BATCH_PENDING, status=409, fields={"batch": [BATCH_PENDING]})
    if batch == profile.batch:
        raise web.invalid("batch", "This is already your batch.")
    row = FraternityBatchChange.objects.create(
        site=gate.site, profile=profile, from_batch=profile.batch, to_batch=batch)
    audit.note(gate.site, profile, "batch_change_requested", row.public_id)


@transaction.atomic
def cancel_batch(gate):
    """A request the member takes back is removed; the audit keeps that it was made and withdrawn."""
    row = FraternityBatchChange.objects.select_for_update().filter(profile=gate.profile, state=PENDING).first()
    if row is not None:
        audit.note(gate.site, gate.profile, "batch_change_cancelled", row.public_id)
        row.delete()
