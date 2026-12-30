"""Messenger sends nobody is sure about are never shown as certain failures, and the answer of a reply names
its message (z8uq9n1kju). Meta is a fake; every name and id is made up."""
import http.client
import logging
from unittest import mock

from django.core.cache import cache
from django.db import connection as db
from django.test.utils import CaptureQueriesContext

from apps.accounts.tests.base import ORIGIN
from apps.inquiries import api_owner, comment_automation, messenger, messenger_inbox
from apps.inquiries.models import InquiryBroadcast, InquiryMessage, InquiryMessageImage, InquiryReply
from apps.inquiries.tests.base import WC_REF, make_stored
from apps.inquiries.tests.broadcast_picture_base import PictureBroadcastCase
from apps.inquiries.tests.picture_base import PictureCase, upload
from apps.inquiries.tests.test_comment_rules import RulesTestCase
from apps.inquiries.tests.test_messenger import PAGE_B, event
from apps.sites.models import Site

NO_ID = (200, {})  # neither a message id nor an error
UNKNOWN_ERROR = (400, {"error": {"code": 9999}})  # Meta clearly refused


class Replies(PictureCase):
    def text(self, text="Hi", *, key="text-key-0001", ref=None, site_id=None, client=None):
        return (client or self.client).post(
            self.url(ref, site_id) + "reply/", data={"text": text, "idempotency_key": key},
            content_type="application/json", secure=True, HTTP_ORIGIN=ORIGIN)

    def thread(self, ref=None):
        return self.client.get(self.url(ref), secure=True).json()

    def failed(self):
        return [m for m in self.thread()["messages"] if m["delivery_state"] == "failed"]


class UncertainTextTests(Replies):
    def test_a_text_with_neither_an_id_nor_an_error_is_provider_down_and_never_sent_again(self):
        self.meta.script = [NO_ID]
        first = self.text().json()
        self.assertEqual((first["state"], first["error_code"]), ("failed", "provider_down"))
        self.assertEqual(self.text().json(), first)
        self.assertEqual(len(self.meta.sends), 1)
        self.assertEqual(InquiryReply.objects.get().error_code, "provider_down")
        self.assertEqual(InquiryMessage.objects.get(direction="out").error_code, "provider_down")

    def test_a_picture_with_neither_an_id_nor_an_error_is_provider_down_and_never_sent_again(self):
        self.meta.script = [NO_ID]
        first = self.send_picture().json()
        self.assertEqual((first["state"], first["error_code"]), ("failed", "provider_down"))
        self.assertEqual(self.send_picture().json(), first)
        self.assertEqual(len(self.meta.sends), 1)
        self.assertEqual(InquiryReply.objects.get().error_code, "provider_down")
        self.assertEqual(InquiryMessage.objects.get(direction="out").error_code, "provider_down")

    def test_a_clear_refusal_keeps_its_code(self):
        self.meta.script = [UNKNOWN_ERROR]
        self.assertEqual(self.text().json()["error_code"], "bad_response")
        self.assertEqual(self.failed()[0]["error_code"], "bad_response")


class ThreadCodeTests(Replies):
    def test_an_old_uncertain_picture_keeps_its_code_after_more_than_twenty_newer_replies(self):
        self.meta.script = [TimeoutError()]
        self.send_picture()
        for i in range(21):
            self.text(f"n{i}", key=f"text-key-{i:04d}")
        data = self.thread()
        self.assertEqual(len(data["replies"]), 20)
        self.assertNotIn("provider_down", [r["error_code"] for r in data["replies"]])
        self.assertEqual([m["error_code"] for m in self.failed()], ["provider_down"])

    def test_only_failed_outgoing_messages_carry_a_code_and_an_unknown_one_is_null(self):
        self.text()
        InquiryMessage.objects.create(site=self.site, conversation=self.conversation, direction="out",
                                      sender_kind="owner", body="old", delivery_state="failed")
        items = {m["text"]: m for m in self.thread()["messages"]}
        self.assertIsNone(items["old"]["error_code"])
        self.assertNotIn("error_code", items["Hi"])
        self.assertNotIn("error_code", items["Hello"])

    def test_more_failed_messages_take_no_more_queries(self):
        def queries():
            with CaptureQueriesContext(db) as seen:
                self.thread()
            return len(seen)

        self.meta.script = [NO_ID] * 4
        self.text(key="text-key-0001")
        one = queries()
        for i in range(2, 5):
            self.text(key=f"text-key-000{i}")
        self.assertEqual(len(self.failed()), 4)
        self.assertEqual(queries(), one)


