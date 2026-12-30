"""A picture reply reached from two connections at once (z8uq9n1h19). Needs real row locks, so PostgreSQL only.
Meta and the private store are fakes."""
import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.core.cache import cache
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.inquiries import crypto, limiter, messenger, messenger_inbox, pictures
from apps.inquiries.models import (
    InquiryConnection, InquiryConversation, InquiryMessage, InquiryMessageImage, InquiryReply,
)
from apps.inquiries.tests.base import KEY, switched_on
from apps.inquiries.tests.picture_base import PICTURE_ON, PictureMeta, upload, use_memory_store
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, event, messenger_on
from apps.sites.tests.base import make_account, make_site
from apps.sites.tests.test_concurrency import run_together


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@switched_on
@messenger_on
@PICTURE_ON
class PictureRaceTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.account = make_account()
        self.site = make_site(self.account, "race-pic", "Race Picture")
        with override_settings(INQUIRIES_CREDENTIALS_KEY=KEY):
            self.row = InquiryConnection.objects.create(
                site=self.site, provider="messenger", status="active", external_page_id=PAGE_A,
                token_encrypted=crypto.encrypt(PAGE_TOKEN))
        now = timezone.now()
        self.conversation = InquiryConversation.objects.create(
            site=self.site, connection=self.row, provider="messenger", psid="psid-1", page_id=PAGE_A,
            external_id="fm_" + "1" * 24, stores_history=True, last_inbound_at=now - timedelta(hours=1),
            last_message_at=now)
        self.meta = PictureMeta()
        for target in (
            mock.patch.object(messenger, "_transport", self.meta),
            mock.patch.object(limiter, "acquire", lambda pk: True),
            mock.patch("apps.inquiries.profile.schedule"),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.files = use_memory_store(self)

    def reply(self):
        return messenger_inbox.reply_picture(self.site, self.account, self.conversation, upload(), "pic-key-0001")

    def test_one_key_twice_at_once_sends_once_and_keeps_one_file(self):
        results = run_together(self.reply, self.reply)
        self.assertEqual(len(self.meta.sends), 1, results)
        self.assertEqual((len(self.files.files), InquiryMessageImage.objects.count(), InquiryReply.objects.count(),
                          InquiryMessage.objects.count()), (1, 1, 1, 1))

    def test_the_echo_and_a_lost_answer_at_once_end_sent(self):
        self.meta.script = [TimeoutError()]
        with mock.patch.object(pictures, "finish_reply"):  # the call is over; its result is saved below
            self.reply()
        row = InquiryReply.objects.get()
        tag = pictures.tag_of(InquiryMessageImage.objects.get())
        run_together(
            lambda: pictures.finish_reply(row.pk, "provider_down"),
            lambda: pictures.echo(self.row, "psid-1", "m_pic_1", tag))
        row.refresh_from_db()
        message = InquiryMessage.objects.get()
        self.assertEqual((row.state, message.delivery_state, message.external_id), ("sent", "sent", "m_pic_1"))

    def test_an_untagged_echo_committed_by_another_connection_takes_the_picture(self):
        real = pictures._held
        seen = []

        def late(*args):
            found = real(*args)
            if not seen:  # the other connection commits its row just after this one looked for it
                seen.append(1)

                def other():
                    InquiryMessage.objects.create(
                        site=self.site, conversation=self.conversation, direction="out", sender_kind="owner",
                        body="", external_id="m_pic_1")
                    connections.close_all()

                thread = threading.Thread(target=other)
                thread.start()
                thread.join(10)
            return found

        with mock.patch.object(pictures, "_held", late):
            self.reply()
        self.assertEqual(InquiryReply.objects.get().state, "sent")
        message = InquiryMessage.objects.get()
        self.assertEqual((message.external_id, message.picture is not None), ("m_pic_1", True))
