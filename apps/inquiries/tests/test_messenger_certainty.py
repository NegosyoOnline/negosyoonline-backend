"""Messenger sends nobody is sure about are never shown as certain failures, and the answer of a reply names
its message (z8uq9n1kju). Meta is a fake; every name and id is made up."""
from django.db import connection as db
from django.test.utils import CaptureQueriesContext

from apps.accounts.tests.base import ORIGIN
from apps.inquiries import messenger_inbox
from apps.inquiries.models import InquiryBroadcast, InquiryMessage, InquiryReply
from apps.inquiries.tests.base import WC_REF, make_stored
from apps.inquiries.tests.broadcast_picture_base import PictureBroadcastCase
from apps.inquiries.tests.picture_base import PictureCase, upload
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
