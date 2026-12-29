"""The shapes of a person, as they are answered. `me_out` is the person's own (and the admin's) view;
`card_out` is what fellow members see, with no contact unless the person shares it."""
from apps.fraternity.models import PENDING
from apps.members.models import VERIFIED


def completion(profile):
    """A whole percentage of eight items (API-CONTRACT.md)."""
    member = profile.member
    done = [
        bool(profile.first_name), bool(profile.last_name), member.email_state == VERIFIED,
        member.mobile_state == VERIFIED, bool(member.avatar_key), bool(profile.city),
        bool(profile.profession or profile.business), bool(profile.link),
    ]
    return round(100 * sum(done) / len(done))


def pending_batch(profile):
    return profile.batch_changes.filter(state=PENDING).values_list("to_batch", flat=True).first()


def me_out(profile):
    member = profile.member
    return {
        "id": profile.public_id,
        "first_name": profile.first_name,
        "last_name": profile.last_name,
        "full_name": profile.full_name,
        "batch": profile.batch,
        "role": profile.role,
        "status": profile.status,
        "city": profile.city,
        "profession": profile.profession,
        "business": profile.business,
        "link": profile.link,
        "email": member.email,
        "email_verified": member.email_state == VERIFIED,
        "mobile": member.mobile,
        "mobile_verified": member.mobile_state == VERIFIED,
        "has_photo": bool(member.avatar_key),
        "share_contact": profile.share_contact,
        "sms_opt_in": profile.sms_opt_in,
        "completion": completion(profile),
        "pending_batch": pending_batch(profile),
    }


def card_out(profile):
    """`email` and `mobile` are absent, not blank, unless the person shares them. Only a confirmed
    contact is shown: an unconfirmed one may belong to someone else."""
    member = profile.member
    card = {
        "id": profile.public_id,
        "full_name": profile.full_name,
        "batch": profile.batch,
        "city": profile.city,
        "profession": profile.profession,
        "business": profile.business,
        "link": profile.link,
        "has_photo": bool(member.avatar_key),
    }
    if profile.share_contact:
        if member.email_state == VERIFIED:
            card["email"] = member.email
        if member.mobile_state == VERIFIED:
            card["mobile"] = member.mobile
    return card
