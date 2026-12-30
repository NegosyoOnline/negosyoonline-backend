"""The owner routes of a picture broadcast, by their real URLs (z8uq9n1h19). The service's rules are tested in
apps/inquiries/tests/test_broadcast_picture*.py."""
import json
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from apps.inquiries.models import InquiryBroadcast, InquiryMessageImage
from apps.inquiries.tests.picture_base import upload, use_memory_store
from apps.inquiries.tests.test_picture_review import bodies
from apps.members.tests.test_owner_broadcast import BASE, OwnerBroadcastCase
from apps.members.tests.test_owner_inbox import BASE as OWNER_BASE, BEN_HOST, HOST, SECRET

SCHEDULED = BASE + "scheduled/"


@override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True)
class OwnerPictureBroadcastTests(OwnerBroadcastCase):
    def setUp(self):
        super().setUp()
        self.files = use_memory_store(self)

    def multipart(self, tail, token=None, host=HOST, **fields):
        """As `o`, with the same fields sent as form fields beside a file."""
        body = {"host": host, "token": self.token if token is None else token, "image": upload(), **fields}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                OWNER_BASE + tail, body, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                HTTP_X_REAL_IP="198.51.100.200")

    def at(self):
        return (timezone.now() + timedelta(days=1)).isoformat()

    def test_send_now_schedule_replace_remove_and_cancel(self):
        listed = self.listed()
        refs = json.dumps([])
        sent = self.multipart(
            BASE + "picture/", list_id=listed["list_id"], request_id="key-00000001", text="Hi", all_except=refs)
        self.assertEqual(sent.status_code, 201, sent.content)
        self.assertIsNotNone(sent.json()["image_id"])
        added = self.multipart(SCHEDULED + "add-picture/", request_id="sch-00000001", scheduled_at=self.at())
        self.assertEqual(added.status_code, 201, added.content)
        broadcast_id = added.json()["id"]
        replaced = self.multipart(SCHEDULED + broadcast_id + "/picture/", text="Words")
        self.assertEqual((replaced.status_code, replaced.json()["text"]), (200, "Words"), replaced.content)
        self.assertNotEqual(replaced.json()["image_id"], added.json()["image_id"])
        with self.captureOnCommitCallbacks(execute=True):
            removed = self.o(SCHEDULED + broadcast_id + "/update/", remove_picture=True)
        self.assertEqual((removed.status_code, removed.json()["image_id"]), (200, None), removed.content)
        self.assertEqual(self.o(SCHEDULED + broadcast_id + "/cancel/").status_code, 200)
        self.assertEqual((InquiryMessageImage.objects.count(), len(self.files.files)), (1, 1))
        self.assertTrue(self.o(BASE + "latest/").json()["messenger_image_available"])

    def test_only_the_owner_of_this_store_and_another_store_is_404(self):
        added = self.multipart(SCHEDULED + "add-picture/", request_id="sch-00000001", scheduled_at=self.at())
        broadcast_id = added.json()["id"]
        _, ben_token = self.ben()
        for who in ({"token": self.buyer_token}, {"token": ben_token}, {"host": BEN_HOST}):
            for tail in (BASE + "picture/", SCHEDULED + "add-picture/", SCHEDULED + broadcast_id + "/picture/"):
                response = self.multipart(tail, **who)
                self.assertEqual(response.status_code, 404, (tail, who, response.content))
        response = self.multipart(SCHEDULED + broadcast_id + "/picture/", token=ben_token, host=BEN_HOST)
        self.assertEqual(response.status_code, 404)
        self.assertEqual((InquiryMessageImage.objects.count(), InquiryBroadcast.objects.count()), (1, 1))

    def test_a_body_that_cannot_be_read_is_400_on_every_upload_route(self):
        self.client.raise_request_exception = False
        for tail in ("inquiries/conversations/fm_1/reply-image/", BASE + "picture/", SCHEDULED + "add-picture/",
                     SCHEDULED + "ibc_" + "a" * 20 + "/picture/"):
            for name, kind, body in bodies():
                with self.subTest(tail=tail, name=name):
                    response = self.client.generic(
                        "POST", OWNER_BASE + tail, body, content_type=kind, secure=True,
                        HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
                    self.assertEqual((response.status_code, response.json()["error"]["code"]),
                                     (400, "invalid_request"), response.content)
