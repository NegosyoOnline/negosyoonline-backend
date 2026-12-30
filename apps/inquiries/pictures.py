"""Pictures the store sends on Messenger (z8uq9n1e3m): one private file and one `InquiryMessageImage` row each.
A reply (here) and Broadcast and Schedule (apps/inquiries/broadcast*.py) all go through this module.

    cleaned = clean(upload)          check an upload and rewrite it, without its hidden data (422 `invalid`)
    image = save(site, cleaned)      the row, then the file (503 `pictures_unavailable`). It has no owner yet:
                                     tie it to a message or a broadcast, or the daily rule removes it after 1 hour
    read(image)                      its bytes, or an error from the private store
    upload_once(image, page, token)  upload to Meta once; the attachment id is kept on the row
    send_by_id(page, token, psid, image, tag=...)   send that upload with an echo tag
    discard_after_commit(ids)        remove pictures that no message and no broadcast holds any more

A file is deleted only after the database commit that let go of it, and its row only after the file, so a
failed delete leaves the row for the daily rule. Deleting a message or a broadcast through the ORM does this by
itself (`connect`, the pre_delete receivers below); `_raw_delete`, raw SQL, TRUNCATE and QuerySet.update skip it.

Nothing here logs or returns a storage key, link, upload id or token."""
import io
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.signals import post_delete, pre_delete
from django.utils import timezone
from PIL import Image, ImageOps

from apps.common import private_files
from apps.common.errors import ApiError
from apps.common.ids import ALPHABET, RANDOM_LENGTH
from apps.inquiries import live, messenger, outcomes
from apps.inquiries.models import (
    InquiryBroadcast, InquiryConnection, InquiryConversation, InquiryMessage, InquiryMessageImage, InquiryReply,
)
from apps.inquiries.switch import picture_schema_exists

logger = logging.getLogger(__name__)

FOLDER = "inquiries/messenger-images"
MAX_BYTES = 4 * 1024 * 1024  # ours: the owner's upload passes through Vercel, which stops at 4.5 MB
MAX_PIXELS = 40_000_000
MAX_WEBP_PIXELS = 16_000_000  # WebP takes about twice the memory per pixel to decode
MAX_SIDE = 2048
ORPHAN_AGE = timedelta(hours=1)  # a picture with no owner this old is an abandoned upload
STALE = timedelta(seconds=90)  # longer than any live call (messenger.PICTURE_TIMEOUT)
TAG_RE = re.compile(rf"^im:(imi_[{ALPHABET}]{{{RANDOM_LENGTH}}})$")
EXT = {"image/jpeg": "jpg", "image/png": "png"}
_DECODING = threading.Lock()


@dataclass(frozen=True)
class Cleaned:
    content: bytes = field(repr=False)
    content_type: str
    width: int
    height: int


def _invalid(message):
    return ApiError("invalid", message, status=422, fields={"image": [message]})


def unavailable(message="We could not save the picture. Try again."):
    return ApiError("pictures_unavailable", message, status=503)


# -- the upload -------------------------------------------------------------------------------

def clean(upload):
    """Cleaned: the upload written again as a JPEG, or as a PNG when it has transparency or was a PNG. Only
    the pixels are kept (no EXIF, GPS, comment or anything after the picture), turned upright, at most
    MAX_SIDE on the long side and MAX_BYTES long. One picture is decoded at a time in a process, so uploads
    that arrive together cannot add up their memory."""
    if upload is None:
        raise _invalid("Choose a picture.")
    try:
        content, content_type = private_files.check(upload, allowed=private_files.IMAGE_TYPES, max_bytes=MAX_BYTES)
    except private_files.FileRefused as error:
        raise _invalid("The picture is at most 4 MB." if error.reason == private_files.TOO_LARGE
                       else "Choose a JPEG, PNG or WebP picture.") from None
    too_many = _invalid("That picture has too many pixels. Use a smaller one.")
    try:
        with _DECODING:
            data, out_type, size = _rewrite(content, content_type, too_many)
    except ApiError:
        raise
    except Image.DecompressionBombError:
        raise too_many from None
    except Exception:  # noqa: BLE001 - whatever Pillow cannot read is the same answer
        raise _invalid("We could not read that picture.") from None
    if len(data) > MAX_BYTES:
        raise _invalid("The picture is at most 4 MB.")
    return Cleaned(data, out_type, *size)


