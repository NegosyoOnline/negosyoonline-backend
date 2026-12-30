"""Messenger broadcast (ClickUp z8uq9n1e3m): one text to everyone whose 24-hour window is open. Meta is faked at
`messenger._transport`; every name, id and text is made up. `AC<n>` names the task's acceptance point."""
import ast
import json
import re
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, override_settings
from django.urls import URLResolver, get_resolver
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.base import ORIGIN
from apps.accounts.tests.test_reviewer_signin import ReviewerCase
from apps.inquiries import broadcast, checks, limiter, messenger, messenger_inbox, retention, stored
from apps.inquiries.checks import check_broadcast_dependencies
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryConnection, InquiryConversation, InquiryMessage, InquiryReply,
)
from apps.inquiries.switch import messenger_listed_id
from apps.inquiries.tests.base import KEY
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_B, PAGE_TOKEN, FakeMeta, MessengerTestCase, event
from apps.members.models import Member
from apps.sites.models import Site

TEXT = "Sale today only - this exact text must never be logged."
BROADCAST_ON = override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=True, INQUIRIES_CREDENTIALS_KEY=KEY)
OK_ANSWER = None  # the fake's normal Send API answer
SLOW = (400, {"error": {"code": 613}})
SERVER_ERROR = (500, {"error": {"code": 1}})
NO_PERMISSION = (403, {"error": {"code": 200}})
BLOCKED = (400, {"error": {"code": 368}})
BAD_TOKEN = (400, {"error": {"code": 190}})
WINDOW = (400, {"error": {"code": 10, "error_subcode": 2018278}})
UNREACHABLE = (400, {"error": {"code": 551}})


class ScriptedMeta(FakeMeta):
    """The Send API answers from `script`, one entry per call: an answer, an exception to raise, a function
    called with the send's form (it returns an answer), or None for the normal one."""

    def __init__(self):
        super().__init__()
        self.script = []
        self.sends = []  # the form of every Send API call, with the Page it went from

    def __call__(self, method, path, **kwargs):
        if not path.endswith("/messages"):
            return super().__call__(method, path, **kwargs)
        form = kwargs["form"]
        self.sends.append({
            "page": path.split("/")[1], "psid": json.loads(form["recipient"])["id"], "type": form["messaging_type"],
            **json.loads(form["message"]),
        })
        self.sent += 1
        answer = self.script.pop(0) if self.script else OK_ANSWER
        if callable(answer):
            answer = answer(self.sends[-1])
        if isinstance(answer, BaseException):
            raise answer
        return answer or (200, {"message_id": f"m_out_{self.sent}"})


@BROADCAST_ON
class BroadcastCase(MessengerTestCase):
    def setUp(self):
        super().setUp()
        self.meta = ScriptedMeta()
        for target, replacement in ((messenger, "_transport"), self.meta), ((limiter, "acquire_bulk"), lambda pk: True):
            patch = mock.patch.object(*target, replacement)
            patch.start()
            self.addCleanup(patch.stop)
        later = mock.patch("apps.inquiries.tasks.broadcast_drain.delay")  # each test calls drain itself
        self.queued = later.start()
        self.addCleanup(later.stop)
        self.row = self.connect_row()
        self.url = f"/v1/sites/{self.site_id}/inquiries/messenger/broadcasts/"

    def person(self, n, *, hours=1, site=None, row=None, **fields):
        site, row = site or self.site, row or self.row
        at = timezone.now() - timedelta(hours=hours)
        values = {
            "site": site, "connection": row, "provider": InquiryConversation.MESSENGER, "psid": f"psid-{n}",
            "page_id": row.external_page_id, "external_id": f"fm_{n:024d}", "stores_history": True,
            "display_name": f"Person {n}", "last_inbound_at": at, "last_message_at": at, "unread": True, **fields,
        }
        conversation = InquiryConversation.objects.create(**values)
        InquiryMessage.objects.create(site=site, conversation=conversation, direction="in", sender_kind="customer",
                                      body="Hello", created_at=at)
        return conversation

    def people(self, count):
        return [self.person(n, hours=20 - n) for n in range(1, count + 1)]  # 1 closes soonest: position order

    def audience(self, client=None, url=None):
        response = self.post((url or self.url) + "audience/", client=client)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def confirm(self, listed=None, key="key-00000001", text=TEXT, **extra):
        listed = listed or self.audience()
        if "only" not in extra:
            extra.setdefault("all_except", [])
        return self.post(self.url, {"list_id": listed["list_id"], "request_id": key, "text": text, **extra})

    def start(self, **kwargs):
        response = self.confirm(**kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return InquiryBroadcast.objects.get(public_id=response.json()["id"])

    def drain(self, row):
        with self.captureOnCommitCallbacks(execute=True):
            result = broadcast.drain(row.pk)
        row.refresh_from_db()
        return result

    def outcomes(self, row):
        return list(row.recipients.order_by("position").values_list("state", "reason"))

    def answered(self, conversation):
        return stored._with_answered(InquiryConversation.objects.filter(pk=conversation.pk)).get().answered

    def out(self, conversation):
        return list(InquiryMessage.objects.filter(conversation=conversation, direction="out").order_by("pk"))

    def echo(self, send, mid, **changes):
        """Meta's echo of one recorded send, delivered to the webhook."""
        payload = event(page=send["page"], psid=send["psid"], mid=mid, text=send["text"], echo=True)
        message = payload["entry"][0]["messaging"][0]["message"]
        if "metadata" in send:
            message["metadata"] = send["metadata"]
        message.update(changes)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.hook(payload).status_code, 200)

    def later(self, **delta):
        return mock.patch.object(broadcast, "_now", lambda at=timezone.now() + timedelta(**delta): at)


