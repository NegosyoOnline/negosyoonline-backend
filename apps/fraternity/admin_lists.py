"""The admin's read-only lists and the member export."""
from django.db import transaction

from apps.fraternity import audit, directory, fields, profiles, web
from apps.fraternity.locks import lock_admin
from apps.fraternity.models import (
    PENDING, REVIEW_STATES, ROLES, PROFILE_STATUSES, FraternityAnnouncement, FraternityAudit,
    FraternityBatchChange, FraternityClaim, FraternityEvent, FraternityHeritageItem, FraternityProfile,
    FraternityRosterEntry, FraternitySmsCampaign,
)
from apps.members.models import VERIFIED

OPERATOR = "NegosyoOnline"


def _choice(field, value, choices):
    if value not in dict(choices):
        raise web.invalid(field, "Choose one of the listed values.")
    return value


def _profiles(site):
    return FraternityProfile.objects.filter(site=site).select_related("member")


def members(gate, *, q="", batch=None, status=None, role=None, page=1):
    rows = directory.search_name(_profiles(gate.site), q)
    if batch is not None:
        rows = rows.filter(batch=fields.batch(batch))
    if status:
        rows = rows.filter(status=_choice("status", status, PROFILE_STATUSES))
    if role:
        rows = rows.filter(role=_choice("role", role, ROLES))
    return web.page(rows, page, profiles.me_out)


EXPORT_HEADER = (
    "first_name", "last_name", "batch", "role", "status", "city", "profession", "business", "link",
    "email", "email_confirmed", "mobile", "mobile_confirmed", "share_contact", "sms_opt_in", "approved_at",
)


def _yes(value):
    return "yes" if value else "no"


@transaction.atomic
def export_members(gate):
    lock_admin(gate)
    rows = [
        (p.first_name, p.last_name, p.batch, p.role, p.status, p.city, p.profession, p.business, p.link,
         p.member.email, _yes(p.member.email_state == VERIFIED), p.member.mobile,
         _yes(p.member.mobile_state == VERIFIED), _yes(p.share_contact), _yes(p.sms_opt_in), p.approved_at)
        for p in _profiles(gate.site)
    ]
    audit.note(gate.site, gate.profile, "members_exported", count=len(rows))
    return web.csv_response("members.csv", EXPORT_HEADER, rows)


def claims(gate, *, state=None, page=1, out):
    state = _choice("state", state or PENDING, REVIEW_STATES)
    return web.page(FraternityClaim.objects.filter(site=gate.site, state=state).select_related("match"), page, out)


def batches(gate, *, page=1):
    rows = FraternityBatchChange.objects.filter(site=gate.site, state=PENDING).select_related("profile")
    return web.page(rows, page, lambda row: {
        "id": row.public_id,
        "member": {"id": row.profile.public_id, "name": row.profile.full_name, "batch": row.profile.batch},
        "from": row.from_batch,
        "to": row.to_batch,
        "created_at": row.created_at.isoformat(),
    })


def _person(row):
    return f"{row.first_name} {row.last_name}".strip()


# Public id prefix -> (model, what to show for a row). A target whose row is gone shows its id.
TARGETS = {
    "frp": (FraternityProfile, _person),
    "frr": (FraternityRosterEntry, _person),
    "frc": (FraternityClaim, _person),
    "frb": (FraternityBatchChange, lambda row: _person(row.profile)),
    "fra": (FraternityAnnouncement, lambda row: row.title),
    "fre": (FraternityEvent, lambda row: row.title),
    "frh": (FraternityHeritageItem, lambda row: row.title),
    "frs": (FraternitySmsCampaign, lambda row: row.text[:60]),
}


def _target_names(site, targets):
    names = {}
    for prefix, (model, show) in TARGETS.items():
        ids = [target for target in targets if target.startswith(f"{prefix}_")]
        if ids:
            names.update({row.public_id: show(row) for row in model.objects.filter(site=site, public_id__in=ids)})
    return names


def history(gate, *, page=1):
    rows = FraternityAudit.objects.filter(site=gate.site).select_related("actor")
    answer = web.page(rows, page, lambda row: row)
    names = _target_names(gate.site, [row.target for row in answer["items"]])
    answer["items"] = [
        {
            "at": row.created_at.isoformat(),
            "actor": row.actor.full_name if row.actor_id else OPERATOR,
            "action": row.action,
            "target": names.get(row.target, row.target),
        }
        for row in answer["items"]
    ]
    return answer