class MessageIdTests(Replies):
    def assertNames(self, answer):
        """`message_id` is the id of the newest outgoing message of the thread."""
        newest = [m for m in self.thread()["messages"] if m["direction"] == "out"][-1]
        self.assertEqual(answer["message_id"], newest["id"])

    def test_a_text_and_its_repeat_name_the_message(self):
        for key, script in (("text-key-0001", []), ("text-key-0002", [UNKNOWN_ERROR]), ("text-key-0003", [NO_ID])):
            self.meta.script = script
            answer = self.text(key, key=key).json()
            self.assertNames(answer)
            self.assertEqual(self.text(key, key=key).json(), answer)

    def test_a_picture_and_its_repeat_name_the_message(self):
        for key, script in (("pic-key-0001", []), ("pic-key-0002", [TimeoutError()])):
            self.meta.script = script
            answer = self.send_picture(key=key).json()
            self.assertNames(answer)
            self.assertEqual(self.send_picture(key=key).json(), answer)

    def test_a_picture_whose_untagged_echo_came_first_names_the_row_that_stayed(self):
        def echo_first(send):
            self.hook(event(psid="psid-1", mid="m_echoed", text=None, echo=True, attachments=["image"]))
            return 200, {"message_id": "m_echoed"}

        self.meta.script = [echo_first]
        self.assertNames(self.send_picture().json())

    def test_null_while_sending_and_when_nothing_was_stored(self):
        seen = []
        self.meta.script = [lambda send: seen.append(self.text().json()) or None]
        self.text()
        self.assertEqual((seen[0]["state"], seen[0]["message_id"]), ("sending", None))
        self.conversation.last_inbound_at = None
        self.conversation.save(update_fields=["last_inbound_at"])
        for _ in range(2):  # the repeat too
            for answer in (self.text(key="text-key-0002").json(), self.send_picture().json()):
                self.assertEqual((answer["state"], answer["message_id"]), ("blocked_window", None))

    def test_the_same_key_in_another_store_names_only_its_own_message(self):
        ben = self.other_client()
        ben_id = self.create_site(client=ben, subdomain="bens-store")["id"]
        ben_site = Site.objects.get(public_id=ben_id)
        row = self.connect_row(site=ben_site, page=PAGE_B, user="fbuser-2")
        theirs = self.person(2, site=ben_site, row=row)
        mine = self.text().json()
        self.assertEqual(self.text(client=ben, site_id=ben_id).status_code, 404)  # my ref, their route
        answer = self.text(client=ben, site_id=ben_id, ref=theirs.external_id).json()
        self.assertNotEqual(answer["message_id"], mine["message_id"])
        self.assertEqual(InquiryMessage.objects.get(pk=answer["message_id"]).site, ben_site)
        self.assertEqual(self.thread()["messages"][-1]["id"], mine["message_id"])

    def test_the_thread_replies_and_other_channels_are_as_they_were(self):
        answer = self.text().json()
        self.assertNotIn("message_id", self.thread()["replies"][0])
        self.assertEqual(set(answer), {"state", "error_code", "created_at", "message_id"})
        make_stored(self.site)
        for _ in range(2):
            self.assertEqual(set(self.text(ref=WC_REF, key="chat-key-0001").json()),
                             {"state", "error_code", "created_at"})

    def test_the_answer_takes_no_query_for_the_message_id(self):
        self.send_picture()
        account = self.site.account
        with CaptureQueriesContext(db) as seen:
            messenger_inbox.reply_picture(self.site, account, self.conversation, upload(), "pic-key-0001")
        self.assertEqual(len(seen), 1)


