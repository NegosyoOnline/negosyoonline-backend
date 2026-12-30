"""The send of a picture broadcast (z8uq9n1h19, plan 10.2 to 10.4 and 10.6). Meta and the private store are fakes.
Each row of the table in 10.4 has a test, with a crash before and after the call and the echo before the result,
in time and late."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.base import ORIGIN
from apps.inquiries import broadcast, limiter, messenger_inbox, tasks
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryConnection, InquiryConversation, InquiryMessageImage,
    InquiryReply,
)
from apps.inquiries.tests.broadcast_picture_base import PictureBroadcastCase
from apps.inquiries.tests.picture_base import upload
from apps.inquiries.tests.test_broadcast import (
    BAD_TOKEN, BLOCKED, NO_PERMISSION, SERVER_ERROR, SLOW, TEXT, WINDOW,
)
from apps.inquiries.tests.test_broadcast_picture_schedule import ScheduleCase
from apps.inquiries.tests.test_messenger import PAGE_B

REFUSED_ID = (400, {"error": {"code": 100, "error_subcode": 2018074}})
UNREACHABLE = (400, {"error": {"code": 551}})
IMAGE = [{"type": "image", "payload": {"url": "https://example.test/p.png"}}]
NO_ANSWERS = (TimeoutError(), SERVER_ERROR, (200, {}))


class Died(BaseException):
    """The worker stops here: nothing catches it."""


class SendCase(PictureBroadcastCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def one(self, **kwargs):
        self.a = self.person(1)
        return self.start_picture(**kwargs)

    def two(self, **kwargs):
        self.a, self.b = self.people(2)
        return self.start_picture(**kwargs)

    def echo_picture(self, send=None, mid="m_echo_p"):
        send = send or next(s for s in self.meta.sends if "attachment" in s)
        self.echo(dict(send, text=""), mid, attachments=IMAGE)

    def echo_text(self, send=None, mid="m_echo_t"):
        send = send or next(s for s in reversed(self.meta.sends) if "text" in s)
        self.echo(send, mid)

    def recover(self, row):
        self.age()
        with self.captureOnCommitCallbacks(execute=True):
            broadcast._recover(row.pk, timezone.now())
        row.refresh_from_db()

    def crash(self, row, where, at=1):
        """A run that dies `before` the call (claimed, nothing sent) or `after` it (Meta has answered), on the
        `at`-th call of the run."""
        target = "_call" if where == "before" else "_record"
        original, calls = getattr(broadcast, target), []

        def dying(*args):
            calls.append(1)
            if len(calls) == at:
                raise Died()
            return original(*args)

        with mock.patch.object(broadcast, target, dying), self.assertRaises(Died):
            self.drain(row)
        cache.clear()  # the dead run's lock runs out

    def finished(self, row, *expected):
        row.refresh_from_db()
        self.assertEqual(self.pictures(row), list(expected))
        self.assertEqual(row.state, "finished")
        return self.counts_add_up(row)


class PictureThenTextTests(SendCase):
    def test_accepted_and_accepted_is_sent_picture_first_each_persons_text_before_the_next_picture(self):
        row = self.two()
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text", "picture", "text"])
        self.assertEqual([s["psid"] for s in self.meta.sends], ["psid-1", "psid-1", "psid-2", "psid-2"])
        self.assertEqual([s.get("metadata") for s in self.meta.sends][:2],
                         [f"bc:{row.public_id}:0:p", f"bc:{row.public_id}:0"])
        self.assertEqual(self.meta.sends[0]["attachment"]["payload"], {"attachment_id": "att-1"})
        self.assertEqual([s["type"] for s in self.meta.sends], ["UPDATE"] * 4)
        data = self.finished(row, ("sent", "", "sent"), ("sent", "", "sent"))
        self.assertEqual((data["sent"], data["partly"], data["image_id"]), (2, 0, row.image.public_id))
        self.assertEqual(
            list(InquiryReply.objects.order_by("pk").values_list("idempotency_key", "state", "body_length"))[:2],
            [(f"bc:{row.public_id}:0:p", "sent", 0), (f"bc:{row.public_id}:0", "sent", len("Sale"))])
        picture, text = self.out(self.a)
        self.assertEqual((picture.body, picture.attachment_types, text.body), ("", "image", "Sale"))

    def test_a_picture_only_broadcast_sends_one_message_per_person(self):
        row = self.two(text=None)
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "picture"])
        data = self.finished(row, ("sent", "", "sent"), ("sent", "", "sent"))
        self.assertEqual((data["sent"], data["text"]), (2, ""))

    def test_neither_message_counts_as_an_answer_and_the_conversation_stays_unread(self):
        row = self.one()
        self.drain(row)
        self.a.refresh_from_db()
        self.assertEqual((self.answered(self.a), self.a.unread), (False, True))
        row = self.start_picture(key="key-00000002", text=None)
        self.drain(row)
        self.assertFalse(self.answered(self.a))

    def test_the_picture_is_progress_for_the_stall_rule(self):
        row = self.one()
        self.meta.script = [None, SLOW]
        self.drain(row)
        self.assertIsNotNone(row.progress_at)

    def test_every_call_takes_a_place_in_the_bulk_limit_the_upload_included(self):
        row = self.two()
        taken = []
        with mock.patch.object(limiter, "acquire_bulk", lambda pk: taken.append(pk) or True):
            self.drain(row)
        self.assertEqual(len(taken), 5)

    def test_no_slot_sends_nothing(self):
        row = self.one()
        with mock.patch.object(limiter, "acquire_bulk", lambda pk: False):
            self.assertEqual(self.drain(row)[0], "more")
        self.assertEqual(self.meta.calls, [])


class SlowDownAndRefusalTests(SendCase):
    def test_a_slow_down_on_the_picture_tries_the_picture_again(self):
        row = self.one()
        self.meta.script = [SLOW]
        self.assertEqual(self.drain(row), ("wait", 60))
        self.assertEqual(self.pictures(row), [("waiting", "", "waiting")])
        with self.later(seconds=61):
            self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "picture", "text"])  # no second upload
        self.finished(row, ("sent", "", "sent"))

    def test_a_slow_down_on_the_text_tries_only_the_text_again(self):
        row = self.one()
        self.meta.script = [None, SLOW]
        self.assertEqual(self.drain(row), ("wait", 60))
        self.assertEqual(self.pictures(row), [("waiting", "", "sent")])
        self.counts_add_up(row)
        with self.later(seconds=61):
            self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text", "text"])
        self.finished(row, ("sent", "", "sent"))

    def test_a_clearly_refused_picture_fails_with_the_usual_reason_and_no_text_goes(self):
        row = self.one()
        self.meta.script = [UNREACHABLE]
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture"])
        self.assertEqual(self.finished(row, ("failed", "unreachable", "failed"))["partly"], 0)
        self.assertEqual(self.out(self.a)[0].delivery_state, "failed")

    def test_a_window_that_closes_before_the_picture_sends_nothing(self):
        row = self.one()
        InquiryConversation.objects.update(last_inbound_at=timezone.now() - messenger_inbox.WINDOW)
        self.drain(row)
        self.assertEqual(self.meta.calls, [])
        self.finished(row, ("skipped", "window_closed", "waiting"))

    def test_meta_saying_the_window_is_closed_on_the_picture_skips(self):
        row = self.one()
        self.meta.script = [WINDOW]
        self.drain(row)
        self.finished(row, ("skipped", "window_closed", "failed"))
        self.assertEqual(self.meta.calls, ["upload", "picture"])


class NoAnswerToThePictureTests(SendCase):
    def held(self, row, sends=("picture",)):
        self.assertEqual(self.pictures(row), [("sending", "", "sending")])
        self.assertEqual(self.meta.calls, ["upload", *sends])
        self.counts_add_up(row)

    def test_no_echo_in_60_seconds_gives_up_and_the_text_is_not_sent(self):
        for answer in NO_ANSWERS:
            with self.subTest(answer=answer), transaction.atomic():
                cache.clear()
                self.meta.calls.clear()
                row = self.one()
                self.meta.script = [answer]
                self.drain(row)
                self.held(row)
                with self.later(seconds=30):
                    broadcast._recover(row.pk, broadcast._now())
                self.assertEqual(self.pictures(row), [("sending", "", "sending")])  # still waiting for the echo
                self.recover(row)
                self.drain(row)
                self.assertEqual(self.meta.calls, ["upload", "picture"])
                self.assertEqual(self.finished(row, ("failed", "picture_unknown", "failed"))["partly"], 0)
                transaction.set_rollback(True)

    def test_a_picture_only_broadcast_says_it_may_have_arrived(self):
        row = self.one(text=None)
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.recover(row)
        self.finished(row, ("failed", "may_have_arrived", "failed"))

    def test_the_echo_in_time_proves_it_and_the_text_goes(self):
        row = self.one()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.queued.reset_mock()
        self.echo_picture()
        self.assertEqual(self.pictures(row), [("waiting", "", "sent")])
        self.queued.assert_called_once_with(row.pk)  # the window may close: it does not wait for the beat
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text"])
        self.finished(row, ("sent", "", "sent"))
        self.assertEqual([m.delivery_state for m in self.out(self.a)], ["sent", "sent"])

    def test_the_echo_before_the_result_links_the_picture_message_and_the_text_goes(self):
        for answer in (TimeoutError(), None):
            with self.subTest(answer=answer), transaction.atomic():
                cache.clear()
                self.meta.calls.clear()
                self.meta.sends.clear()
                row = self.one()

                def echo_first(send, answer=answer):
                    self.echo_picture(send, "m_pic_1")
                    return answer

                self.meta.script = [echo_first]
                self.drain(row)
                self.assertEqual(self.meta.calls, ["upload", "picture", "text"])
                self.finished(row, ("sent", "", "sent"))
                self.assertEqual(len(self.out(self.a)), 2)
                transaction.set_rollback(True)

    def test_the_late_echo_after_giving_up_leaves_the_text_unsent(self):
        row = self.one()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.recover(row)
        self.echo_picture()
        self.echo_picture()  # Meta retries
        data = self.finished(row, ("failed", "text_not_sent", "sent"))
        self.assertEqual((data["failed"], data["partly"]), (1, 1))
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture"])

    def test_the_late_echo_of_a_picture_only_broadcast_counts_it_as_sent(self):
        row = self.one(text=None)
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.recover(row)
        self.echo_picture()
        self.assertEqual(self.finished(row, ("sent", "", "sent"))["sent"], 1)

    def test_a_worker_that_dies_before_the_call_never_sends_that_person_anything_again(self):
        row = self.one()
        self.crash(row, "before")
        self.held(row, sends=())
        self.recover(row)
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload"])
        self.finished(row, ("failed", "picture_unknown", "failed"))

    def test_a_worker_that_dies_after_the_call_is_the_same_without_an_echo(self):
        row = self.one()
        self.crash(row, "after")
        self.held(row)
        self.recover(row)
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture"])
        self.finished(row, ("failed", "picture_unknown", "failed"))

    def test_a_worker_that_dies_after_the_call_with_the_echo_sends_the_text(self):
        row = self.one()
        self.crash(row, "after")
        self.echo_picture()
        self.recover(row)
        self.assertEqual(self.pictures(row), [("waiting", "", "sent")])
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text"])
        self.finished(row, ("sent", "", "sent"))

    def test_others_are_sent_while_one_picture_waits_for_its_echo(self):
        row = self.two()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.assertEqual([s["psid"] for s in self.meta.sends], ["psid-1", "psid-2", "psid-2"])
        self.echo_picture(self.meta.sends[0])
        self.drain(row)
        self.finished(row, ("sent", "", "sent"), ("sent", "", "sent"))

    def test_a_late_result_after_the_person_was_given_up_neither_reopens_nor_recounts(self):
        for answer, expected in ((SLOW, ("failed", "picture_unknown", "failed")),
                                 (UNREACHABLE, ("failed", "picture_unknown", "failed")),
                                 (None, ("failed", "text_not_sent", "sent"))):
            with self.subTest(answer=answer), transaction.atomic():
                cache.clear()
                row = self.one()

                def given_up(send, answer=answer):
                    self.recover(InquiryBroadcast.objects.get(pk=row.pk))
                    return answer

                self.meta.script = [given_up]
                self.drain(row)
                self.finished(row, expected)
                transaction.set_rollback(True)


class ClaimTimeTests(SendCase):
    def test_stale_is_counted_from_the_claim_of_that_call(self):
        row = self.one()
        seen = []

        def age_then_answer(send):
            InquiryBroadcastRecipient.objects.update(claimed_at=timezone.now() - timedelta(seconds=55))

        def during_the_text(send):
            with self.later(seconds=30):  # 85 s after the picture's claim, 30 s after the text's
                broadcast._recover(row.pk, broadcast._now())
            seen.append(self.pictures(row))

        self.meta.script = [age_then_answer, during_the_text]
        self.drain(row)
        self.assertEqual(seen, [[("sending", "", "sent")]])
        self.finished(row, ("sent", "", "sent"))

    def test_an_unanswered_picture_waits_60_seconds_from_the_missing_answer(self):
        row = self.one()

        def slow_timeout(send):
            InquiryBroadcastRecipient.objects.update(claimed_at=timezone.now() - timedelta(seconds=55))
            return TimeoutError()

        self.meta.script = [slow_timeout]
        self.drain(row)
        with self.later(seconds=30):
            broadcast._recover(row.pk, broadcast._now())
        self.assertEqual(self.pictures(row), [("sending", "", "sending")])


class TextAfterThePictureTests(SendCase):
    def assert_text_not_sent(self, row):
        data = self.counts_add_up(row)
        self.assertEqual(self.pictures(row), [("failed", "text_not_sent", "sent")])
        self.assertEqual((data["failed"], data["partly"]), (1, 1))

    def after_the_picture(self, change):
        """Run `change` while the picture's call is out, so it applies before the text."""
        row = self.one()

        def answer(send):
            change(row)

        self.meta.script = [answer]
        self.drain(row)
        row.refresh_from_db()
        return row

    def test_text_refused(self):
        row = self.one()
        self.meta.script = [None, UNREACHABLE]
        self.drain(row)
        self.assert_text_not_sent(row)

    def test_meta_says_the_window_closed_on_the_text(self):
        row = self.one()
        self.meta.script = [None, WINDOW]
        self.drain(row)
        self.assert_text_not_sent(row)

    def test_the_window_closes_between_the_two(self):
        row = self.after_the_picture(
            lambda row: InquiryConversation.objects.update(last_inbound_at=timezone.now() - messenger_inbox.WINDOW))
        self.assert_text_not_sent(row)
        self.assertEqual(self.meta.calls, ["upload", "picture"])

    def test_stop_between_the_two(self):
        row = self.after_the_picture(lambda row: self.post(f"{self.url}{row.public_id}/stop/"))
        self.assertEqual((row.state, self.meta.calls), ("stopped", ["upload", "picture"]))
        self.assert_text_not_sent(row)

    def test_stop_after_the_text_was_slowed_down(self):
        row = self.one()
        self.meta.script = [None, SLOW]
        self.drain(row)
        self.post(f"{self.url}{row.public_id}/stop/")
        self.assert_text_not_sent(row)

    def test_stop_while_the_text_call_is_slowed_down(self):
        row = self.one()

        def stop_then_slow(send):
            self.post(f"{self.url}{row.public_id}/stop/")
            return SLOW

        self.meta.script = [None, stop_then_slow]
        self.drain(row)
        self.assert_text_not_sent(row)

    def test_the_broadcast_ends_for_another_reason(self):
        row = self.after_the_picture(lambda row: InquiryConnection.objects.update(external_page_id=PAGE_B))
        self.assertEqual((row.state, row.end_reason), ("ended", "page_changed"))
        self.assert_text_not_sent(row)

    def test_a_bad_token_on_the_text_ends_it(self):
        row = self.one()
        self.meta.script = [None, BAD_TOKEN]
        self.drain(row)
        row.refresh_from_db()
        self.assertEqual((row.state, row.end_reason), ("ended", "page_invalid"))
        self.assert_text_not_sent(row)
        self.assertEqual(InquiryConnection.objects.get().status, "invalid")

    def test_no_answer_on_the_text_is_never_resent(self):
        for answer in NO_ANSWERS:
            with self.subTest(answer=answer), transaction.atomic():
                cache.clear()
                self.meta.calls.clear()
                row = self.one()
                self.meta.script = [None, answer]
                self.drain(row)
                with self.later(minutes=5):
                    self.drain(row)
                self.assertEqual(self.meta.calls, ["upload", "picture", "text"])
                self.assertEqual(self.finished(row, ("failed", "text_unknown", "sent"))["partly"], 1)
                transaction.set_rollback(True)

    def test_the_late_echo_of_the_text_makes_it_sent(self):
        row = self.one()
        self.meta.script = [None, TimeoutError()]
        self.drain(row)
        self.echo_text()
        data = self.finished(row, ("sent", "", "sent"))
        self.assertEqual((data["sent"], data["partly"]), (1, 0))

    def test_the_echo_of_the_text_before_its_result(self):
        row = self.one()

        def echo_first(send):
            self.echo_text(send, "m_txt_2")
            return TimeoutError()

        self.meta.script = [None, echo_first]
        self.drain(row)
        self.finished(row, ("sent", "", "sent"))
        self.assertEqual(len(self.out(self.a)), 2)

    def test_a_worker_that_dies_before_or_after_the_text_call(self):
        for where, calls in (("before", ["upload", "picture"]), ("after", ["upload", "picture", "text"])):
            with self.subTest(where=where), transaction.atomic():
                cache.clear()
                self.meta.calls.clear()
                row = self.one()
                self.crash(row, where, at=2)
                self.recover(row)
                self.drain(row)
                self.assertEqual(self.meta.calls, calls)
                self.finished(row, ("failed", "text_unknown", "sent"))
                transaction.set_rollback(True)

    def test_a_dead_text_claim_with_the_echo_is_sent(self):
        row = self.one()
        self.meta.script = [None, lambda send: self.echo_text(send, "m_txt_2")]
        self.crash(row, "after", at=2)
        self.recover(row)
        self.finished(row, ("sent", "", "sent"))


