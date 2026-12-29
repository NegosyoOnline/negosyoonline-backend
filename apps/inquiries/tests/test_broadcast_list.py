"""The list of a store's Messenger broadcasts (ClickUp z8uq9n1kju), GET .../messenger/broadcasts/. Every name, id
and text is made up."""
import base64
import json
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.tests.test_reviewer_signin import ReviewerCase
from apps.inquiries import api_owner, broadcast
from apps.inquiries.models import InquiryBroadcast, InquiryBroadcastRecipient, InquiryMessageImage
from apps.inquiries.tests.test_broadcast import BroadcastCase
from apps.inquiries.tests.test_messenger import PAGE_B
from apps.sites.tests.base import make_account, make_site

Recipient = InquiryBroadcastRecipient


class ListCase(BroadcastCase):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.made = 0

    def make(self, state="finished", *, ago=1, at=None, scheduled=None, recipients=(), image=False, site=None,
             account=None, **fields):
        """One broadcast made `ago` hours ago; `scheduled` is its time, also in hours ago. `recipients` is a
        list of (state, reason)."""
        self.made += 1
        site = site or self.site
        created = at or self.now - timedelta(hours=ago)
        if image:
            fields["image"] = InquiryMessageImage.objects.create(
                site=site, storage_key=f"test/{self.made}", content_type="image/jpeg", size=1, width=1, height=1)
        row = InquiryBroadcast.objects.create(
            site=site, created_by=account or self.account, page_id=PAGE_B, request_id=f"list-{self.made:08d}",
            text=f"Text {self.made}", state=state, size=len(recipients), created_at=created,
            scheduled_at=None if scheduled is None else self.now - timedelta(hours=scheduled), **fields)
        for position, (status, reason) in enumerate(recipients):
            Recipient.objects.create(broadcast=row, position=position, state=status, reason=reason)
        counts = [status for status, _ in recipients]
        InquiryBroadcast.objects.filter(pk=row.pk).update(
            sent=counts.count("sent"), skipped=counts.count("skipped"), failed=counts.count("failed"))
        return row

    def listed(self, client=None, **query):
        response = self.get(self.url + "".join(["?", "&".join(f"{k}={v}" for k, v in query.items())]), client)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def ids(self, data):
        return [item["id"] for item in data["items"]]

    def walk(self, limit):
        seen, cursor = [], ""
        while True:
            data = self.listed(limit=limit, cursor=cursor)
            seen += self.ids(data)
            cursor = data["next_cursor"]
            if cursor is None:
                return seen
            self.assertEqual(len(data["items"]), limit)


class ContentTests(ListCase):
    def test_an_empty_store(self):
        response = self.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json(), {
            "items": [], "next_cursor": None, "active": None, "messenger_image_available": False})

    def test_newest_first_by_when_it_started_and_what_is_left_out(self):
        oldest = self.make(ago=5)
        ran = self.make(ago=10, scheduled=2)  # made long ago, started 2 hours ago
        self.make("scheduled", scheduled=-24)
        self.make("scheduled", scheduled=0)  # due, not started yet
        self.make("cancelled", scheduled=1)
        never = self.make("ended", ago=20, scheduled=3, end_reason="empty_audience")  # due, never started
        newest = self.make("stopped", ago=0.5)
        self.assertEqual(self.ids(self.listed()), [r.public_id for r in (newest, ran, never, oldest)])

    @override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True)
    def test_a_row_is_the_broadcast_without_problems(self):
        self.make(recipients=[("sent", ""), ("skipped", "window_closed"), ("failed", "text_not_sent")], image=True)
        data = self.listed()
        row, = data["items"]
        self.assertNotIn("problems", row)
        one = self.get(self.url + row["id"] + "/").json()
        one.pop("problems")
        self.assertEqual(row, one)
        self.assertIsNotNone(row["image_id"])
        self.assertIs(data["messenger_image_available"], True)

    def test_the_counts_of_every_state_are_those_of_the_broadcast_itself(self):
        mixed = [("sent", ""), ("skipped", "window_closed"), ("failed", "text_not_sent"),
                 ("failed", "text_unknown"), ("failed", "refused"), ("waiting", ""), ("waiting", ""),
                 ("sending", "")]
        rows = [self.make(state, ago=n + 1, recipients=mixed) for n, state in
                enumerate(("finished", "stopped", "ended", "sending"))]
        listed = {item["id"]: item for item in self.listed()["items"]}
        for row in rows:
            one = self.get(self.url + row.public_id + "/").json()
            one.pop("problems")
            self.assertEqual(listed[row.public_id], one, row.state)
        counts = [(listed[r.public_id]["waiting"], listed[r.public_id]["not_sent"], listed[r.public_id]["partly"])
                  for r in (rows[0], rows[3])]
        self.assertEqual(counts, [(1, 2, 2), (3, 0, 2)])

    def test_active_is_null_or_the_running_one_as_it_is_read_on_every_page(self):
        self.make(ago=1)
        self.make(ago=2)
        self.assertIsNone(self.listed()["active"])
        running = self.make("waiting", ago=3, recipients=[("skipped", "window_closed"), ("waiting", "")])
        one = self.get(self.url + running.public_id + "/").json()
        self.assertEqual(len(one["problems"]), 1)
        first = self.listed(limit=2)
        second = self.listed(limit=2, cursor=first["next_cursor"])
        self.assertEqual((first["active"], second["active"]), (one, one))
        self.assertEqual(self.ids(second), [running.public_id])  # also in the list

    def test_the_number_of_queries_does_not_grow_with_the_rows(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.listed(limit=100)
            return len(captured)

        recipients = [("sent", ""), ("failed", "text_not_sent"), ("waiting", "")]
        with override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True):
            self.make(recipients=recipients, image=True)
            one = queries()
            for n in range(19):
                self.make("ended" if n % 2 else "stopped", ago=n + 2, scheduled=n + 2 if n % 3 else None,
                          recipients=recipients, image=True)
            self.assertEqual(len(self.listed(limit=100)["items"]), 20)
            self.assertEqual(queries(), one)


