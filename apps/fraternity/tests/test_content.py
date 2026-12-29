"""Announcements, events, RSVP and the attendance export."""
import csv
import io
import threading
from datetime import timedelta
from unittest import skipUnless

from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.fraternity.api_content import answer_event
from apps.fraternity.models import (
    SUSPENDED, FraternityAnnouncement, FraternityAudit, FraternityEvent, FraternityProfile, FraternityRsvp,
)
from apps.members import services
from apps.members.models import FRATERNITY_CLAIM, PENDING

from .base import NOT_FOUND, FraternityTestCase, make_fraternity

MEMBER_ROUTES = ("announcements/", "events/", "events/rsvp/")
ADMIN_ROUTES = (
    "admin/announcements/", "admin/announcements/save/", "admin/announcements/state/", "admin/events/",
    "admin/events/save/", "admin/events/state/", "admin/events/rsvps/", "admin/events/export/",
)
BODIES = {
    "events/rsvp/": {"answer": "going"},
    "admin/announcements/save/": {"title": "T", "body": "B"},
    "admin/announcements/state/": {"state": "published"},
    "admin/events/save/": {"title": "T", "starts_at": "2030-01-01T10:00:00+08:00"},
    "admin/events/state/": {"state": "published"},
}


class ContentTestCase(FraternityTestCase):
    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def event(self, *, site=None, state="published", days=5, hours=None, title="Sample Event"):
        start = timezone.now() + timedelta(days=days)
        return FraternityEvent.objects.create(
            site=site or self.site, title=title, state=state, starts_at=start,
            ends_at=start + timedelta(hours=hours) if hours else None)

    def announcement(self, *, site=None, state="published", title="Sample News"):
        return FraternityAnnouncement.objects.create(
            site=site or self.site, title=title, body="Sample body", state=state,
            published_at=None if state == "draft" else timezone.now())


class AnnouncementTests(ContentTestCase):
    def test_create_publish_archive_and_what_members_see(self):
        admin, member = self.admin(), self.person()
        made = self.ok(self.as_(admin, "admin/announcements/save/", title=" Hello ", body="Text"))["announcement"]
        self.assertEqual(
            (made["title"], made["state"], made["published_at"], made["author_name"]),
            ("Hello", "draft", None, "Sample Admin"))
        self.assertEqual(self.ok(self.as_(member, "announcements/"))["total"], 0)
        published = self.ok(self.as_(admin, "admin/announcements/state/", id=made["id"], state="published"))
        stamp = published["announcement"]["published_at"]
        self.assertTrue(stamp)
        self.assertEqual(self.ok(self.as_(member, "announcements/"))["items"][0]["id"], made["id"])
        edited = self.ok(self.as_(admin, "admin/announcements/save/", id=made["id"], title="New", body="Text"))
        self.assertEqual((edited["announcement"]["title"], edited["announcement"]["published_at"]), ("New", stamp))
        archived = self.ok(self.as_(admin, "admin/announcements/state/", id=made["id"], state="archived"))
        self.assertEqual(archived["announcement"]["published_at"], stamp)
        self.assertEqual(self.ok(self.as_(member, "announcements/"))["total"], 0)
        drafted = self.ok(self.as_(admin, "admin/announcements/state/", id=made["id"], state="draft"))
        self.assertIsNone(drafted["announcement"]["published_at"])
        actions = list(FraternityAudit.objects.filter(site=self.site).values_list("action", "target", "detail"))
        self.assertEqual(len(actions), 5)
        self.assertNotIn("Hello", str(actions))

    def test_admin_list_has_one_order_and_filters_by_state(self):
        admin = self.admin()
        first, second = self.announcement(state="draft"), self.announcement()
        third = self.announcement(state="draft")
        ids = [item["id"] for item in self.ok(self.as_(admin, "admin/announcements/"))["items"]]
        self.assertEqual(ids, [third.public_id, second.public_id, first.public_id])
        drafts = self.ok(self.as_(admin, "admin/announcements/", state="draft"))
        self.assertEqual(drafts["total"], 2)

    def test_pages_of_twenty(self):
        for _ in range(21):
            self.announcement()
        found = self.ok(self.as_(self.person(), "announcements/", page=2))
        self.assertEqual((found["page"], found["pages"], found["total"], len(found["items"])), (2, 2, 21, 1))

    def test_values_are_checked(self):
        admin = self.admin()
        for body in ({"title": " ", "body": "x"}, {"title": "x", "body": ""}, {"title": "x" * 141, "body": "x"},
                     {"title": "x", "body": "x", "state": "published"}):
            self.assert_error(self.as_(admin, "admin/announcements/save/", **body), 400, "invalid_request")
        self.assert_error(
            self.as_(admin, "admin/announcements/state/", id=self.announcement().public_id, state="cancelled"),
            400, "invalid_request")


