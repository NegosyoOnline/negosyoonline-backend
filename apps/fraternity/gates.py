"""Who may call a fraternity route. The order, on every private route:

    served fraternity site (else 404) -> live session of that site (else 401 signed_out)
    -> active profile (else 401 signed_out) -> admin role on admin routes (else 404)

Nothing is cached: every call reads the rows again. A row of another site is never found, because
every query starts from the site the host names."""
from dataclasses import dataclass

from django.conf import settings

from apps.common.errors import ApiError
from apps.fraternity.models import ACTIVE, ADMIN, FraternityProfile
from apps.members import sessions
from apps.sites import templates
from apps.sites.api_public import served

SIGN_IN_AGAIN = "Please sign in again."


def enabled():
    return bool(settings.FRATERNITY_ENABLED and settings.MEMBERS_ENABLED)


def not_found():
    return ApiError("not_found", "Not found.", status=404)


def signed_out():
    return ApiError("signed_out", SIGN_IN_AGAIN, status=401)


def served_fraternity_site(host):
    """The fraternity site this host serves right now, or ApiError 404."""
    found = served(host) if enabled() else None
    if found is None or found[0].template != templates.FRATERNITY:
        raise ApiError("not_found", "Not found.", status=404, event="site_not_found", reason="missing")
    return found[0]


@dataclass(frozen=True)
class Gate:
    site: object
    profile: object
    session: object
    token: str

    @property
    def member(self):
        return self.profile.member


def member_gate(host, token):
    site = served_fraternity_site(host)
    session = sessions.find_session(site, token)
    if session is None:
        raise signed_out()
    profile = FraternityProfile.objects.filter(site=site, member=session.member, status=ACTIVE).first()
    if profile is None:
        raise signed_out()
    profile.member = session.member
    return Gate(site=site, profile=profile, session=session, token=token)


def admin_gate(host, token):
    gate = member_gate(host, token)
    if gate.profile.role != ADMIN:
        raise not_found()
    return gate


def row(model, site, public_id, *, lock=False, no_key=False):
    """The row of this site with this public id, or 404. Another site's id is 404."""
    rows = model.objects.filter(site=site)
    if lock:
        rows = rows.select_for_update(no_key=no_key)
    found = rows.filter(public_id=public_id).first() if public_id and len(public_id) <= 40 else None
    if found is None:
        raise not_found()
    return found
