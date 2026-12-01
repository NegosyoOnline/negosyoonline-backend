"""The Subscriber's product articles, under /v1/sites/{site_id}/product-articles/:

    GET    .../product-articles/                        -> {articles: [article]}
    POST   .../product-articles/                        {product_id, title, summary?, body?, status?, sort_order?} -> 201 article
    PATCH  .../product-articles/{article_id}/           any of the same keys -> article
    DELETE .../product-articles/{article_id}/           -> {status: "deleted"}
    POST   .../product-articles/{article_id}/cover/     multipart `file` (JPEG, PNG, WebP, 2 MB) -> article
    DELETE .../product-articles/{article_id}/cover/     -> article
    POST   .../product-articles/{article_id}/images/    multipart `file` -> {image_key, image_url} for an image block

The product picker is the existing owner catalog read, GET .../catalog/products/ (id, code, name,
category). Same gates as the member notices (apps/members/api_notices.py): the owner session, the
Santé site found first (404 for a missing, foreign or non-Santé site), 404 while MEMBERS_ENABLED is
off. An article is read under the caller's own site; another site's id is a 404. Every answer is
Cache-Control: no-store.
"""
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.members.api_owner import member_site

from . import services

router = Router(tags=["product-articles"], auth=member_site)


class StrictSchema(Schema):
    model_config = ConfigDict(extra="forbid")


class ArticleIn(StrictSchema):
    product_id: str
    title: str
    summary: str = ""
    body: list[dict[str, Any]] = []
    status: str = "draft"
    sort_order: int = 1


class ArticlePatch(StrictSchema):
    """Only the keys sent are changed."""

    product_id: str | None = None
    title: str | None = None
    summary: str | None = None
    body: list[dict[str, Any]] | None = None
    status: str | None = None
    sort_order: int | None = None


def _json(data, status=200):
    response = JsonResponse(data, status=status, encoder=DjangoJSONEncoder)
    response["Cache-Control"] = "no-store"
    return response


@router.get("/sites/{site_id}/product-articles/")
def article_list(request, site_id: str):
    return _json({"articles": [services.article_out(a) for a in services.list_for_owner(request.member_site)]})


@router.post("/sites/{site_id}/product-articles/")
def article_create(request, site_id: str, payload: ArticleIn):
    article = services.create_article(request.member_site, payload.dict())
    return _json(services.article_out(article), 201)


@router.patch("/sites/{site_id}/product-articles/{article_id}/")
def article_update(request, site_id: str, article_id: str, payload: ArticlePatch):
    data = payload.dict(exclude_unset=True)
    for name in ("product_id", "title", "summary", "status"):  # a null is a wrong value, not "leave it"
        if name in data and data[name] is None:
            data[name] = ""
    article = services.update_article(request.member_site, article_id, data)
    return _json(services.article_out(article))


@router.delete("/sites/{site_id}/product-articles/{article_id}/")
def article_delete(request, site_id: str, article_id: str):
    services.delete_article(request.member_site, article_id)
    return _json({"status": "deleted"})


@router.post("/sites/{site_id}/product-articles/{article_id}/cover/")
def cover_set(request, site_id: str, article_id: str):
    """A form post (multipart): `file` is a JPEG, PNG or WebP of at most 2 MB."""
    return _json(services.article_out(services.set_cover(request.member_site, article_id, request.FILES.get("file"))))


@router.delete("/sites/{site_id}/product-articles/{article_id}/cover/")
def cover_clear(request, site_id: str, article_id: str):
    return _json(services.article_out(services.clear_cover(request.member_site, article_id)))


@router.post("/sites/{site_id}/product-articles/{article_id}/images/")
def image_upload(request, site_id: str, article_id: str):
    return _json(services.upload_image(request.member_site, article_id, request.FILES.get("file")), 201)