class EventTests(ContentTestCase):
    def test_admin_creates_and_changes_an_event(self):
        admin = self.admin()
        made = self.ok(self.as_(
            admin, "admin/events/save/", title="Reunion", starts_at="2030-01-01T18:00:00+08:00",
            ends_at="2030-01-01T21:00:00+08:00", location="Hall"))["event"]
        self.assertEqual((made["state"], made["location"], made["description"]), ("draft", "Hall", ""))
        self.assertEqual(made["counts"], {"going": 0, "maybe": 0, "not_going": 0})
        changed = self.ok(self.as_(
            admin, "admin/events/save/", id=made["id"], title="Reunion 2",
            starts_at="2030-01-02T18:00:00+08:00"))["event"]
        self.assertEqual((changed["title"], changed["ends_at"], changed["location"]), ("Reunion 2", None, ""))
        for state in ("published", "cancelled", "archived", "draft"):
            answer = self.ok(self.as_(admin, "admin/events/state/", id=made["id"], state=state))
            self.assertEqual(answer["event"]["state"], state)
        self.assertEqual(FraternityAudit.objects.filter(site=self.site).count(), 6)

    def test_times_need_a_zone_and_the_end_is_not_before_the_start(self):
        admin = self.admin()
        for body in ({"starts_at": "2030-01-01T18:00:00"},
                     {"starts_at": "2030-01-01T18:00:00+08:00", "ends_at": "2030-01-01T17:00:00+08:00"}):
            self.assert_error(self.as_(admin, "admin/events/save/", title="x", **body), 400, "invalid_request")
        self.assertFalse(FraternityEvent.objects.exists())

    def test_members_see_published_and_cancelled_upcoming_and_past(self):
        later = self.event(days=9)
        soon = self.event(days=2, state="cancelled")
        ongoing = self.event(days=0, hours=None)
        FraternityEvent.objects.filter(pk=ongoing.pk).update(
            starts_at=timezone.now() - timedelta(hours=1), ends_at=timezone.now() + timedelta(hours=1))
        past = self.event(days=-3)
        older = self.event(days=-9, hours=2)
        self.event(state="draft")
        self.event(state="archived")
        member = self.person()
        upcoming = [e["id"] for e in self.ok(self.as_(member, "events/", when="upcoming"))["items"]]
        self.assertEqual(upcoming, [ongoing.public_id, soon.public_id, later.public_id])
        found = self.ok(self.as_(member, "events/", when="past"))
        self.assertEqual([e["id"] for e in found["items"]], [past.public_id, older.public_id])

    def test_the_list_does_not_query_per_event(self):
        member = self.person()
        token = self.token(member)

        def queries():
            from django.test.utils import CaptureQueriesContext
            with CaptureQueriesContext(connection) as seen:
                self.ok(self.post("events/", token=token))
            return len(seen)

        self.event()
        queries()  # the first call of a session writes its own things
        one = queries()
        for _ in range(5):
            self.event()
        self.assertEqual(queries(), one)

    def test_rsvp_and_changing_it_keeps_one_row(self):
        event, member = self.event(), self.person()
        other = self.person()
        self.ok(self.as_(other, "events/rsvp/", id=event.public_id, answer="maybe"))
        for answer in ("going", "not_going"):
            found = self.ok(self.as_(member, "events/rsvp/", id=event.public_id, answer=answer))["event"]
            self.assertEqual(found["my_answer"], answer)
        self.assertEqual(found["counts"], {"going": 0, "maybe": 1, "not_going": 1})
        self.assertEqual(FraternityRsvp.objects.filter(profile=member).count(), 1)
        self.assert_error(
            self.as_(member, "events/rsvp/", id=event.public_id, answer="yes"), 400, "invalid_request")

    def test_rsvp_is_refused_on_cancelled_past_draft_and_archived(self):
        member = self.person()
        for event in (self.event(state="cancelled"), self.event(days=-1), self.event(days=-1, hours=2)):
            self.assert_error(
                self.as_(member, "events/rsvp/", id=event.public_id, answer="going"), 409, "rsvp_closed")
        for event in (self.event(state="draft"), self.event(state="archived")):
            response = self.as_(member, "events/rsvp/", id=event.public_id, answer="going")
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertFalse(FraternityRsvp.objects.exists())

    def test_attendance_records_and_export(self):
        admin, event = self.admin(), self.event()
        going = self.person(first="=cmd", last="Aaa", batch=3, share_contact=True)
        maybe = self.person(first="Bea", last="Bbb", batch=4)
        for person, answer in ((going, "going"), (maybe, "maybe")):
            self.ok(self.as_(person, "events/rsvp/", id=event.public_id, answer=answer))
        found = self.ok(self.as_(admin, "admin/events/rsvps/", id=event.public_id))
        self.assertEqual(
            [(r["member_id"], r["name"], r["batch"], r["answer"]) for r in found["items"]],
            [(going.public_id, "=cmd Aaa", 3, "going"), (maybe.public_id, "Bea Bbb", 4, "maybe")])
        only = self.ok(self.as_(admin, "admin/events/rsvps/", id=event.public_id, answer="maybe"))
        self.assertEqual(only["total"], 1)
        response = self.as_(admin, "admin/events/export/", id=event.public_id)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Cache-Control"], "no-store")  # the surface's own rule for every reply
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["name", "batch", "answer", "answered_at"])
        self.assertEqual(rows[1][:3], ["'=cmd Aaa", "3", "going"])
        self.assertNotIn(going.member.email, response.content.decode("utf-8-sig"))
        entry = FraternityAudit.objects.get(site=self.site, action="event_rsvps_exported")
        self.assertEqual((entry.target, entry.detail), (event.public_id, {"rows": 2}))


