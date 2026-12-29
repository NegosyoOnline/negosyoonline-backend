"""The picture of a broadcast that has been sent, through every real caller that deletes (z8uq9n1h19, plan 10.5),
and the pack test-order command with a picture message. Meta and the private store are fakes."""
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.billing.tests.base import make_live_subscription
from apps.common import retention as common_retention
from apps.inquiries import messenger_inbox, retention
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryConversation, InquiryMessage, InquiryMessageImage,
)
from apps.inquiries.tests.broadcast_picture_base import PictureBroadcastCase
from apps.inquiries.tests.picture_base import PictureCase
from apps.members.models import Member
from apps.pack.tests.owner_base import make_order
from apps.sites.models import Site


@override_settings(RETENTION_ENABLED=True)
class SentBroadcastDeletionTests(PictureBroadcastCase):
    def setUp(self):
        super().setUp()
        self.conversation = self.person(1)
        self.row_sent = self.start_picture()
        self.drain(self.row_sent)
        self.assertEqual(self.row_sent.sent, 1)

    def run_it(self, caller):
        with self.captureOnCommitCallbacks(execute=True):
            return caller()

    def test_old_messages_leaves_the_broadcasts_picture(self):
        InquiryConversation.objects.update(last_message_at=timezone.now() - timedelta(days=181))
        report = self.run_it(lambda: common_retention.run_all(only=["inquiry_messages"]))
        self.assertEqual((report.errors, InquiryMessage.objects.count()), ({}, 0))
        self.assertEqual((InquiryMessageImage.objects.count(), len(self.files.files)), (1, 1))
        self.assertEqual(InquiryBroadcastRecipient.objects.get().picture_message, None)

    def test_blank_inquiries_of_a_disposed_store(self):
        self.run_it(lambda: retention.blank_inquiries(Site.objects.filter(pk=self.site.pk)))
        self.assertFalse(InquiryBroadcast.objects.exists())
        self.nothing_stored()

    def test_metas_data_deletion(self):
        with mock.patch.object(messenger_inbox, "unsubscribe_row"):
            self.run_it(lambda: messenger_inbox.erase_user("fbuser-1"))
        self.assertFalse(InquiryBroadcast.objects.exists())
        self.nothing_stored()


@override_settings(APP_ENVIRONMENT="staging", PACK_ENABLED=True, MEMBERS_ENABLED=True, BILLING_ENABLED=True)
class PackTestOrderTests(PictureCase):
    def test_the_command_removes_the_picture_message_its_file_and_its_row(self):
        site = make_live_subscription(email="pack@example.test", name="pack-store").site
        order, _ = make_order(site)
        member = order.member
        conversation = InquiryConversation.objects.create(
            site=site, member=member, provider=InquiryConversation.SMS, contact_mobile="+639171234567",
            stores_history=True, external_id="sm_" + "b" * 24)
        _, key = self.picture_message(conversation)
        with self.captureOnCommitCallbacks(execute=True):
            call_command("pack_delete_test_order", "--site", site.public_id, "--order", order.order_number,
                         "--apply", stdout=StringIO())
        self.assertFalse(Member.objects.filter(pk=member.pk).exists())
        self.assertEqual(InquiryMessageImage.objects.filter(storage_key=key).count(), 0)
        self.assertNotIn(key, self.files.files)
