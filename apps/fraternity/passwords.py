"""Password rules, hashing and the one order of locks around a password. Django's own hashers and
validators; a password is never trimmed, and only its hash is ever kept."""
from functools import lru_cache

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, get_hasher, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from apps.common.errors import ApiError
from apps.fraternity.models import FraternityProfile
from apps.members.models import Member, MemberOtpChallenge

MIN_LENGTH, MAX_LENGTH = 8, 128
RESET_PURPOSE = "password_reset"  # outside OTP_PURPOSES, as apps/members/owner_link.py does


def validate(field, password, *, first_name="", last_name="", email=""):
    """400 invalid_request with the reasons under `field`; the answer never holds the password."""
    if len(password) > MAX_LENGTH:
        reasons = [f"Use up to {MAX_LENGTH} characters."]
    elif len(password) < MIN_LENGTH:
        reasons = [f"Use at least {MIN_LENGTH} characters."]
    else:
        person = get_user_model()()  # unsaved: what the similarity rule compares with
        person.username, person.first_name, person.last_name, person.email = "", first_name, last_name, email
        try:
            validate_password(password, person)
            return
        except ValidationError as refused:
            reasons = refused.messages
    raise ApiError("invalid_request", "Some values are missing or invalid.", fields={field: reasons})


def hashed(password):
    return make_password(password)


@lru_cache(maxsize=None)
def _dummy(algorithm):
    return make_password("no member has this password", hasher=algorithm)


def check(password, encoded):
    """(right, outdated). Always spends one hash check: without a stored hash, one against a dummy.
    Over-long input is cut to one past the limit, so it can never match."""
    outdated = []
    right = check_password(password[:MAX_LENGTH + 1], encoded or _dummy(get_hasher().algorithm),
                           setter=lambda raw: outdated.append(True))
    return bool(encoded) and right, bool(outdated)


def lock_person(site, member_pk):
    """(profile, member), both locked, or (None, None). The profile first and then the Member, the
    order an admin's suspend takes (people.locked_profile), so the two never deadlock. FOR NO KEY
    UPDATE: another transaction may still take the key share a foreign key to either row needs (an
    approval naming this admin, a new code for this member). Call inside a transaction."""
    profile = FraternityProfile.objects.select_for_update(no_key=True).filter(site=site, member_id=member_pk).first()
    member = Member.objects.select_for_update(no_key=True).filter(pk=member_pk, site=site).first()
    if profile is None or member is None:
        return None, None
    profile.member = member
    return profile, member


def drop_reset_codes(site, member, now):
    """Every unused reset code of this member stops working."""
    MemberOtpChallenge.objects.filter(
        site=site, purpose=RESET_PURPOSE, member=member, used_at__isnull=True, superseded_at__isnull=True,
    ).update(superseded_at=now)
