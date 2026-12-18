"""The store owner's Media Library in the Command Center (ClickUp z8uq9m92fv, step 2c), mounted under
/storefront/v1/member/owner/ next to the other owner routers.

Each route is a dash route of apps/media_library/api_owner.py with the `sites/{site_id}/` part left out, called with
POST because the member session token travels in the body: {host, token, visitor_ip?} plus the dash's own fields. The
dash's PATCH and DELETE (no body-token) are POST .../update/ and .../delete/, its list and create share one path, so
create is .../add/. The answers, status codes (201 on create) and errors are the dash's: the same services of
apps/media_library/services.py build them, called with the site of the host.

    media/                      -> {assets: [asset], video_host?}   (drafts and switched-off ones too)
    media/add/                  {title, asset_type, category?, product_category?, crop_ratio?, caption?, width?, height?,
                                 duration_seconds?, order?, active?} -> 201 asset (a draft)
    media/reorder/              {ids: [every asset id]} -> {assets}
    media/{id}/update/          any of title, category, product_category, crop_ratio, caption, width, height,
                                duration_seconds, order, active -> asset   (`shared` is not sent from here)
    media/{id}/delete/          -> {status: "deleted"}
    media/{id}/publish/         {published_at?} -> asset      media/{id}/unpublish/ -> asset
    media/{id}/image/           multipart {host, token, kind: file|poster|thumb, file} -> asset (JPEG, PNG or WebP)
    media/{id}/image/token/     {kind: file|poster, content_type} -> what the browser needs to PUT one JPEG, PNG or WebP
                                (at most 10 MB) straight to the public store
    media/{id}/image/attach/    {kind: file|poster, url, width?, height?} -> asset
    media/{id}/image/clear/     -> asset (the thumbnail removed)
    media/{id}/video/token/     -> what the browser needs to PUT one MP4 straight to the public store (it never
                                passes through the storefronts server or this one)
    media/{id}/video/attach/    {url} | {video_id} -> asset

The gate is the S0 owner check (404 for anything else, see api_owner_store.py), the dash's MEMBERS_ENABLED switch (404
while off) and its Billing-only rule (403 `billing_only`). Only the store's own assets are reachable (a foreign id is 404,
as for a missing one). Unknown body keys answer 400 invalid_request. Every answer is Cache-Control: no-store.
"""
from datetime import datetime

from django.conf import settings
from ninja import File, Form, Router
from ninja.files import UploadedFile

from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.media_library import api_owner as dash, services as svc

from .api_owner_orders import Gate, need
from .api_owner_store import OwnerIn

router = Router()


def _on():
    return settings.MEMBERS_ENABLED


def _gate(body):
    return Gate(body, _on)


def _upload(g):
    hit("media_upload", g.account.pk, limit=dash.UPLOAD_LIMIT, window=dash.UPLOAD_WINDOW)


class AssetIn(OwnerIn):
    title: str | None = None  # required, checked after the gate (need()) so a non-owner always gets the 404
    asset_type: str | None = None
    category: str | None = None
    product_category: str | None = None
    crop_ratio: str | None = None
    caption: str | None = None
    width: int | None = None
    height: int | None = None
    duration_seconds: int | None = None
    order: int | None = None
    active: bool | None = None


class AssetPatch(OwnerIn):
    title: str | None = None
    category: str | None = None
    product_category: str | None = None
    crop_ratio: str | None = None
    caption: str | None = None
    width: int | None = None
    height: int | None = None
    duration_seconds: int | None = None
    order: int | None = None
    active: bool | None = None


class PublishIn(OwnerIn):
    published_at: datetime | None = None


class ReorderIn(OwnerIn):
    ids: list[str] | None = None


class AttachIn(OwnerIn):
    url: str | None = None
    video_id: str | None = None


class ImageIn(OwnerIn):
    kind: str = "file"


