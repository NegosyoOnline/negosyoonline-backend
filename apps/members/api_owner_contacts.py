"""The store owner's Store Contacts in the Santé Dashboard (ClickUp z8uq9mpu7e, S2), mounted under
/storefront/v1/member/owner/ next to the S0 and S1 owner routers.

Each route is a dash route of apps/inbox/contacts_owner.py with the `sites/{site_id}/` part left out, called
with POST because the member session token travels in the body: the dash query parameters and JSON fields are
body fields next to {host, token, visitor_ip}. The dash's GET list and POST create share one path, and its
PATCH and DELETE carry no body-token, so here the verbs are distinct sub-paths. The answers are the dash's
own (the same functions in contacts_owner.py build them), so a JSON shape or status code (201, 204) never
differs from the dash route.

    contacts/status/                                         -> {contacts, count, max, referrals}
    contacts/groups/            | groups/add/ {name} 201 | groups/{id}/update/ {name} | groups/{id}/delete/ 204
    contacts/upload/check/ {text, group?}  | upload/save/ {text, group?, expected_new} 201
    contacts/ {group?, q?, cursor?, limit?, referrals?, kind?, rank?} -> {results, next, count, courses: [{id, title}]; each row also
        progress: null (not a member of this store) | {course id: {state: not_started|in_progress|completed, percent}}; contact_courses.py} | contacts/add/ {first_name, last_name?, mobile, groups?} 201
    contacts/{id}/ | contacts/{id}/update/ {...} | contacts/{id}/delete/ 204 | contacts/{id}/main-group/
        (CONTACT-PANEL-EDIT, z8uq9mtbwh: update and add take ONE form: first_name, last_name, mobile, groups plus main_group
         (prospect | affiliate | member | distributor; a rank code is a 400), username, sponsor_username, diamond_username; all or
         nothing, every field error in one 400 `fields{}`; the answer is the row with the full `mobile` and the fresh `main_group`
         block, whose `kind` reads a stored rank as "distributor"; apps/inbox/contact_editor.py)
    members/distributors/ {state?, q?, page?} | distributors/add/ {...} 201 | distributors/import/ {text}
        | members/{member_id}/username/ {username} -> {member_id, username} (api_owner.py)
        | upline/candidates/ {field, q, member_id|invite_id} -> {results: [{username, name, rank_label}]}  (apps/members/upline.py,
          z8uq9mtbrq: the store's people by name or username, at most 20, never the person; field "diamond" only rank diamond_ed)
        | upline/ {member_id|invite_id, field, username} -> {sponsor_username, sponsor_name, diamond_username, diamond_name}
          (field "sponsor" | "diamond", username "" clears, 400 invalid_request field `username` for a self pick, a
          loop, a non-Diamond, an unknown or another store's username or "Nothing was changed."; 404 for a person not in the store;
          the detail read's main_group carries the same four keys as `upline`)
        | distributors/{invite_id}/edit/ {first_name, last_name, mobile, username, rank, sponsor_username, diamond_username}
          (omitted keys keep their value; the updated row; 404 / 400 invalid_request as the dash PATCH route; a username
          change cascades; a claimed row refuses a different mobile; LEGACY-DIST-EDIT, LEGACY-DIST-TABLE-REWORK)
        | distributors/{invite_id}/rank/ {rank}  (the updated row; "" clears; 404 / 400 invalid_request as the dash route)
        (every row these routes answer also carries the full `mobile`: the claimed Member's number, else the invite's;
        the dash/HQ rows stay mobile_masked only; never in a log or the audit)
        (the Legacy Subscribers tab, apps/members/api_distributors.py; gate = MEMBERS_ENABLED like the dash, and only the one
        store of apps/members/legacy_access.py: any other store answers 404)

The gate is the S0 owner check (404 for anything else, see api_owner_store.py); then the dash's own switches
(STORE_CONTACTS_ENABLED, INQUIRIES_ENABLED and the tables answer 404 while off) and its Billing-only rule
(403 `billing_only`). Only the store's own contacts (owner_kind=site) are reachable, never the owner's own
distributor contacts. Writes run as the site's Account and the store audit entries carry `via` "(Santé
Dashboard)" (no name, no number). The list rows here also carry the contact's full `mobile` next to `mobile_masked` (Coach Ed, 2026-12-04,
MY-TEAM-CONTACTS-COLUMNS: the My Team table shows the full number, as the prospects list does). The list also takes
`kind` (member | distributor = every rank above Member | affiliate = a legacy affiliate; the three are exclusive, MY-TEAM-AFFILIATE-FILTER) and `rank` (one Santé rank code), ANDed with group, referrals and
the search (CONTACTS-FILTER-BAR-2; the status is read from the Legacy invite or the member, no new data); the dash list
stays masked. No new audit entry, as for the prospects list: the existing contact_find entry on a number search
and contact_open on a single contact remain. Unknown body keys answer 400 invalid_request. Every answer is
Cache-Control: no-store (the surface wrapper sets it).
"""
from ninja import Router

