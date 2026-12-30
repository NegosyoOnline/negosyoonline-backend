"""Shared fixtures for the Messenger picture tests (z8uq9n1h19). Meta and the private file store are fakes;
every name, id and picture is made up."""
import io
import json
from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from PIL import Image

from apps.accounts.tests.base import ORIGIN
from apps.common import private_files
from apps.inquiries import limiter, messenger
from apps.inquiries.models import InquiryConversation, InquiryMessage, InquiryMessageImage
from apps.inquiries.tests.base import KEY
from apps.inquiries.tests.test_messenger import PAGE_A, FakeMeta, MessengerTestCase

PICTURE_ON = override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True, INQUIRIES_CREDENTIALS_KEY=KEY)


class MemoryStore:
    """The private store, in memory. `fail` names the actions that do not work."""

    def __init__(self):
        self.files, self.fail = {}, set()

    def _check(self, action):
        if action in self.fail:
            raise private_files.StoreError(f"The private store {action} failed.")

    def put(self, key, content, content_type):
        self._check("put")
        self.files[key] = content

    def get(self, key):
        self._check("get")
        return self.files[key]

    def delete(self, key):
        self._check("delete")
        self.files.pop(key, None)


def use_memory_store(case):
    store = MemoryStore()
    for name, value in (("store", lambda: store), ("available", lambda: True)):
        patch = mock.patch.object(private_files, name, value)
        patch.start()
        case.addCleanup(patch.stop)
    return store


def picture(fmt="PNG", size=(40, 20), mode="RGB", color=(200, 10, 10), **save):
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, fmt, **save)
    return buffer.getvalue()


def upload(content=None, *, name="photo.png", content_type="image/png"):
    return SimpleUploadedFile(name, picture() if content is None else content, content_type=content_type)


class PictureMeta(FakeMeta):
    """FakeMeta that takes a file and a timeout. `script` answers the Send API, one entry per call: an answer,
    an exception to raise, or a function (its answer is used); None or nothing for the normal one."""

    def __init__(self):
        super().__init__()
        self.sends, self.uploads, self.script = [], [], []

    def __call__(self, method, path, *, params=None, form=None, token=None, timeout=None, files=None):
        if path.endswith("/message_attachments"):
            self.uploads.append({"path": path, "form": form, "files": files, "timeout": timeout})
            return 200, {"attachment_id": f"att-{len(self.uploads)}"}
        if not path.endswith("/messages"):
            return super().__call__(method, path, params=params, form=form, token=token)
        self.sent += 1
        self.sends.append({"path": path, "form": form, "files": files, "timeout": timeout,
                           "message": json.loads(form["message"])})
        answer = self.script.pop(0) if self.script else None
        if callable(answer):
            answer = answer(self.sends[-1])
        if isinstance(answer, BaseException):
            raise answer
        return answer or (200, {"message_id": f"m_pic_{self.sent}"})


@PICTURE_ON
class PictureCase(MessengerTestCase):
    def setUp(self):
        super().setUp()
        self.meta = PictureMeta()
        for target, name, value in ((messenger, "_transport", self.meta), (limiter, "acquire", lambda pk: True)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.files = use_memory_store(self)
        self.row = self.connect_row()
        self.conversation = self.person(1)

    def person(self, n, *, hours=1, site=None, row=None, **fields):
        site, row = site or self.site, row or self.row
        at = timezone.now() - timedelta(hours=hours)
        values = {
            "site": site, "connection": row, "provider": InquiryConversation.MESSENGER, "psid": f"psid-{n}",
            "page_id": row.external_page_id, "external_id": f"fm_{n:024d}", "stores_history": True,
            "display_name": f"Person {n}", "last_inbound_at": at, "last_message_at": at, "unread": True, **fields,
        }
        conversation = InquiryConversation.objects.create(**values)
        InquiryMessage.objects.create(site=site, conversation=conversation, direction="in", sender_kind="customer",
                                      body="Hello", created_at=at)
        return conversation

    def url(self, ref=None, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/inquiries/conversations/{ref or self.conversation.external_id}/"

    def send_picture(self, ref=None, *, key="pic-key-0001", image=None, client=None, site_id=None):
        data = {"idempotency_key": key, "image": upload() if image is None else image}
        return (client or self.client).post(self.url(ref, site_id) + "reply-image/", data=data, secure=True, HTTP_ORIGIN=ORIGIN)

    def picture_message(self, conversation, *, external_id="", attachment_types="image"):
        """A stored picture message with its file, made directly (for the deletion paths)."""
        message = InquiryMessage.objects.create(
            site=conversation.site, conversation=conversation, direction="out", sender_kind="owner", body="",
            attachment_types=attachment_types, external_id=external_id, delivery_state="sent",
        )
        key = private_files.new_key(f"inquiries/messenger-images/site-{conversation.site_id}", "image/png")
        self.files.files[key] = picture()
        InquiryMessageImage.objects.create(
            site=conversation.site, message=message, storage_key=key, content_type="image/png",
            size=10, width=40, height=20,
        )
        return message, key
