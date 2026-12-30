"""Shared fixtures for Broadcast and Schedule with a picture (z8uq9n1h19). Meta and the private store are fakes;
every name, id and picture is made up."""
import json
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from apps.accounts.tests.base import ORIGIN
from apps.inquiries import messenger
from apps.inquiries.models import InquiryBroadcast, InquiryMessageImage
from apps.inquiries.tests.picture_base import upload, use_memory_store
from apps.inquiries.tests.test_broadcast import BroadcastCase, ScriptedMeta

IMAGE_ON = override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True)


class BothMeta(ScriptedMeta):
    """ScriptedMeta that also takes an upload (`upload_script`, else it answers an id) and records the order of
    every call. A send's record holds `attachment` for a picture and `text` for a text."""

    def __init__(self):
        super().__init__()
        self.uploads, self.upload_script, self.calls = [], [], []

    def __call__(self, method, path, *, params=None, form=None, token=None, timeout=None, files=None):
        if path.endswith("/message_attachments"):
            self.uploads.append({"page": path.split("/")[1], "files": files})
            self.calls.append("upload")
            answer = self.upload_script.pop(0) if self.upload_script else None
            if callable(answer):
                answer = answer(self.uploads[-1])
            if isinstance(answer, BaseException):
                raise answer
            return answer or (200, {"attachment_id": f"att-{len(self.uploads)}"})
        if not path.endswith("/messages"):
            return super().__call__(method, path, params=params, form=form, token=token)
        message = json.loads(form["message"])
        picture = "attachment" in message
        self.calls.append("picture" if picture else "text")
        self.sent += 1
        send = {"page": path.split("/")[1], "psid": json.loads(form["recipient"])["id"],
                "type": form["messaging_type"], **message}
        self.sends.append(send)
        answer = self.script.pop(0) if self.script else None
        if callable(answer):
            answer = answer(send)
        if isinstance(answer, BaseException):
            raise answer
        return answer or (200, {"message_id": f"m_{'pic' if picture else 'txt'}_{self.sent}"})


@IMAGE_ON
class PictureBroadcastCase(BroadcastCase):
    def setUp(self):
        super().setUp()
        self.meta = BothMeta()
        patch = mock.patch.object(messenger, "_transport", self.meta)
        patch.start()
        self.addCleanup(patch.stop)
        self.files = use_memory_store(self)
        self.picture_url = self.url + "picture/"

    def confirm_picture(self, listed=None, key="key-00000001", text="Sale", image=None, client=None, url=None,
                        **fields):
        listed = listed or self.audience()
        data = {"list_id": listed["list_id"], "request_id": key, "image": upload() if image is None else image}
        if text is not None:
            data["text"] = text
        if "only" not in fields:
            fields.setdefault("all_except", [])
        data.update({name: json.dumps(value) for name, value in fields.items()})
        return (client or self.client).post(url or self.picture_url, data=data, secure=True, HTTP_ORIGIN=ORIGIN)

    def start_picture(self, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.confirm_picture(**kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return InquiryBroadcast.objects.get(public_id=response.json()["id"])

    def pictures(self, row):
        return list(row.recipients.order_by("position").values_list("state", "reason", "picture_state"))

    def nothing_stored(self):
        self.assertEqual((InquiryMessageImage.objects.count(), self.files.files), (0, {}))

    def counts_add_up(self, row):
        data = self.client.get(self.url + f"{row.public_id}/", secure=True).json()
        self.assertEqual(data["sent"] + data["skipped"] + data["failed"] + data["waiting"] + data["not_sent"],
                         data["size"], data)
        return data

    def age(self, seconds=120):
        """Every claim is this old, as if the picture's answer had never come."""
        from apps.inquiries.models import InquiryBroadcastRecipient
        InquiryBroadcastRecipient.objects.filter(state="sending").update(
            claimed_at=timezone.now() - timedelta(seconds=seconds))
