"""Scheduled Messenger broadcast, text only (ClickUp z8uq9n1h19, plan section 1). Meta is faked at
`messenger._transport`; every name, id and text is made up."""
import base64
import json
from datetime import timedelta
from unittest import mock
from urllib.parse import urlencode

from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.test_reviewer_signin import ReviewerCase
from apps.inquiries import broadcast, broadcast_schedule, retention, tasks
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryConnection, InquiryConversation,
)
from apps.inquiries.tests.test_broadcast import TEXT, BroadcastCase
from apps.inquiries.tests.test_messenger import PAGE_B

Recipient = InquiryBroadcastRecipient


class ScheduleCase(BroadcastCase):
    def setUp(self):
        super().setUp()
        self.base = self.url + "scheduled/"

    def when(self, **delta):
        return (timezone.now() + timedelta(**(delta or {"minutes": 20}))).isoformat()

    def schedule(self, key="sch-00000001", text=TEXT, at=None, **delta):
        return self.post(self.base, {"request_id": key, "scheduled_at": at or self.when(**delta), "text": text})

    def scheduled(self, **kwargs):
        response = self.schedule(**kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return InquiryBroadcast.objects.get(public_id=response.json()["id"])

    def tick(self, row=None, **delta):
        with self.later(**(delta or {"minutes": 21})), self.captureOnCommitCallbacks(execute=True):
            tasks.broadcast_tick()
        if row:
            row.refresh_from_db()
        return row

    def ended(self, row, reason):
        self.assertEqual((row.state, row.end_reason, row.size, row.sent), ("ended", reason, 0, 0))
        self.assertIsNotNone(row.finished_at)
        self.assertEqual((row.recipients.count(), self.meta.sends), (0, []))

    def active_one(self):
        return InquiryBroadcast.objects.create(
            site=self.site, created_by=self.site.account, connection=self.row, page_id=self.row.external_page_id,
            request_id="now-00000001", text="Now", state="waiting", size=1, progress_at=timezone.now())


class CreateTests(ScheduleCase):
    def test_a_scheduled_one_holds_the_text_and_the_time_and_no_people(self):
        self.people(2)
        at = self.when(days=2)
        response = self.schedule(at=at)
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual((data["state"], data["size"], data["text"], data["waiting"], data["not_sent"]),
                         ("scheduled", 0, TEXT, 0, 0))
        self.assertEqual(data["scheduled_at"], at)
        self.assertIs(data["waiting_for_broadcast"], False)
        self.assertEqual(Recipient.objects.count(), 0)
        self.tick()
        self.assertEqual((InquiryBroadcast.objects.get().state, self.meta.sends), ("scheduled", []))
        event = AccountAuditEvent.objects.get(event="messenger_broadcast_scheduled")
        self.assertNotIn(TEXT, json.dumps(event.detail))
        self.assertEqual(event.detail["broadcast"], data["id"])

    def test_the_same_request_id_makes_one_row(self):
        first, again = self.schedule(), self.schedule(text="Other")
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.json(), again.json())
        self.assertEqual(InquiryBroadcast.objects.count(), 1)

    def test_the_time_and_the_text_are_checked(self):
        for kwargs, code in (
            ({"minutes": 9}, "too_soon"), ({"days": 31}, "too_far"), ({"at": "soon"}, "invalid"),
            ({"text": "  "}, "invalid"), ({"text": "x" * 2000}, "invalid"), ({"key": "short"}, "invalid"),
        ):
            with self.subTest(kwargs=kwargs):
                self.error(self.schedule(**kwargs), 422, code)
        self.assertEqual(InquiryBroadcast.objects.count(), 0)
        self.assertEqual(self.schedule(text="x" * 1999).status_code, 201)

    def test_a_time_without_a_zone_is_manila_time(self):
        naive = (timezone.now() + timedelta(days=1, hours=8)).replace(tzinfo=None, microsecond=0)
        row = self.scheduled(at=naive.isoformat())
        self.assertEqual(row.scheduled_at, naive.replace(tzinfo=timezone.get_fixed_timezone(480)))

    def test_night_hours_are_allowed(self):
        night = (timezone.localtime() + timedelta(days=2)).replace(hour=2, minute=0).isoformat()
        self.assertEqual(self.schedule(at=night).status_code, 201)

    def test_at_most_20_scheduled_and_a_cancelled_one_does_not_count(self):
        rows = [self.scheduled(key=f"sch-{n:08d}") for n in range(20)]
        self.error(self.schedule(key="sch-00000099"), 409, "schedule_limit")
        self.assertEqual(self.schedule(key="sch-00000000").status_code, 200)  # the same key still answers
        self.assertEqual(self.post(self.base + rows[0].public_id + "/cancel/").status_code, 200)
        self.assertEqual(self.schedule(key="sch-00000099").status_code, 201)

    def test_no_connected_page_and_a_store_on_hold_refuse(self):
        InquiryConnection.objects.filter(pk=self.row.pk).update(status=InquiryConnection.INVALID)
        self.error(self.schedule(), 409, "page_not_connected")
        InquiryConnection.objects.filter(pk=self.row.pk).update(status=InquiryConnection.ACTIVE)
        with mock.patch.object(broadcast, "_held", lambda site: True):
            self.error(self.schedule(), 409, "site_held")

    def test_a_scheduled_one_does_not_block_a_send_now(self):
        self.people(1)
        self.scheduled()
        self.assertEqual(self.start().state, "waiting")


