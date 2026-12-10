"""Email Marketing BE-B (ClickUp z8uq9mrxem): a store's bulk and scheduled email, the unsubscribe link, the owner
routes of the Santé Dashboard. The transport is the fake outbox; the store's sender helpers (BE-A) are mocked.
Every name and address is made up."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.inquiries.tests.test_stored import StoredOwnerTestCase
from apps.members import sessions
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.notifications import email_bulk, email_transport as et, retention as notifications_retention
from apps.notifications.models import EmailBulkBatch, EmailBulkRecipient, EmailUnsubscribe
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
OWNER_BASE = "/storefront/v1/member/owner/email/bulk/"
IDENTITY = ("support@santestore.example.test", "Ana's Store")
REPLY_TO = "support@santestore.example.test"
SUBJECT, TEXT = "Big sale this week", "Hello! Everything is 20 percent off until Sunday."
URL = "https://api.example.test"


def key(n):
    return f"key-email-{n:04d}"


@override_settings(
    EMAIL_MARKETING_ENABLED=True, EMAIL_UNSUBSCRIBE_BASE_URL=URL, EMAIL_BULK_DAILY_LIMIT=2000,
    MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET, BILLING_ENABLED=True,
)
class EmailCase(StoredOwnerTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        et.clear_outbox()
        self.addCleanup(et.clear_outbox)
        self.ready = True
        self.sleeps = []
        for target, value in (
            (email_bulk, mock.patch.object(email_bulk, "store_identity", side_effect=lambda site: IDENTITY if self.ready else ("", ""))),
            (email_bulk, mock.patch.object(email_bulk, "store_reply_to", side_effect=lambda site: REPLY_TO if self.ready else "")),
            (email_bulk.time, mock.patch.object(email_bulk.time, "sleep", side_effect=self.sleeps.append)),
            (email_bulk, mock.patch.object(email_bulk.transaction, "on_commit", side_effect=lambda fn: None)),
        ):
            value.start()
            self.addCleanup(value.stop)
        self.root = f"/v1/sites/{self.site_id}/email/bulk/"
        self.members = [self.member(i) for i in range(3)]

    def member(self, n, site=None, **fields):
        fields.setdefault("email", f"m{n}@buyer.test")
        return new_member(site or self.site, name=f"Member {n}", **fields)

    def body(self, n=1, **extra):
        return {"subject": SUBJECT, "text": TEXT, "audience": "all", "idempotency_key": key(n), **extra}

    def create(self, n=1, **extra):
        return self.send("post", self.root + "create/", self.body(n, **extra))

    def make(self, n=1, **extra):
        response = self.create(n, **extra)
        self.assertIn(response.status_code, (200, 201), response.content)
        return EmailBulkBatch.objects.get(public_id=response.json()["id"])

    def code(self, response):
        return response.status_code, response.json().get("error", {}).get("code")

    def later(self, days=2):
        return (timezone.now() + timedelta(days=days)).isoformat()


class AudienceTests(EmailCase):
    def test_all_members_with_a_valid_email_each_once_unverified_included(self):
        self.member(10, email_state="pending")
        chosen, left = email_bulk.audience(self.site)
        self.assertEqual(len(chosen), 4)
        self.assertEqual(left, {})

    def test_left_out_with_a_count_each(self):
        self.member(11, email="")  # no email is simply not an address: not counted
        bad = new_member(self.site, name="Bad", email="not-an-address")
        for n, reason in ((20, "unsubscribed"), (21, "bounced"), (22, "complained")):
            m = self.member(n)
            EmailUnsubscribe.objects.create(site=self.site, email=m.email, reason=reason)
        chosen, left = email_bulk.audience(self.site)
        self.assertEqual(len(chosen), 3)
        self.assertEqual(left, {"invalid": 1, "unsubscribed": 1, "bounced": 1, "complained": 1})
        self.assertNotIn(bad.pk, [c[0] for c in chosen])

    def test_another_stores_members_and_unsubscribes_do_not_count(self):
        self.member(30, site=self.ben_site)
        EmailUnsubscribe.objects.create(site=self.ben_site, email=self.members[0].email, reason="unsubscribed")
        chosen, left = email_bulk.audience(self.site)
        self.assertEqual((len(chosen), left), (3, {}))

    def test_preview_route(self):
        response = self.send("post", self.root + "preview/", {"audience": "all"})
        self.assertEqual(response.json(), {"audience": "all", "size": 3, "left_out": {}, "sender_ready": True})
        self.ready = False
        self.assertFalse(self.send("post", self.root + "preview/", {"audience": "all"}).json()["sender_ready"])
        self.assertEqual(self.code(self.send("post", self.root + "preview/", {"audience": "pick"}))[1], "invalid_audience")


class SenderTests(EmailCase):
    def test_a_store_with_no_sender_cannot_send_or_schedule(self):
        self.ready = False
        self.assertEqual(self.code(self.create()), (409, "email_not_set_up"))
        self.assertEqual(self.code(self.create(2, scheduled_at=self.later())), (409, "email_not_set_up"))
        self.assertFalse(EmailBulkBatch.objects.exists())
        self.assertFalse(self.get(self.root + "status/").json()["sender_ready"])

    def test_no_unsubscribe_base_url_cannot_send(self):
        with override_settings(EMAIL_UNSUBSCRIBE_BASE_URL=""):
            self.assertEqual(self.code(self.create()), (409, "unsubscribe_link"))

    def test_switch_off_is_404_everywhere(self):
        with override_settings(EMAIL_MARKETING_ENABLED=False):
            self.assertEqual(self.get(self.root).status_code, 404)
            self.assertEqual(self.create().status_code, 404)
            self.assertEqual(self.get(self.root + "status/").status_code, 404)
            self.assertEqual(email_bulk.drain(1), 0)
            self.assertEqual(email_bulk.start_due(), 0)


class SendTests(EmailCase):
    def test_create_writes_recipients_and_drain_sends_with_headers_and_identity(self):
        response = self.create()
        self.assertEqual(response.status_code, 201)
        out = response.json()
        self.assertEqual((out["state"], out["size"], out["subject"], out["left_out"]), ("waiting", 3, SUBJECT, {}))
        self.assertNotIn("m0@buyer.test", response.content.decode())
        batch = EmailBulkBatch.objects.get()
        # Unsubscribe links carry a signing timestamp: freeze it so the re-sign below cannot straddle a second.
        with mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp()):
            self.assertEqual(email_bulk.drain(batch.pk), 3)
            self.assertEqual(len(et.outbox), 3)
            for message in et.outbox:
                self.assertEqual((message.from_addr, message.from_name, message.reply_to), (*IDENTITY, REPLY_TO))
                self.assertEqual(message.subject, SUBJECT)
                self.assertTrue(message.text.startswith(TEXT))
                url = email_bulk.unsubscribe_url(self.site, message.to)
                self.assertIn(url, message.text)
                self.assertEqual(message.headers["List-Unsubscribe"], f"<{url}>")
                self.assertEqual(message.headers["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
                self.assertTrue(url.startswith(URL + "/v1/email/unsubscribe/"))
        self.assertEqual(sorted(m.to for m in et.outbox), sorted(m.email for m in self.members))
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent, batch.failed, batch.not_sent), ("finished", 3, 0, 0))
        self.assertIsNotNone(batch.finished_at)

    def test_addresses_are_masked_when_the_batch_ends(self):
        batch = self.make()
        self.assertTrue(batch.recipients.filter(email="m0@buyer.test").exists())
        email_bulk.drain(batch.pk)
        emails = set(batch.recipients.values_list("email", flat=True))
        self.assertEqual(emails, {"m***@buyer.test"})
        self.assertFalse(batch.recipients.exclude(name="").exists())
        self.assertEqual(batch.recipients.filter(state="sent").count(), 3)

    def test_same_key_is_the_same_batch(self):
        first = self.create().json()
        again = self.create()
        self.assertEqual((again.status_code, again.json()["id"]), (200, first["id"]))
        self.assertEqual(EmailBulkBatch.objects.count(), 1)

    def test_one_active_batch_per_store(self):
        self.make(1)
        self.assertEqual(self.code(self.create(2)), (409, "batch_running"))

    def test_validation(self):
        for field, value in (("subject", ""), ("subject", "a\nb"), ("subject", "x" * 151), ("text", "  ")):
            with self.subTest(field=field):
                response = self.create(**{field: value})
                self.assertEqual(self.code(response), (422, "invalid"))
        self.assertEqual(self.code(self.create(idempotency_key="x")), (422, "invalid"))
        self.assertEqual(self.code(self.create(audience="pick")), (400, "invalid_audience"))

    def test_nobody_to_send_to(self):
        EmailUnsubscribe.objects.bulk_create([EmailUnsubscribe(site=self.site, email=m.email) for m in self.members])
        self.assertEqual(self.code(self.create()), (409, "empty_audience"))

    def test_daily_cap_refuses_a_batch_that_does_not_fit_and_counts_sent(self):
        with override_settings(EMAIL_BULK_DAILY_LIMIT=2):
            self.assertEqual(self.code(self.create()), (409, "daily_cap"))
        with override_settings(EMAIL_BULK_DAILY_LIMIT=3):
            batch = self.make()
            email_bulk.drain(batch.pk)
            status = self.get(self.root + "status/").json()
            self.assertEqual((status["used_today"], status["left_today"], status["daily_limit"]), (3, 0, 3))
            self.assertEqual(self.code(self.create(2)), (409, "daily_cap"))

    def test_daily_cap_reached_mid_batch_ends_it_with_the_rest_not_sent(self):
        batch = self.make()
        with override_settings(EMAIL_BULK_DAILY_LIMIT=2):
            EmailBulkRecipient.objects.filter(batch=batch, position=0).update(state="sent", sent_at=timezone.now())
            email_bulk.drain(batch.pk)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.end_reason), ("ended", "daily_cap"))
        self.assertEqual((batch.sent, batch.not_sent), (2, 1))

    def test_chunks_of_100_paced_between_calls(self):
        sizes = []
        real = et.send_batch
        with mock.patch.object(et, "send_batch", side_effect=lambda msgs: (sizes.append(len(msgs)), real(msgs))[1]):
            for n in range(3, 250):
                self.member(100 + n)
            batch = self.make()
            email_bulk.drain(batch.pk)
        self.assertEqual(sizes, [100, 100, 50])
        self.assertEqual(self.sleeps.count(email_bulk.CALL_GAP), 3)
        self.assertEqual(len(et.outbox), 250)

    def test_a_429_is_retried_with_a_wait_then_sent(self):
        results = [[et.SendResult(False, "", "rate_limited")] * 3, [et.SendResult(False, "", "rate_limited")] * 3]
        real = et.send_batch

        def fake(msgs):
            return results.pop(0) if results else real(msgs)

        with mock.patch.object(et, "send_batch", side_effect=fake):
            batch = self.make()
            email_bulk.drain(batch.pk)
        self.assertEqual([s for s in self.sleeps if s != email_bulk.CALL_GAP], [1, 2])
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent), ("finished", 3))

    def test_a_429_that_does_not_clear_leaves_the_emails_waiting_for_the_next_tick(self):
        limited = lambda msgs: [et.SendResult(False, "", "rate_limited") for _ in msgs]  # noqa: E731
        with mock.patch.object(et, "send_batch", side_effect=limited):
            batch = self.make()
            email_bulk.drain(batch.pk)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent, batch.failed), ("sending", 0, 0))
        self.assertEqual(batch.recipients.filter(state="waiting").count(), 3)
        self.assertEqual(email_bulk.drain_active(), 1)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent), ("finished", 3))

    def test_a_provider_failure_marks_the_email_failed_with_its_code(self):
        bad = lambda msgs: [et.SendResult(False, "", "rejected") for _ in msgs]  # noqa: E731
        with mock.patch.object(et, "send_batch", side_effect=bad):
            batch = self.make()
            email_bulk.drain(batch.pk)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent, batch.failed), ("finished", 0, 3))
        self.assertEqual(set(batch.recipients.values_list("reason", flat=True)), {"rejected"})

    def test_a_run_that_died_does_not_send_again(self):
        batch = self.make()
        EmailBulkRecipient.objects.filter(batch=batch, position=0).update(state="sending")
        email_bulk.drain(batch.pk)
        self.assertEqual(len(et.outbox), 2)
        batch.refresh_from_db()
        self.assertEqual((batch.sent, batch.failed), (2, 1))

    def test_someone_who_unsubscribed_after_the_batch_started_is_skipped(self):
        batch = self.make()
        email_bulk.suppress(self.site, self.members[1].email)
        email_bulk.drain(batch.pk)
        self.assertNotIn(self.members[1].email, [m.to for m in et.outbox])
        batch.refresh_from_db()
        self.assertEqual((batch.sent, batch.not_sent), (2, 1))

    def test_stop_and_cancel_on_a_sending_batch(self):
        batch = self.make()
        out = self.send("post", f"{self.root}{batch.public_id}/cancel/").json()
        self.assertEqual((out["state"], out["not_sent"], out["end_reason"]), ("stopped", 3, "stopped"))
        self.assertEqual(self.send("post", f"{self.root}{batch.public_id}/cancel/").json()["state"], "stopped")
        self.assertEqual(email_bulk.drain(batch.pk), 0)
        self.assertEqual(et.outbox, [])
        self.assertEqual(set(batch.recipients.values_list("email", flat=True)), {"m***@buyer.test"})
        self.make(2)  # the store can send again

    def test_cancel_of_a_finished_batch_is_refused(self):
        batch = self.make()
        email_bulk.drain(batch.pk)
        self.assertEqual(self.code(self.send("post", f"{self.root}{batch.public_id}/cancel/")), (409, "not_running"))

    def test_the_store_without_a_sender_when_draining_ends_the_batch(self):
        batch = self.make()
        self.ready = False
        email_bulk.drain(batch.pk)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.end_reason, batch.not_sent), ("ended", "email_not_set_up", 3))
        self.assertEqual(et.outbox, [])


class ScheduleTests(EmailCase):
    def test_creates_a_scheduled_batch_with_no_recipients(self):
        response = self.create(scheduled_at=self.later())
        self.assertEqual(response.status_code, 201)
        out = response.json()
        self.assertEqual((out["state"], out["size"]), ("scheduled", 3))
        self.assertFalse(EmailBulkRecipient.objects.exists())

    def test_a_time_without_a_zone_is_manila_time(self):
        when = (timezone.now() + timedelta(days=3)).astimezone(email_bulk.MANILA).replace(tzinfo=None, microsecond=0)
        batch = self.make(scheduled_at=when.isoformat())
        self.assertEqual(batch.scheduled_at.utcoffset(), timedelta(0))
        self.assertEqual(batch.scheduled_at.astimezone(email_bulk.MANILA).replace(tzinfo=None), when)

    def test_time_limits(self):
        soon = (timezone.now() + timedelta(minutes=2)).isoformat()
        self.assertEqual(self.code(self.create(1, scheduled_at=soon)), (422, "too_soon"))
        self.assertEqual(self.code(self.create(2, scheduled_at=self.later(31))), (422, "too_far"))
        self.assertEqual(self.code(self.create(3, scheduled_at="soon")), (422, "invalid"))
        self.assertEqual(self.create(4, scheduled_at=self.later(29)).status_code, 201)

    def test_a_scheduled_batch_does_not_block_an_ordinary_one(self):
        self.make(1, scheduled_at=self.later())
        self.assertEqual(self.create(2).status_code, 201)

    def test_edit_then_cancel(self):
        batch = self.make(scheduled_at=self.later())
        self.member(40)
        new_time = self.later(5)
        out = self.send("post", f"{self.root}{batch.public_id}/update/", {"subject": "New subject", "scheduled_at": new_time}).json()
        self.assertEqual((out["subject"], out["size"], out["text"]), ("New subject", 4, TEXT))
        cancelled = self.send("post", f"{self.root}{batch.public_id}/cancel/").json()
        self.assertEqual((cancelled["state"], cancelled["end_reason"]), ("cancelled", "cancelled"))
        self.assertEqual(self.send("post", f"{self.root}{batch.public_id}/cancel/").json()["state"], "cancelled")
        self.assertEqual(self.code(self.send("post", f"{self.root}{batch.public_id}/update/", {"text": "x"})), (409, "already_started"))

    def test_update_of_an_unscheduled_batch_is_not_found(self):
        batch = self.make()
        self.assertEqual(self.code(self.send("post", f"{self.root}{batch.public_id}/update/", {"text": "x"}))[0], 404)

    def test_start_due_is_idempotent_and_starts_only_when_due(self):
        batch = self.make(scheduled_at=self.later())
        self.assertEqual(email_bulk.start_due(), 0)
        batch.refresh_from_db()
        self.assertEqual(batch.state, "scheduled")
        due = batch.scheduled_at + timedelta(minutes=1)
        self.assertEqual(email_bulk.start_due(now=due), 1)
        self.assertEqual(email_bulk.start_due(now=due), 0)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.size), ("waiting", 3))
        self.assertEqual(batch.recipients.count(), 3)
        email_bulk.drain(batch.pk)
        self.assertEqual(len(et.outbox), 3)

    def test_the_audience_is_recounted_at_start(self):
        batch = self.make(scheduled_at=self.later())
        email_bulk.suppress(self.site, self.members[0].email)
        email_bulk.start_due(now=batch.scheduled_at + timedelta(minutes=1))
        batch.refresh_from_db()
        self.assertEqual((batch.size, batch.left_out), (2, {"unsubscribed": 1}))

    def test_cancelled_never_starts(self):
        batch = self.make(scheduled_at=self.later())
        self.send("post", f"{self.root}{batch.public_id}/cancel/")
        self.assertEqual(email_bulk.start_due(now=batch.scheduled_at + timedelta(hours=1)), 0)
        batch.refresh_from_db()
        self.assertEqual(batch.state, "cancelled")

    def test_start_ends_with_a_reason_when_it_cannot_go(self):
        cases = (("ready", "email_not_set_up"), ("empty", "empty_audience"), ("cap", "daily_cap"))
        batches = [self.make(n, scheduled_at=self.later(n + 1)) for n, _ in enumerate(cases, 1)]
        for batch, (setup, reason) in zip(batches, cases):
            if setup == "ready":
                self.ready = False
            elif setup == "empty":
                self.ready = True
                EmailUnsubscribe.objects.bulk_create([EmailUnsubscribe(site=self.site, email=m.email) for m in self.members])
            else:
                EmailUnsubscribe.objects.all().delete()
            with override_settings(EMAIL_BULK_DAILY_LIMIT=1 if setup == "cap" else 2000):
                email_bulk.start_due(now=batch.scheduled_at + timedelta(minutes=1))
            batch.refresh_from_db()
            self.assertEqual((batch.state, batch.end_reason, batch.not_sent), ("ended", reason, batch.size), setup)

    def test_a_due_batch_waits_while_another_is_sending(self):
        batch = self.make(1, scheduled_at=self.later())
        EmailBulkBatch.objects.create(site=self.site, created_by=self.account, request_id=key(9), subject="x", text="x", state="sending")
        email_bulk.start_due(now=batch.scheduled_at + timedelta(minutes=1))
        batch.refresh_from_db()
        self.assertEqual(batch.state, "scheduled")

    def test_the_tick_starts_and_sends(self):
        batch = self.make(scheduled_at=self.later())
        email_bulk.drain_active(now=batch.scheduled_at + timedelta(minutes=1))
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent), ("finished", 3))


class UnsubscribeTests(EmailCase):
    def link(self, member=None):
        return f"/v1/email/unsubscribe/{email_bulk.token_for(self.site, (member or self.members[0]).email)}/"

    def test_get_shows_and_changes_nothing_post_records(self):
        path = self.link()
        got = self.client.get(path, secure=True)
        self.assertEqual((got.status_code, got.json()), (200, {"email": "m***@buyer.test", "unsubscribed": False}))
        self.assertFalse(EmailUnsubscribe.objects.exists())
        posted = self.client.post(path, data="List-Unsubscribe=One-Click", content_type="application/x-www-form-urlencoded", secure=True)
        self.assertEqual((posted.status_code, posted.json()["unsubscribed"]), (200, True))
        row = EmailUnsubscribe.objects.get()
        self.assertEqual((row.site_id, row.email, row.reason), (self.site.pk, self.members[0].email, "unsubscribed"))
        self.assertEqual(self.client.post(path, secure=True).status_code, 200)  # idempotent
        self.assertEqual(EmailUnsubscribe.objects.count(), 1)
        self.assertTrue(self.client.get(path, secure=True).json()["unsubscribed"])

    def test_html_page_for_a_browser(self):
        path = self.link()
        page = self.client.get(path, secure=True, HTTP_ACCEPT="text/html")
        self.assertEqual(page["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("<form", page.content.decode())
        self.assertNotIn("m0@buyer.test", page.content.decode())
        done = self.client.post(path, secure=True, HTTP_ACCEPT="text/html")
        self.assertIn("Unsubscribed", done.content.decode())
        self.assertEqual(EmailUnsubscribe.objects.count(), 1)

    def test_a_bad_token_is_404_and_so_is_a_token_of_another_salt(self):
        from django.core import signing

        for token in ("nope", signing.dumps({"s": self.site.public_id, "e": "a@b.test"}, salt="other")):
            self.assertEqual(self.client.post(f"/v1/email/unsubscribe/{token}/", secure=True).status_code, 404)
        self.assertFalse(EmailUnsubscribe.objects.exists())

    def test_works_with_the_switch_off_and_the_token_does_not_expire(self):
        path = self.link()
        with override_settings(EMAIL_MARKETING_ENABLED=False), mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 86400 * 800):
            self.assertEqual(self.client.post(path, secure=True).status_code, 200)

    def test_the_link_in_a_sent_email_unsubscribes_that_person_only_for_that_store(self):
        batch = self.make()
        email_bulk.drain(batch.pk)
        first = et.outbox[0]
        path = first.headers["List-Unsubscribe"].strip("<>").replace(URL, "")
        self.assertEqual(self.client.post(path, secure=True).status_code, 200)
        self.assertTrue(email_bulk.is_unsubscribed(self.site, first.to))
        self.assertFalse(email_bulk.is_unsubscribed(self.ben_site, first.to))
        self.assertEqual(email_bulk.audience(self.site)[1], {"unsubscribed": 1})

    def test_suppress_keeps_the_first_reason(self):
        self.assertTrue(email_bulk.suppress(self.site, "A@Buyer.test", "bounced"))
        self.assertFalse(email_bulk.suppress(self.site, "a@buyer.test", "unsubscribed"))
        self.assertEqual(EmailUnsubscribe.objects.get().reason, "bounced")


class IsolationAndAuditTests(EmailCase):
    def test_another_store_cannot_see_or_change_a_batch(self):
        batch = self.make(scheduled_at=self.later())
        base = f"/v1/sites/{self.ben_site_id}/email/bulk/"
        self.assertEqual(self.get(f"{base}{batch.public_id}/", client=self.ben).status_code, 404)
        self.assertEqual(self.send("post", f"{base}{batch.public_id}/cancel/", client=self.ben).status_code, 404)
        self.assertEqual(self.send("post", f"{base}{batch.public_id}/update/", {"text": "x"}, client=self.ben).status_code, 404)
        self.assertEqual(self.get(base, client=self.ben).json()["items"], [])
        self.assertEqual(self.get(f"/v1/sites/{self.site_id}/email/bulk/", client=self.ben).status_code, 404)
        batch.refresh_from_db()
        self.assertEqual(batch.state, "scheduled")

    def test_the_list_pages_newest_first(self):
        ids = []
        for n in range(1, 4):
            ids.append(self.make(n, scheduled_at=self.later(n + 1)).public_id)
        first = self.get(self.root + "?limit=2").json()
        self.assertEqual([i["id"] for i in first["items"]], ids[::-1][:2])
        second = self.get(f"{self.root}?limit=2&cursor={first['next_cursor']}").json()
        self.assertEqual(([i["id"] for i in second["items"]], second["next_cursor"]), (ids[:1], None))
        self.assertEqual(self.code(self.get(self.root + "?cursor=ebk_" + "ab" * 12)), (422, "invalid_cursor"))

    def test_no_address_subject_or_text_in_audit_or_logs(self):
        with self.assertLogs("apps.notifications.email_bulk", level="DEBUG") as logs, mock.patch.object(
                email_bulk, "_send_with_retry", side_effect=RuntimeError("boom m0@buyer.test")):
            batch = self.make()
            email_bulk.drain(batch.pk)
            email_bulk.logger.error("probe")  # assertLogs needs one record
        self.assertNotIn("buyer.test", "".join(logs.output))
        self.assertNotIn(SUBJECT, "".join(logs.output))
        batch = self.make(2, scheduled_at=self.later())
        self.send("post", f"{self.root}{batch.public_id}/cancel/")
        events = list(AccountAuditEvent.objects.filter(event__startswith="email_bulk").values_list("event", "detail"))
        self.assertTrue(events)
        blob = repr(events)
        for secret in ("buyer.test", SUBJECT, "20 percent"):
            self.assertNotIn(secret, blob)
        self.assertIn(batch.public_id, blob)


class RetentionTests(EmailCase):
    def test_a_batch_is_deleted_180_days_after_it_was_created_unless_active(self):
        old = self.make(1)
        email_bulk.drain(old.pk)
        fresh = self.make(2)
        email_bulk.drain(fresh.pk)
        EmailBulkBatch.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=181))
        active = EmailBulkBatch.objects.create(
            site=self.site, created_by=self.account, request_id=key(5), subject="s", text="t", state="sending",
            created_at=timezone.now() - timedelta(days=200))
        now = timezone.now()
        self.assertEqual(notifications_retention.email_bulk_batches(now, True), 1)
        self.assertEqual(notifications_retention.email_bulk_batches(now, False), 1)
        self.assertEqual(set(EmailBulkBatch.objects.values_list("pk", flat=True)), {active.pk, fresh.pk})
        self.assertFalse(EmailBulkRecipient.objects.filter(batch=old).exists())
        self.assertIn("email_bulk_batches", notifications_retention.DAILY_RULES)


class OwnerRouteTests(EmailCase):
    def setUp(self):
        super().setUp()
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    def o(self, tail, token=None, host=HOST, **fields):
        body = {"host": host, "token": self.token if token is None else token, **fields}
        return self.client.post(OWNER_BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        bid = "ebk_" + "ab" * 12
        k = self.body()
        routes = [("status/", {}), ("", {}), ("preview/", {"audience": "all"}), ("create/", k), (f"{bid}/", {}),
                  (f"{bid}/update/", {"text": "x"}), (f"{bid}/cancel/", {})]
        for label, kwargs in {"signed out": {"token": ""}, "non-owner": {"token": self.buyer_token},
                              "unknown host": {"host": "nowhere.negosyotest.com"}}.items():
            for tail, fields in routes:
                with self.subTest(case=label, route=tail):
                    response = self.o(tail, **kwargs, **fields)
                    self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
                    self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(EmailBulkBatch.objects.exists())

    def test_switch_off_is_404_for_the_owner_too(self):
        with override_settings(EMAIL_MARKETING_ENABLED=False):
            self.assertEqual(self.o("status/").status_code, 404)

    def test_the_owner_previews_creates_reads_updates_and_cancels(self):
        # the owner and the buyer are members too: 5 in all
        self.assertEqual(self.o("preview/", audience="all").json()["size"], 5)
        self.assertEqual(self.o("status/").json()["sender_ready"], True)
        made = self.o("create/", **self.body(1, scheduled_at=self.later()))
        self.assertEqual(made.status_code, 201, made.content)
        bid = made.json()["id"]
        self.assertEqual(self.o("create/", **self.body(1, scheduled_at=self.later())).status_code, 200)
        self.assertEqual(self.o("").json()["items"][0]["id"], bid)
        self.assertEqual(self.o(f"{bid}/").json()["subject"], SUBJECT)
        self.assertEqual(self.o(f"{bid}/update/", subject="Changed").json()["subject"], "Changed")
        self.assertEqual(self.o(f"{bid}/cancel/").json()["state"], "cancelled")
        event = AccountAuditEvent.objects.get(event="email_bulk_scheduled")
        self.assertEqual(event.detail["via"], "(Santé Dashboard)")
        self.assertNotIn("buyer.test", repr(event.detail))

    def test_not_set_up_and_missing_fields(self):
        self.ready = False
        self.assertFalse(self.o("preview/", audience="all").json()["sender_ready"])
        response = self.o("create/", **self.body())
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "email_not_set_up"))
        self.assertEqual(self.o("create/", subject=SUBJECT).status_code, 400)

    def test_another_stores_owner_cannot_reach_this_batch(self):
        batch = self.make(scheduled_at=self.later())
        ben_owner = new_member(self.ben_site, name="Ben Owner", email="benowner@buyer.test")
        link(self.ben_site, ben_owner)
        ben_token = sessions.create_session(self.ben_site, ben_owner)[1]
        response = self.o(f"{batch.public_id}/", token=ben_token, host="bens-store.negosyotest.com")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.o(f"{batch.public_id}/cancel/", token=ben_token).status_code, 404)


class RealSenderTests(EmailCase):
    """With BE-A's real helpers: the sender is the store's StoreEmailSettings row."""

    def setUp(self):
        super().setUp()
        for name in ("store_identity", "store_reply_to"):
            patch = mock.patch.object(email_bulk, name, getattr(et, name))
            patch.start()
            self.addCleanup(patch.stop)

    def test_no_settings_row_is_not_set_up_and_a_row_with_an_address_sends_from_it(self):
        from apps.inquiries.models import StoreEmailSettings

        self.assertEqual(self.code(self.create()), (409, "email_not_set_up"))
        self.assertFalse(self.send("post", self.root + "preview/", {"audience": "all"}).json()["sender_ready"])
        StoreEmailSettings.objects.create(site=self.site, from_address="support@santestore.example.test", from_name="Ana's Store")
        self.assertTrue(self.send("post", self.root + "preview/", {"audience": "all"}).json()["sender_ready"])
        batch = self.make()
        email_bulk.drain(batch.pk)
        message = et.outbox[0]
        self.assertEqual((message.from_addr, message.reply_to), ("support@santestore.example.test",) * 2)
        self.assertIn("List-Unsubscribe", message.headers)
