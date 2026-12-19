"""The member's Product Information Center reads (contract v1, BILLING Supervisor 2026-12-04):

    POST /storefront/v1/member/pic/catalog/
    POST /storefront/v1/member/pic/products/{slug}/
    POST /storefront/v1/member/pic/products/{slug}/topics/{topic_slug}/
    POST /storefront/v1/member/pic/products/{slug}/research/
    POST /storefront/v1/member/pic/products/{slug}/distributor/{module}/    (distributors only: 403)
    POST /storefront/v1/member/pic/files/{resource_id}/{download|preview}/  (a restricted file's bytes)

Same gates as apps/education/api.py: the storefronts server's credential, MEMBERS_ENABLED, a served
Santé host (404), a live member session of that host's site (401 member_session_invalid). Content
is read from published snapshots only (apps/education/pic.py); drafts never appear (404).
"""
from ninja import Router, Schema

from apps.members.api import _session, _site

from . import pic

router = Router()


class SessionIn(Schema):
    host: str = ""
    token: str = ""


class CatalogIn(SessionIn):
    category: str | None = None
    q: str | None = None
    sort: str | None = None
    tab: str | None = None


class ResearchIn(SessionIn):
    topic: str | None = None
    ingredient: str | None = None
    year: int | None = None
    study_type: str | None = None
    scope: str | None = None
    page: int = 1


class PageIn(SessionIn):
    page: int = 1


def _who(body):
    session = _session(_site(body.host), body.token)
    # AFFILIATE-MENU (Coach Ed, 2026-12-20): an affiliate reads the PIC like a member. The distributor module
    # stays distributors-only (pic.distributor_out answers 403 for any non-distributor).
    return session.member.site, session.member


@router.post("/catalog/", response=dict)
def catalog(request, body: CatalogIn):
    site, _ = _who(body)
    return pic.catalog_out(site, category=body.category, q=body.q, sort=body.sort, tab=body.tab)


@router.post("/products/{slug}/", response=dict)
def product(request, slug: str, body: SessionIn):
    site, member = _who(body)
    return pic.detail_out(site, member, slug)


@router.post("/products/{slug}/topics/{topic_slug}/", response=dict)
def topic(request, slug: str, topic_slug: str, body: SessionIn):
    site, member = _who(body)
    return pic.topic_out(site, member, slug, topic_slug)


@router.post("/products/{slug}/research/", response=dict)
def research(request, slug: str, body: ResearchIn):
    site, _ = _who(body)
    return pic.research_out(site, slug, topic=body.topic, ingredient=body.ingredient, year=body.year,
                            study_type=body.study_type, scope=body.scope, page=body.page)


@router.post("/products/{slug}/distributor/{module}/", response=dict)
def distributor(request, slug: str, module: str, body: PageIn):
    site, member = _who(body)
    return pic.distributor_out(site, member, slug, module, page=body.page)


@router.post("/files/{resource_id}/{part}/")
def resource_file(request, resource_id: int, part: str, body: SessionIn):
    """A restricted marketing file (D2): part is `download` or `preview`. Streams the bytes."""
    site, member = _who(body)
    return pic.resource_file(site, member, resource_id, part)