class AudienceTests(BroadcastCase):
    def test_ac1_every_open_window_is_listed_and_counted_closed_conversations_included(self):
        first, second = self.people(2)
        closed = self.person(3, status=InquiryConversation.CLOSED)
        self.person(4, hours=25)  # window over
        self.person(5, page_id=PAGE_B)  # arrived on another Page
        self.person(6, psid="")  # erased
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+639170000999", email="d@example.test")
        self.person(7, member=member)  # a distributor's own
        InquiryConversation.objects.create(
            site=self.site, provider="webchat", external_id="wc_1", stores_history=True, last_inbound_at=timezone.now())
        listed = self.audience()
        self.assertEqual((listed["count"], listed["max_text"]), (3, 1999))
        self.assertEqual([p["ref"] for p in listed["people"]],
                         [first.external_id, second.external_id, closed.external_id])
        self.assertGreater(listed["people"][0]["seconds_left"], 0)
        self.assertNotIn("psid-", json.dumps(listed))
        closed.refresh_from_db()
        self.assertEqual(closed.status, InquiryConversation.CLOSED)  # not reopened

    def test_ac1_the_owner_unticks_with_all_except_or_only(self):
        a, b, c = self.people(3)
        row = self.start(all_except=[b.external_id])
        self.assertEqual(list(row.recipients.order_by("position").values_list("conversation", flat=True)), [a.pk, c.pk])
        InquiryBroadcast.objects.all().delete()
        row = self.start(key="key-00000002", only=[b.external_id])
        self.assertEqual(list(row.recipients.values_list("conversation", flat=True)), [b.pk])

    def test_ac1_an_unknown_ref_refuses_the_whole_request(self):
        self.people(2)
        for extra in ({"all_except": ["fm_nobody"]}, {"only": ["fm_nobody"]}, {"all_except": [], "only": []}):
            self.error(self.confirm(**extra), 422, "invalid")
        self.assertEqual(InquiryBroadcast.objects.count(), 0)
        self.assertEqual(self.meta.sends, [])

    def test_the_list_expires_and_an_empty_one_and_a_long_text_are_refused(self):
        a, = self.people(1)
        listed = self.audience()
        cache.delete(broadcast._list_key(self.site, listed["list_id"]))
        self.error(self.confirm(listed), 410, "list_expired")
        self.error(self.confirm(all_except=[a.external_id]), 409, "empty_audience")
        self.error(self.confirm(text="   "), 422, "invalid")
        self.error(self.confirm(text="x" * 2000), 422, "invalid")
        self.error(self.confirm(key="short"), 422, "invalid")

    def test_no_connected_page(self):
        InquiryConnection.objects.filter(pk=self.row.pk).update(status=InquiryConnection.INVALID)
        self.error(self.post(self.url + "audience/"), 409, "page_not_connected")

    def test_a_page_switched_after_the_list_refuses_the_confirm(self):
        self.people(1)
        listed = self.audience()
        InquiryConnection.objects.filter(pk=self.row.pk).update(external_page_id=PAGE_B)
        self.error(self.confirm(listed), 409, "page_changed")


class SendTests(BroadcastCase):
    def test_ac2_one_text_is_confirmed_and_sent_now_to_each_person(self):
        a, b = self.people(2)
        with self.captureOnCommitCallbacks(execute=True):
            row = self.start()
        self.queued.assert_called_once_with(row.pk)
        self.assertEqual((row.state, self.meta.sends), ("waiting", []))  # nothing goes out in the request
        with mock.patch("apps.inquiries.live._send") as published:
            self.assertEqual(self.drain(row), (broadcast.OVER, None))
        self.assertEqual(published.call_count, 1)  # once per run
        self.assertEqual([(s["page"], s["psid"], s["type"], s["text"]) for s in self.meta.sends],
                         [(PAGE_A, "psid-1", "UPDATE", TEXT), (PAGE_A, "psid-2", "UPDATE", TEXT)])
        self.assertEqual([s["metadata"] for s in self.meta.sends], [f"bc:{row.public_id}:0", f"bc:{row.public_id}:1"])
        self.assertEqual((row.state, row.sent, row.skipped, row.failed), ("finished", 2, 0, 0))
        for conversation in (a, b):
            before = conversation.last_message_at
            conversation.refresh_from_db()
            self.assertEqual([(m.body, m.delivery_state) for m in self.out(conversation)], [(TEXT, "sent")])
            self.assertTrue(conversation.unread)  # unchanged
            self.assertGreater(conversation.last_message_at, before)
            self.assertFalse(self.answered(conversation))  # a broadcast answers nobody
        data = self.get(self.url + "latest/").json()["broadcast"]
        self.assertEqual((data["id"], data["sent"], data["waiting"], data["not_sent"], data["problems"]),
                         (row.public_id, 2, 0, 0, []))
        self.assertEqual(self.get(self.url + row.public_id + "/").json(), data)

    def test_a_broadcast_leaves_an_answered_conversation_answered(self):
        a, = self.people(1)
        InquiryMessage.objects.create(site=self.site, conversation=a, direction="out", sender_kind="owner",
                                      body="Yes", delivery_state="sent")
        self.drain(self.start())
        self.assertTrue(self.answered(a))

    def test_ac3_a_window_that_closed_after_the_confirm_is_skipped_never_sent(self):
        a, b = self.people(2)
        row = self.start()
        InquiryConversation.objects.filter(pk=a.pk).update(last_inbound_at=timezone.now() - timedelta(hours=25))
        self.drain(row)
        self.assertEqual([s["psid"] for s in self.meta.sends], ["psid-2"])
        self.assertEqual(self.outcomes(row), [("skipped", "window_closed"), ("sent", "")])
        self.assertEqual((row.state, row.sent, row.skipped), ("finished", 1, 1))
        self.assertEqual(self.out(a), [])
        problem, = self.get(self.url + row.public_id + "/").json()["problems"]
        self.assertEqual((problem["ref"], problem["display_name"], problem["reason"]),
                         (a.external_id, "Person 1", "window_closed"))

    def test_ac3_metas_window_answer_is_a_skip(self):
        a, = self.people(1)
        self.meta.script = [WINDOW]
        row = self.start()
        self.drain(row)
        self.assertEqual(self.outcomes(row), [("skipped", "window_closed")])
        self.assertEqual(self.out(a), [])

    def test_ac3_the_window_is_checked_again_after_the_wait_for_a_slot(self):
        a, = self.people(1)
        row = self.start()

        def slot(pk):
            InquiryConversation.objects.filter(pk=a.pk).update(last_inbound_at=timezone.now() - timedelta(hours=25))
            return True

        with mock.patch.object(limiter, "acquire_bulk", slot):
            self.drain(row)
        self.assertEqual((self.meta.sends, self.outcomes(row)), ([], [("skipped", "window_closed")]))

    def test_ac4_stop_sends_nothing_further_and_keeps_the_call_already_out(self):
        self.people(3)
        row = self.start()
        stopped = []

        def stop_now(send):
            stopped.append(self.post(self.url + row.public_id + "/stop/"))

        self.meta.script = [stop_now]
        self.assertEqual(self.drain(row), (broadcast.OVER, None))
        self.assertEqual(stopped[0].status_code, 200, stopped[0].content)
        self.assertEqual((stopped[0].json()["waiting"], stopped[0].json()["not_sent"]), (1, 2))  # one in flight
        self.assertEqual(len(self.meta.sends), 1)
        self.assertEqual((row.state, row.sent), ("stopped", 1))
        data = self.get(self.url + row.public_id + "/").json()
        self.assertEqual((data["waiting"], data["not_sent"]), (0, 2))
        self.drain(row)
        with self.captureOnCommitCallbacks(execute=True):
            broadcast.tick()
        self.assertEqual(len(self.meta.sends), 1)
        self.error(self.post(self.url + row.public_id + "/stop/"), 409, "not_running")

    def test_ac4_results_count_sent_skipped_and_failed(self):
        self.people(3)
        self.meta.script = [OK_ANSWER, UNREACHABLE, WINDOW]
        row = self.start()
        self.drain(row)
        data = self.get(self.url + row.public_id + "/").json()
        self.assertEqual((data["sent"], data["failed"], data["skipped"], data["state"]), (1, 1, 1, "finished"))
        self.assertEqual([p["reason"] for p in data["problems"]], ["unreachable", "window_closed"])