class StartTests(ScheduleCase):
    def test_the_audience_is_taken_at_the_start_not_at_scheduling(self):
        gone = self.person(1)
        row = self.scheduled()
        InquiryConversation.objects.filter(pk=gone.pk).update(last_inbound_at=timezone.now() - timedelta(hours=25))
        late = self.person(2, status=InquiryConversation.CLOSED)
        self.tick(row)
        self.assertEqual((row.state, row.size), ("waiting", 1))
        self.assertEqual(list(row.recipients.values_list("conversation", flat=True)), [late.pk])
        self.queued.assert_called_with(row.pk)
        self.assertIsNotNone(AccountAuditEvent.objects.get(event="messenger_broadcast_schedule_started"))
        with self.later(minutes=22):
            self.drain(row)
        self.assertEqual((row.state, row.sent, [s["psid"] for s in self.meta.sends]), ("finished", 1, ["psid-2"]))

    def test_two_ticks_start_it_once(self):
        self.people(2)
        row = self.scheduled()
        self.tick()
        self.tick(row)
        self.assertEqual((row.recipients.count(), row.size), (2, 2))
        self.assertEqual(AccountAuditEvent.objects.filter(event="messenger_broadcast_schedule_started").count(), 1)

    def test_a_row_scheduled_days_ahead_does_not_end_as_stalled(self):
        person, = self.people(1)
        row = self.scheduled(days=5)
        InquiryBroadcast.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=3))
        InquiryConversation.objects.filter(pk=person.pk).update(
            last_inbound_at=timezone.now() + timedelta(days=5) - timedelta(hours=1))
        self.tick(row, days=5, minutes=1)
        self.assertEqual(row.state, "waiting")
        self.assertGreater(row.progress_at, timezone.now() + timedelta(days=4))
        with self.later(days=5, minutes=2):
            self.drain(row)
        self.assertEqual((row.state, row.end_reason, row.sent), ("finished", "", 1))

    def test_nobodys_window_is_open(self):
        self.person(1, hours=25)
        self.ended(self.tick(self.scheduled()), "empty_audience")

    def test_the_page_was_disconnected_or_needs_reconnecting_and_there_is_no_retry(self):
        self.people(1)
        for n, (status, reason) in enumerate(
                ((InquiryConnection.UNSET, "page_disconnected"), (InquiryConnection.INVALID, "page_invalid"))):
            InquiryConnection.objects.filter(pk=self.row.pk).update(status=InquiryConnection.ACTIVE)
            row = self.scheduled(key=f"sch-{n:08d}")
            InquiryConnection.objects.filter(pk=self.row.pk).update(status=status)
            self.ended(self.tick(row), reason)
            InquiryConnection.objects.filter(pk=self.row.pk).update(status=InquiryConnection.ACTIVE)
            self.tick(row)
            self.ended(row, reason)

    def test_the_page_changed_since_scheduling(self):
        self.people(1)
        row = self.scheduled()
        InquiryConnection.objects.filter(pk=self.row.pk).update(external_page_id=PAGE_B)
        self.person(2, row=InquiryConnection.objects.get(pk=self.row.pk))  # open on the new Page
        self.ended(self.tick(row), "page_changed")

    def test_another_broadcast_running_is_tried_for_an_hour_then_ended(self):
        self.people(1)
        row, second = self.scheduled(), self.scheduled(key="sch-00000002")
        busy = self.active_one()
        with mock.patch.object(broadcast, "tick", lambda: None):  # the running one stays as it is
            self.assertEqual(self.tick(row).state, "scheduled")
            self.assertEqual(self.tick(row, minutes=79).state, "scheduled")
            InquiryBroadcast.objects.filter(pk=busy.pk).update(state="finished")
            self.assertEqual(self.tick(row, minutes=79).state, "waiting")  # the slot is free
            self.ended(self.tick(second, minutes=82), "broadcast_running")

    def test_our_worker_was_down_under_an_hour_starts(self):
        self.people(1)
        self.assertEqual(self.tick(self.scheduled(), minutes=79).state, "waiting")

    def test_our_worker_was_down_over_an_hour_is_missed(self):
        self.people(1)
        self.ended(self.tick(self.scheduled(), minutes=81), "missed")

    def test_a_store_on_hold(self):
        self.people(1)
        row = self.scheduled()
        with mock.patch.object(broadcast, "_held", lambda site: True):
            self.ended(self.tick(row), "site_held")

    def test_a_billing_only_store(self):
        self.people(1)
        row = self.scheduled()
        with mock.patch.object(broadcast, "_billing_only", lambda site: True):
            self.ended(self.tick(row), "billing_only")

    def test_the_switch_is_off(self):
        self.people(1)
        row = self.scheduled()
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            self.ended(self.tick(row), "switched_off")

    def test_a_send_now_that_takes_the_place_during_the_start_leaves_it_scheduled(self):
        self.people(1)
        row = self.scheduled()
        self.active_one()
        real = InquiryBroadcast.objects.filter

        def blind(*args, **kwargs):  # the start does not see the other one, the constraint does
            return real(pk=0) if "state__in" in kwargs else real(*args, **kwargs)

        with mock.patch.object(InquiryBroadcast.objects, "filter", blind), self.later(minutes=21):
            broadcast_schedule.start_due()
        row.refresh_from_db()
        self.assertEqual((row.state, row.recipients.count()), ("scheduled", 0))


