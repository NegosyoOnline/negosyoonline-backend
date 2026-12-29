"""When a Messenger broadcast is removed (BROADCAST-RETENTION-CLOCK, z8uq9n1h19): 180 days from its last
successful send; from its start if nothing was sent; from when it was made if it never started."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.common import retention as common_retention
from apps.inquiries import broadcast, retention
from apps.inquiries.models import InquiryBroadcast, InquiryConversation
from apps.inquiries.tests.test_broadcast import SLOW
from apps.inquiries.tests.test_broadcast_picture_schedule import ScheduleCase

DAY = timedelta(days=1)
LIMIT = retention.BROADCAST_RETENTION


@override_settings(RETENTION_ENABLED=True)
class ClockTests(ScheduleCase):
    def gone_at(self, row, start):
        """`row` stays until LIMIT after `start`, and goes exactly then."""
        early = start + LIMIT - timedelta(seconds=1)
        self.assertEqual(retention.old_broadcasts(early, False), 0)
        self.assertTrue(InquiryBroadcast.objects.filter(pk=row.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(retention.old_broadcasts(start + LIMIT, False), 1)
        self.assertFalse(InquiryBroadcast.objects.filter(pk=row.pk).exists())

    def test_scheduled_30_days_ahead_and_sent_counts_from_the_send_and_outlives_its_messages(self):
        conversation = self.person(1, hours=-29 * 24)  # their window is open when it starts
        row = self.scheduled(days=29)
        self.tick(row, days=29, minutes=1)
        with self.later(days=29, minutes=1):
            self.drain(row)
        self.assertEqual(row.sent, 1)
        self.assertGreater(row.progress_at, row.created_at + 28 * DAY)
        conversation.refresh_from_db()
        messages = conversation.last_message_at
        self.assertLessEqual(messages, row.progress_at)
        # at 180 days from when it was made its messages are still kept, so the broadcast is too
        self.assertEqual(retention.old_broadcasts(row.created_at + LIMIT, False), 0)
        self.gone_at(row, row.progress_at)

    def test_started_with_nothing_sent_counts_from_the_start(self):
        self.person(1, hours=-19 * 24)
        row = self.scheduled(days=19)
        self.tick(row, days=19, minutes=1)
        self.assertEqual((row.state, row.sent), ("waiting", 0))
        self.post(f"{self.url}{row.public_id}/stop/")
        row.refresh_from_db()
        self.gone_at(row, row.progress_at)

    def test_sent_now_with_nothing_sent_counts_from_when_it_was_made(self):
        self.person(1)
        row = self.start_picture()
        self.post(f"{self.url}{row.public_id}/stop/")
        row.refresh_from_db()
        self.assertIsNone(row.progress_at)
        self.gone_at(row, row.created_at)

    def test_cancelled_and_missed_count_from_when_they_were_made(self):
        cancelled = self.scheduled()
        self.cancel(cancelled)
        missed = self.scheduled(key="sch-00000002")
        self.tick(missed, hours=3)
        self.assertEqual((missed.state, missed.end_reason, missed.progress_at), ("ended", "missed", None))
        for row in (cancelled, missed):
            row.refresh_from_db()
            self.gone_at(row, row.created_at)

    def test_active_and_scheduled_rows_are_never_removed(self):
        self.person(1)
        active = self.start_picture()
        later = self.scheduled()
        InquiryBroadcast.objects.update(created_at=timezone.now() - 400 * DAY, progress_at=None)
        self.assertEqual(retention.old_broadcasts(timezone.now(), False), 0)
        self.assertEqual(InquiryBroadcast.objects.filter(pk__in=(active.pk, later.pk)).count(), 2)

    def test_a_success_recorded_after_stop_moves_the_clock(self):
        for how in ("result", "echo", "recovery"):
            with self.subTest(how=how):
                InquiryBroadcast.objects.all().delete()
                cache.clear()
                self.meta.sends.clear()
                conversation = self.person({"result": 11, "echo": 12, "recovery": 13}[how])
                row = self.start_picture(key=f"key-{how:>08}", text="Sale")

                def stop(send):
                    self.assertEqual(self.post(f"{self.url}{row.public_id}/stop/").status_code, 200)
                    if how == "echo":
                        return TimeoutError()
                    if how == "recovery":
                        self.echo(dict(send, text=""), "m_echo_recovery", attachments=[{"type": "image", "payload": {}}])
                        return TimeoutError()

                self.meta.script = [stop]
                before = timezone.now()
                if how == "recovery":
                    with mock.patch.object(broadcast, "_record", side_effect=SystemExit()), \
                            self.assertRaises(SystemExit):
                        self.drain(row)
                    cache.clear()
                    InquiryBroadcast.objects.filter(pk=row.pk).update(progress_at=None)
                    self.age()
                    broadcast._recover(row.pk, timezone.now())
                else:
                    self.drain(row)
                    if how == "echo":
                        self.echo(dict(self.meta.sends[0], text=""), "m_echo",
                                  attachments=[{"type": "image", "payload": {}}])
                row.refresh_from_db()
                self.assertEqual(row.state, "stopped")
                self.assertIsNotNone(row.progress_at, how)
                self.assertGreaterEqual(row.progress_at, before - timedelta(seconds=1))
                self.assertEqual(retention.old_broadcasts(timezone.now() + 100 * DAY, True), 0)
                InquiryConversation.objects.filter(pk=conversation.pk).update(
                    last_inbound_at=timezone.now() - 2 * DAY)  # out of the next round's audience

    def test_the_daily_run_removes_it_with_its_picture(self):
        self.person(1)
        row = self.start_picture()
        self.drain(row)
        InquiryBroadcast.objects.filter(pk=row.pk).update(progress_at=timezone.now() - LIMIT)
        with self.captureOnCommitCallbacks(execute=True):
            report = common_retention.run_all(only=["inquiry_broadcasts"])
        self.assertEqual(report.errors, {})
        self.nothing_stored()