class NoDoubleSendTests(BroadcastCase):
    def test_ac5_a_double_click_makes_one_broadcast_and_a_second_run_sends_nothing(self):
        self.people(2)
        listed = self.audience()
        first = self.confirm(listed)
        second = self.confirm(listed)
        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(first.json()["id"], second.json()["id"])
        row = InquiryBroadcast.objects.get()
        self.drain(row)
        self.drain(row)
        self.assertEqual(self.confirm(listed).status_code, 200)  # after the end too
        self.assertEqual(len(self.meta.sends), 2)

    def test_ac5_a_double_click_that_passes_the_first_look_still_makes_one(self):
        self.people(1)
        listed = self.audience()
        first = self.confirm(listed).json()["id"]
        InquiryBroadcast.objects.update(state="finished")
        real = broadcast._existing
        with mock.patch.object(broadcast, "_existing", side_effect=[None, real(self.site, "key-00000001")]):
            again = self.confirm(listed)
        self.assertEqual((again.status_code, again.json()["id"]), (200, first))
        self.assertEqual(InquiryBroadcast.objects.count(), 1)

    def test_ac5_a_run_that_is_already_going_holds_the_others_off(self):
        self.people(1)
        row = self.start()
        cache.add(f"inq:bc:drain:{row.pk}", 1, 60)
        self.assertEqual(self.drain(row), (broadcast.BUSY, None))
        self.assertEqual(self.meta.sends, [])

    def test_ac5_a_worker_that_died_mid_send_is_failed_and_never_resent(self):
        a, b = self.people(2)
        row = self.start()
        step, _ = broadcast._claim(row.pk, True, timezone.now())  # claimed, then the worker is gone
        self.assertEqual(step, broadcast._SEND)
        with self.later(seconds=61), self.captureOnCommitCallbacks(execute=True):
            broadcast.tick()
        self.queued.assert_called_with(row.pk)
        self.drain(row)
        self.assertEqual([s["psid"] for s in self.meta.sends], ["psid-2"])
        self.assertEqual(self.outcomes(row), [("failed", "may_have_arrived"), ("sent", "")])
        self.assertEqual(InquiryReply.objects.get(conversation=a).state, InquiryReply.FAILED)

    def test_ac5_a_worker_that_dies_after_the_call_is_not_repeated(self):
        self.people(1)
        row = self.start()
        with mock.patch.object(broadcast, "_record", side_effect=RuntimeError("psid-1 " + TEXT)), \
                self.assertLogs("apps.inquiries.broadcast", "ERROR") as logs:
            self.assertEqual(self.drain(row), (broadcast.WAIT, None))
        self.assertNotIn("psid-1", "".join(logs.output))
        self.assertNotIn(TEXT, "".join(logs.output))
        with self.later(seconds=61):
            self.drain(row)
        self.assertEqual((len(self.meta.sends), row.state, self.outcomes(row)),
                         (1, "finished", [("failed", "may_have_arrived")]))

    def test_ac5_a_timeout_or_a_server_error_is_may_have_arrived_and_not_repeated(self):
        for n, answer in enumerate((TimeoutError(), SERVER_ERROR, (200, {})), start=1):
            with self.subTest(answer=answer):
                InquiryBroadcast.objects.all().delete()
                InquiryConversation.objects.all().update(last_inbound_at=None)
                a = self.person(n)
                self.meta.script, self.meta.sends = [answer], []
                row = self.start(key=f"key-0000000{n}")
                self.drain(row)
                self.drain(row)
                with self.captureOnCommitCallbacks(execute=True):
                    broadcast.tick()
                self.assertEqual(len(self.meta.sends), 1)
                self.assertEqual(self.outcomes(row), [("failed", "may_have_arrived")])
                self.assertEqual([m.delivery_state for m in self.out(a)], ["failed"])
                self.assertFalse(self.answered(a))

    def test_ac5_the_reply_key_is_a_second_guard(self):
        a, = self.people(1)
        row = self.start()
        InquiryReply.objects.create(site=self.site, conversation=a, author=self.account,
                                    idempotency_key=f"bc:{row.public_id}:0", body_length=1, state="sending")
        self.drain(row)
        self.assertEqual((self.meta.sends, self.outcomes(row)), ([], [("failed", "may_have_arrived")]))