class HeldBackTests(ScheduleCase):
    """Due rows waiting behind their own store's broadcast must not fill a run (E2 finding 7)."""

    def due(self, site, row, n, minutes):
        return InquiryBroadcast.objects.create(
            site=site, created_by=site.account, connection=row, page_id=row.external_page_id,
            request_id=f"due-{n:08d}", text="T", state="scheduled",
            scheduled_at=timezone.now() - timedelta(minutes=minutes))

    def other_store(self):
        from apps.sites.tests.base import make_account, make_site
        site = make_site(make_account(email="other@example.test"), "other-one", "Other One")
        row = self.connect_row(site=site, page=PAGE_B)
        self.person(9, site=site, row=row)
        return site, row

    def start_due(self):
        with mock.patch.object(broadcast_schedule, "RUN_LIMIT", 2), self.captureOnCommitCallbacks(execute=True):
            broadcast_schedule.start_due()

    def test_another_store_still_starts(self):
        self.people(1)
        self.active_one()
        held = [self.due(self.site, self.row, n, 30 - n) for n in range(3)]
        other = self.due(*self.other_store(), 9, 1)
        self.start_due()
        other.refresh_from_db()
        self.assertEqual((other.state, other.size), ("waiting", 1))
        for row in held:
            row.refresh_from_db()
            self.assertEqual(row.state, "scheduled")

    def test_those_past_the_late_limit_are_still_ended(self):
        self.active_one()
        late = [self.due(self.site, self.row, n, 90 - n) for n in range(2)]
        self.start_due()
        for row in late:
            row.refresh_from_db()
            self.assertEqual((row.state, row.end_reason), ("ended", "broadcast_running"))