class EchoTagTests(SendCase):
    def test_a_text_tag_never_settles_the_picture(self):
        row = self.one()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        untagged = dict(self.meta.sends[0], metadata=f"bc:{row.public_id}:0", text="Sale")
        self.echo(untagged, "m_wrong")  # the text's tag while only the picture was sent
        self.assertEqual(self.pictures(row), [("sending", "", "sending")])
        self.recover(row)
        self.echo(untagged, "m_wrong_2")
        self.assertEqual(self.pictures(row), [("failed", "picture_unknown", "failed")])

    def test_a_picture_tag_means_nothing_for_a_text_only_broadcast(self):
        self.a = self.person(1)
        row = self.start()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.echo(dict(self.meta.sends[0], metadata=f"bc:{row.public_id}:0:p"), "m_wrong")
        self.assertEqual(self.outcomes(row), [("failed", "may_have_arrived")])

    def test_the_tag_names_nobody_for_another_customer(self):
        row = self.one()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        self.assertIsNone(broadcast.echo(
            self.row, self.row.external_page_id, "psid-9", "m_x", self.meta.sends[0]["metadata"], "", "image",
            timezone.now()))


class UploadTests(SendCase):
    def test_a_failed_upload_reached_nobody_and_is_tried_again_after_the_waits(self):
        row = self.one()
        self.meta.upload_script = [TimeoutError(), SLOW, (200, {})]
        self.assertEqual(self.drain(row), ("wait", 60))
        self.assertEqual(self.pictures(row), [("waiting", "", "waiting")])
        with self.later(seconds=61):
            self.assertEqual(self.drain(row), ("wait", 120))
        with self.later(seconds=200):
            self.assertEqual(self.drain(row), ("wait", 300))
        with self.later(seconds=600):
            self.drain(row)
        self.assertEqual(self.meta.calls, ["upload"] * 4 + ["picture", "text"])
        row.refresh_from_db()
        self.assertEqual((row.slow_downs, row.retry_at), (0, None))  # not a slow-down for a person

    def test_an_upload_that_never_works_ends_as_stalled(self):
        row = self.one()
        self.meta.upload_script = [SLOW]
        self.drain(row)
        with self.later(minutes=31):
            self.drain(row)
        self.assertEqual((row.state, row.end_reason, row.sent), ("ended", "stalled", 0))

    def test_credentials_and_a_block_on_the_upload_end_it(self):
        for answer, reason in ((BAD_TOKEN, "page_invalid"), (BLOCKED, "meta_blocked")):
            with self.subTest(reason=reason), transaction.atomic():
                cache.clear()
                InquiryConnection.objects.update(status="active")
                row = self.one()
                self.meta.upload_script = [answer]
                self.drain(row)
                row.refresh_from_db()
                self.assertEqual((row.state, row.end_reason, self.meta.sends), ("ended", reason, []))
                self.counts_add_up(row)
                transaction.set_rollback(True)

    def test_credentials_and_a_block_on_the_picture_end_it(self):
        for answer, reason in ((BAD_TOKEN, "page_invalid"), (BLOCKED, "meta_blocked")):
            with self.subTest(reason=reason), transaction.atomic():
                cache.clear()
                InquiryConnection.objects.update(status="active")
                row = self.one()
                self.meta.script = [answer]
                self.drain(row)
                row.refresh_from_db()
                self.assertEqual((row.state, row.end_reason), ("ended", reason))
                self.assertEqual(self.pictures(row), [("waiting", "", "waiting")])
                self.counts_add_up(row)
                transaction.set_rollback(True)

    def test_a_refused_upload_id_ends_the_broadcast_after_that_person(self):
        row = self.two()
        self.meta.script = [None, None, REFUSED_ID]
        self.drain(row)
        row.refresh_from_db()
        self.assertEqual((row.state, row.end_reason), ("ended", "picture_refused"))
        self.assertEqual(self.pictures(row), [("sent", "", "sent"), ("failed", "refused", "failed")])
        self.assertEqual(self.meta.calls, ["upload", "picture", "text", "picture"])
        self.counts_add_up(row)

    def test_a_file_that_cannot_be_read_ends_it_and_nobody_gets_anything(self):
        row = self.one()
        self.files.fail.add("get")
        self.drain(row)
        row.refresh_from_db()
        self.assertEqual((row.state, row.end_reason, self.meta.calls), ("ended", "picture_missing", []))
        self.counts_add_up(row)

    def test_a_file_removed_after_the_upload_does_not_turn_it_into_text_only(self):
        row = self.two()
        self.meta.script = [None, None, SLOW]
        self.drain(row)
        self.files.files.clear()
        with self.later(seconds=61):
            self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text", "picture", "picture", "text"])

    def test_the_upload_is_not_repeated_after_a_worker_dies(self):
        row = self.one()
        self.crash(row, "before")
        self.recover(row)
        self.assertEqual(InquiryMessageImage.objects.get().meta_attachment_id, "att-1")
        self.assertEqual(len(self.meta.uploads), 1)