class EchoTests(BroadcastCase):
    """Meta echoes each message the Page sends; a broadcast's echo is never an ordinary reply, and it proves
    delivery: the person counts as sent."""

    def one(self):
        self.a, = self.people(1)
        return self.start()

    def check(self, row, mid="m_echo"):
        message, = self.out(self.a)
        self.assertEqual((message.external_id, message.delivery_state, message.body), (mid, "sent", TEXT))
        self.assertEqual(row.recipients.get().message, message)
        self.assertFalse(self.answered(self.a))

    def proven(self, row, mid="m_echo", state="finished"):
        """One person, counted as sent, with the thread message and the audit row in step."""
        row.refresh_from_db()
        self.check(row, mid)
        self.assertEqual(self.outcomes(row), [("sent", "")])
        self.assertEqual((row.state, row.end_reason, row.sent, row.skipped, row.failed), (state, "", 1, 0, 0))
        reply = InquiryReply.objects.get()
        self.assertEqual((reply.state, reply.provider_message_ref, reply.error_code, reply.message),
                         (InquiryReply.SENT, mid, "", self.out(self.a)[0]))

    def uncertain(self, row):
        row.refresh_from_db()
        self.assertEqual(self.outcomes(row), [("failed", "may_have_arrived")])
        self.assertEqual((row.sent, row.failed), (0, 1))
        self.assertEqual(InquiryReply.objects.get().state, InquiryReply.FAILED)

    def echo_of_first(self, row, mid="m_echo"):
        self.echo({"page": PAGE_A, "psid": "psid-1", "text": TEXT, "metadata": f"bc:{row.public_id}:0"}, mid)

    def stop(self, row):
        self.assertEqual(self.post(f"{self.url}{row.public_id}/stop/").status_code, 200)

    def test_an_echo_before_the_result_is_saved(self):
        row = self.one()

        def answer(send):
            self.echo(send, "m_echo")
            # already tied to the broadcast while the result of the send is still out
            self.assertFalse(self.answered(self.a))
            self.assertEqual(row.recipients.get().message, self.out(self.a)[0])
            return 200, {"message_id": "m_echo"}

        self.meta.script = [answer]
        self.drain(row)
        self.proven(row)

    def test_an_echo_after_the_result_is_saved(self):
        row = self.one()
        self.drain(row)
        self.echo(self.meta.sends[0], "m_out_1")
        self.proven(row, "m_out_1")

    def test_an_echo_after_a_send_that_timed_out_counts_it_as_sent(self):
        for answer in (TimeoutError(), SERVER_ERROR, (200, {})):
            with self.subTest(answer=answer), transaction.atomic():
                row = self.one()
                self.meta.script = [answer]
                self.drain(row)
                self.uncertain(row)
                before = InquiryConversation.objects.get(pk=self.a.pk).last_message_at
                sends = len(self.meta.sends)
                self.echo(self.meta.sends[-1], "m_echo")
                self.echo(self.meta.sends[-1], "m_echo")  # Meta retries
                self.proven(row)
                self.assertIsNotNone(row.progress_at)  # over: kept for the 180-day rule, which counts from the last send
                self.assertGreater(InquiryConversation.objects.get(pk=self.a.pk).last_message_at, before)
                with self.later(minutes=2):
                    self.drain(row)
                    broadcast.tick()
                self.assertEqual(len(self.meta.sends), sends)
                transaction.set_rollback(True)

    def test_an_echo_while_a_send_that_then_fails_uncertainly_is_still_out(self):
        for outcome in (TimeoutError(), SERVER_ERROR, (200, {})):
            with self.subTest(outcome=outcome), transaction.atomic():
                row = self.one()

                def answer(send):
                    self.echo(send, "m_echo")
                    return outcome

                self.meta.script = [answer]
                self.drain(row)
                self.proven(row)
                transaction.set_rollback(True)

    def test_an_echo_after_the_worker_died(self):
        row = self.one()
        broadcast._claim(row.pk, True, timezone.now())
        with self.later(seconds=61):
            self.drain(row)
        self.assertEqual(self.out(self.a), [])
        self.uncertain(row)
        self.echo_of_first(row)
        self.proven(row)

    def test_an_echo_before_the_dead_worker_is_settled(self):
        row = self.one()
        broadcast._claim(row.pk, True, timezone.now())
        self.echo_of_first(row)
        with self.later(seconds=61):
            self.drain(row)
        self.proven(row)
        self.assertEqual(self.meta.sends, [])

    def test_a_late_uncertain_result_never_undoes_an_echo(self):
        row = self.one()

        def answer(send):
            broadcast._recover(row.pk, timezone.now() + timedelta(seconds=61))  # taken for dead
            self.echo(send, "m_echo")
            return TimeoutError()

        self.meta.script = [answer]
        self.drain(row)
        self.proven(row)

    def test_an_echo_after_stop(self):
        for order in ("result first", "echo first", "dead worker"):
            with self.subTest(order=order), transaction.atomic():
                row = self.one()
                if order == "dead worker":
                    broadcast._claim(row.pk, True, timezone.now())
                    self.stop(row)
                    with self.later(seconds=61):
                        broadcast.tick()
                    self.uncertain(row)
                    self.echo_of_first(row)
                else:
                    def answer(send):
                        self.stop(row)
                        if order == "echo first":
                            self.echo(send, "m_echo")
                        return TimeoutError()

                    self.meta.script = [answer]
                    self.drain(row)
                    if order == "result first":
                        self.uncertain(row)
                        self.echo(self.meta.sends[-1], "m_echo")
                self.proven(row, state="stopped")
                self.assertIsNotNone(row.progress_at)
                transaction.set_rollback(True)

    def test_an_echo_while_the_broadcast_is_still_going_is_progress(self):
        self.people(2)
        row = self.start()
        self.meta.script = [TimeoutError(), SLOW]
        self.drain(row)
        self.assertIsNone(row.progress_at)
        self.echo(self.meta.sends[0], "m_echo")
        row.refresh_from_db()
        self.assertEqual((row.state, row.sent, row.failed), ("sending", 1, 0))
        self.assertIsNotNone(row.progress_at)
        self.assertEqual(self.outcomes(row), [("sent", ""), ("waiting", "")])

    def test_a_clear_refusal_stays_failed(self):
        row = self.one()
        self.meta.script = [UNREACHABLE]
        self.drain(row)
        self.echo(self.meta.sends[0], "m_echo")
        row.refresh_from_db()
        self.assertEqual(self.outcomes(row), [("failed", "unreachable")])
        self.assertEqual((row.sent, row.failed), (0, 1))
        self.assertEqual(InquiryReply.objects.get().state, InquiryReply.FAILED)

    def test_an_echo_is_proof_so_a_slow_down_answer_does_not_send_again(self):
        row = self.one()

        def answer(send):
            self.echo(send, "m_echo")
            return SLOW

        self.meta.script = [answer]
        self.drain(row)
        self.proven(row)
        self.assertEqual(len(self.meta.sends), 1)

    def test_an_echo_after_a_slow_down_requeued_the_person_does_not_send_again(self):
        row = self.one()
        self.meta.script = [SLOW]
        self.drain(row)
        self.echo(self.meta.sends[0], "m_echo")
        self.proven(row)
        with self.later(minutes=2):
            self.drain(row)
        self.assertEqual(len(self.meta.sends), 1)

    def test_an_echo_is_tied_with_the_switch_off(self):
        row = self.one()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            self.echo(self.meta.sends[0], "m_echo")
        self.check(row)

    def test_an_echo_without_the_tag_is_matched_by_the_message_id(self):
        row = self.one()

        def answer(send):
            self.echo({k: v for k, v in send.items() if k != "metadata"}, "m_echo")
            return 200, {"message_id": "m_echo"}

        self.meta.script = [answer]
        self.drain(row)
        self.check(row)

    def test_a_genuine_owner_reply_is_never_taken(self):
        row = self.one()
        self.meta.script = [TimeoutError()]
        self.drain(row)
        send = self.meta.sends[0]
        typed = {k: v for k, v in send.items() if k != "metadata"}  # typed in Meta's inbox, even the same words
        for n, changes in enumerate(({}, {"metadata": "someone else's tag"}, {"metadata": "bc:ibc_nope:0"},
                                     {"metadata": send["metadata"][:-1] + "7"}, {"metadata": 5})):
            self.echo(typed, f"m_typed_{n}", **changes)
        messages = self.out(self.a)
        self.assertEqual(len(messages), 6)
        self.assertEqual(row.recipients.get().message, messages[0])
        self.assertEqual(messages[0].external_id, "")  # none of them was adopted
        self.assertTrue(self.answered(self.a))

    def test_the_tag_counts_only_for_its_own_person_and_store(self):
        row = self.one()
        other = self.person(2)
        self.drain(row)
        self.echo({"page": PAGE_A, "psid": "psid-2", "text": TEXT, "metadata": f"bc:{row.public_id}:0"}, "m_other")
        self.assertTrue(self.answered(other))
        self.assertEqual(row.recipients.get().message, self.out(self.a)[0])
        ben = Site.objects.get(public_id=self.create_site(client=self.other_client(), subdomain="ben-store")["id"])
        bens_row = self.connect_row(site=ben, page=PAGE_B, user="fbuser-2")
        theirs = self.person(1, site=ben, row=bens_row)
        self.echo({"page": PAGE_B, "psid": "psid-1", "text": TEXT, "metadata": f"bc:{row.public_id}:0"}, "m_ben")
        self.assertTrue(self.answered(theirs))


