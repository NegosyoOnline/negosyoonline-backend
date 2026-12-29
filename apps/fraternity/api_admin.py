"""The admin's routes about people, under admin/."""
from typing import Any

from ninja import File, Form
from ninja.files import UploadedFile
from pydantic import StrictBool

from apps.fraternity import admin_lists, claims, fields, forms, gates, people, roster, web
from apps.fraternity.models import (
    ACTIVE, PENDING, SUSPENDED, FraternityBatchChange, FraternityClaim, FraternityProfile, FraternityRosterEntry,
)

router = web.router()
NOT_DATA = {"host", "visitor_ip", "token", "id"}


class MembersIn(web.Paged):
    q: str = ""
    batch: Any = None
    status: str | None = None
    role: str | None = None


class CorrectIn(web.ById):
    first_name: str | None = None
    last_name: str | None = None
    batch: Any = None
    city: str | None = None
    profession: str | None = None
    business: str | None = None


class RoleIn(web.ById):
    role: str = ""


class ReasonIn(web.ById):
    reason: str = ""


class RosterIn(web.Paged):
    q: str = ""
    batch: Any = None
    linked: StrictBool | None = None


class RosterSaveIn(web.ById):
    first_name: str | None = None
    last_name: str | None = None
    batch: Any = None
    email: str | None = None
    mobile: str | None = None


class ImportIn(web.Private):
    digest: str = ""
    expected_new: int = -1
    confirm: bool = False


class ClaimsIn(web.Paged):
    state: str | None = None


class ApproveIn(web.ById):
    roster_id: str | None = None


class DecideIn(web.ById):
    approve: StrictBool


def _gate(body):
    return gates.admin_gate(body.host, body.token)


def _given(body):
    return body.dict(exclude_unset=True, exclude=NOT_DATA)


@router.post("/summary/")
def summary(request, body: web.Private):
    site = _gate(body).site
    profiles = FraternityProfile.objects.filter(site=site)
    return {
        "pending_claims": FraternityClaim.objects.filter(site=site, state=PENDING).count(),
        "pending_batches": FraternityBatchChange.objects.filter(site=site, state=PENDING).count(),
        "active": profiles.filter(status=ACTIVE).count(),
        "suspended": profiles.filter(status=SUSPENDED).count(),
        "roster": FraternityRosterEntry.objects.filter(site=site).count(),
    }


@router.post("/members/")
def members(request, body: MembersIn):
    return admin_lists.members(_gate(body), q=body.q, batch=body.batch, status=body.status, role=body.role,
                               page=body.page)


@router.post("/members/update/")
def correct(request, body: CorrectIn):
    return {"member": people.correct(_gate(body), body.id, _given(body))}


@router.post("/members/role/")
def role(request, body: RoleIn):
    return {"member": people.set_role(_gate(body), body.id, body.role)}


@router.post("/members/suspend/")
def suspend(request, body: ReasonIn):
    gate = _gate(body)
    return {"member": people.suspend(gate, body.id, fields.reason(body.reason))}


@router.post("/members/restore/")
def restore(request, body: ReasonIn):
    gate = _gate(body)
    return {"member": people.restore(gate, body.id, fields.reason(body.reason))}


@router.post("/members/export/")
def export(request, body: web.Private):
    return admin_lists.export_members(_gate(body))


@router.post("/roster/")
def roster_list(request, body: RosterIn):
    return roster.entries(_gate(body), q=body.q, batch=body.batch, linked=body.linked, page=body.page)


@router.post("/roster/save/")
def roster_save(request, body: RosterSaveIn):
    return {"entry": roster.save(_gate(body), body.id, _given(body))}


@router.post("/roster/remove/")
def roster_remove(request, body: web.ById):
    roster.remove(_gate(body), body.id)
    return {"ok": True}


@router.post("/roster/import/preview/")
def import_preview(request, body: Form[web.Private], file: File[UploadedFile] = None):
    gate = _gate(body)
    forms.only(request)
    return roster.preview(gate, file)


@router.post("/roster/import/confirm/")
def import_confirm(request, body: Form[ImportIn], file: File[UploadedFile] = None):
    gate = _gate(body)
    forms.only(request, "digest", "expected_new", "confirm")
    return roster.confirm(gate, file, digest=body.digest, expected_new=body.expected_new, confirmed=body.confirm)


@router.post("/claims/")
def claim_list(request, body: ClaimsIn):
    return admin_lists.claims(_gate(body), state=body.state, page=body.page, out=claims.claim_out)


@router.post("/claims/approve/")
def approve(request, body: ApproveIn):
    return {"member": claims.approve(_gate(body), body.id, body.roster_id)}


@router.post("/claims/reject/")
def reject(request, body: ReasonIn):
    gate = _gate(body)
    return {"claim": claims.reject(gate, body.id, fields.reason(body.reason))}


@router.post("/batches/")
def batch_list(request, body: web.Paged):
    return admin_lists.batches(_gate(body), page=body.page)


@router.post("/batches/decide/")
def decide(request, body: DecideIn):
    people.decide_batch(_gate(body), body.id, body.approve)
    return {"ok": True}


@router.post("/audit/")
def audit_list(request, body: web.Paged):
    return admin_lists.history(_gate(body), page=body.page)