from apps.common.errors import ApiError
from apps.inbox import contacts, contacts_owner as dash
from apps.inbox.switch import store_contacts_on
from apps.inquiries.switch import inquiries_on, tables_exist

from . import api_distributors as legacy, contact_courses, legacy_access, owner_link, upline
from .models import Member
from .api_owner_orders import Gate, _members_on, need
from .api_owner_store import OwnerIn

router = Router()

_OWNER_KEYS = {"host", "token", "visitor_ip"}


def _on():
    return store_contacts_on() and inquiries_on() and tables_exist()


class Call:
    """The owner's call, past the gate: the dash's ContactScope for this store, labelled for the audit."""

    def __init__(self, body):
        self.gate = Gate(body, _on)
        self.owner = self.gate.member
        self.scope = contacts.site_scope(self.gate.account, self.gate.site, via=owner_link.AUDIT_LABEL)
        if self.scope is None:  # switched off between the check and here
            raise ApiError("not_found", "Not found.", status=404)


def _referred_mobiles(call):
    """The numbers of the members this owner referred on this store (Member.referred_by = the owner's member).
    A contact is the same person when its number is the member's (the AUTO-GROUPS link)."""
    return Member.objects.filter(site=call.gate.site, referred_by=call.owner).values("mobile")


class GroupBody(OwnerIn):
    name: str | None = None


class UploadBody(OwnerIn):
    text: str | None = None
    group: str | None = None


class UploadSaveBody(UploadBody):
    expected_new: int | None = None


class ListBody(OwnerIn):
    group: str | None = None
    q: str | None = None
    cursor: str | None = None
    limit: int | None = None
    kind: str | None = None  # "member", "distributor" (Distributor and every higher rank) or "affiliate"; exclusive; ANDed with the rest
    rank: str | None = None  # one Santé rank code (member, distributor, director, senior_director, executive_director, gold_ed, platinum_ed, diamond_ed)
    referrals: bool | None = None  # true: only the contacts who are members the owner referred ("My referrals")


class AddBody(OwnerIn):
    first_name: str | None = None
    last_name: str | None = None
    mobile: str | None = None
    groups: list[str] | None = None
    # the one contact editor (CONTACT-PANEL-EDIT, z8uq9mtbwh): Save as contact takes the same extras as an update
    main_group: str | None = None  # prospect | affiliate | member | distributor
    username: str | None = None
    sponsor_username: str | None = None
    diamond_username: str | None = None


class PatchBody(OwnerIn, dash.ContactPatch):
    pass


# Static paths come before the {id} paths, so "groups", "status", "upload" and "add" are never read as an id.


@router.post("/contacts/status/")
def contacts_status(request, body: OwnerIn):
    c = Call(body)
    return {**dash.status_out(c.scope), "referrals": c.scope.contacts.filter(mobile__in=_referred_mobiles(c)).count()}


@router.post("/contacts/groups/")
def groups_list(request, body: OwnerIn):
    return contacts.list_groups(Call(body).scope)


@router.post("/contacts/groups/add/", response={201: dict})
def groups_add(request, body: GroupBody):
    c = Call(body)
    need(name=body.name)
    return 201, contacts.add_group(c.scope, {"name": body.name})


@router.post("/contacts/groups/{group_id}/update/")
def groups_rename(request, group_id: str, body: GroupBody):
    c = Call(body)
    need(name=body.name)
    return contacts.rename_group(c.scope, group_id, {"name": body.name})


@router.post("/contacts/groups/{group_id}/delete/", response={204: None})
def groups_remove(request, group_id: str, body: OwnerIn):
    contacts.remove_group(Call(body).scope, group_id)
    return 204, None


@router.post("/contacts/upload/check/")
def upload_check(request, body: UploadBody):
    c = Call(body)
    need(text=body.text)
    return dash.upload_check_out(c.scope, body.text, body.group)


@router.post("/contacts/upload/save/", response={201: dict})
def upload_save(request, body: UploadSaveBody):
    c = Call(body)
    need(text=body.text, expected_new=body.expected_new)
    return 201, contacts.save_upload(c.scope, body.text, body.group, body.expected_new)


@router.post("/contacts/")
def contacts_list(request, body: ListBody):
    c = Call(body)
    out = dash.team_list_out(c.scope, body.group, body.q, body.cursor, body.limit, body.kind, body.rank,
                             _referred_mobiles(c) if body.referrals else None)
    # H69-FIX-1 (z8uq9murb5): the site's published Academy courses and each member contact's progress in them
    out["courses"] = contact_courses.attach(c.gate.site, out["results"])
    return out


@router.post("/contacts/add/", response={201: dict})
def contacts_add(request, body: AddBody):
    c = Call(body)
    need(first_name=body.first_name, mobile=body.mobile)
    data = body.model_dump(exclude=_OWNER_KEYS)
    return 201, dash.add_out(c.scope, data)


