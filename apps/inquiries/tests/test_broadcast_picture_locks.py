"""Races of a picture broadcast, with real connections (z8uq9n1h19). PostgreSQL only; Meta and the private store
are fakes."""
import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.common.errors import ApiError
from apps.inquiries import broadcast, broadcast_schedule, crypto, limiter, messenger
from apps.inquiries.models import (
    InquiryBroadcast, InquiryConnection, InquiryConversation, InquiryMessage, InquiryMessageImage,
)
from apps.inquiries.tests.base import KEY, switched_on
from apps.inquiries.tests.broadcast_picture_base import IMAGE_ON, BothMeta
from apps.inquiries.tests.picture_base import picture, upload, use_memory_store
from apps.inquiries.tests.test_broadcast import BROADCAST_ON
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, messenger_on
from apps.sites.tests.base import make_account, make_site
from apps.sites.tests.test_concurrency import run_together


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@switched_on
@messenger_on
@BROADCAST_ON
@IMAGE_ON
class PictureBroadcastRaceTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.account = make_account()
        self.site = make_site(self.account, "race-bcp", "Race Picture Broadcast")
        with override_settings(INQUIRIES_CREDENTIALS_KEY=KEY):
            self.row = InquiryConnection.objects.create(
                site=self.site, provider="messenger", status="active", external_page_id=PAGE_A,
                token_encrypted=crypto.encrypt(PAGE_TOKEN))
        now = timezone.now()
        self.people = [InquiryConversation.objects.create(
            site=self.site, connection=self.row, provider="messenger", psid=f"psid-{n}", page_id=PAGE_A,
            external_id=f"fm_{n:024d}", stores_history=True, last_inbound_at=now - timedelta(hours=5 - n),
            last_message_at=now) for n in range(1, 4)]
        self.meta = BothMeta()
        for target in (
            mock.patch.object(messenger, "_transport", self.meta),
            mock.patch.object(limiter, "acquire_bulk", lambda pk: True),
            mock.patch("apps.inquiries.tasks.broadcast_drain.delay"),
            mock.patch("apps.inquiries.profile.schedule"),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.files = use_memory_store(self)

    def send_now(self):
        listed = broadcast.audience(self.site)
        data = broadcast.create(
            self.site, self.account, list_id=listed["list_id"], request_id="key-00000001", text="Sale",
            all_except=[], upload=upload(), picture=True)[0]
        return InquiryBroadcast.objects.get(public_id=data["id"])

    def scheduled(self):
        data = broadcast_schedule.create(
            self.site, self.account, request_id="sch-00000001", text="Sale", upload=upload(), picture=True,
            scheduled_at=(timezone.now() + timedelta(minutes=20)).isoformat())[0]
        return InquiryBroadcast.objects.get(public_id=data["id"])

    def one_file(self, row):
        row.refresh_from_db()
        self.assertEqual(InquiryMessageImage.objects.get().pk, row.image_id)
        self.assertEqual(len(self.files.files), 1)

    def test_two_runs_without_the_cache_lock_send_each_person_one_picture_and_one_text(self):
        row = self.send_now()
        with mock.patch.object(broadcast.cache, "add", return_value=True), \
                mock.patch.object(broadcast._RunLock, "refresh", return_value=True):
            run_together(lambda: broadcast.drain(row.pk), lambda: broadcast.drain(row.pk))
        for _ in range(3):
            broadcast.drain(row.pk)
        for kind in ("attachment", "text"):
            self.assertEqual(sorted(s["psid"] for s in self.meta.sends if kind in s),
                             ["psid-1", "psid-2", "psid-3"], kind)
        row.refresh_from_db()
        self.assertEqual((row.state, row.sent, row.failed), ("finished", 3, 0))
        self.assertEqual(InquiryMessage.objects.filter(direction="out").count(), 6)

    def test_cancel_against_the_start_ends_one_way(self):
        for attempt in range(4):
            with self.subTest(attempt=attempt):
                InquiryBroadcast.objects.all().delete()
                self.files.files.clear()
                row = self.scheduled()
                InquiryBroadcast.objects.filter(pk=row.pk).update(scheduled_at=timezone.now())

                def cancel():
                    try:
                        return broadcast_schedule.cancel(self.site, self.account, row.public_id)
                    except ApiError as error:
                        return error

                result = run_together(cancel, broadcast_schedule.start_due)[0]
                row.refresh_from_db()
                if row.state == "cancelled":
                    self.assertEqual((row.image_id, row.recipients.count(), len(self.files.files)), (None, 0, 0))
                else:
                    self.assertEqual((row.state, result.code), ("waiting", "already_started"))
                    self.one_file(row)

    def test_replacing_the_picture_against_the_start_keeps_exactly_one_file(self):
        for attempt in range(4):
            with self.subTest(attempt=attempt):
                InquiryBroadcast.objects.all().delete()
                self.files.files.clear()
                row = self.scheduled()
                InquiryBroadcast.objects.filter(pk=row.pk).update(scheduled_at=timezone.now())

                def replace():
                    try:
                        return broadcast_schedule.set_picture(
                            self.site, self.account, row.public_id, upload(picture(color=(1, 2, 3))), {})
                    except ApiError as error:
                        return error

                result = run_together(replace, broadcast_schedule.start_due)[0]
                row.refresh_from_db()
                self.one_file(row)
                if isinstance(result, ApiError):
                    self.assertEqual((result.code, row.state), ("already_started", "waiting"))

    def test_two_replaces_at_once_leave_one_file(self):
        row = self.scheduled()
        run_together(*(lambda c=c: broadcast_schedule.set_picture(
            self.site, self.account, row.public_id, upload(picture(color=c)), {}) for c in ((1, 2, 3), (3, 2, 1))))
        self.one_file(row)

    def test_stop_during_the_picture_call_does_not_wait_and_no_text_goes(self):
        row = self.send_now()

        def stop_elsewhere(send):
            def stop():
                try:
                    broadcast.stop(self.site, self.account, row.public_id)
                finally:
                    connection.close()

            thread = threading.Thread(target=stop)
            thread.start()
            thread.join(10)
            self.assertFalse(thread.is_alive())  # no lock is held while Meta is being called

        self.meta.script = [stop_elsewhere]
        broadcast.drain(row.pk)
        row.refresh_from_db()
        self.assertEqual(self.meta.calls, ["upload", "picture"])
        self.assertEqual((row.state, row.sent, row.failed), ("stopped", 0, 1))
        self.assertEqual(row.recipients.get(position=0).reason, "text_not_sent")
