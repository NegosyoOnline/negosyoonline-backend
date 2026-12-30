"""A Messenger picture through the Santé/TWCako dashboard (z8uq9n1h19): the dash's answers behind the owner gate,
as the site's Account. The service's own rules are tested in apps/inquiries/tests/test_picture.py."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.inquiries import limiter, messenger
from apps.inquiries.models import InquiryConversation, InquiryMessageImage, InquiryReply
from apps.inquiries.tests.picture_base import PictureMeta, upload, use_memory_store
from apps.members import sessions
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_inbox import BASE, HOST, SECRET, OwnerInboxCase


@override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True)
class OwnerPictureTests(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        self.meta = PictureMeta()
        for target, name, value in ((messenger, "_transport", self.meta), (limiter, "acquire", lambda pk: True)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.files = use_memory_store(self)
        self.row = self.ready()
        at = timezone.now() - timedelta(hours=1)
        self.conversation = InquiryConversation.objects.create(
            site=self.site, connection=self.row, provider=InquiryConversation.MESSENGER, psid="psid-1",
            page_id=self.row.external_page_id, external_id="fm_" + "1" * 24, stores_history=True,
            last_inbound_at=at, last_message_at=at,
        )
        self.tail = f"inquiries/conversations/{self.conversation.external_id}/"

    def send_picture(self, token=None, key="pic-key-0001"):
        data = {"host": HOST, "token": self.token if token is None else token, "idempotency_key": key,
                "image": upload()}
        return self.client.post(BASE + self.tail + "reply-image/", data, secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def test_the_owner_sends_reads_and_opens_a_picture(self):
        response = self.send_picture()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["state"], len(self.meta.sends)), ("sent", 1))
        image = InquiryMessageImage.objects.get()
        thread = self.o(self.tail).json()
        self.assertEqual((thread["messages"][-1]["image_id"], thread["messenger_image_available"]),
                         (image.public_id, True))
        shown = self.o(f"inquiries/messenger/images/{image.public_id}/")
        self.assertEqual((shown.status_code, shown.content, shown["Cache-Control"], shown["X-Content-Type-Options"]),
                         (200, self.files.files[image.storage_key], "no-store", "nosniff"))
        self.assertNotIn(image.storage_key, thread.__repr__())
        self.assertEqual(InquiryReply.objects.get().author, self.site.account)

    def test_a_distributor_cannot_open_or_send(self):
        self.send_picture()
        image = InquiryMessageImage.objects.get()
        token = sessions.create_session(self.site, self.buyer)[1]
        response = self.send_picture(token=token, key="pic-key-0002")
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        response = self.o(f"inquiries/messenger/images/{image.public_id}/", token=token)
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual((len(self.meta.sends), len(self.files.files)), (1, 1))

    def test_uploads_are_limited_per_account(self):
        with mock.patch("apps.members.api_owner_inbox.inbox.PICTURE_LIMIT", 1):
            self.assertEqual(self.send_picture().status_code, 200)
            response = self.send_picture(key="pic-key-0002")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (429, "rate_limited"))

    def test_a_picture_read_has_its_own_hourly_count(self):
        self.send_picture()
        url = f"inquiries/messenger/images/{InquiryMessageImage.objects.get().public_id}/"
        account = self.site.account.pk
        cache.delete(f"throttle:inq-read:{account}")
        self.assertEqual(self.o(url).status_code, 200)
        self.assertIsNone(cache.get(f"throttle:inq-read:{account}"))
        cache.set(f"throttle:inq-read:{account}", 10_000, 3600)  # the Inbox's reads are used up
        self.assertEqual(self.o(url).status_code, 200)
        with mock.patch("apps.members.api_owner_inbox.inbox.PICTURE_READ_LIMIT", 2):
            self.assertEqual([self.o(url).status_code for _ in range(2)], [429, 429])  # two reads are already counted