class EditCancelTests(ScheduleCase):
    def patch(self, row, body):
        return self.send("patch", self.base + row.public_id + "/", body)

    def test_the_edit_route_saves_and_answers_the_broadcast(self):
        row = self.scheduled()
        response = self.patch(row, {"text": "Changed"})
        self.assertEqual((response.status_code, response.json()["text"]), (200, "Changed"))
        self.error(self.patch(row, {"scheduled_at": "soon"}), 422, "invalid")

    def test_edit_changes_the_text_the_time_or_both(self):
        row = self.scheduled()
        at = self.when(days=3)
        with self.subTest("text"):
            self.assertEqual(broadcast_schedule.edit(
                self.site, self.site.account, row.public_id, {"text": "New"})["text"], "New")
        out = broadcast_schedule.edit(self.site, self.site.account, row.public_id, {"scheduled_at": at})
        self.assertEqual((out["text"], out["scheduled_at"]), ("New", at))
        for data, code in (({"text": " "}, "invalid"), ({"scheduled_at": self.when(minutes=1)}, "too_soon")):
            with self.assertRaises(Exception) as caught:
                broadcast_schedule.edit(self.site, self.site.account, row.public_id, data)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(AccountAuditEvent.objects.filter(event="messenger_broadcast_schedule_edited").count(), 2)

    def test_cancel_twice_answers_the_same_and_it_never_starts(self):
        self.people(1)
        row = self.scheduled()
        url = self.base + row.public_id + "/cancel/"
        first, again = self.post(url), self.post(url)
        self.assertEqual((first.status_code, again.status_code), (200, 200))
        self.assertEqual(first.json(), again.json())
        self.assertEqual((first.json()["state"], first.json()["end_reason"]), ("cancelled", "cancelled"))
        self.assertEqual((self.tick(row).state, self.meta.sends), ("cancelled", []))
        self.assertEqual(AccountAuditEvent.objects.filter(event="messenger_broadcast_schedule_cancelled").count(), 1)

    def test_once_started_edit_and_cancel_answer_409(self):
        self.people(1)
        row = self.tick(self.scheduled())
        self.error(self.post(self.base + row.public_id + "/cancel/"), 409, "already_started")
        with self.assertRaises(Exception) as caught:
            broadcast_schedule.edit(self.site, self.site.account, row.public_id, {"text": "New"})
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "already_started"))
        self.assertEqual(self.post(self.url + row.public_id + "/stop/").json()["state"], "stopped")

    def test_a_send_now_broadcast_is_not_found_here(self):
        self.people(1)
        row = self.start()
        self.error(self.post(self.base + row.public_id + "/cancel/"), 404, "not_found")


