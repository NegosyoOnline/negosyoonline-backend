"""Heritage items and their private files.

A file is checked by its content, an image is written again (which drops location and other hidden
data), and the key never leaves the server: the bytes go out only through a signed-in route."""
import io
import logging

from django.utils.text import slugify

from apps.common import private_files
from apps.common.errors import ApiError
from apps.fraternity.models import DOCUMENT, PHOTO, FraternityHeritageItem

logger = logging.getLogger(__name__)

FOLDER = "fraternity/heritage"
MAX_BYTES = 4 * 1024 * 1024
MAX_PIXELS = 25_000_000  # a JPEG; refused before decoding
MAX_PIXELS_FULL = 8_000_000  # a PNG or WebP: always decoded at full size, so it costs far more memory
MAX_EDGE = 2000
PDF = "application/pdf"
ALLOWED = {PHOTO: private_files.IMAGE_TYPES, DOCUMENT: (*private_files.IMAGE_TYPES, PDF)}


def item_out(item):
    return {
        "id": item.public_id,
        "kind": item.kind,
        "title": item.title,
        "body": item.body,
        "position": item.position,
        "state": item.state,
        "has_file": bool(item.file_key),
        "content_type": item.content_type,
        "size": item.size,
    }


def _refused(message, code="invalid_file"):
    return ApiError(code, message, fields={"file": [message]})


def _image(raw, content_type):
    """The picture written again as a JPEG, upright, on white, at most MAX_EDGE on its long side."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        image = Image.open(io.BytesIO(raw))
        limit = MAX_PIXELS if content_type == "image/jpeg" else MAX_PIXELS_FULL
        if image.width * image.height > limit:
            raise _refused("This picture is too large. Use a smaller one.", "file_too_large")
        scale = min(1, MAX_EDGE / max(image.size))  # draft wants the picture's own shape, not a square
        image.draft("RGB", tuple(max(1, round(side * scale)) for side in image.size))  # reduces a JPEG only
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (255, 255, 255))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            image = flat
        else:
            image = image.convert("RGB")
        image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=88, optimize=True)
    except ApiError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise _refused("We could not read this picture. Try another one.") from None
    return out.getvalue()


def prepare(kind, upload):
    """(bytes, content type) to store for an upload, or ApiError."""
    if kind not in ALLOWED:
        raise _refused("A text item has no file.")
    try:
        raw, content_type = private_files.check(upload, allowed=ALLOWED[kind], max_bytes=MAX_BYTES)
    except private_files.FileRefused as refused:
        if refused.reason == private_files.TOO_LARGE:
            raise _refused("The file must be 4 MB or smaller.", "file_too_large") from None
        wanted = "a JPEG, PNG or WebP picture" if kind == PHOTO else "a PDF, JPEG, PNG or WebP file"
        raise _refused(f"Use {wanted}.", "invalid_file_type") from None
    if content_type == PDF:
        return raw, PDF
    return _image(raw, content_type), "image/jpeg"


def _folder(site):
    return f"{FOLDER}/site-{site.pk}"


def _unavailable(message):
    return ApiError("store_unavailable", message, status=503)


def store(site, content, content_type):
    try:
        return private_files.save(_folder(site), content, content_type)
    except private_files.StoreError:
        raise _unavailable("We could not save the file. Please try again shortly.") from None


def read(site, item):
    """The item's bytes, or None when it has no file."""
    if not item.file_key or not item.file_key.startswith(_folder(site) + "/"):
        return None
    try:
        return private_files.read(item.file_key)
    except private_files.StoreError:
        logger.warning("fraternity heritage file could not be read, site %s", site.public_id)
        raise _unavailable("We could not load the file.") from None


def download_name(item):
    """A name for a download, or None for a picture that is shown in the page."""
    if item.kind != DOCUMENT and item.content_type != PDF:
        return None
    return (slugify(item.title)[:60] or item.public_id) + private_files.EXT[item.content_type]
