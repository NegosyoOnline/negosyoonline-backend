"""The check before each bulk text of a fraternity site (apps/fraternity/sms_recheck.py). Live
sending is not built, so these tests make the batch rows themselves and use a fake phone."""
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.utils import timezone

from apps.fraternity import sms_recheck
from apps.fraternity.models import SUSPENDED, FraternityProfile
from apps.inquiries import store_bulk
from apps.inquiries.models import InquirySmsOptOut, InquirySmsSettings
from apps.members.models import UNVERIFIED, Member
from apps.notifications import sms
from apps.notifications.models import SmsDevice, SmsMessage, StoreBulkBatch, StoreBulkRecipient
from apps.notifications.tests.base import gateway_on, make_phone, online_phone

from .base import FraternityTestCase

DAY = datetime(2026, 11, 24, 10, 0, tzinfo=ZoneInfo("Asia/Manila"))
TEXT = "Reunion on Saturday at 6 PM. See you there."


@gateway_on
@override_settings(INQUIRY_SMS_ENABLED=True, SMS_SITE_LINES_ENABLED=True, STORE_BULK_SMS_ENABLED=True)
class RecheckTests(FraternityTestCase):
    def setUp(self):
        super().setUp()
        line = mock.patch.object(sms, "site_has_line", return_value=True)
        line.start()
        self.addCleanup(line.stop)
        self.platform = online_phone(forwards_incoming=True)
        self.own = make_phone("clan-line", "token-clan", site=self.site)
        InquirySmsSettings.objects.create(site=self.site, enabled=True)
        self.brother = self.person(sms_opt_in=True)

    def batch(self, *people):
        """A batch as a live hand-off would make it, each number as it was then."""
        people = people or (self.brother,)
        batch = StoreBulkBatch.objects.create(
            site=self.site, created_by=self.site.account, request_id="req-clan", text=TEXT,
            audience=StoreBulkBatch.ALL, size=len(people))
        for i, profile in enumerate(people):
            StoreBulkRecipient.objects.create(
                batch=batch, position=i, name=profile.full_name, mobile=profile.member.mobile,
                member_ref=profile.member_id)
        return batch

    def feed(self, times=1):
        for _ in range(times):
            store_bulk.feed(self.site, DAY)
            SmsMessage.objects.filter(status=SmsMessage.Status.QUEUED).update(status=SmsMessage.Status.SENT)

    def assert_refused(self, batch, reason):
        self.feed(2)
        recipient = batch.recipients.get()
        self.assertEqual((recipient.state, recipient.reason), (StoreBulkRecipient.NOT_SENT, reason))
        self.assertFalse(SmsMessage.objects.exists())

    def test_a_member_who_passes_gets_exactly_one_text(self):
        batch = self.batch()
        self.feed(3)
        message = SmsMessage.objects.get()
        self.assertEqual((message.recipient, message.site_id), (self.brother.member.mobile, self.site.pk))
        self.assertTrue(SmsMessage.objects.filter(sms.claimable(self.own)).exists())
        self.assertFalse(SmsMessage.objects.filter(sms.claimable(self.platform)).exists())
        self.assertEqual(batch.recipients.get().state, StoreBulkRecipient.SENT)

    def test_suspended_after_the_batch_was_made(self):
        batch = self.batch()
        FraternityProfile.objects.filter(pk=self.brother.pk).update(status=SUSPENDED)
        self.assert_refused(batch, "suspended")

    def test_deactivated_after_the_batch_was_made(self):
        batch = self.batch()
        Member.objects.filter(pk=self.brother.member_id).update(deactivated_at=timezone.now())
        self.assert_refused(batch, "suspended")

    def test_opted_out_of_texts_after_the_batch_was_made(self):
        batch = self.batch()
        FraternityProfile.objects.filter(pk=self.brother.pk).update(sms_opt_in=False)
        self.assert_refused(batch, "not_opted_in")

    def test_a_changed_mobile(self):
        batch = self.batch()
        Member.objects.filter(pk=self.brother.member_id).update(mobile="+639175550999")
        self.assert_refused(batch, "number_changed")

    def test_a_mobile_no_longer_verified(self):
        batch = self.batch()
        Member.objects.filter(pk=self.brother.member_id).update(mobile_state=UNVERIFIED)
        self.assert_refused(batch, "no_confirmed_mobile")

    def test_a_mobile_that_is_not_philippine(self):
        Member.objects.filter(pk=self.brother.member_id).update(mobile="+14155550100")
        self.brother.member.refresh_from_db()
        self.assert_refused(self.batch(), "not_philippine")

    def test_stop_after_the_batch_was_made(self):
        batch = self.batch()
        InquirySmsOptOut.objects.create(site=self.site, mobile=self.brother.member.mobile)
        self.assert_refused(batch, "opted_out")

    def test_no_longer_a_member(self):
        batch = self.batch()
        FraternityProfile.objects.filter(pk=self.brother.pk).delete()
        self.assert_refused(batch, "member_removed")

    def test_a_member_of_another_fraternity_is_never_texted(self):
        self.assert_refused(self.batch(self.person(self.other_site, sms_opt_in=True)), "member_removed")

    def test_with_the_own_phone_gone_no_other_phone_carries_the_text(self):
        batch = self.batch()
        SmsDevice.objects.filter(pk=self.own.pk).update(is_active=False)
        self.assertEqual(sms.bulk_phone(self.site), self.platform)  # the store rule alone would use it
        self.assertEqual(store_bulk.feed_platform(self.platform, DAY), 1)
        self.assert_refused(batch, sms_recheck.NO_OWN_PHONE)

    def test_a_check_that_fails_sends_nothing(self):
        batch = self.batch()
        broken = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.dict(store_bulk._RECHECKS, {"fraternity": broken}), self.assertLogs(store_bulk.logger, "ERROR"):
            self.assert_refused(batch, "not_sent")
        broken.assert_called_once()

    def test_a_refused_member_does_not_stop_the_next_one(self):
        second = self.person(sms_opt_in=True)
        batch = self.batch(self.brother, second)
        FraternityProfile.objects.filter(pk=self.brother.pk).update(sms_opt_in=False)
        self.feed(3)
        self.assertEqual(list(SmsMessage.objects.values_list("recipient", flat=True)), [second.member.mobile])
        self.assertEqual(
            list(batch.recipients.order_by("position").values_list("state", flat=True)),
            [StoreBulkRecipient.NOT_SENT, StoreBulkRecipient.SENT])
