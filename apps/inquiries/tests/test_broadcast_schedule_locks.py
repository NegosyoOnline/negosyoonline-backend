"""Scheduled broadcast row locks (ClickUp z8uq9n1h19): the start against edit, cancel and a second tick, and the
20 limit under two creates at once. Real row locks, so PostgreSQL only."""
import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from apps.common.errors import ApiError
from apps.inquiries import broadcast, broadcast_schedule
from apps.inquiries.models import InquiryBroadcast, InquiryBroadcastRecipient
from apps.inquiries.tests import test_broadcast_locks
from apps.inquiries.tests.base import switched_on
from apps.inquiries.tests.test_broadcast import BROADCAST_ON
from apps.inquiries.tests.test_messenger import messenger_on
from apps.sites.tests.test_concurrency import run_together


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@switched_on
@messenger_on
@BROADCAST_ON
class ScheduleRaceTests(TransactionTestCase):
    setUp = test_broadcast_locks.BroadcastRaceTests.setUp

    def due_row(self, n=1, **delta):
        return InquiryBroadcast.objects.create(
            site=self.site, created_by=self.account, connection=self.row, page_id=self.row.external_page_id,
            request_id=f"sch-{n:08d}", text="T", state="scheduled",
            scheduled_at=timezone.now() + timedelta(**(delta or {"seconds": -1})))

    def against_the_start(self, change):
        """Run `change` while a start holds the row's lock, and return what it answered."""
        due = self.due_row()
        held, go, answer = threading.Event(), threading.Event(), []
        real = broadcast._end_reason

        def slow(row):
            held.set()
            go.wait(5)
            return real(row)

        def start():
            try:
                with mock.patch.object(broadcast, "_end_reason", slow):
                    broadcast_schedule.start_due()
            finally:
                connections.close_all()

        def other():
            try:
                answer.append(change(due))
            except ApiError as error:
                answer.append(error)
            finally:
                connections.close_all()

        first, second = threading.Thread(target=start), threading.Thread(target=other)
        first.start()
        self.assertTrue(held.wait(5))
        second.start()
        second.join(0.5)
        self.assertTrue(second.is_alive(), "it did not wait for the row lock")
        go.set()
        first.join(10)
        second.join(10)
        due.refresh_from_db()
        return due, answer[0]

    def test_cancel_racing_the_start_gets_409_and_the_start_wins(self):
        due, answer = self.against_the_start(
            lambda row: broadcast_schedule.cancel(self.site, self.account, row.public_id))
        self.assertEqual((answer.code, due.state, due.recipients.count()), ("already_started", "waiting", 5))

    def test_edit_racing_the_start_gets_409_and_the_text_stays(self):
        due, answer = self.against_the_start(
            lambda row: broadcast_schedule.edit(self.site, self.account, row.public_id, {"text": "Changed"}))
        self.assertEqual((answer.code, due.state, due.text), ("already_started", "waiting", "T"))

    def test_a_cancel_that_came_first_stops_the_start(self):
        due = self.due_row()
        locked, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    broadcast_schedule.cancel(self.site, self.account, due.public_id)
                    locked.set()
                    release.wait(5)
            finally:
                connections.close_all()

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(locked.wait(5))
        threading.Timer(0.5, release.set).start()
        broadcast_schedule.start_due()
        thread.join(10)
        due.refresh_from_db()
        self.assertEqual((due.state, InquiryBroadcastRecipient.objects.count()), ("cancelled", 0))

    def test_two_ticks_at_once_start_it_once(self):
        due = self.due_row()
        run_together(broadcast_schedule.start_due, broadcast_schedule.start_due)
        due.refresh_from_db()
        self.assertEqual((due.state, due.size, due.recipients.count()), ("waiting", 5, 5))

    def test_the_20_limit_holds_under_two_creates_at_once(self):
        for n in range(19):
            self.due_row(n, days=2)
        at = (timezone.now() + timedelta(days=1)).isoformat()

        def create(key):
            def call():
                try:
                    return broadcast_schedule.create(
                        self.site, self.account, request_id=key, scheduled_at=at, text="T")[1]
                except ApiError as error:
                    return error.code
            return call

        results = run_together(create("two-00000001"), create("two-00000002"))
        self.assertEqual(sorted(map(str, results)), ["True", "schedule_limit"], results)
        self.assertEqual(InquiryBroadcast.objects.filter(state="scheduled").count(), 20)

    def test_the_same_request_id_twice_at_once_makes_one_row(self):
        for n in range(19):
            self.due_row(n, days=2)
        at = (timezone.now() + timedelta(days=1)).isoformat()

        def call():
            return broadcast_schedule.create(
                self.site, self.account, request_id="same-0000001", scheduled_at=at, text="T")

        results = run_together(call, call)
        self.assertEqual(sorted(created for _, created in results), [False, True], results)
        self.assertEqual(results[0][0]["id"], results[1][0]["id"])
