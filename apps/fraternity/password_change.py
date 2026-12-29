"""Changing the password while signed in. The current one is asked for; other devices are signed
out and this one stays."""
from django.db import transaction
from django.utils import timezone

from apps.common import throttle
from apps.common.errors import ApiError
from apps.fraternity import audit, gates, passwords
from apps.fraternity.models import FraternityPassword
from apps.members import sessions
from apps.members.models import SIGN_OUT

LIMIT = ("fraternity-password-change", 10, 15 * 60)  # tries per member, counted first
WRONG_CURRENT = "That is not your current password."
SAME = "Choose a password different from the current one."


def _wrong():
    return ApiError("wrong_password", WRONG_CURRENT, fields={"current_password": [WRONG_CURRENT]})


def change(gate, *, current, new):
    """How many other sessions ended."""
    throttle.hit(LIMIT[0], gate.member.pk, limit=LIMIT[1], window=LIMIT[2])
    row = FraternityPassword.objects.filter(site=gate.site, profile=gate.profile).first()
    encoded = row.password if row else ""
    if not passwords.check(current, encoded)[0]:
        raise _wrong()
    passwords.validate("new_password", new, first_name=gate.profile.first_name,
                       last_name=gate.profile.last_name, email=gate.member.email)
    if new == current:
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields={"new_password": [SAME]})
    replacement = passwords.hashed(new)
    with transaction.atomic():
        profile, member = passwords.lock_person(gate.site, gate.member.pk)
        if member is None:
            raise gates.signed_out()
        # Reset codes die with the old password. Before recheck, which raises the Member lock to FOR
        # UPDATE: a resend holding a code's row would then deadlock waiting for its key share.
        passwords.drop_reset_codes(gate.site, member, timezone.now())
        if not sessions.recheck(gate.session.pk, member.pk):
            raise gates.signed_out()
        row = FraternityPassword.objects.filter(site=gate.site, profile=profile).first()
        if row is None or row.password != encoded:
            raise _wrong()  # reset or changed elsewhere meanwhile
        row.password, row.set_at = replacement, timezone.now()
        row.save(update_fields=["password", "set_at", "updated_at"])
        ended = sessions.revoke_other_sessions(member, gate.session.pk, SIGN_OUT)
        audit.note(gate.site, profile, "password_changed", profile.public_id)
    return ended