class OneActiveAndPaceTests(BroadcastCase):
    def test_ac6_one_active_broadcast_per_store(self):
        self.people(1)
        row = self.start()
        self.error(self.confirm(key="key-00000002"), 409, "broadcast_running")
        with self.assertRaises(IntegrityError), transaction.atomic():
            InquiryBroadcast.objects.create(site=self.site, created_by=self.account, page_id=PAGE_A,
                                            request_id="key-00000003", text="x", state="sending")
        self.drain(row)
        self.assertEqual(self.confirm(key="key-00000002").status_code, 201)

    def test_ac6_a_race_for_the_one_place_answers_409(self):
        self.people(1)
        listed = self.audience()
        real = InquiryBroadcast.objects.filter
        self.start(listed=listed)
        with mock.patch.object(InquiryBroadcast.objects, "filter", side_effect=[
                real(pk=0), real(pk=0), real(pk=0)]):
            self.error(self.confirm(listed, key="key-00000002"), 409, "broadcast_running")

    def test_ac7_a_broadcast_takes_every_second_slot_and_a_reply_always_has_one(self):
        def held():
            return [slot for slot in range(3999, 4012) if cache.get(f"inq:rl:99:{slot}")]

        clock = {"now": lambda: 1000.01, "sleep": lambda seconds: None}  # slot 4000 is running
        for _ in range(2):
            self.assertTrue(limiter.acquire(99, every=2, **clock))  # what acquire_bulk asks for
        self.assertEqual(held(), [4000, 4002])
        self.assertTrue(limiter.acquire(99, **clock))  # a reply
        self.assertEqual(held(), [4000, 4001, 4002])

    def test_ac7_no_free_slot_queues_the_next_run_without_claiming(self):
        self.people(1)
        row = self.start()
        with mock.patch.object(limiter, "acquire_bulk", lambda pk: False):
            self.assertEqual(self.drain(row), (broadcast.MORE, None))
        self.assertEqual(self.outcomes(row), [("waiting", "")])

    def test_ac7_a_long_broadcast_is_sent_in_runs(self):
        self.people(3)
        row = self.start()
        clock = iter([0, 0, 11])
        with mock.patch.object(broadcast, "_clock", lambda: next(clock)):
            self.assertEqual(self.drain(row), (broadcast.MORE, None))
        self.assertEqual(row.sent, 1)
        from apps.inquiries import tasks
        with mock.patch.object(tasks.broadcast_drain, "apply_async") as again, \
                override_settings(CELERY_TASK_ALWAYS_EAGER=False), \
                mock.patch.object(broadcast, "drain", return_value=(broadcast.MORE, None)):
            tasks.broadcast_drain(row.pk)
        again.assert_called_once_with(args=[row.pk], countdown=1)

    def test_ac7_613_waits_1_2_then_5_minutes_and_sends_the_same_person_again(self):
        self.people(2)
        row = self.start()
        start = timezone.now()
        at = start
        for wait in (60, 120, 300, 300):
            self.meta.script = [SLOW]
            with mock.patch.object(broadcast, "_now", lambda at=at: at):
                self.assertEqual(self.drain(row), (broadcast.WAIT, wait))
                self.assertEqual(self.drain(row), (broadcast.WAIT, None))  # not before its time
            self.assertEqual(row.retry_at, at + timedelta(seconds=wait))
            at = row.retry_at
        self.assertEqual({s["psid"] for s in self.meta.sends}, {"psid-1"})
        self.assertEqual(len(self.meta.sends), 4)
        with mock.patch.object(broadcast, "_now", lambda: at):
            self.drain(row)
        self.assertEqual((row.sent, row.slow_downs, row.state), (2, 0, "finished"))
        self.assertEqual(InquiryReply.objects.filter(state="sent").count(), 2)

    def test_ac7_thirty_minutes_with_nothing_sent_ends_it(self):
        self.people(1)
        row = self.start()
        self.meta.script = [SLOW]
        self.drain(row)
        InquiryBroadcast.objects.filter(pk=row.pk).update(retry_at=timezone.now() + timedelta(hours=1))
        with self.later(minutes=31):
            self.drain(row)
        self.assertEqual((row.state, row.end_reason), ("ended", "stalled"))
        self.assertEqual(len(self.meta.sends), 1)


class PageTests(BroadcastCase):
    def run_with(self, change, people=3, before=OK_ANSWER):
        """Send the first person, change something while that call is out, and finish."""
        self.people(people)
        row = self.start()

        def answer(send):
            change()
            return before

        self.meta.script = [answer]
        self.drain(row)
        return row

    def ended(self, row, reason):
        self.assertEqual((row.state, row.end_reason, len(self.meta.sends)), ("ended", reason, 1))
        data = self.get(self.url + "latest/").json()
        if "broadcast" in data:
            self.assertEqual(data["broadcast"]["sent"] + data["broadcast"]["not_sent"], row.size)

    def connection(self, **values):
        return lambda: InquiryConnection.objects.filter(pk=self.row.pk).update(**values)

    def test_ac8_a_switched_page_sends_nothing_from_the_new_one(self):
        self.ended(self.run_with(self.connection(external_page_id=PAGE_B)), "page_changed")
        self.assertEqual({s["page"] for s in self.meta.sends}, {PAGE_A})

    def test_ac8_a_disconnected_page(self):
        self.ended(self.run_with(lambda: messenger_inbox.disconnect(self.site)), "page_disconnected")

    def test_ac8_an_invalid_page(self):
        self.ended(self.run_with(self.connection(status=InquiryConnection.INVALID)), "page_invalid")

    def test_ac8_a_dead_token_marks_the_connection_invalid_so_the_owner_sees_reconnect(self):
        self.people(2)
        self.meta.script = [BAD_TOKEN]
        row = self.start()
        self.drain(row)
        self.row.refresh_from_db()
        self.assertEqual((self.row.status, self.row.last_test_outcome), ("invalid", "token_invalid"))
        self.assertIsNotNone(self.row.last_test_at)
        self.ended(row, "page_invalid")
        self.assertEqual(row.sent, 0)

    def test_ac8_a_dead_token_of_a_page_since_replaced_leaves_the_new_one_alone(self):
        self.run_with(self.connection(external_page_id=PAGE_B), before=BAD_TOKEN)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "active")

    def test_ac8_metas_policy_block_ends_it(self):
        self.people(2)
        self.meta.script = [BLOCKED]
        row = self.start()
        self.drain(row)
        self.ended(row, "meta_blocked")

    def test_ac8_three_permission_refusals_in_a_row_end_it(self):
        self.people(6)
        self.meta.script = [NO_PERMISSION, NO_PERMISSION, OK_ANSWER, NO_PERMISSION, NO_PERMISSION, OK_ANSWER]
        row = self.start()
        self.drain(row)
        self.assertEqual((row.state, row.failed, row.sent), ("finished", 4, 2))  # never three in a row
        InquiryBroadcast.objects.all().delete()
        InquiryReply.objects.all().delete()
        self.meta.script, self.meta.sends = [NO_PERMISSION] * 3, []
        row = self.start(key="key-00000002")
        self.drain(row)
        self.assertEqual((row.state, row.end_reason, len(self.meta.sends)), ("ended", "no_permission", 3))

    def test_ac8_a_held_store(self):
        self.ended(self.run_with(lambda: Site.objects.filter(pk=self.site.pk).update(operator_hold=True)), "site_held")

    def test_ac8_a_billing_only_store(self):
        self.people(2)
        row = self.start()
        with mock.patch.object(broadcast.billing, "position", return_value=mock.Mock(billing_only=True)):
            self.drain(row)
        self.assertEqual((row.state, row.end_reason, self.meta.sends), ("ended", "billing_only", []))

    def test_ac8_the_switch_turned_off_mid_run(self):
        self.people(2)
        row = self.start()
        off = override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False)

        def answer(send):
            off.enable()

        self.meta.script = [answer]
        try:
            self.drain(row)
        finally:
            off.disable()
        self.assertEqual((row.state, row.end_reason, row.sent, len(self.meta.sends)), ("ended", "switched_off", 1, 1))

    def test_ac8_a_person_who_is_gone_or_moved_is_accounted_for(self):
        a, b, c = self.people(3)
        row = self.start()
        a.messages.all().delete()
        a.delete()
        InquiryConversation.objects.filter(pk=b.pk).update(page_id=PAGE_B)
        self.drain(row)
        self.assertEqual(self.outcomes(row),
                         [("skipped", "conversation_removed"), ("skipped", "page_changed"), ("sent", "")])


