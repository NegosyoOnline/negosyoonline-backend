"""The daily email that stores are due for erasure (ClickUp z8uq9mu7v3). Time is patched, never read."""
import logging
from unittest import mock

from django.conf import settings
from django.core import mail
from django.test import override_settings

from apps.lifecycle import tasks, workflow
from apps.lifecycle.models import ErasureHold
from apps.lifecycle.tests.base import NOW, LifecycleTestCase, days, ended_site
from apps.lifecycle.tests.run_base import ON, staff_user
from apps.notifications.services import EmailNotSent

ADDRESS, FALLBACK = "erasure-alerts@example.test", "billing-alerts@example.test"


def run_at(now=NOW):
    with mock.patch("apps.lifecycle.tasks.timezone.now", return_value=now):
        return tasks.due_reminder()


@override_settings(LIFECYCLE_ALERT_EMAIL=ADDRESS, BILLING_STAFF_ALERT_EMAIL="", **ON)
class DueReminderTests(LifecycleTestCase):
    def setUp(self):
        self.staff = staff_user()

    def test_the_switch_off_does_nothing_and_reads_no_lifecycle_table(self):
        ended_site()
        with override_settings(SITE_ERASURE_ENABLED=False), mock.patch(
            "apps.lifecycle.tasks.workflow.unbatched_due"
        ) as read:
            result = run_at()
        read.assert_not_called()
        self.assertEqual(result, {"due": 0, "sent": False})
        self.assertEqual(len(mail.outbox), 0)

    def test_zero_due_sends_nothing(self):
        ended_site(due=NOW + days(3))
        self.assertEqual(run_at(), {"due": 0, "sent": False})
        self.assertEqual(len(mail.outbox), 0)

    def test_one_email_with_the_count_the_oldest_date_and_the_link(self):
        ended_site("a@example.test", "a-store", due=NOW - days(2))
        ended_site("b@example.test", "b-store", due=NOW - days(1))
        with override_settings(HQ_STAFF_ORIGIN="https://hq.example.test"):
            self.assertEqual(run_at(), {"due": 2, "sent": True})
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [ADDRESS])
        self.assertEqual(message.subject, "Stores due for data erasure: 2")
        self.assertIn("2 stores are due for data erasure and not in a batch yet.", message.body)
        self.assertIn("The oldest was due on 28 December 2026.", message.body)
        self.assertIn("https://hq.example.test/lifecycle/", message.body)
        self.assertNotIn("Overdue", message.body)

    def test_the_overdue_line_shows_after_more_than_three_days_only(self):
        ended_site("a@example.test", "a-store", due=NOW - days(3))
        run_at()
        self.assertNotIn("Overdue", mail.outbox[0].body)
        mail.outbox.clear()
        run_at(NOW + days(1))
        self.assertIn("Overdue: the oldest has been due for 4 days.", mail.outbox[0].body)

    def test_a_held_store_is_not_counted(self):
        held = ended_site("a@example.test", "a-store")
        ended_site("b@example.test", "b-store")
        workflow.place_hold(
            self.staff, held.site.public_id, reason_code="legal", reference="r1", now=NOW
        )
        self.assertEqual(ErasureHold.objects.count(), 1)
        self.assertEqual(run_at(), {"due": 1, "sent": True})
        self.assertIn("1 store is due", mail.outbox[0].body)

    def test_a_store_in_an_open_batch_is_not_counted(self):
        batched = ended_site("a@example.test", "a-store")
        ended_site("b@example.test", "b-store")
        workflow.propose(self.staff, [batched.site.public_id], NOW)
        self.assertEqual(run_at(), {"due": 1, "sent": True})
        self.assertIn("1 store is due", mail.outbox[0].body)

    def test_only_batched_stores_means_no_email(self):
        batched = ended_site()
        workflow.propose(self.staff, [batched.site.public_id], NOW)
        self.assertEqual(run_at(), {"due": 0, "sent": False})
        self.assertEqual(len(mail.outbox), 0)

    def test_the_billing_address_is_the_fallback(self):
        ended_site()
        with override_settings(LIFECYCLE_ALERT_EMAIL="", BILLING_STAFF_ALERT_EMAIL=FALLBACK):
            run_at()
        self.assertEqual(mail.outbox[0].to, [FALLBACK])

    def test_neither_address_logs_one_warning_with_counts_only_and_sends_nothing(self):
        ended_site()
        with override_settings(LIFECYCLE_ALERT_EMAIL="", BILLING_STAFF_ALERT_EMAIL=""):
            with self.assertLogs("apps.lifecycle.tasks", level=logging.WARNING) as logs:
                result = run_at()
        self.assertEqual(result, {"due": 1, "sent": False})
        self.assertEqual(len(logs.records), 1)
        self.assertIn("due=1", logs.output[0])
        self.assertEqual(len(mail.outbox), 0)

    def test_a_failed_send_never_raises(self):
        ended_site()
        with mock.patch("apps.lifecycle.tasks.send_email", side_effect=EmailNotSent()):
            self.assertEqual(run_at(), {"due": 1, "sent": False})

    def test_the_body_has_no_store_identifiers(self):
        sub = ended_site("planted.person@example.test", "planted-store")
        run_at()
        text = mail.outbox[0].subject + mail.outbox[0].body
        for value in (sub.site.public_id, sub.site.account.public_id, sub.site.display_name,
                      sub.site.account.email, "planted-store", "planted.person"):
            self.assertNotIn(value, text)

    def test_the_task_is_registered_and_scheduled_at_nine_manila(self):
        from config.celery import app

        entry = settings.CELERY_BEAT_SCHEDULE["lifecycle-due-reminder"]
        self.assertEqual(entry["task"], "lifecycle.due_reminder")
        self.assertEqual((entry["schedule"].hour, entry["schedule"].minute), ({9}, {0}))
        self.assertIn("lifecycle.due_reminder", app.tasks)
