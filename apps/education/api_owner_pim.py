"""The Product Information editor for the Santé catalog owner, inside the dashboard
(PIC-EDITOR-INSIDE-DASH). One route, under /v1/sites/{site_id}/pim/:

    GET/POST/PATCH  /v1/sites/{site_id}/pim/{rest}

`rest` is exactly the path the HQ editor uses under /staff/v1/pim/ (apps/education/staff_pim.py:
{kind}/, {kind}/{id}/, {kind}/{id}/status/, families/{id}/new-variant/, variants/{id}/duplicate/,
variants/{id}/preview/, marketing-resources/{id}/file/ (multipart), media/, media/{id}/,
media/{id}/file/, bulk-assign/, me/), and it is answered by the SAME staff_pim routing, so the
workflow (draft -> pending_review -> approved -> published, archive, restore) and every validation
are one code path.

Gates, in order: MEMBERS_ENABLED (404 when off), the owner session with an allowed Origin on
writes and the caller's own Santé site (404 for any other), then apps.sante.services.is_catalog_writer
(404 for every Santé site that is not the designated catalog owner). Owner actions leave every
`*_by` staff column null and write one AccountAuditEvent "pic.<action>" with {site_id, kind,
row_id, status}: no names and no content. Every answer is Cache-Control: no-store.
"""
import json

from ninja import Router

from apps.accounts.models import AccountAuditEvent
from apps.common.errors import ApiError
from apps.members.api_owner import member_site
from apps.sante.services import is_catalog_writer

from . import editorial, staff_pim

router = Router(tags=["product-information"], auth=member_site)


def _action(parts):
    """The audit action of a successful write, from its route."""
    if parts[0] == "bulk-assign":
        return "bulk-assign"
    if parts[0] == "media":
        return "media-video" if parts[1:3] == ["video", "upload"] else "media"
    if len(parts) == 1:
        return "create"
    if len(parts) == 2:
        return "save"
    return {"file": "upload"}.get(parts[2], parts[2])[:30]


def _audit(request, parts, answer):
    if not parts:
        return
    action = _action(parts)
    kind, row_id, status = parts[0], None, None
    if action == "bulk-assign":
        try:
            kind = str(json.loads(request.body or b"{}").get("target") or "")[:40]
        except (ValueError, AttributeError):
            kind = ""
    elif action in ("media", "media-video"):
        kind = "media"
    elif len(parts) > 1 and parts[1].isdigit():
        row_id = int(parts[1])
    if action in ("new-variant", "duplicate"):
        kind = "variants"
    if isinstance(answer, dict):
        if action in ("create", "new-variant", "duplicate", "media") and isinstance(answer.get("id"), int):
            row_id = answer["id"]
        if action == "media-video" and isinstance(answer.get("media"), dict):
            row_id = answer["media"].get("id")
        status = answer.get("status") if isinstance(answer.get("status"), str) else None
    AccountAuditEvent.objects.create(
        account=request.account, event=f"pic.{action}",
        detail={"site_id": request.member_site.public_id, "kind": kind, "row_id": row_id, "status": status})


@router.api_operation(["GET", "POST", "PATCH"], "/sites/{site_id}/pim/{path:rest}")
def pim(request, site_id: str, rest: str):
    site = request.member_site
    if not is_catalog_writer(site):
        raise ApiError("not_found", "Not found.", status=404)
    actor = editorial.OwnerActor(request.account, site)
    return staff_pim.serve(request, actor, rest, audit=_audit)