class AccessTests(BroadcastCase):
    def routes(self, base, broadcast_id):
        return (
            ("post", base + "audience/", None),
            ("post", base, {"list_id": "a" * 32, "request_id": "key-00000009", "text": "x", "all_except": []}),
            ("get", base + "latest/", None),
            ("get", base + broadcast_id + "/", None),
            ("post", base + broadcast_id + "/stop/", None),
        )

    def call(self, method, url, body, client=None):
        return self.get(url, client) if method == "get" else self.post(url, body, client=client)

    def test_ac9_another_stores_owner_and_a_signed_out_caller_are_refused(self):
        self.people(1)
        row = self.start()
        other = self.other_client()
        self.create_site(client=other, subdomain="ben-store")
        for method, url, body in self.routes(self.url, row.public_id):
            self.assertEqual(self.call(method, url, body, other).status_code, 404, url)
            self.assertEqual(self.call(method, url, body, self.client_class()).status_code, 401, url)
        self.assertEqual(InquiryBroadcast.objects.get().state, "waiting")

    def test_ac9_a_store_reaches_only_its_own_people_and_broadcasts(self):
        a, = self.people(1)
        row = self.start()
        other = self.other_client()
        ben_id = self.create_site(client=other, subdomain="ben-store")["id"]
        ben = Site.objects.get(public_id=ben_id)
        bens_row = self.connect_row(site=ben, page=PAGE_B, user="fbuser-2")
        theirs = self.person(9, site=ben, row=bens_row)
        url = f"/v1/sites/{ben_id}/inquiries/messenger/broadcasts/"
        listed = self.audience(client=other, url=url)
        self.assertEqual([p["ref"] for p in listed["people"]], [theirs.external_id])
        self.assertIsNone(self.get(url + "latest/", other).json()["broadcast"])
        self.assertEqual(self.get(url + row.public_id + "/", other).status_code, 404)
        self.assertEqual(self.post(url + row.public_id + "/stop/", client=other).status_code, 404)
        # my ref in their list refuses; their list id means nothing to me
        body = {"list_id": listed["list_id"], "request_id": "key-00000002", "text": "x", "only": [a.external_id]}
        self.error(self.post(url, body, client=other), 422, "invalid")
        InquiryBroadcast.objects.filter(pk=row.pk).update(state="finished")
        self.error(self.post(self.url, {**body, "only": [theirs.external_id]}), 410, "list_expired")

    def test_ac9_a_billing_only_store_is_403(self):
        with mock.patch("apps.sites.api.billing.position", return_value=mock.Mock(billing_only=True)):
            for method, url, body in self.routes(self.url, "ibc_" + "a" * 20):
                self.error(self.call(method, url, body), 403, "billing_only")

    def test_ac10_the_service_refuses_a_reviewer_session(self):
        for call in (
            lambda: broadcast.audience(self.site, reviewer_session=True),
            lambda: broadcast.create(self.site, self.account, list_id="a", request_id="key-00000001", text="x",
                                     all_except=[], reviewer_session=True),
            lambda: broadcast.latest(self.site, reviewer_session=True),
            lambda: broadcast.get(self.site, "x", reviewer_session=True),
            lambda: broadcast.stop(self.site, self.account, "x", reviewer_session=True),
        ):
            with self.assertRaises(Exception) as caught:
                call()
            self.assertEqual(caught.exception.status, 403)

    def test_ac11_switch_off_answers_404_and_the_channels_answer_is_as_before(self):
        self.people(1)
        row = self.start()
        channels = f"/v1/sites/{self.site_id}/inquiries/channels/"
        on = self.get(channels).json()
        self.assertIs(on.pop("messenger_broadcast_available"), True)
        for off in ({"INQUIRY_MESSENGER_BROADCAST_ENABLED": False}, {"INQUIRY_MESSENGER_ENABLED": False},
                    {"META_MESSENGER_APP_SECRET": ""}):
            with self.subTest(off=off), override_settings(**off):
                self.assertEqual(self.get(channels).json(), on)
                for method, url, body in self.routes(self.url, row.public_id):
                    self.assertEqual(self.call(method, url, body).status_code, 404, url)

    def test_ac11_without_the_tables_nothing_changes(self):
        with mock.patch("apps.inquiries.api_owner.broadcast_ready", return_value=False):
            self.assertNotIn("messenger_broadcast_available",
                             self.get(f"/v1/sites/{self.site_id}/inquiries/channels/").json())
        with mock.patch("apps.inquiries.stored.broadcast_tables_exist", return_value=False):
            self.assertFalse(self.answered(self.person(1)))


class ReviewerBroadcastTests(ReviewerCase):
    @override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
    def test_ac10_the_reviewer_sees_no_flag_and_every_route_is_403(self):
        client = self.signed_in_client()
        base = f"/v1/sites/{self.site.public_id}/inquiries/"
        self.assertNotIn("messenger_broadcast_available", self.get(base + "channels/", client).json())
        url = base + "messenger/broadcasts/"
        bid = "ibc_" + "a" * 20
        for response in (
            self.post(url + "audience/", client=client),
            self.post(url, {"list_id": "a", "request_id": "key-00000001", "text": "x", "all_except": []}, client=client),
            self.get(url + "latest/", client), self.get(url + bid + "/", client),
            self.post(url + bid + "/stop/", client=client),
        ):
            self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(InquiryBroadcast.objects.count(), 0)