class ReplyKeyTests(Replies):
    def keys(self, ref=None):
        return [m["reply_key"] for m in self.thread(ref)["messages"] if m["direction"] == "out"]

    def test_text_and_picture_replies_carry_their_request_key_and_nothing_else_does(self):
        self.text(key="text-key-0001")
        self.send_picture(key="pic-key-0001")
        self.hook(event(psid="psid-1", mid="m_elsewhere", text="typed on Facebook", echo=True))
        messages = self.thread()["messages"]
        got = {(m["direction"], m["text"]): m["reply_key"] for m in messages}
        self.assertEqual(got, {("in", "Hello"): None, ("out", "Hi"): "text-key-0001", ("out", ""): "pic-key-0001",
                               ("out", "typed on Facebook"): None})

    def test_a_picture_still_sending_already_carries_its_key(self):
        seen = []
        self.meta.script = [lambda send: seen.append(self.keys()) or None]
        self.send_picture()
        self.assertEqual(seen, [["pic-key-0001"]])

    def test_failed_and_uncertain_replies_carry_their_key(self):
        for key, script in (("text-key-0001", UNKNOWN_ERROR), ("text-key-0002", NO_ID)):
            self.meta.script = [script]
            self.text(key=key)
        self.meta.script = [TimeoutError()]
        self.send_picture(key="pic-key-0001")
        self.assertEqual(self.keys(), ["text-key-0001", "text-key-0002", "pic-key-0001"])

    def test_a_reply_that_took_over_the_echoed_row_gives_it_its_key(self):
        def echo_first(mid, **kind):
            def answer(send):
                self.hook(event(psid="psid-1", mid=mid, echo=True, **kind))
                return 200, {"message_id": mid}
            return answer

        self.meta.script = [echo_first("m_text", text="Hi")]
        self.text()
        self.meta.script = [echo_first("m_picture", text=None, attachments=["image"])]
        self.send_picture()
        self.assertEqual(self.keys(), ["text-key-0001", "pic-key-0001"])

    def test_an_old_reply_keeps_its_key_after_more_than_twenty_newer_ones(self):
        for i in range(22):
            self.text(f"n{i}", key=f"text-key-{i:04d}")
        self.assertEqual(self.keys(), [f"text-key-{i:04d}" for i in range(22)])

    def test_another_store_never_sees_this_stores_key(self):
        ben = self.other_client()
        ben_id = self.create_site(client=ben, subdomain="bens-store")["id"]
        ben_site = Site.objects.get(public_id=ben_id)
        theirs = self.person(2, site=ben_site, row=self.connect_row(site=ben_site, page=PAGE_B, user="fbuser-2"))
        self.text(key="text-key-mine")
        self.text(client=ben, site_id=ben_id, ref=theirs.external_id, key="text-key-ben1")
        mine = InquiryMessage.objects.get(site=self.site, direction="out")
        # a reply row of another store pointing at my message must not name it
        InquiryReply.objects.filter(site=ben_site).update(message=mine)
        InquiryReply.objects.filter(site=self.site).delete()
        self.assertEqual(self.keys(), [None])
        self.assertEqual(self.client.get(self.url(theirs.external_id, ben_id), secure=True).status_code, 404)

    def test_other_channels_have_no_reply_key_and_it_is_not_logged(self):
        with self.assertLogs("apps", "DEBUG") as logs:
            logging.getLogger("apps").debug("start")
            self.text(key="text-key-secret")
            self.thread()
        self.assertNotIn("text-key-secret", "".join(logs.output))
        make_stored(self.site)
        self.text(ref=WC_REF, key="chat-key-0001")
        self.assertFalse([m for m in self.thread(WC_REF)["messages"] if "reply_key" in m])

    def test_the_number_of_queries_does_not_grow_with_the_messages(self):
        def queries():
            with CaptureQueriesContext(db) as seen:
                self.thread()
            return len(seen)

        self.text(key="text-key-0001")
        one = queries()
        for i in range(2, 8):
            self.text(key=f"text-key-000{i}")
        self.assertEqual(queries(), one)