class ContentAccessTests(ContentTestCase):
    def body(self, path, event):
        """A body that would be accepted, so the refusal comes from the gate."""
        lists = ("announcements/", "events/", "admin/announcements/", "admin/events/")
        return {**BODIES.get(path, {}), **({} if path in lists else {"id": event.public_id})}

    def test_another_sites_id_is_404(self):
        admin, member = self.admin(), self.person()
        event, news = self.event(site=self.other_site), self.announcement(site=self.other_site)
        calls = [(member, "events/rsvp/", event)]
        calls += [(admin, path, event) for path in (
            "admin/events/save/", "admin/events/state/", "admin/events/rsvps/", "admin/events/export/")]
        calls += [(admin, path, news) for path in ("admin/announcements/save/", "admin/announcements/state/")]
        for who, path, row in calls:
            response = self.as_(who, path, id=row.public_id, **BODIES.get(path, {}))
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        for path in ("announcements/", "events/", "admin/announcements/", "admin/events/"):
            who = admin if path.startswith("admin/") else member
            self.assertEqual(self.ok(self.as_(who, path))["total"], 0, path)
        event.refresh_from_db()
        news.refresh_from_db()
        self.assertEqual((event.title, news.title), ("Sample Event", "Sample News"))
        self.assertFalse(FraternityAudit.objects.exists())
        self.assertFalse(FraternityRsvp.objects.exists())

    def test_a_member_gets_404_on_every_admin_route(self):
        member = self.person()
        event = self.event()
        for path in ADMIN_ROUTES:
            response = self.as_(member, path, **self.body(path, event))
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    def test_a_suspended_person_is_signed_out(self):
        event = self.event()
        admin = self.admin()
        tokens = self.token(admin)
        FraternityProfile.objects.filter(pk=admin.pk).update(status=SUSPENDED)
        for path in MEMBER_ROUTES + ADMIN_ROUTES:
            self.assert_error(self.post(path, token=tokens, **self.body(path, event)), 401, "signed_out")


@skipUnless(connection.vendor == "postgresql", "needs two real connections")
@override_settings(
    MEMBERS_ENABLED=True, FRATERNITY_ENABLED=True, BILLING_ENABLED=True, SITE_PARENT_HOST="negosyotest.com")
class RsvpRaceTests(TransactionTestCase):
    def test_answers_that_arrive_together_leave_one_row(self):
        site = make_fraternity("race@example.test", "race-clan", "Race Clan")
        member = services.create_member(
            site, full_name="Sample Racer", email="racer@example.test", mobile="09171230000",
            source=FRATERNITY_CLAIM, email_state=PENDING)
        profile = FraternityProfile.objects.create(
            site=site, member=member, first_name="Sample", last_name="Racer", batch=1)
        event = FraternityEvent.objects.create(
            site=site, title="Race", state="published", starts_at=timezone.now() + timedelta(days=1))
        barrier, errors = threading.Barrier(4), []

        def run(value):
            try:
                barrier.wait(timeout=10)
                answer_event(site, profile, event.public_id, value)
            except Exception as error:  # noqa: BLE001 - reported by the assertion below
                errors.append(repr(error))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, args=(value,)) for value in ("going", "maybe") * 2]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(FraternityRsvp.objects.filter(event=event, profile=profile).count(), 1)