class AuditRetentionTests(BroadcastCase):
    def test_ac12_no_text_and_no_customer_id_in_logs_or_audit_rows(self):
        self.people(5)
        self.meta.script = [OK_ANSWER, TimeoutError(), SERVER_ERROR, NO_PERMISSION, UNREACHABLE]
        with self.assertLogs(level="INFO") as logs:
            row = self.start()
            self.drain(row)
        events = AccountAuditEvent.objects.filter(event__startswith="messenger_broadcast")
        self.assertEqual([e.event for e in events.order_by("pk")],
                         ["messenger_broadcast_confirmed", "messenger_broadcast_ended"])
        said = "".join(logs.output) + json.dumps([e.detail for e in events])
        for secret in (TEXT, "psid-", "Person ", PAGE_TOKEN):
            self.assertNotIn(secret, said)
        self.assertEqual(events.order_by("pk").last().detail, {
            "broadcast": row.public_id, "site": self.site_id, "reason": "finished", "size": 5, "sent": 1,
            "skipped": 0, "failed": 4,
        })
        self.assertNotIn(TEXT, repr(row) + repr(row.recipients.first()))

    def test_ac12_stop_is_audited(self):
        self.people(1)
        row = self.start()
        self.post(self.url + row.public_id + "/stop/")
        detail = AccountAuditEvent.objects.get(event="messenger_broadcast_stopped").detail
        self.assertEqual((detail["broadcast"], detail["reason"], detail["sent"]), (row.public_id, "stopped", 0))

    @override_settings(RETENTION_ENABLED=True)
    def test_ac12_broadcasts_are_deleted_after_180_days_never_an_active_one(self):
        self.people(1)
        row = self.start()
        now = timezone.now() + timedelta(days=181)
        self.assertEqual(retention.old_broadcasts(now, False), 0)  # active
        self.drain(row)
        self.assertEqual(retention.old_broadcasts(timezone.now() + timedelta(days=179), False), 0)
        self.assertEqual(retention.old_broadcasts(now, True), 1)
        with override_settings(RETENTION_ENABLED=False):
            self.assertEqual(retention.old_broadcasts(now, False), 0)
        self.assertEqual(retention.old_broadcasts(now, False), 1)
        self.assertEqual((InquiryBroadcast.objects.count(), InquiryBroadcastRecipient.objects.count()), (0, 0))

    def test_ac12_disposal_and_erasure_delete_broadcasts(self):
        self.people(1)
        self.drain(self.start())
        counts = retention.blank_inquiries_of(self.account, dry_run=True)
        self.assertEqual((counts["inquiry_broadcasts"], InquiryBroadcast.objects.count()), (1, 1))
        retention.blank_inquiries_of(self.account)
        self.assertEqual((InquiryBroadcast.objects.count(), InquiryBroadcastRecipient.objects.count()), (0, 0))
        self.assertIn("inquiry_broadcasts", retention.blanked())

    def test_ac12_metas_data_deletion_deletes_the_broadcasts_of_that_persons_pages(self):
        self.people(1)
        self.drain(self.start())
        messenger_inbox.erase_user("fbuser-1")
        self.assertEqual(InquiryBroadcast.objects.count(), 0)


class CheckTests(BroadcastCase):
    def test_the_deploy_check(self):
        self.assertEqual(check_broadcast_dependencies(None), [])
        for name in ("INQUIRIES_ENABLED", "INQUIRY_MESSENGER_ENABLED"):
            with override_settings(**{name: False}):
                self.assertEqual([e.id for e in check_broadcast_dependencies(None)], ["inquiries.E011"])
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False, INQUIRIES_ENABLED=False):
            self.assertEqual(check_broadcast_dependencies(None), [])



class DefaultsTests(SimpleTestCase):
    def test_off_by_default_and_the_beat_tick_is_scheduled(self):
        self.assertIs(settings.INQUIRY_MESSENGER_BROADCAST_ENABLED, False)
        self.assertEqual(settings.CELERY_BEAT_SCHEDULE["inquiries-broadcast-tick"],
                         {"task": "inquiries.broadcast_tick", "schedule": 60, "options": {"expires": 60}})


# -- INQUIRY_MESSENGER_LIMIT_SITES (z8uq9n25hg) ---------------------------------------------------

LIMIT = "INQUIRY_MESSENGER_LIMIT_SITES"
UNLISTED = ("site_" + "z" * 20,)  # a list that is not empty and names no store of these tests
METHODS = ("get", "post", "put", "patch", "delete")


def broadcast_paths(prefix):
    """Every broadcast address under `prefix`, read from the URL table, so a new route cannot be missed."""
    def walk(patterns, head=""):
        for pattern in patterns:
            route = head + str(pattern.pattern)
            if isinstance(pattern, URLResolver):
                yield from walk(pattern.url_patterns, route)
            elif "messenger/broadcasts/" in route:
                yield "/" + route

    return sorted({route for route in walk(get_resolver().url_patterns) if route.startswith(prefix)})


def broadcast_counts():
    return (
        list(InquiryBroadcast.objects.order_by("pk").values_list("pk", "state", "end_reason", "text", "scheduled_at")),
        InquiryBroadcastRecipient.objects.count(), InquiryMessage.objects.count(), InquiryReply.objects.count(),
        AccountAuditEvent.objects.filter(event__startswith="messenger_broadcast").count(),
    )


class LimitSitesRouteTests(BroadcastCase):
    """Every dash broadcast route of a store that is not listed answers as with the switch off."""

    def setUp(self):
        super().setUp()
        self.people(2)
        done = self.start()
        self.drain(done)
        response = self.post(self.url + "scheduled/", {
            "request_id": "sch-00000001", "text": TEXT,
            "scheduled_at": (timezone.now() + timedelta(minutes=20)).isoformat()})
        self.assertEqual(response.status_code, 201, response.content)
        self.scheduled_id = response.json()["id"]
        self.listed = self.audience()
        self.active = self.start(key="key-00000002")
        self.meta.sends.clear()

    def requests(self):
        """(method, address, body) for every method of every broadcast address of the dash API."""
        paths = broadcast_paths("/v1/")
        self.assertGreaterEqual(len(paths), 11, paths)
        when = (timezone.now() + timedelta(minutes=30)).isoformat()
        body = {"list_id": self.listed["list_id"], "request_id": "key-00000009", "text": "x", "all_except": []}
        for path in paths:
            ident = self.scheduled_id if "/scheduled/<" in path else self.active.public_id
            url = re.sub(r"<(?:\w+:)?broadcast_id>", ident, re.sub(r"<(?:\w+:)?site_id>", self.site_id, path))
            self.assertNotIn("<", url)
            data = body
            if url.endswith("/scheduled/"):
                data = {"request_id": "sch-00000009", "text": "x", "scheduled_at": when}
            elif "/scheduled/" in url:
                data = {"text": "changed"}
            elif url.endswith(("/audience/", "/stop/")):
                data = {}
            for method in METHODS:
                yield method, url, data

    def answer(self, method, url, data, client=None):
        client = client or self.client
        extra = {"secure": True, "HTTP_ORIGIN": ORIGIN}
        if method != "get":
            extra.update(data=json.dumps(data), content_type="application/json")
        token = client.cookies.get(settings.CSRF_COOKIE_NAME)
        if token:
            extra["HTTP_X_CSRFTOKEN"] = token.value
        response = getattr(client, method)(url, **extra)
        return response.status_code, response.content

    def test_every_route_answers_as_off_and_nothing_is_written_or_sent(self):
        requests = list(self.requests())
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            off = [self.answer(*request) for request in requests]
        before = broadcast_counts()
        with override_settings(**{LIMIT: UNLISTED}):
            for request, expected in zip(requests, off):
                with self.subTest(method=request[0], url=request[1]):
                    self.assertEqual(self.answer(*request), expected)
        self.assertIn(404, [status for status, _ in off])
        self.assertEqual({status for status, _ in off} - {404, 405}, set())
        self.assertEqual((broadcast_counts(), self.meta.sends), (before, []))

    def test_a_listed_store_answers_as_today(self):
        reads = [r for r in self.requests() if r[0] == "get"]
        today = [self.answer(*request) for request in reads]
        with override_settings(**{LIMIT: (self.site_id,)}):
            self.assertEqual([self.answer(*request) for request in reads], today)
            self.assertEqual(self.post(self.url + self.active.public_id + "/stop/").status_code, 200)
        self.assertIn(200, [status for status, _ in today])

    def test_another_owner_and_a_signed_out_caller_on_a_listed_store_answer_as_today(self):
        other = self.other_client()
        self.create_site(client=other, subdomain="ben-store")
        for client in (other, self.client_class()):
            reads = [r for r in self.requests() if r[0] == "get"]
            today = [self.answer(*request, client=client)[0] for request in reads]
            with override_settings(**{LIMIT: (self.site_id,)}):
                self.assertEqual([self.answer(*request, client=client)[0] for request in reads], today)