class ReadTests(ScheduleCase):
    def row_of(self, n, state, at, **fields):
        return InquiryBroadcast.objects.create(
            site=self.site, created_by=self.site.account, connection=self.row, page_id=self.row.external_page_id,
            request_id=f"row-{n:08d}", text="T", state=state, scheduled_at=at, **fields)

    def listed(self, **query):
        response = self.get(self.base + ("?" + urlencode(query) if query else ""))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def pages(self, limit):
        ids, cursor = [], None
        while True:
            data = self.listed(limit=limit, **({"cursor": cursor} if cursor else {}))
            ids += [item["id"] for item in data["items"]]
            cursor = data["next_cursor"]
            if not cursor:
                return ids

    def test_latest_never_returns_scheduled_cancelled_or_never_started_rows(self):
        now = timezone.now()
        latest = lambda: self.get(self.url + "latest/").json()["broadcast"]
        for n, (state, reason) in enumerate((("scheduled", ""), ("cancelled", "cancelled"), ("ended", "missed"))):
            self.row_of(n, state, now, end_reason=reason)
        self.assertIsNone(latest())
        ran = self.row_of(5, "finished", now - timedelta(days=2), size=1)
        self.assertEqual(latest()["id"], ran.public_id)

    def test_latest_is_the_active_one_and_else_the_one_that_ran_last(self):
        now = timezone.now()
        later_run = self.row_of(1, "finished", now - timedelta(hours=1), size=1)
        InquiryBroadcast.objects.filter(pk=later_run.pk).update(created_at=now - timedelta(days=9))
        self.row_of(2, "finished", None, size=1, created_at=now - timedelta(days=3))
        self.assertEqual(self.get(self.url + "latest/").json()["broadcast"]["id"], later_run.public_id)
        InquiryBroadcast.objects.filter(pk=later_run.pk).update(state="waiting", scheduled_at=now - timedelta(days=8))
        self.assertEqual(self.get(self.url + "latest/").json()["broadcast"]["id"], later_run.public_id)

    def test_latest_is_the_one_that_ran_last_although_an_earlier_time_was_on_it(self):
        """A due one is held back, a later send-now runs first, then the scheduled one runs."""
        now = timezone.now()
        for state, ended_field in (("finished", "finished_at"), ("stopped", "stopped_at"), ("ended", "finished_at")):
            with self.subTest(state=state):
                InquiryBroadcast.objects.all().delete()
                held = self.row_of(1, state, now - timedelta(minutes=30), size=1,
                                   **{ended_field: now - timedelta(minutes=10)})
                self.row_of(2, "finished", None, size=1, created_at=now - timedelta(minutes=28),
                            finished_at=now - timedelta(minutes=27))
                self.assertEqual(self.get(self.url + "latest/").json()["broadcast"]["id"], held.public_id)

    def test_the_list_has_unfinished_soonest_first_then_past_newest_first_across_pages(self):
        now = timezone.now()
        past = [self.row_of(n, ("finished", "stopped", "ended", "cancelled")[n % 4], now - timedelta(days=30 - n))
                for n in range(24)]
        ahead = self.row_of(30, "cancelled", now + timedelta(days=9))  # past group although its time is ahead
        same = now + timedelta(days=2)
        upcoming = [self.row_of(40, "sending", now - timedelta(minutes=5)), self.row_of(41, "scheduled", same),
                    self.row_of(42, "scheduled", same), self.row_of(43, "scheduled", now + timedelta(days=4))]
        self.row_of(50, "finished", None)  # a send-now one is not listed
        data = self.listed()
        self.assertEqual([i["id"] for i in data["items"][:4]], [r.public_id for r in upcoming])
        self.assertEqual(data["max_text"], 1999)
        self.assertIs(data["messenger_image_available"], False)
        expected = [r.public_id for r in upcoming] + [ahead.public_id] + [r.public_id for r in reversed(past)]
        for limit in (1, 3, 4, 5, 20):
            with self.subTest(limit=limit):
                self.assertEqual(self.pages(limit), expected)

    def test_equal_times_in_the_past_group_page_without_loss(self):
        at = timezone.now() - timedelta(days=1)
        rows = [self.row_of(n, "finished", at) for n in range(5)]
        self.assertEqual(self.pages(2), [r.public_id for r in reversed(rows)])

    def test_a_row_that_changes_group_between_pages_does_not_break_paging(self):
        now = timezone.now()
        old = [self.row_of(n, "finished", now - timedelta(days=9 - n)) for n in range(3)]
        first, second, third = [self.row_of(10 + n, "scheduled", now + timedelta(days=n + 1)) for n in range(3)]
        page = self.listed(limit=2)
        self.assertEqual([i["id"] for i in page["items"]], [first.public_id, second.public_id])
        InquiryBroadcast.objects.filter(pk=second.pk).update(state="cancelled")  # the cursor's own row ends
        rest = self.listed(limit=20, cursor=page["next_cursor"])
        self.assertEqual([i["id"] for i in rest["items"]],
                         [third.public_id, second.public_id] + [r.public_id for r in reversed(old)])

    def test_a_bad_or_foreign_cursor_is_422(self):
        self.row_of(1, "scheduled", timezone.now())
        forged = base64.urlsafe_b64encode(json.dumps(
            [0, timezone.now().isoformat(), "ibc_" + "a" * 20]).encode()).decode()
        for cursor in ("x", "????", "W10", forged, "A" * 500,
                       base64.urlsafe_b64encode(b'[5,"2030-01-01T00:00:00+00:00","x"]').decode()):
            with self.subTest(cursor=cursor[:20]):
                self.error(self.get(self.base + "?" + urlencode({"cursor": cursor})), 422, "invalid_cursor")

    def test_waiting_for_broadcast_only_when_due_and_another_is_active(self):
        now = timezone.now()
        due = self.row_of(1, "scheduled", now - timedelta(minutes=1))
        ahead = self.row_of(2, "scheduled", now + timedelta(days=1))
        for n, state in enumerate(("finished", "stopped", "ended", "cancelled"), start=3):
            self.row_of(n, state, now - timedelta(days=1))
        flags = lambda: {i["id"]: i["waiting_for_broadcast"] for i in self.listed()["items"]}
        self.assertEqual(set(flags().values()), {False})
        for state in ("waiting", "sending"):
            InquiryBroadcast.objects.filter(state__in=("waiting", "sending")).delete()
            busy = self.row_of(20, state, now - timedelta(minutes=2))
            got = flags()
            self.assertEqual([key for key, on in got.items() if on], [due.public_id], state)
            self.assertIs(got[busy.public_id], False)
            self.assertIs(self.get(self.url + due.public_id + "/").json()["waiting_for_broadcast"], True)
            self.assertIs(self.get(self.url + ahead.public_id + "/").json()["waiting_for_broadcast"], False)

    def test_the_list_asks_for_the_active_broadcast_once(self):
        now = timezone.now()
        for n in range(3):
            self.row_of(n, "scheduled", now - timedelta(minutes=1))
        with mock.patch.object(broadcast, "active_exists", wraps=broadcast.active_exists) as asked:
            self.listed()
        self.assertEqual(asked.call_count, 1)