class SwitchOffTests(SendCase):
    def off(self):
        return self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False)

    def test_off_when_sending_starts_nobody_gets_anything(self):
        row = self.one()
        with self.off():
            self.drain(row)
        row.refresh_from_db()
        self.assertEqual((row.state, row.end_reason, self.meta.calls), ("ended", "picture_switched_off", []))
        self.counts_add_up(row)

    def test_off_while_sending_the_person_with_the_picture_gets_no_text(self):
        row = self.two()
        switch = self.off()

        def answer(send):
            switch.enable()

        self.meta.script = [answer]
        try:
            self.drain(row)
        finally:
            switch.disable()
        row.refresh_from_db()
        self.assertEqual((row.state, row.end_reason), ("ended", "picture_switched_off"))
        self.assertEqual(self.pictures(row), [("failed", "text_not_sent", "sent"), ("waiting", "", "waiting")])
        self.assertEqual(self.meta.calls, ["upload", "picture"])
        self.counts_add_up(row)

    def test_off_leaves_a_text_only_broadcast_alone(self):
        self.a = self.person(1)
        row = self.start()
        with self.off():
            self.drain(row)
        row.refresh_from_db()
        self.assertEqual((row.state, row.sent), ("finished", 1))


class LockAndTickTests(SendCase):
    def key(self, row):
        return f"inq:bc:drain:{row.pk}"

    def test_the_lock_is_refreshed_before_each_call(self):
        row = self.one()
        clock = [0]

        def slow(send):
            clock[0] += 30  # calls of 30 seconds: longer than the lock without a refresh

        self.meta.upload_script = [lambda upload: clock.__setitem__(0, clock[0] + 30)]
        self.meta.script = [slow, slow]
        with mock.patch.object(broadcast, "_lock_clock", lambda: clock[0]), \
                mock.patch.object(cache, "touch", wraps=cache.touch) as touch:
            self.drain(row)
        self.assertEqual(touch.call_count, 3)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text"])

    def test_a_lock_another_run_has_taken_is_not_refreshed_deleted_or_sent_under(self):
        row = self.two()
        self.meta.script = [lambda send: cache.set(self.key(row), "another-run", 60) and None]  # redis returns True
        self.assertEqual(self.drain(row)[0], "busy")
        self.assertEqual(self.meta.calls, ["upload", "picture"])
        self.assertEqual(cache.get(self.key(row)), "another-run")

    def test_a_lock_near_its_end_is_left_alone(self):
        row = self.one()
        clock = [0]
        self.meta.script = [lambda send: clock.__setitem__(0, 58)]
        with mock.patch.object(broadcast, "_lock_clock", lambda: clock[0]), \
                mock.patch.object(cache, "delete", wraps=cache.delete) as delete:
            self.assertEqual(self.drain(row)[0], "busy")
        self.assertNotIn(mock.call(self.key(row)), delete.call_args_list)

    def test_a_failing_part_of_the_tick_does_not_stop_the_others(self):
        parts = ("apps.inquiries.broadcast.tick", "apps.inquiries.broadcast_schedule.start_due",
                 "apps.inquiries.pictures.settle_dead_replies")
        for broken in parts:
            with self.subTest(broken=broken):
                patches = [mock.patch(name, autospec=True,
                                      side_effect=RuntimeError("secret") if name == broken else None)
                           for name in parts]
                started = [p.start() for p in patches]
                try:
                    with self.assertLogs("apps.inquiries.tasks", level="ERROR") as logs:
                        tasks.broadcast_tick()
                    self.assertEqual([m.call_count for m in started], [1, 1, 1])
                    self.assertNotIn("secret", "".join(logs.output))
                finally:
                    for p in patches:
                        p.stop()

    def test_one_broadcasts_failing_recovery_does_not_stop_the_tick(self):
        row = self.one()
        self.crash(row, "before")
        self.age()
        self.queued.reset_mock()
        with mock.patch.object(broadcast, "_recover", side_effect=RuntimeError()):
            broadcast.tick()
        self.queued.assert_called_once_with(row.pk)


