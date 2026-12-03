"""The store owner's routes in the Santé Dashboard (ClickUp z8uq9mpr5g, S0), mounted under
/storefront/v1/member/owner/. Server-to-server like every member route: the storefronts server's Bearer
credential, and the body carries {host, token}. The site comes from the host, the session is the site-bound
member session, and the member must be `site.owner_member`. Anything else (unknown host, no or foreign session,
a member who is not the owner, no link) answers the same 404 as a missing route, so nothing shows that these
routes exist. Later slices add their routes here and run them as `owner_link.owner_actor(site)`.
"""
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.common.errors import ApiError

from . import owner_link, sessions
from .api import _site

router = Router()


class OwnerIn(Schema):
    model_config = ConfigDict(extra="forbid")
    host: str = ""
    token: str = ""
    visitor_ip: str = ""


def owner_context(body):
    """(site, owner member) for this call, or the plain 404."""
    site = _site(body.host)
    session = sessions.find_session(site, body.token)
    if session is None:
        raise ApiError("not_found", "Not found.", status=404)
    return site, owner_link.require_owner(site, session.member)


class PingOut(Schema):
    ok: bool


@router.post("/ping/", response=PingOut)
def ping(request, body: OwnerIn):
    owner_context(body)
    return {"ok": True}