@override_settings(RETENTION_ENABLED=True)
class RetentionTests(ScheduleCase):
    def test_old_broadcasts_never_removes_a_scheduled_row(self):
        row = self.scheduled()
        cancelled = self.scheduled(key="sch-00000002")
        self.post(self.base + cancelled.public_id + "/cancel/")
        InquiryBroadcast.objects.update(created_at=timezone.now() - timedelta(days=200))
        self.assertEqual(retention.old_broadcasts(timezone.now(), False), 1)
        self.assertEqual(list(InquiryBroadcast.objects.values_list("pk", flat=True)), [row.pk])


class RouteTests(ScheduleCase):
    def test_the_fixed_paths_win_over_the_id_and_the_switch_off_is_404(self):
        response = self.get(self.base)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("items", response.json())  # not the {id}/ route
        row = self.scheduled()
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            for response in (self.get(self.base), self.schedule(), self.post(self.base + row.public_id + "/cancel/")):
                self.assertEqual(response.status_code, 404, response.content)

    def test_another_stores_row_is_404(self):
        other = self.other_store_broadcast()
        self.error(self.post(self.base + other + "/cancel/"), 404, "not_found")
        with self.assertRaises(Exception) as caught:
            broadcast_schedule.edit(self.site, self.site.account, other, {"text": "x"})
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(InquiryBroadcast.objects.get().state, "scheduled")

    def other_store_broadcast(self):
        from apps.sites.tests.base import make_account, make_site
        account = make_account(email="other@example.test")
        site = make_site(account, "other-one", "Other One")
        return InquiryBroadcast.objects.create(
            site=site, created_by=account, page_id=PAGE_B, request_id="other-000001", text="T", state="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1)).public_id


class ReviewerScheduleTests(ReviewerCase):
    @override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
    def test_every_schedule_route_is_403_for_a_reviewer(self):
        client = self.signed_in_client()
        url = f"/v1/sites/{self.site.public_id}/inquiries/messenger/broadcasts/scheduled/"
        row = url + "ibc_" + "a" * 20 + "/"
        for response in (
            self.get(url, client),
            self.post(url, {"request_id": "sch-00000001", "scheduled_at": "2030-01-01T10:00:00", "text": "x"},
                      client=client),
            self.send("patch", row, {}, client=client),
            self.post(row + "cancel/", client=client),
        ):
            self.assertEqual(response.status_code, 403, response.content)

    def test_the_service_refuses_a_reviewer_session(self):
        for call in (
            lambda: broadcast_schedule.create(self.site, self.account, request_id="sch-00000001",
                                              scheduled_at="2030-01-01T10:00:00", text="x", reviewer_session=True),
            lambda: broadcast_schedule.edit(self.site, self.account, "x", {}, reviewer_session=True),
            lambda: broadcast_schedule.cancel(self.site, self.account, "x", reviewer_session=True),
            lambda: broadcast_schedule.list_scheduled(self.site, reviewer_session=True),
        ):
            with self.assertRaises(Exception) as caught:
                call()
            self.assertEqual(caught.exception.status, 403)


class LimitSitesScheduleTests(ScheduleCase):
    """INQUIRY_MESSENGER_LIMIT_SITES (z8uq9n25hg): a scheduled one of a store taken off the list."""

    def test_it_stays_until_due_then_ends_as_switched_off_and_sends_nothing(self):
        self.people(2)
        row = self.scheduled()
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=("site_" + "z" * 20,)):
            self.tick(row, minutes=1)
            self.assertEqual(row.state, "scheduled")
            self.tick(row)
        self.ended(row, "switched_off")

    def test_a_listed_store_starts_as_today(self):
        self.people(2)
        row = self.scheduled()
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site_id,)):
            self.tick(row)
        self.assertEqual((row.state, row.size), ("waiting", 2))