def _rewrite(content, content_type, too_many):
    """(bytes, content type, size). The picture is made small before it is turned or converted."""
    image = Image.open(io.BytesIO(content), formats=("JPEG", "PNG", "WEBP"))  # reads the header only
    width, height = image.size  # the limits are judged on the original size
    if width * height > (MAX_WEBP_PIXELS if image.format == "WEBP" else MAX_PIXELS):
        raise too_many
    longest = max(width, height)
    if image.format == "JPEG" and longest > MAX_SIDE:  # decode at 1/2, 1/4 or 1/8, never below the final size
        image.draft(None, (-(-width * MAX_SIDE // longest), -(-height * MAX_SIDE // longest)))
    image.load()
    clear = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
    if image.mode == "I" or image.mode.startswith("I;16"):  # 16-bit grey: scale, or it all turns white
        clear = False
        wide = image.convert("I")
        wide.info = dict(image.info)
        wide.info.pop("transparency", None)
        image = wide
        image.thumbnail((MAX_SIDE, MAX_SIDE))
        image = image.point(lambda value: value * (1 / 256)).convert("L")
        image.info = wide.info
    elif image.mode in ("1", "P", "PA") or "transparency" in image.info:  # cannot be resized well as they are
        image = image.convert("RGBA" if clear else "RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    image = ImageOps.exif_transpose(image)
    image = image.convert("RGBA" if clear else "RGB")
    image.info.clear()  # nothing of the file's own data is written again
    as_png = clear or content_type == "image/png"
    data = _encode(image, "PNG") if as_png else b""
    if not as_png or len(data) > MAX_BYTES:
        as_png = False
        if image.mode == "RGBA":
            white = Image.new("RGB", image.size, (255, 255, 255))
            white.paste(image, mask=image.getchannel("A"))
            image = white
        data = _encode(image, "JPEG", quality=85)
    return data, "image/png" if as_png else "image/jpeg", image.size


def _encode(image, fmt, **options):
    buffer = io.BytesIO()
    image.save(buffer, fmt, **options)
    return buffer.getvalue()


# -- the file and its row ---------------------------------------------------------------------

def save(site, cleaned):
    """Store a cleaned picture for this store. The row first, so a file can never be left unlisted."""
    if not private_files.available():
        raise unavailable()
    key = private_files.new_key(f"{FOLDER}/site-{site.pk}", cleaned.content_type)
    image = InquiryMessageImage.objects.create(
        site=site, storage_key=key, content_type=cleaned.content_type, size=len(cleaned.content),
        width=cleaned.width, height=cleaned.height,
    )
    try:
        private_files.store().put(key, cleaned.content, cleaned.content_type)
    except Exception:  # noqa: BLE001 - the store's own error is logged there, without the key
        discard([image.pk])  # it may have been kept even so: delete it, or leave its row for the daily rule
        raise unavailable() from None
    return image


def read(image):
    return private_files.read(image.storage_key)


def filename(content_type):
    return f"picture.{EXT[content_type]}"


def discard(ids):
    """Remove the pictures in `ids` that nothing holds any more: the file, then the row. Never raises. At the
    first file that cannot be deleted it stops (the store is likely down, and each try can take seconds): the
    rows left are tried again by the daily rule. Returns how many went."""
    gone = []
    try:
        if not ids or not picture_schema_exists():
            return 0
        orphans = InquiryMessageImage.objects.filter(message__isnull=True, broadcast__isnull=True)
        for pk, key in list(orphans.filter(pk__in=ids).values_list("pk", "storage_key")):
            try:
                private_files.delete(key)
            except Exception:  # noqa: BLE001 - never fails the deletion that led here
                logger.warning("A picture file was not deleted.")
                break
            gone.append(pk)
        if gone:
            orphans.filter(pk__in=gone).delete()
    except Exception as error:  # noqa: BLE001 - runs after a commit: nothing may come out of it
        logger.warning("Picture clean-up failed (%s)", type(error).__name__)
    return len(gone)


def discard_after_commit(ids, using=None):
    ids = list(ids)
    if ids:
        transaction.on_commit(lambda: discard(ids), using=using)


# -- Meta -------------------------------------------------------------------------------------

def tag_of(image):
    """The Send API `metadata` of a picture reply; Meta's echo brings it back (`echo`)."""
    return f"im:{image.public_id}"


def upload_once(image, page_id, page_token):
    """Result(ok, Meta's attachment id). Uploads only while the row has none. The caller makes sure that two
    runs do not upload the same picture at once. An unreadable file raises the store's error."""
    if image.meta_attachment_id:
        return messenger.Result(outcomes.OK, image.meta_attachment_id)
    result = messenger.upload_image(
        page_id, page_token, (filename(image.content_type), read(image), image.content_type))
    if result.ok:
        image.meta_attachment_id = result.value
        InquiryMessageImage.objects.filter(pk=image.pk).update(meta_attachment_id=result.value)
    return result


def send_by_id(page_id, page_token, psid, image, *, tag, messaging_type="UPDATE"):
    """Send the uploaded picture. Result(ok, Meta's message id)."""
    return messenger.send_image(
        page_id, page_token, psid, attachment_id=image.meta_attachment_id, messaging_type=messaging_type,
        metadata=tag)


# -- a picture reply's result: from the call, from Meta's echo, or from a dead worker ---------

def finish_reply(reply_pk, code, mid="", *, only_sending=False):
    """Save what is known about one picture reply. `code` is `ok` with Meta's message id, or why it failed.
    A message that Meta's echo has already shown stays sent. `only_sending` leaves a settled reply alone.
    Returns the reply row, or None when nothing was to do."""
    now = timezone.now()
    with transaction.atomic():
        row = InquiryReply.objects.select_for_update(of=("self",)).select_related("conversation", "site").filter(
            pk=reply_pk).first()
        if row is None or (only_sending and row.state != InquiryReply.SENDING):
            return None
        message = InquiryMessage.objects.select_for_update().filter(pk=row.message_id).first()
        sent = code == outcomes.OK or bool(message and message.external_id)
        if sent:
            mid = mid or (message.external_id if message else "")
            if message is not None and message.external_id != mid:
                message = _take_mid(row, message, mid)
            if message is not None and message.delivery_state not in ("delivered", "seen"):
                message.delivery_state, message.error_code = "sent", ""
                message.save(update_fields=["external_id", "delivery_state", "error_code"])
            row.state, row.error_code, row.provider_message_ref = InquiryReply.SENT, "", mid
            _touch(row.conversation_id, message.created_at if message else row.created_at, now)
        else:
            row.state = InquiryReply.BLOCKED_WINDOW if code == outcomes.WINDOW_CLOSED else (
                InquiryReply.BLOCKED_RATE if code == outcomes.RATE_LIMITED else InquiryReply.FAILED)
            row.error_code = code
            if message is not None:
                message.delivery_state, message.error_code = "failed", code
                message.save(update_fields=["delivery_state", "error_code"])
        row.save(update_fields=["state", "error_code", "provider_message_ref", "message"])
        live.publish(row.site, row.conversation.external_id, live.KIND_MESSAGE, now)
    return row


def _touch(conversation_pk, replied_at, now):
    """The conversation moves up, never back. It counts as read only when the customer wrote nothing after the
    reply: a late result or echo must not hide a newer message."""
    conversation = InquiryConversation.objects.filter(pk=conversation_pk)
    conversation.filter(Q(last_message_at__isnull=True) | Q(last_message_at__lt=now)).update(last_message_at=now)
    conversation.filter(Q(last_inbound_at__isnull=True) | Q(last_inbound_at__lte=replied_at)).update(unread=False)


def _held(site_id, mid, pk):
    """Another stored message with Meta's id `mid`."""
    return InquiryMessage.objects.filter(site_id=site_id, external_id=mid).exclude(pk=pk).first()


def _take_mid(row, message, mid):
    """Give the message Meta's id. When Meta's echo came without our tag and was stored on its own, that row is
    the message: the picture moves to it and the placeholder goes."""
    earlier = _held(row.site_id, mid, message.pk)
    if earlier is None:
        try:
            with transaction.atomic():
                InquiryMessage.objects.filter(pk=message.pk).update(external_id=mid)
            message.external_id = mid
            return message
        except IntegrityError:  # the webhook stored it just now: that row won
            earlier = _held(row.site_id, mid, message.pk)
            if earlier is None:
                raise
    InquiryMessageImage.objects.filter(message=message).update(message=earlier)
    earlier.attachment_types = "image"
    earlier.save(update_fields=["attachment_types"])
    row.message = earlier
    row.save(update_fields=["message"])
    message.delete()
    return earlier


def echo(connection, psid, mid, tag):
    """Meta's echo of a picture reply. Returns "stored" or "duplicate", or None when the tag names no picture
    reply of this store to this customer (stored as an ordinary reply). Runs whatever the switch says."""
    found = TAG_RE.match(tag) if isinstance(tag, str) else None
    if not found or not picture_schema_exists():
        return None
    reply = InquiryReply.objects.filter(
        site=connection.site, message__picture__public_id=found[1], conversation__connection=connection,
        conversation__psid=psid,
    ).select_related("message").first()
    if reply is None:
        return None
    if reply.message.external_id:
        return "duplicate"
    finish_reply(reply.pk, outcomes.OK, mid)
    return "stored"


def settle_dead_replies(now=None):
    """Picture replies still `sending` after STALE: their worker died. They may have arrived, so they are marked
    failed and are never sent again. For the beat tick. Returns how many were settled."""
    if not picture_schema_exists():
        return 0
    stale = InquiryReply.objects.filter(
        state=InquiryReply.SENDING, message__picture__isnull=False,
        created_at__lte=(now or timezone.now()) - STALE,
    ).values_list("pk", flat=True)
    return sum(1 for pk in list(stale) if finish_reply(pk, outcomes.PROVIDER_DOWN, only_sending=True))


# -- deleted messages and broadcasts ----------------------------------------------------------
# The message's link to its picture is SET_NULL and is cleared before the messages go, so the pictures are found
# in pre_delete. One `delete()` sends every signal with the same `origin`; what is read is kept on it, so there is
# one read per store, not per message, and one clean-up after the commit.

def _batch(origin):
    batch = getattr(origin, "_pictures", None)
    if batch is None:
        batch = origin._pictures = {"schema": picture_schema_exists(), "sites": {}, "ids": []}
    return batch


def _add(batch, pk, using):
    if not batch["ids"]:
        ids = batch["ids"]
        transaction.on_commit(lambda: discard(ids), using=using)
    batch["ids"].append(pk)


def _message_deleted(sender, instance, using, origin, **kwargs):
    if "image" not in instance.attachment_types:  # a text message: nothing to look for
        return
    batch = _batch(origin)
    if not batch["schema"]:
        return
    held = batch["sites"].get(instance.site_id)
    if held is None:
        held = batch["sites"][instance.site_id] = dict(InquiryMessageImage.objects.using(using).filter(
            site_id=instance.site_id, message__isnull=False).values_list("message_id", "pk"))
    if instance.pk in held:
        _add(batch, held[instance.pk], using)


def _broadcast_deleted(sender, instance, using, origin, **kwargs):
    batch = _batch(origin)
    if batch["schema"] and instance.image_id:
        _add(batch, instance.image_id, using)


def _done(sender, origin, **kwargs):
    if hasattr(origin, "_pictures"):
        del origin._pictures


def connect():
    pre_delete.connect(_message_deleted, sender=InquiryMessage, dispatch_uid="inquiry_picture_message")
    pre_delete.connect(_broadcast_deleted, sender=InquiryBroadcast, dispatch_uid="inquiry_picture_broadcast")
    for model in (InquiryMessage, InquiryBroadcast):
        post_delete.connect(_done, sender=model, dispatch_uid=f"inquiry_picture_done_{model.__name__}")
