"""EM-INBOUND-FORMAT (z8uq9mt711): only the new text of an incoming mail, at the provider's received time."""
import io
from datetime import timedelta

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.inquiries import email_inbound
from apps.inquiries.email_inbound import new_text, received_time
from apps.inquiries.models import InquiryConversation, InquiryMessage
from apps.inquiries.tests.test_email_marketing import INBOUND, MarketingCase

GMAIL = "Thanks, see you!\n\nOn Fri, Dec 11, 2026 at 5:06 PM Santé Barley PH <support@x.test> wrote:\n> Hey there!\n> More"
APPLE = "Sounds good\n\n> On Dec 12, 2026, at 1:06 AM, Santé Barley PH\n> <support@x.test> wrote:\n>\n> Hey there!"
APPLE_WRAP = "Sounds good\n\nOn Dec 12, 2026, at 1:06 AM, Santé Barley PH\n<support@x.test> wrote:\n\nHey there!"
QUOTED_HEADER = "Yes please\n>On Dec 12, 2026, at 1:06 AM, Santé <s@x.test> wrote:\n> Hey there!"


class NewTextTests(SimpleTestCase):
    def test_gmail_header_cuts(self):
        self.assertEqual(new_text(GMAIL), "Thanks, see you!")

    def test_apple_wrapped_two_line_header_cuts(self):
        self.assertEqual(new_text(APPLE_WRAP), "Sounds good")

    def test_quoted_wrapped_header_cuts(self):
        self.assertEqual(new_text(APPLE), "Sounds good")

    def test_quoted_header_cuts(self):
        self.assertEqual(new_text(QUOTED_HEADER), "Yes please")

    def test_header_is_case_insensitive(self):
        self.assertEqual(new_text("Hi\nON MON, X WROTE:\nold"), "Hi")

    def test_outlook_original_message_cuts(self):
        self.assertEqual(new_text("Ok\n\n-----Original Message-----\nFrom: a\nold"), "Ok")
        self.assertEqual(new_text("Ok\n--- original message ---\nold"), "Ok")

    def test_outlook_from_sent_block_cuts(self):
        text = "Ok\n\nFrom: Santé <s@x.test>\nSent: Friday, December 11, 2026 5:06 PM\nTo: me\nSubject: Hi\n\nold"
        self.assertEqual(new_text(text), "Ok")
        self.assertEqual(new_text("Ok\nFrom: S <s@x.test>\nDate: Fri\nold"), "Ok")

    def test_underline_separator_before_from_block_cuts(self):
        text = "Ok\n\n________________________________\nFrom: S <s@x.test>\nSent: Fri\nold"
        self.assertEqual(new_text(text), "Ok")

    def test_from_without_sent_is_kept(self):
        self.assertEqual(new_text("From: the farm\nWe ship daily"), "From: the farm\nWe ship daily")

    def test_normal_sentence_starting_with_on_is_kept(self):
        text = "On Monday I will pay.\nOn second thought, he wrote: nothing"
        self.assertEqual(new_text(text), text)

    def test_quoted_lines_are_dropped(self):
        self.assertEqual(new_text("one\n> quoted\n  > also\ntwo"), "one\ntwo")

    def test_trailing_space_and_blank_lines_trimmed_and_three_blank_lines_collapse(self):
        self.assertEqual(new_text("a  \n\n\n\n\nb\n\n\nc\n\nd\n\n\n"), "a\n\nb\n\n\nc\n\nd")

    def test_nothing_left_keeps_the_cleaned_original(self):
        text = "> only quoted\n> lines"
        self.assertEqual(new_text(text), text)
        self.assertEqual(new_text("On Dec 1, X wrote:\nold"), "On Dec 1, X wrote:\nold")


class ReceivedTimeTests(SimpleTestCase):
    def test_parsed_and_naive_is_utc(self):
        now = timezone.now()
        got = received_time("2026-12-11T17:06:00.000Z", now)
        self.assertEqual((got.year, got.month, got.day, got.hour, got.minute), (2026, 12, 11, 17, 6))
        self.assertEqual(received_time("2026-12-11T17:06:00", now).utcoffset(), timedelta(0))

    def test_missing_unparseable_or_future_is_now(self):
        now = timezone.now()
        for bad in (None, "", "nope", "2026-99-99T00:00:00Z", (now + timedelta(hours=1)).isoformat()):
            self.assertEqual(received_time(bad, now), now)

    def test_small_skew_is_accepted(self):
        now = timezone.now()
        soon = now + timedelta(minutes=2)
        self.assertEqual(received_time(soon.isoformat(), now), soon)


