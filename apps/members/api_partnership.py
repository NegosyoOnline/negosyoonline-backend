"""The member's Partner HQ referrals (ClickUp z8uq9mnumq), added to the storefront surface next to the member
routes (apps/storefront/api.py mounts this router under /member/):

    POST /storefront/v1/member/partnership/   {host, token, visitor_ip?}
        -> {referral_username, prospects: [{id, name, source, video_percent, stage, last_activity, mobile}],
            team: [{id, name, type, joined}]}

Same gates as the other member routes: the storefronts server's credential, MEMBERS_ENABLED, a served Santé
host (404 not_found) and a live member session of that host's site (401 member_session_invalid). Only this
member's own referrals are read, under the session's own site. See apps/members/partnership.py.
"""
from ninja import Router, Schema
from pydantic import ConfigDict

from . import partnership, types
from .api import _session, _site

router = Router()


class SessionIn(Schema):
    model_config = ConfigDict(extra="forbid")
    host: str = ""
    token: str = ""
    visitor_ip: str = ""


class ProspectOut(Schema):
    id: str
    name: str
    source: str
    video_percent: int
    stage: str
    last_activity: str
    mobile: str


class TeamOut(Schema):
    id: str
    name: str
    type: str
    joined: str


class PartnershipOut(Schema):
    referral_username: str
    prospects: list[ProspectOut]
    team: list[TeamOut]


@router.post("/partnership/", response=PartnershipOut)
def overview(request, body: SessionIn):
    session = _session(_site(body.host), body.token)
    types.refuse_affiliate(session.member)
    return partnership.overview(session.member)
