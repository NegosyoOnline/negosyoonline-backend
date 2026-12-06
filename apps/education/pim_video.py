"""A video file uploaded in the dashboard's Product Information > Media library (task z8uq9mqbqk,
ruling PIM-VIDEO-UPLOAD-IN-DASHBOARD).

The catalog owner's store uploads straight into its OWN Bunny Stream library (the lesson path:
apps/training/stream.py and video.py), gated like a lesson upload: the store needs a library row
and its key variable, otherwise the answer is the usual "Video uploads are not available yet."
No new switch, MEDIA_VIDEO_BUNNY_ENABLED is not read. The row is an ordinary PicMedia video row
(url = the Academy's canonical embed link), so every picker and the storefront work unchanged.
Only the owner route offers this: the HQ staff route keeps paste-a-link.
"""
import logging
import secrets

from django.conf import settings
from django.db import transaction

from apps.common.errors import ApiError
from apps.training import stream
from apps.training import video as training_video

from . import editorial
from . import models as m
from . import staff_validate as v
from .staff_kinds import catalog
from .staff_tools import media_out, media_row

logger = logging.getLogger(__name__)

TOO_LARGE_MSG = "This video is too large to upload."


def _owner_only(user):
    if not isinstance(user, editorial.OwnerActor):
        raise ApiError(
            "upload_not_offered", "Video files are uploaded in the store dashboard. Paste a link here.", status=403)


def _library(user):
    try:
        return stream.library_for_site(user.site)
    except stream.NotConfigured:
        raise training_video.not_available() from None


def _size(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise v.bad("Send the size of the video in bytes.", "size")
    if value > settings.MEDIA_VIDEO_MAX_BYTES:
        raise v.bad(TOO_LARGE_MSG, "size", code="video_too_large")
    return value


def start(body, user):
    """Create the video in the store's own library, add the Media library row and sign the direct
    (TUS) upload for the browser. {name, size, alt?} -> {media, upload}. A Bunny failure leaves no
    row (502); a row failure after the create deletes the Bunny video again."""
    _owner_only(user)
    unknown = [k for k in body if k not in ("name", "size", "alt")]
    if unknown:
        raise v.bad("Unknown field.", unknown[0])
    name = v.text(200, required=True)(body.get("name"), "name")
    alt = v.text(300)(body.get("alt"), "alt")
    _size(body.get("size"))
    library = _library(user)
    try:
        guid = stream.create_video(library, name)
    except stream.StreamError:
        raise ApiError("video_failed", "The video could not be started. Try again.", status=502) from None
    try:
        link = v.bunny_video_url(stream.embed_url(library.id, guid), "url")
        with transaction.atomic():
            row = m.PicMedia.objects.create(
                catalog=catalog(), key=f"video/{secrets.token_hex(12)}", name=name, alt=alt,
                kind=m.PicMedia.VIDEO, url=link, created_by=None)
    except BaseException:
        _discard(library, guid)
        raise
    return {"media": media_out(row), "upload": stream.tus_signature(library, guid)}


def _discard(library, guid):
    try:
        stream.delete_video(library, guid)
    except Exception:  # noqa: BLE001 - a failed clean-up never hides the failure that led to it
        logger.warning("A Stream video clean-up did not complete.")


def status(pk, user):
    """Ask Bunny about an uploaded video of this store: {media, status: processing|ready|failed}.
    `uploading` (bytes not all there yet) reads as processing. Records the size once ready. A row
    that is not a video of this store's own library (a pasted link) is 404."""
    _owner_only(user)
    row = media_row(pk)
    found = training_video.parse_bunny_link(row.url) if row.kind == m.PicMedia.VIDEO else None
    library = _library(user)
    if found is None or found[0] != library.id:
        raise ApiError("not_found", "Not found.", status=404)
    try:
        answer = stream.get_video(library, found[1])
    except stream.StreamError:
        raise ApiError("video_failed", "The video status could not be read. Try again.", status=502) from None
    state = stream.status_name(answer["status"])
    state = "processing" if state == training_video.UPLOADING else state
    if state == training_video.READY and row.size != answer["storage_size"]:
        row.size = answer["storage_size"]
        row.save(update_fields=["size"])
    return {"media": media_out(row), "status": state}