class PrivacyTests(SendCase):
    def test_no_text_id_key_or_token_in_logs_audit_rows_or_answers(self):
        row = self.two(text=TEXT)
        self.meta.upload_script = [SERVER_ERROR]
        self.meta.script = [TimeoutError(), None, REFUSED_ID]
        with self.assertLogs(level="INFO") as logs:
            self.drain(row)
            with self.later(seconds=61):
                self.drain(row)
            self.recover(row)
            self.echo_picture(self.meta.sends[0])
        image = InquiryMessageImage.objects.get()
        private = (TEXT, "psid-1", "psid-2", image.storage_key, "att-", "page-token")
        data = self.client.get(f"{self.url}{row.public_id}/", secure=True).content.decode()
        audit = " ".join(str(e.__dict__) for e in AccountAuditEvent.objects.filter(
            event__startswith="messenger_broadcast"))
        for value in private:
            self.assertNotIn(value, "".join(logs.output), value)
            self.assertNotIn(value, audit, value)
        for value in private[1:]:
            self.assertNotIn(value, data, value)


class PermissionRowTests(SendCase):
    """Meta takes each picture and refuses each text with code 200: three in a row end it (E2 finding 1)."""

    def refused(self, *script):
        cache.clear()
        row = self.start_picture()
        self.meta.script = list(script)
        self.drain(row)
        return row

    def ended_after(self, row, calls, *expected):
        self.assertEqual((row.state, row.end_reason, len(self.meta.sends)), ("ended", "no_permission", calls))
        self.assertEqual(self.pictures(row)[:len(expected)], list(expected))
        self.counts_add_up(row)

    def test_three_texts_refused_after_their_pictures_end_it(self):
        self.people(8)
        row = self.refused(*[None, NO_PERMISSION] * 8)
        self.ended_after(row, 6, *[("failed", "text_not_sent", "sent")] * 3)
        self.assertEqual(self.outcomes(row)[3:], [("waiting", "")] * 5)

    def test_picture_and_text_refusals_count_together(self):
        self.people(5)
        row = self.refused(NO_PERMISSION, None, NO_PERMISSION, NO_PERMISSION)
        self.ended_after(
            row, 4, ("failed", "no_permission", "failed"), ("failed", "text_not_sent", "sent"),
            ("failed", "no_permission", "failed"))

    def test_another_reason_for_a_text_breaks_the_row(self):
        self.people(5)
        row = self.refused(None, NO_PERMISSION, None, NO_PERMISSION, None, UNREACHABLE, None, NO_PERMISSION)
        self.assertEqual((row.state, row.end_reason, row.failed, row.sent), ("finished", "", 4, 1))