class RateLimitedWordingTests(Replies):
    def test_a_rate_limited_messenger_reply_never_carries_the_email_text(self):
        self.meta.script = [(429, {"error": {"code": 613}})]
        for answer in (self.text().json(), self.text().json(), self.thread()["replies"][0]):
            self.assertEqual(answer["error_code"], "rate_limited")
            self.assertNotIn("message", answer)

    def test_the_thread_takes_no_query_per_failed_reply(self):
        def queries():
            with CaptureQueriesContext(db) as seen:
                self.thread()
            return len(seen)

        self.meta.script = [UNKNOWN_ERROR] * 4
        self.text(key="text-key-0001")
        one = queries()
        for i in range(2, 5):
            self.text(key=f"text-key-000{i}")
        self.assertEqual(queries(), one)


CUT_SHORT = http.client.IncompleteRead(b"{")  # Meta's answer stopped part-way


class CutShortAnswerTests(Replies):
    def check(self, send):
        self.meta.script = [CUT_SHORT]
        first = send().json()
        self.assertEqual((first["state"], first["error_code"]), ("failed", "provider_down"))
        self.assertEqual(send().json(), first)
        self.assertEqual(len(self.meta.sends), 1)
        self.assertEqual([m["error_code"] for m in self.failed()], ["provider_down"])

    def test_a_text_reply_is_uncertain_and_never_sent_again(self):
        self.check(self.text)

    def test_a_picture_reply_is_uncertain_and_never_sent_again(self):
        self.check(self.send_picture)

    def test_the_call_answers_with_no_meta_error_code(self):
        self.meta.script = [UNKNOWN_ERROR, CUT_SHORT]
        for expected in (("bad_response", 9999), ("provider_down", None)):
            result = messenger.send_text("1", "made-up-token", "psid-1", "Hi")
            self.assertEqual((result.code, messenger.last_error_code()), expected)


    def test_every_inbox_send_answers_provider_down(self):
        sends = (
            lambda: messenger.send_text("1", "made-up-token", "psid-1", "Hi"),
            lambda: messenger.send_image("1", "made-up-token", "psid-1", attachment_id="att1"),
            lambda: messenger.upload_image("1", "made-up-token", ("p.jpg", b"x", "image/jpeg")),
        )
        with mock.patch.object(messenger, "_transport", side_effect=CUT_SHORT):
            for send in sends:
                self.assertEqual(send().code, "provider_down")


class CutShortCommentTests(RulesTestCase):
    """Only the Inbox sends read a cut-short answer as provider_down. A comment's private reply keeps its claim,
    so the one-private-reply rule still holds and a second one never reaches the customer."""

    def press(self, comment, key):
        return self.send("post", f"{self.base}{comment.ref}/private-reply/", {"text": "hi", "idempotency_key": key})

    def assertSentOnce(self, comment, transport):
        second = self.press(comment, "key-bbbbbbbb")
        self.assertEqual(second.json()["error"]["code"], "already_sent")
        self.assertEqual(transport.call_count, 1)

    def test_a_cut_short_private_reply_never_goes_out_twice(self):
        comment = self.stored()
        self.client.raise_request_exception = False
        with mock.patch.object(messenger, "_transport", side_effect=CUT_SHORT) as transport:
            self.assertEqual(self.press(comment, "key-aaaaaaaa").status_code, 500)
            self.assertSentOnce(comment, transport)

    def test_a_cut_short_automatic_private_reply_is_not_followed_by_a_manual_one(self):
        comment, _ = self.go(private_text="Details by message")
        private = self.queued(comment, "private").get()
        with mock.patch.object(messenger, "_transport", side_effect=CUT_SHORT) as transport:
            with self.assertRaises(http.client.IncompleteRead):
                comment_automation.send(private.pk)
            self.assertSentOnce(comment, transport)

    def test_other_calls_let_a_cut_short_answer_through_as_before(self):
        calls = (
            lambda: messenger.private_reply("1", "made-up-token", "111_333", "Hi"),
            lambda: messenger.reply_comment("made-up-token", "111_333", "Hi"),
            lambda: messenger.hide_comment("made-up-token", "111_333"),
            lambda: messenger.exchange_code("made-up-code", "https://example.test/cb"),
            lambda: messenger.profile("psid-1", "made-up-token"),
        )
        with mock.patch.object(messenger, "_transport", side_effect=CUT_SHORT):
            for call in calls:
                with self.assertRaises(http.client.IncompleteRead):
                    call()