class UplineCandidatesBody(OwnerIn):
    field: str = ""
    q: str = ""
    member_id: str | None = None
    invite_id: str | None = None


class UplineBody(OwnerIn):
    field: str = ""
    username: str = ""
    member_id: str | None = None
    invite_id: str | None = None


@router.post("/contacts/upline/candidates/")
def upline_candidates(request, body: UplineCandidatesBody):
    g = Gate(body, _members_on)
    return upline.candidates(g.site, body.field, body.q, member_id=body.member_id, invite_id=body.invite_id)


@router.post("/contacts/upline/")
def upline_set(request, body: UplineBody):
    g = Gate(body, _members_on)
    return upline.set_upline(g.site, body.field, body.username, member_id=body.member_id, invite_id=body.invite_id,
                             via=owner_link.AUDIT_LABEL)


@router.post("/contacts/{contact_id}/")
def contact_open(request, contact_id: str, body: OwnerIn):
    return dash.open_out(Call(body).scope, contact_id)


@router.post("/contacts/{contact_id}/update/")
def contact_edit(request, contact_id: str, body: PatchBody):
    c = Call(body)
    return dash.edit_out(c.scope, contact_id, body.model_dump(exclude_unset=True, exclude=_OWNER_KEYS))


@router.post("/contacts/{contact_id}/delete/", response={204: None})
def contact_remove(request, contact_id: str, body: OwnerIn):
    dash.remove_out(Call(body).scope, contact_id)
    return 204, None


@router.post("/contacts/{contact_id}/main-group/")
def contact_main_group(request, contact_id: str, body: OwnerIn):
    return dash.main_group_out(Call(body).scope, contact_id)


# --- Legacy Subscribers tab of the dash Contacts page (apps/members/api_distributors.py) ------------------

def _legacy_gate(body):
    """The owner gate, then the one store the Legacy Subscribers tab is for (apps/members/legacy_access.py): any other
    store's owner gets the same 404 as an unknown route."""
    g = Gate(body, _members_on)
    legacy_access.require(g.site)
    return g


class LegacyListBody(OwnerIn):
    state: str = "all"
    q: str = ""
    page: int = 1
    type: str = ""  # ignored: one list of every legacy subscriber (LEGACY-SUBSCRIBERS-ONE-PAGE); kept so an older page still posts


class LegacyAddBody(OwnerIn, legacy.AddIn):
    pass


class LegacyImportBody(OwnerIn):
    text: str | None = None


@router.post("/members/distributors/")
def legacy_list(request, body: LegacyListBody):
    return legacy.list_response(_legacy_gate(body).site, body.state, body.q, body.page, full_mobile=True)


@router.post("/members/distributors/add/")
def legacy_add(request, body: LegacyAddBody):
    g = _legacy_gate(body)
    return legacy.add_response(g.site, body.model_dump(exclude=_OWNER_KEYS), via=owner_link.AUDIT_LABEL, full_mobile=True)


@router.post("/members/distributors/import/")
def legacy_import(request, body: LegacyImportBody):
    g = _legacy_gate(body)
    need(text=body.text)
    return legacy.import_response(g.site, body.text, via=owner_link.AUDIT_LABEL)


class LegacyRankBody(OwnerIn):
    rank: str | None = ""


@router.post("/members/distributors/{invite_id}/rank/")
def legacy_rank(request, invite_id: str, body: LegacyRankBody):
    g = _legacy_gate(body)
    return legacy.rank_response(g.site, invite_id, body.rank, full_mobile=True)


class LegacyEditBody(OwnerIn, legacy.EditIn):
    pass


@router.post("/members/distributors/{invite_id}/edit/")
def legacy_edit(request, invite_id: str, body: LegacyEditBody):
    g = _legacy_gate(body)
    return legacy.edit_response(g.site, invite_id, body.model_dump(exclude=_OWNER_KEYS, exclude_unset=True),
                                via=owner_link.AUDIT_LABEL, full_mobile=True,
                                contact_actor=("subscriber", g.account.pk, g.label))


class MemberUsernameBody(OwnerIn):
    username: str = ""


@router.post("/members/{member_id}/username/")
def member_username(request, member_id: str, body: MemberUsernameBody):
    from .api_owner import _json, username_out

    g = Gate(body, _members_on)
    return _json(username_out(g.site, member_id, body.username))



@router.post("/members/{member_id}/inactive/")
def member_set_inactive(request, member_id: str, body: OwnerIn):
    from . import activation
    from .api_owner import _json

    g = Gate(body, _members_on)
    return _json(activation.set_inactive(g.site, member_id, g.account, via=owner_link.AUDIT_LABEL))


@router.post("/members/{member_id}/reactivate/")
def member_reactivate(request, member_id: str, body: OwnerIn):
    from . import activation
    from .api_owner import _json

    g = Gate(body, _members_on)
    return _json(activation.reactivate(g.site, member_id, g.account, via=owner_link.AUDIT_LABEL))