class UploadFieldTests(SendCase):
    def test_a_deeply_nested_list_of_refs_is_the_same_422_as_bad_json(self):
        self.people(1)
        listed = self.audience()
        self.client.raise_request_exception = False
        for name in ("all_except", "only"):
            answers = []
            for value in ("not json", "[" * 100000):
                response = self.client.post(
                    self.picture_url, data={
                        "list_id": listed["list_id"], "request_id": "key-00000001", "image": upload(), name: value},
                    secure=True, HTTP_ORIGIN=ORIGIN)
                self.assertEqual(response.status_code, 422, (name, value[:8]))
                answers.append(response.json())
            self.assertEqual(answers[0], answers[1])
        self.nothing_stored()


class NulCharacterTests(ScheduleCase):
    """PostgreSQL cannot keep a NUL character: it is a bad text, not a server error (E2 finding 9)."""

    def bad(self, response):
        self.assertEqual(response.status_code, 422, response.content)
        self.assertEqual(response.json()["error"]["fields"].keys(), {"text"})

    def test_send_now_and_schedule_text_only_and_with_a_picture(self):
        self.people(1)
        self.client.raise_request_exception = False
        text = "Sale\x00today"
        self.bad(self.confirm(text=text))
        self.bad(self.confirm_picture(text=text))
        self.bad(self.post(self.base, {"request_id": "sch-txt-0001", "scheduled_at": self.when(), "text": text}))
        self.bad(self.schedule(text=text))
        self.assertFalse(InquiryBroadcast.objects.exists())
        self.nothing_stored()

    def test_changing_a_scheduled_one(self):
        self.client.raise_request_exception = False
        row = self.scheduled()
        self.bad(self.edit(row, text="a\x00b"))
        self.bad(self.replace(row, text="a\x00b"))
        row.refresh_from_db()
        self.assertEqual(row.text, "Sale")
        self.only_file(row)