class StoredFormatTests(MarketingCase):
    def test_body_is_only_the_new_text_and_time_is_the_received_time(self):
        when = timezone.now() - timedelta(hours=3)
        self.assertEqual(self.mail(text=GMAIL, received_at=when.isoformat()), "stored")
        msg = InquiryMessage.objects.get()
        conv = msg.conversation
        self.assertEqual(msg.body, "Thanks, see you!")
        self.assertEqual((msg.created_at, conv.last_message_at, conv.last_inbound_at), (when, when, when))

    def test_missing_and_future_times_fall_back_to_now(self):
        before = timezone.now()
        self.mail(message_id="<a@x>", received_at=None)
        self.mail(message_id="<b@x>", sender="b@visitor.test", received_at=(before + timedelta(days=1)).isoformat())
        for msg in InquiryMessage.objects.all():
            self.assertGreaterEqual(msg.created_at, before)
            self.assertLessEqual(msg.created_at, timezone.now())

    def test_an_older_received_time_does_not_move_the_conversation_backwards(self):
        newer = timezone.now() - timedelta(hours=1)
        older = newer - timedelta(hours=5)
        self.mail(message_id="<n@x>", received_at=newer.isoformat())
        self.mail(message_id="<o@x>", received_at=older.isoformat())
        conv = InquiryConversation.objects.get()
        self.assertEqual((conv.last_message_at, conv.last_inbound_at), (newer, newer))
        self.assertEqual(InquiryMessage.objects.filter(created_at=older).count(), 1)

    def test_webhook_event_uses_fetched_created_at_else_event_created_at(self):
        fetched_at = "2026-12-11T17:06:00.000Z"
        event_at = "2026-12-11T09:00:00.000Z"

        def run(http_created, mid):
            def http(method, url, headers, body):
                data = {"text": GMAIL, "html": "", "headers": {}}
                if http_created:
                    data["created_at"] = http_created
                return 200, data
            event = {"type": "email.received", "data": {
                "email_id": "em_abc123", "from": "Maria <maria@visitor.test>", "to": [f"support@{INBOUND}"],
                "subject": "Sizes", "message_id": mid, "created_at": event_at}}
            return email_inbound.handle_resend_event(event, http=http)

        self.assertEqual(run(fetched_at, "<f1@x>"), "stored")
        self.assertEqual(run("", "<f2@x>"), "stored")
        first = InquiryMessage.objects.get(external_id="em:<f1@x>")
        second = InquiryMessage.objects.get(external_id="em:<f2@x>")
        self.assertEqual((first.created_at.hour, first.created_at.minute), (17, 6))
        self.assertEqual(second.created_at.hour, 9)
        self.assertEqual(first.body, "Thanks, see you!")

    def test_fetch_received_returns_created_at(self):
        http = lambda *a: (200, {"text": "hi", "headers": {}, "created_at": "2026-12-11T17:06:00.000Z"})  # noqa: E731
        self.assertEqual(email_inbound.fetch_received("em_abc123", http=http), ("hi", {}, "2026-12-11T17:06:00.000Z"))


class FakeCommandReceivedAtTests(MarketingCase):
    def run_cmd(self, *extra):
        out = io.StringIO()
        call_command("email_fake_inbound", "--to", f"support@{INBOUND}", "--from", "maria@visitor.test",
                     "--text", "Hello\n> quoted", *extra, stdout=out)
        return out.getvalue().strip()

    def test_received_at_is_passed_through(self):
        self.assertEqual(self.run_cmd("--received-at", "2026-12-11T17:06:00Z"), "stored")
        msg = InquiryMessage.objects.get()
        self.assertEqual((msg.created_at.day, msg.created_at.hour, msg.body), (11, 17, "Hello"))

    @override_settings(EMAIL_MARKETING_TRANSPORT="resend")
    def test_still_refused_with_a_real_transport(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.run_cmd("--received-at", "2026-12-11T17:06:00Z")
