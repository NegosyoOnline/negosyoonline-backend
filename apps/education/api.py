"""The member's product education reads, on the storefront surface next to the other member
routes (apps/storefront/api.py mounts this router under /member/):

    POST /storefront/v1/member/product-articles/                {host, token}
         -> {articles: [{id, title, summary, cover_url, product: {name, category}}]}   published only
    POST /storefront/v1/member/product-articles/{article_id}/   {host, token}
         -> the article + {body: [block], updated_at}; 404 for a draft, a missing id or another site's

Same gates as the other member routes: the storefronts server's credential, MEMBERS_ENABLED, a
served Santé host (404), a live member session of that host's site (401 member_session_invalid).
"""
from datetime import datetime

from ninja import Router, Schema

from apps.members.api import _session, _site

from . import services

router = Router()


class SessionIn(Schema):
    host: str = ""
    token: str = ""


class ProductRefOut(Schema):
    name: str
    category: str


class ArticleRowOut(Schema):
    id: str
    title: str
    summary: str
    cover_url: str | None
    product: ProductRefOut


class ArticlesOut(Schema):
    articles: list[ArticleRowOut]


class BlockOut(Schema):
    type: str
    text: str | None = None
    image_url: str | None = None
    alt: str | None = None
    caption: str | None = None


class ArticleOut(ArticleRowOut):
    body: list[BlockOut]
    updated_at: datetime


def _site_of(body):
    # AFFILIATE-MENU (Coach Ed, 2026-12-20): an affiliate reads Product Information like a member.
    return _session(_site(body.host), body.token).member.site


@router.post("/product-articles/", response=ArticlesOut)
def article_list(request, body: SessionIn):
    site = _site_of(body)
    return {"articles": [services.member_row_out(a) for a in services.published_for_members(site)]}


@router.post("/product-articles/{article_id}/", response=ArticleOut)
def article_detail(request, article_id: str, body: SessionIn):
    return services.member_article_out(services.member_article(_site_of(body), article_id))
