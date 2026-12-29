"""A picture's file goes after every real caller that deletes its message or broadcast (z8uq9n1h19, plan 10.5).
Each test runs the caller itself; Meta and the private file store are fakes, and everything is made up."""
import io
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, transaction
from django.db.models.signals import post_delete, pre_delete
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.common import retention as common_retention
from apps.common.test_data_deletion import delete_member
from apps.inquiries import messenger_inbox, pictures, retention
from apps.inquiries.models import (
    InquiryBroadcast, InquiryConversation, InquiryMessage, InquiryMessageImage,
)
from apps.inquiries.tests.picture_base import PictureCase
from apps.members import retention as member_retention
from apps.members.models import Member
from apps.sites.models import Site

NUMBER = "+639171234567"


@override_settings(RETENTION_ENABLED=True)
class DeletionTests(PictureCase):
    def reply_with_picture(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.send_picture().json()["state"], "sent")
        return InquiryMessageImage.objects.get()

    def assert_gone(self):
        self.assertEqual((InquiryMessageImage.objects.count(), self.files.files), (0, {}))

    def run_caller(self, caller):
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                return caller()

    def sms_conversation(self, **fields):
        return InquiryConversation.objects.create(
            site=self.site, provider=InquiryConversation.SMS, contact_mobile=NUMBER, stores_history=True,
            external_id="sm_" + "a" * 24, **fields)

    def broadcast(self, **fields):
        message, key = self.picture_message(self.conversation)
        image = InquiryMessageImage.objects.get(message=message)
        InquiryMessageImage.objects.filter(pk=image.pk).update(message=None)
        values = {"request_id": "req-00000001", "state": InquiryBroadcast.FINISHED, "image": image, **fields}
        return InquiryBroadcast.objects.create(
            site=self.site, created_by=self.site.account, connection=self.row,
            page_id=self.row.external_page_id, text="", **values)

    def test_old_messages(self):
        self.reply_with_picture()
        InquiryConversation.objects.update(last_message_at=timezone.now() - timedelta(days=181))
        with self.captureOnCommitCallbacks(execute=True):
            report = common_retention.run_all(only=["inquiry_messages"])
        self.assertEqual(report.errors, {})
        self.assert_gone()

    def test_blank_inquiries_of_a_disposed_store(self):
        self.reply_with_picture()
        self.broadcast()
        self.run_caller(lambda: retention.blank_inquiries(Site.objects.filter(pk=self.site.pk)))
        self.assert_gone()

    def test_metas_data_deletion(self):
        self.reply_with_picture()
        self.broadcast()
        with mock.patch.object(messenger_inbox, "unsubscribe_row"):
            self.run_caller(lambda: messenger_inbox.erase_user("fbuser-1"))
        self.assert_gone()

    @override_settings(MEMBERS_ENABLED=True)
    def test_members_retention_removing_a_member(self):
        member = Member.objects.create(site=self.site, mobile=NUMBER)
        self.picture_message(self.sms_conversation())
        self.run_caller(lambda: member_retention.blank_members(
            Site.objects.filter(pk=self.site.pk), only_member=member, ignore_switch=True))
        self.assert_gone()

    def test_test_data_deletion(self):
        member = Member.objects.create(site=self.site, mobile=NUMBER)
        self.picture_message(self.sms_conversation(member=member))
        self.run_caller(lambda: delete_member(member))
        self.assert_gone()

    @override_settings(SMS_GATEWAY_ENABLED=True)
    def test_sms_inbox_delete(self):
        get_user_model().objects.create_user(username="ana", password=None, is_staff=True)
        self.picture_message(self.sms_conversation())
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(NUMBER + "\n")), self.captureOnCommitCallbacks(execute=True):
            call_command("sms_inbox_delete", actor="ana", confirm=True, stdout=out, stderr=io.StringIO())
        self.assertIn("Deleted:", out.getvalue())
        self.assert_gone()

    def test_an_old_broadcast_takes_its_picture(self):
        self.broadcast(created_at=timezone.now() - timedelta(days=181))
        with self.captureOnCommitCallbacks(execute=True):
            report = common_retention.run_all(only=["inquiry_broadcasts"])
        self.assertEqual(report.errors, {})
        self.assert_gone()

    def test_removing_one_customer_keeps_a_broadcasts_picture(self):
        self.broadcast()
        self.run_caller(lambda: InquiryMessage.objects.all().delete())
        self.assertEqual((InquiryMessageImage.objects.count(), len(self.files.files)), (1, 1))

    def test_a_rolled_back_deletion_keeps_the_file(self):
        self.reply_with_picture()
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(ZeroDivisionError), transaction.atomic():
                InquiryMessage.objects.all().delete()
                self.assertEqual(len(self.files.files), 1)  # nothing goes before the commit
                1 / 0
        self.assertEqual((InquiryMessageImage.objects.exclude(message=None).count(), len(self.files.files)), (1, 1))

    def test_a_failing_store_never_breaks_the_deletion_and_the_daily_rule_tries_again(self):
        self.reply_with_picture()
        self.files.fail = {"delete"}
        self.run_caller(lambda: retention.blank_inquiries(Site.objects.filter(pk=self.site.pk)))
        self.assertFalse(InquiryMessage.objects.exists())
        self.assertEqual((InquiryMessageImage.objects.filter(message=None).count(), len(self.files.files)), (1, 1))
        later = timezone.now() + timedelta(hours=2)
        with self.captureOnCommitCallbacks(execute=True):
            common_retention.run_all(now=later, only=["inquiry_pictures"])
        self.assertEqual(InquiryMessageImage.objects.count(), 1)  # still failing: kept
        self.files.fail = set()
        with self.captureOnCommitCallbacks(execute=True):
            report = common_retention.run_all(now=later, only=["inquiry_pictures"])
        self.assertEqual((report.counts, report.errors), ({"inquiry_pictures": 1}, {}))
        self.assert_gone()

    def test_the_daily_rule_takes_abandoned_uploads_after_an_hour_and_waits_for_its_switch(self):
        self.picture_message(self.conversation)
        InquiryMessageImage.objects.update(message=None)
        later = timezone.now() + timedelta(hours=2)
        with self.captureOnCommitCallbacks(execute=True):
            common_retention.run_all(only=["inquiry_pictures"])  # too fresh
            with override_settings(RETENTION_ENABLED=False):
                common_retention.run_all(now=later, only=["inquiry_pictures"])
            common_retention.run_all(now=later, dry_run=True, only=["inquiry_pictures"])
        self.assertEqual(len(self.files.files), 1)
        with self.captureOnCommitCallbacks(execute=True):
            common_retention.run_all(now=later, only=["inquiry_pictures"])
        self.assert_gone()

    def test_quiet_while_0015_is_not_applied(self):
        """The picture jobs do nothing when the schema check says no. The column is really there in this test, so
        it does not show that deleting a message works without it: disposal and Meta's data deletion need 0015
        (docs/runbooks/inquiries.md)."""
        self.reply_with_picture()
        absent = lambda: False  # noqa: E731
        with mock.patch.object(pictures, "picture_schema_exists", absent), \
                mock.patch.object(retention, "picture_schema_exists", absent), \
                mock.patch.object(pictures.InquiryMessageImage.objects, "using", side_effect=AssertionError):
            self.assertEqual(pictures.discard([1]), 0)
            self.assertEqual(pictures.settle_dead_replies(), 0)
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                report = common_retention.run_all(only=["inquiry_pictures", "inquiry_messages"])
                InquiryMessage.objects.all().delete()
            self.assertEqual((report.errors, len(callbacks)), ({}, 0))
        self.assertEqual(len(self.files.files), 1)

    def test_deleting_500_picture_messages_takes_a_bounded_number_of_queries(self):
        def make(start):
            for n in range(500):
                message = InquiryMessage.objects.create(
                    site=self.site, conversation=self.conversation, direction="out", sender_kind="owner", body="",
                    attachment_types="image")
                key = f"inquiries/messenger-images/site-{self.site.pk}/{start + n:032x}.png"
                self.files.files[key] = b"x"
                InquiryMessageImage.objects.create(
                    site=self.site, message=message, storage_key=key, content_type="image/png", size=1, width=1,
                    height=1)

        def count():
            with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
                InquiryMessage.objects.filter(attachment_types="image").delete()
            return len(queries)

        make(0)
        for signal in pre_delete, post_delete:
            for name in "message", "broadcast", "done_InquiryMessage", "done_InquiryBroadcast":
                signal.disconnect(sender=InquiryMessage if "essage" in name else InquiryBroadcast,
                                  dispatch_uid=f"inquiry_picture_{name}")
        try:
            before = count()
        finally:
            pictures.connect()
        InquiryMessageImage.objects.all().delete()
        self.files.files.clear()
        make(1000)
        after = count()
        print(f"\nqueries to delete 500 picture messages: {before} without the clean-up, {after} with it")
        self.assert_gone()
        self.assertLessEqual(after - before, 10)