class PageTests(ListCase):
    def test_equal_times_page_by_the_newest_row_first(self):
        at = self.now - timedelta(hours=3)
        rows = [self.make(at=at) for _ in range(4)] + [self.make(at=self.now - timedelta(days=2), scheduled=3)]
        expected = [r.public_id for r in reversed(rows)]
        for limit in (1, 2, 3):
            self.assertEqual(self.walk(limit), expected, limit)

    def test_a_row_starting_or_ending_between_pages_repeats_and_loses_nothing(self):
        running = self.make("sending", ago=1, recipients=[("waiting", "")])
        second = self.make(ago=2)
        third = self.make(ago=3)
        due = self.make("scheduled", ago=50, scheduled=0.25)  # its time is newer than the whole first page
        first = self.listed(limit=2)
        self.assertEqual(self.ids(first), [running.public_id, second.public_id])
        InquiryBroadcast.objects.filter(pk=running.pk).update(state="finished", finished_at=self.now)
        InquiryBroadcast.objects.filter(pk=due.pk).update(state="finished", finished_at=self.now)
        rest = self.listed(limit=2, cursor=first["next_cursor"])
        self.assertEqual((self.ids(rest), rest["next_cursor"]), ([third.public_id], None))

    def test_the_limit_is_as_in_the_other_lists(self):
        for n in range(21):
            self.make(ago=n + 1)
        self.assertEqual(len(self.listed()["items"]), 20)
        self.assertEqual(len(self.listed(limit=0)["items"]), 1)
        self.assertEqual(len(self.listed(limit=1000)["items"]), 21)

    def test_another_stores_rows_and_cursor(self):
        mine = self.make(ago=2)
        account = make_account(email="other@example.test")
        site = make_site(account, "other-one", "Other One")
        theirs = self.make(ago=1, site=site, account=account)
        self.make("waiting", site=site, account=account)
        data = self.listed()
        self.assertEqual((self.ids(data), data["active"]), ([mine.public_id], None))
        cursor = self.cursor(theirs.created_at.isoformat(), theirs.public_id)
        self.error(self.get(self.url + "?cursor=" + cursor), 422, "invalid_cursor")

    def cursor(self, *parts):
        return base64.urlsafe_b64encode(json.dumps(list(parts)).encode()).decode()

    def test_bad_cursors(self):
        row = self.make()
        at = row.created_at.isoformat()
        for cursor in (
            "x", "!!!!", "a" * 201, self.cursor(), self.cursor(at), self.cursor(1, at, row.public_id),
            self.cursor("soon", row.public_id), self.cursor("2030-01-01T00:00:00", row.public_id),
            self.cursor(5, row.public_id), self.cursor(at, "sbk_" + "a" * 20), self.cursor(at, 5),
            self.cursor(at, "ibc_" + "a" * 20), self.cursor("9999-12-31T23:59:59-10:00", row.public_id),
            base64.urlsafe_b64encode(b"{}").decode(), base64.urlsafe_b64encode(b"5").decode(),
        ):
            with self.subTest(cursor=cursor):
                self.error(self.get(self.url + "?cursor=" + cursor), 422, "invalid_cursor")


class ListAccessTests(ListCase):
    def test_another_stores_owner_and_a_signed_out_caller_are_refused(self):
        self.make()
        other = self.other_client()
        self.create_site(client=other, subdomain="ben-store")
        self.assertEqual(self.get(self.url, other).status_code, 404)
        self.assertEqual(self.get(self.url, self.client_class()).status_code, 401)

    def test_a_billing_only_store_is_403(self):
        with mock.patch("apps.sites.api.billing.position", return_value=mock.Mock(billing_only=True)):
            self.error(self.get(self.url), 403, "billing_only")

    def test_each_switch_off_is_404(self):
        for off in ({"INQUIRY_MESSENGER_BROADCAST_ENABLED": False}, {"INQUIRY_MESSENGER_ENABLED": False},
                    {"INQUIRIES_ENABLED": False}, {"META_MESSENGER_APP_SECRET": ""}):
            with self.subTest(off=off), override_settings(**off):
                self.assertEqual(self.get(self.url).status_code, 404)

    def test_the_read_limit(self):
        with mock.patch.object(api_owner, "READ_LIMIT", 1):
            self.listed()
            self.error(self.get(self.url), 429, "rate_limited")
            self.error(self.get(self.url + "latest/"), 429, "rate_limited")  # the same bucket

    def test_the_service_refuses_a_reviewer_session(self):
        with self.assertRaises(Exception) as caught:
            broadcast.list_all(self.site, reviewer_session=True)
        self.assertEqual(caught.exception.status, 403)


class ReviewerListTests(ReviewerCase):
    @override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
    def test_a_reviewer_is_403(self):
        client = self.signed_in_client()
        response = self.get(f"/v1/sites/{self.site.public_id}/inquiries/messenger/broadcasts/", client)
        self.assertEqual(response.status_code, 403, response.content)