class EchoRaceTests(Replies):
    def test_an_echo_saved_between_the_look_up_and_the_insert_is_the_reply_message(self):
        real, missed = InquiryMessage.objects.filter, []

        def echo_first(send):
            self.hook(event(psid="psid-1", mid="m_raced", text="Hi", echo=True))
            missed.append(False)
            return 200, {"message_id": "m_raced"}

        def look_up(*args, **kwargs):
            if missed == [False] and set(kwargs) == {"site", "external_id"}:
                missed[0] = True
                return InquiryMessage.objects.none()
            return real(*args, **kwargs)

        self.meta.script = [echo_first]
        with mock.patch.object(InquiryMessage.objects, "filter", look_up):
            response = self.text()
        self.assertEqual(missed, [True])
        self.assertEqual((response.status_code, response.json()["state"]), (200, "sent"))
        out = [m for m in self.thread()["messages"] if m["direction"] == "out"]
        self.assertEqual([(m["id"], m["reply_key"]) for m in out],
                         [(response.json()["message_id"], "text-key-0001")])
        self.assertEqual(InquiryReply.objects.get().state, "sent")


class PictureReadCountTests(Replies):
    def test_a_picture_read_has_its_own_hourly_count(self):
        self.send_picture()
        image = InquiryMessageImage.objects.get()
        url = f"/v1/sites/{self.site_id}/inquiries/messenger/images/{image.public_id}/"
        account = self.site.account.pk
        self.assertEqual((api_owner.PICTURE_READ_LIMIT, api_owner.READ_LIMIT), (1200, 1200))
        cache.set(f"throttle:inq-read:{account}", api_owner.READ_LIMIT, 3600)  # the Inbox's reads are used up
        response = self.client.get(url, secure=True)
        self.assertEqual((response.status_code, response["Cache-Control"]), (200, "no-store"))
        self.assertEqual(cache.get(f"throttle:inq-read:{account}"), api_owner.READ_LIMIT)
        with mock.patch.object(api_owner, "PICTURE_READ_LIMIT", 1):
            self.assertEqual(self.client.get(url, secure=True).status_code, 429)


class BroadcastCodeTests(PictureBroadcastCase):
    def thread_of(self, conversation):
        url = f"/v1/sites/{self.site_id}/inquiries/conversations/{conversation.external_id}/"
        return self.client.get(url, secure=True).json()

    def failed(self, conversation):
        return [m["error_code"] for m in self.thread_of(conversation)["messages"] if m["delivery_state"] == "failed"]

    def check(self, row, script, code):
        conversation = self.person(1)
        self.meta.script = [script]
        self.drain(row())
        self.assertEqual(self.failed(conversation), [code])
        self.assertEqual(InquiryReply.objects.get().error_code, code)

    def test_an_uncertain_text_is_provider_down(self):
        self.check(self.start, NO_ID, "provider_down")

    def test_an_uncertain_picture_is_provider_down(self):
        self.check(lambda: self.start_picture(text=None), NO_ID, "provider_down")

    def test_a_clearly_refused_text_keeps_its_code(self):
        self.check(self.start, UNKNOWN_ERROR, "bad_response")
        self.assertEqual(InquiryBroadcast.objects.count(), 1)

    def test_a_broadcast_message_has_no_reply_key(self):
        conversation = self.person(1)
        self.drain(self.start())
        self.assertEqual(InquiryReply.objects.get().message.conversation, conversation)  # the row that must not count
        self.assertEqual([m["reply_key"] for m in self.thread_of(conversation)["messages"]], [None, None])

    def test_a_cut_short_answer_is_not_sent_again_and_the_next_person_still_gets_it(self):
        first, second = self.people(2)
        self.meta.script = [http.client.IncompleteRead(b"{")]
        row = self.start()
        self.drain(row)
        self.drain(row)
        self.assertEqual([send["psid"] for send in self.meta.sends], ["psid-1", "psid-2"])
        self.assertEqual(self.outcomes(row), [("failed", "may_have_arrived"), ("sent", "")])
        self.assertEqual(self.failed(first), ["provider_down"])
        self.assertEqual(self.failed(second), [])