class ImageTokenIn(OwnerIn):
    kind: str = "file"  # file or poster
    content_type: str | None = None  # image/jpeg, image/png or image/webp (checked by the service)


class ImageAttachIn(OwnerIn):
    kind: str = "file"
    url: str | None = None
    width: int | None = None
    height: int | None = None


def _fields(body):
    return body.dict(exclude_unset=True, exclude={"host", "token", "visitor_ip"})


@router.post("/media/")
def asset_list(request, body: OwnerIn):
    g = _gate(body)
    out = {"assets": [svc.owner_out(a) for a in svc.list_for_owner(g.site)]}
    if svc.uses_bunny(g.site):
        out["video_host"] = "bunny"
    return dash._json(out)


@router.post("/media/add/")
def asset_create(request, body: AssetIn):
    g = _gate(body)
    need(title=body.title, asset_type=body.asset_type)
    return dash._json(svc.owner_out(svc.create_asset(g.site, _fields(body))), 201)


# Registered before media/{asset_id}/ so "reorder" and "add" are never read as an id.
@router.post("/media/reorder/")
def asset_reorder(request, body: ReorderIn):
    g = _gate(body)
    need(ids=body.ids)
    return dash._json({"assets": [svc.owner_out(a) for a in svc.reorder(g.site, body.ids)]})


@router.post("/media/{asset_id}/update/")
def asset_update(request, asset_id: str, body: AssetPatch):
    g = _gate(body)
    return dash._json(svc.owner_out(svc.update_asset(g.site, asset_id, _fields(body))))


@router.post("/media/{asset_id}/delete/")
def asset_delete(request, asset_id: str, body: OwnerIn):
    g = _gate(body)
    svc.delete_asset(g.site, asset_id)
    return dash._json(dash.DELETED)


@router.post("/media/{asset_id}/publish/")
def asset_publish(request, asset_id: str, body: PublishIn):
    g = _gate(body)
    return dash._json(svc.owner_out(svc.publish(g.site, asset_id, body.published_at)))


@router.post("/media/{asset_id}/unpublish/")
def asset_unpublish(request, asset_id: str, body: OwnerIn):
    g = _gate(body)
    return dash._json(svc.owner_out(svc.unpublish(g.site, asset_id)))


@router.post("/media/{asset_id}/image/")
def asset_image_set(request, asset_id: str, body: Form[ImageIn], file: File[UploadedFile] = None):
    g = _gate(body)
    _upload(g)
    return dash._json(svc.owner_out(svc.set_image(g.site, asset_id, body.kind or "file", file)))


@router.post("/media/{asset_id}/image/token/")
def image_token(request, asset_id: str, body: ImageTokenIn):
    g = _gate(body)
    _upload(g)
    return dash._json(svc.image_token(g.site, asset_id, body.kind, body.content_type or ""))


@router.post("/media/{asset_id}/image/attach/")
def image_attach(request, asset_id: str, body: ImageAttachIn):
    g = _gate(body)
    return dash._json(svc.owner_out(svc.attach_image(g.site, asset_id, body.kind, body.url, body.width, body.height)))


@router.post("/media/{asset_id}/image/clear/")
def asset_thumb_clear(request, asset_id: str, body: OwnerIn):
    g = _gate(body)
    return dash._json(svc.owner_out(svc.clear_thumb(g.site, asset_id)))


@router.post("/media/{asset_id}/video/token/")
def video_token(request, asset_id: str, body: OwnerIn):
    g = _gate(body)
    _upload(g)
    return dash._json(svc.video_token(g.site, asset_id))


@router.post("/media/{asset_id}/video/attach/")
def video_attach(request, asset_id: str, body: AttachIn):
    g = _gate(body)
    if (body.url is None) == (body.video_id is None):
        raise svc._invalid({"url": "Send the url or the video_id of the uploaded video."})
    return dash._json(svc.owner_out(svc.attach_video(g.site, asset_id, url=body.url, video_id=body.video_id)))