class LimitSitesSendTests(BroadcastCase):
    def other_store(self):
        client = self.other_client()
        self.create_site(client=client, subdomain="ben-store")
        site = Site.objects.exclude(pk=self.site.pk).get()
        row = self.connect_row(site=site, page=PAGE_B, user="fbuser-2")
        for n in (11, 12):
            self.person(n, site=site, row=row)
        url = f"/v1/sites/{site.public_id}/inquiries/messenger/broadcasts/"
        listed = self.audience(client, url)
        response = self.post(url, {"list_id": listed["list_id"], "request_id": "key-ben-0001", "text": "Ben",
                                   "all_except": []}, client=client)
        self.assertEqual(response.status_code, 201, response.content)
        return site, InquiryBroadcast.objects.get(public_id=response.json()["id"])

    def test_a_store_taken_off_the_list_ends_and_sends_nothing(self):
        self.people(2)
        with override_settings(**{LIMIT: (self.site_id,)}):
            row = self.start()
        with override_settings(**{LIMIT: UNLISTED}):
            self.drain(row)
        self.assertEqual((row.state, row.end_reason, row.sent, self.meta.sends), ("ended", "switched_off", 0, []))

    def test_an_unlisted_store_does_not_affect_a_listed_one_and_the_reverse(self):
        self.people(2)
        mine = self.start()
        site, theirs = self.other_store()
        for listed, sends, stays in ((site, theirs, mine), (self.site, mine, theirs)):
            InquiryBroadcast.objects.update(state="waiting", end_reason="", finished_at=None)
            InquiryBroadcastRecipient.objects.update(state="waiting", claimed_at=None, done_at=None)
            InquiryReply.objects.all().delete()
            self.meta.sends.clear()
            with self.subTest(listed=listed.pk), override_settings(**{LIMIT: (listed.public_id,)}):
                self.drain(sends)
                self.assertEqual((sends.state, sends.sent), ("finished", 2))
                self.assertEqual({s["page"] for s in self.meta.sends}, {sends.page_id})
                self.drain(stays)
                self.assertEqual((stays.state, stays.end_reason, stays.sent), ("ended", "switched_off", 0))
                self.assertEqual(len(self.meta.sends), 2)


class LimitSitesCheckTests(SimpleTestCase):
    def test_a_wrong_entry_is_reported_without_its_value(self):
        for listed in ((), ("site_" + "a" * 20,)):
            with override_settings(**{LIMIT: listed}):
                self.assertEqual(checks.check_messenger_limit_sites(None), [])
        with override_settings(**{LIMIT: ("site_" + "a" * 20, "wrong-value-1", "SITE_X")}):
            errors = checks.check_messenger_limit_sites(None)
        self.assertEqual([e.id for e in errors], ["inquiries.E015"])
        self.assertIn("2 entries", errors[0].msg)
        self.assertNotIn("wrong-value-1", errors[0].msg + errors[0].hint)

    def test_the_global_switch_functions_are_only_used_where_the_store_is_checked_too(self):
        """A new caller of a switch function without a store would ignore the list."""
        apps_dir = Path(settings.BASE_DIR) / "apps"
        used = {}
        for path in apps_dir.rglob("*.py"):
            if "tests" in path.parts or "migrations" in path.parts or path.name == "switch.py":
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                    if name in ("messenger_tab_open", "broadcast_on", "broadcast_ready"):
                        used.setdefault(name, set()).add(path.relative_to(apps_dir).as_posix())
        self.assertEqual(used, {"broadcast_ready": {
            "inquiries/api_owner.py", "inquiries/api_broadcast.py", "members/api_owner_inbox.py"}})


class LimitSitesBlankValueTests(SimpleTestCase):
    """INQUIRY_MESSENGER_LIMIT_SITES set to only commas and spaces (z8uq9n25ne)."""

    def test_only_a_value_with_no_id_in_it_counts_as_blank(self):
        from config.settings import set_without_site_id
        for raw in (" ", ",", " , ,", "\t,\n"):
            with self.subTest(raw=raw):
                self.assertIs(set_without_site_id(raw), True)
        for raw in (None, "", "site_" + "a" * 20, f" , site_{'a' * 20} ,, ", "not-an-id"):
            with self.subTest(raw=raw):
                self.assertIs(set_without_site_id(raw), False)

    def test_a_blank_value_is_reported_without_its_value_and_still_means_every_store(self):
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(), INQUIRY_MESSENGER_LIMIT_SITES_BLANK=False):
            self.assertEqual(checks.check_messenger_limit_sites(None), [])
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(), INQUIRY_MESSENGER_LIMIT_SITES_BLANK=True):
            errors = checks.check_messenger_limit_sites(None)
            self.assertIs(messenger_listed_id("site_" + "a" * 20), True)
        self.assertEqual([e.id for e in errors], ["inquiries.E016"])
        self.assertIn("INQUIRY_MESSENGER_LIMIT_SITES", errors[0].msg)
        self.assertNotIn(",,", errors[0].msg + errors[0].hint)

    def test_the_check_is_part_of_the_deploy_checks(self):
        from django.core.checks import registry
        self.assertIn(checks.check_messenger_limit_sites, registry.registry.get_checks(include_deployment_checks=True))
