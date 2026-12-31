"""Races of a connect, a deletion request and incoming events, with real connections (z8uq9n2hhf).
PostgreSQL only; Meta is a fake."""
import threading
import time
from datetime import timedelta
from unittest import mock, skipUnless

from django.apps import apps
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.common import retention as registry
from apps.inquiries import (
    api_messenger, comment_media, comments, crypto, messenger, messenger_inbox, pictures, retention,
)
from apps.inquiries.models import (
    InquiryComment, InquiryConnection, InquiryConversation, InquiryMessage, InquiryPost, InquiryReply,
)
from apps.inquiries.tests.base import KEY, switched_on
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, FakeMeta, messenger_on
from apps.sites.models import Site
from apps.sites.tests.base import make_account, make_site
from apps.sites.tests.test_concurrency import run_together

A, B, C = "fbuser-1", "fbuser-2", "fbuser-3"


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@switched_on
@messenger_on
class ReplacedIdRaceTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.account = make_account()
        self.site = make_site(self.account, "race-rid", "Race Replaced Id")
        with override_settings(INQUIRIES_CREDENTIALS_KEY=KEY):
            self.row = InquiryConnection.objects.create(
                site=self.site, provider="messenger", status="active", external_page_id=PAGE_A,
                meta_user_id=A, token_encrypted=crypto.encrypt(PAGE_TOKEN))
        for target in (
            mock.patch.object(messenger, "_transport", FakeMeta()),
            mock.patch("apps.inquiries.profile.schedule"),
            mock.patch("apps.inquiries.comment_media.schedule"),
            mock.patch("apps.inquiries.comment_automation.schedule"),
            mock.patch("apps.inquiries.live.publish"),
        ):
            target.start()
            self.addCleanup(target.stop)

    def past(self):
        model = apps.get_model("inquiries", "InquiryPastConnector")
        return list(model.objects.order_by("ended_at", "pk").values_list("meta_user_id", flat=True))

    def connect(self, user, account=None):
        account = account or self.account
        with override_settings(INQUIRIES_CREDENTIALS_KEY=KEY):
            cache.set(messenger_inbox.pick_key(self.site, account), {
                "pages": [{"id": PAGE_A, "name": "Page", "token": crypto.encrypt(PAGE_TOKEN)}],
                "user_id": user, "comments_ok": False,
            }, 600)
            api_messenger.connect_out(self.site, account, PAGE_A, False)

    def message(self, mid, psid="psid-1"):
        return messenger_inbox._store_event(self.row, PAGE_A, {
            "sender": {"id": psid}, "recipient": {"id": PAGE_A},
            "timestamp": int(time.time() * 1000), "message": {"mid": mid, "text": mid},
        }, timezone.now())

    def comment(self, number, author="999", verb="add", **extra):
        return comments._store(self.row, PAGE_A, {
            "item": "comment", "verb": verb, "comment_id": f"{PAGE_A}_{number}", "post_id": f"{PAGE_A}_200",
            "from": {"id": author, "name": "Maria"}, "message": "hi", **extra,
        }, timezone.now())

    def test_two_people_connecting_at_once_leave_one_row_for_each_one_replaced(self):
        other = make_account(email="second@example.com")  # its own pick list: one key each
        results = run_together(lambda: self.connect(B), lambda: self.connect(C, other))
        self.assertEqual([r for r in results if isinstance(r, Exception)], [])
        current = InquiryConnection.objects.get().meta_user_id
        self.assertIn(current, (B, C))
        self.assertEqual(self.past(), [A, C if current == B else B])

    def during_erase(self, other):
        """Run `other` in a second connection while erase_user(A) holds its locks, before it commits."""
        errors, reached = [], threading.Event()

        def run():
            try:
                other()
            except Exception as error:  # noqa: BLE001
                errors.append(error)
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        real = messenger_inbox._erase_row

        def paused(*args, **kwargs):
            gone = real(*args, **kwargs)
            thread.start()
            thread.join(timeout=1.5)  # it either finished, or waits for our locks
            reached.set()
            return gone

        with mock.patch.object(messenger_inbox, "_erase_row", paused):
            messenger_inbox.erase_user(A)
        thread.join(timeout=30)
        self.assertTrue(reached.is_set())
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_a_takeover_during_the_erase_waits_and_keeps_the_new_persons_connection(self):
        self.message("m_old")
        self.during_erase(lambda: self.connect(B))
        row = InquiryConnection.objects.get()
        self.assertEqual((row.status, row.meta_user_id), ("active", B))
        self.assertFalse(InquiryMessage.objects.exists())

    def test_a_message_arriving_while_a_past_persons_conversation_goes_is_kept(self):
        self.message("m_old")
        self.connect(B)
        time.sleep(0.003)
        self.during_erase(lambda: self.message("m_new"))
        self.assertEqual(list(InquiryMessage.objects.values_list("body", flat=True)), ["m_new"])
        self.assertEqual(InquiryConversation.objects.get().psid, "psid-1")

    def test_a_comment_arriving_while_a_past_persons_post_goes_is_kept(self):
        self.comment(301)
        self.connect(B)
        time.sleep(0.003)
        self.during_erase(lambda: self.comment(302))
        self.assertEqual(list(InquiryComment.objects.values_list("external_id", flat=True)), [f"{PAGE_A}_302"])
        self.assertEqual(InquiryPost.objects.count(), 1)

    # -- deadlocks ------------------------------------------------------------------------------

    def while_paused(self, run_main, other, target, name, match=lambda *a: True):
        """Run `run_main` here; the first time it reaches `target.name` (a `match`ing call), start `other` on
        a second connection, give it a moment, then go on. Returns what `other` raised or returned."""
        out, main, started = [], threading.current_thread(), []
        real = getattr(target, name)

        def run():
            try:
                out.append(other())
            except Exception as error:  # noqa: BLE001
                out.append(error)
            finally:
                connection.close()

        thread = threading.Thread(target=run)

        def paused(*args, **kwargs):
            result = real(*args, **kwargs)
            if threading.current_thread() is main and not started and match(*args):
                started.append(1)
                thread.start()
                thread.join(timeout=1.5)
            return result

        with mock.patch.object(target, name, paused):
            run_main()
        self.assertTrue(started)
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual([r for r in out if isinstance(r, Exception)], [])
        return out[0]

    def during_locks(self, user, other):
        """`other` while erase_user(user) holds its locks and has deleted no comment or message yet."""
        return self.while_paused(lambda: messenger_inbox.erase_user(user), other, comment_media, "forget")

    def dispose(self):
        with transaction.atomic():
            return retention.blank_inquiries(Site.objects.filter(pk=self.site.pk))

    def test_a_picture_reply_result_during_the_erase_does_not_deadlock(self):
        self.message("m_old")
        conversation = InquiryConversation.objects.get()
        message = InquiryMessage.objects.create(
            site=self.site, conversation=conversation, direction="out", sender_kind="owner", body="",
            attachment_types="image", created_at=timezone.now())
        reply = InquiryReply.objects.create(
            site=self.site, conversation=conversation, author=self.account, idempotency_key="key-12345678",
            body_length=0, message=message)
        self.during_locks(A, lambda: pictures.finish_reply(reply.pk, "ok", "mid-1"))
        self.assertFalse(InquiryMessage.objects.exists())
        self.assertEqual(InquiryReply.objects.get().state, "sent")

    @override_settings(RETENTION_ENABLED=True)
    def test_the_comment_retention_rule_during_the_erase_does_not_deadlock(self):
        self.comment(301)
        old = timezone.now() - timedelta(days=181)
        InquiryComment.objects.update(created_at=old)
        InquiryPost.objects.update(created_at=old)
        report = []
        self.during_locks(A, lambda: report.append(registry.run_all(only=["inquiry_comments"])))
        self.assertEqual(report[0].errors, {})
        self.assertEqual((InquiryComment.objects.count(), InquiryPost.objects.count()), (0, 0))

    def test_a_disposal_during_the_erase_does_not_deadlock(self):
        self.message("m_old")
        self.comment(301)
        self.during_locks(A, self.dispose)
        self.assertEqual((InquiryMessage.objects.count(), InquiryComment.objects.count(), InquiryPost.objects.count()),
                         (0, 0, 0))

    def test_a_takeover_during_a_disposal_leaves_no_past_row(self):
        model = apps.get_model("inquiries", "InquiryPastConnector")
        self.while_paused(self.dispose, lambda: self.connect(B), QuerySet, "delete",
                          match=lambda queryset: queryset.model is model)
        self.assertEqual(self.past(), [])

    def test_a_page_reply_arriving_during_a_disposal_does_not_deadlock(self):
        self.comment(301)
        self.while_paused(
            self.dispose, lambda: self.comment(302, author=PAGE_A, parent_id=f"{PAGE_A}_301"), QuerySet, "delete",
            match=lambda queryset: queryset.model is InquiryComment)
        self.assertEqual((InquiryComment.objects.count(), InquiryPost.objects.count()), (0, 0))

    # -- arriving during the current person's erase ---------------------------------------------

    def late(self, other):
        """`other` after the current person's erase (B) has cleared the Page, before it commits."""
        return self.while_paused(
            lambda: messenger_inbox.erase_user(B), other, messenger_inbox, "clear_connection")

    def second_person(self):
        self.connect(B)
        time.sleep(0.003)

    def test_a_message_for_a_surviving_conversation_is_not_stored_on_the_disconnected_row(self):
        self.message("a_old")
        self.second_person()
        self.message("b_1")
        self.late(lambda: self.message("b_late"))
        self.assertEqual(list(InquiryMessage.objects.values_list("body", flat=True)), ["a_old"])

    def test_a_message_for_a_removed_conversation_leaves_no_new_conversation(self):
        self.second_person()
        self.message("b_1")
        self.late(lambda: self.message("b_late"))
        self.assertEqual((InquiryMessage.objects.count(), InquiryConversation.objects.count()), (0, 0))

    def test_a_comment_for_a_surviving_post_is_not_stored_on_the_disconnected_row(self):
        self.comment(301)
        self.second_person()
        self.comment(302)
        self.late(lambda: self.comment(303))
        self.assertEqual(list(InquiryComment.objects.values_list("external_id", flat=True)), [f"{PAGE_A}_301"])

    def test_a_comment_for_a_removed_post_leaves_no_new_post(self):
        self.second_person()
        self.comment(302)
        self.late(lambda: self.comment(303))
        self.assertEqual((InquiryComment.objects.count(), InquiryPost.objects.count()), (0, 0))

    def test_a_first_message_under_the_second_person_waits_in_an_earlier_conversation(self):
        self.message("a_old")
        self.second_person()
        self.late(lambda: self.message("b_first"))
        self.assertEqual(list(InquiryMessage.objects.values_list("body", flat=True)), ["a_old"])

    def test_a_first_comment_under_the_second_person_waits_on_an_earlier_post(self):
        self.comment(301)
        self.second_person()
        self.late(lambda: self.comment(302))
        self.assertEqual(list(InquiryComment.objects.values_list("external_id", flat=True)), [f"{PAGE_A}_301"])

    # -- a removal of a comment never stored ----------------------------------------------------

    def remove(self, number):
        return self.comment(number, verb="remove")

    def test_a_removal_during_the_erase_leaves_no_placeholder_on_a_surviving_post(self):
        self.comment(301)
        self.second_person()
        self.comment(302)
        self.late(lambda: self.remove(303))
        self.assertEqual(list(InquiryComment.objects.values_list("external_id", flat=True)), [f"{PAGE_A}_301"])

    def test_a_removal_written_after_the_erase_leaves_no_placeholder_and_no_post(self):
        self.second_person()
        self.comment(302)
        messenger_inbox.erase_user(B)
        self.assertEqual(self.remove(303), comments.DROPPED)  # self.row was read before the erase
        self.assertEqual((InquiryComment.objects.count(), InquiryPost.objects.count()), (0, 0))

    def test_a_removal_on_a_connected_page_works_as_before(self):
        self.assertEqual(self.remove(303), comments.REMOVED)  # never stored: a blank placeholder
        self.assertEqual(self.remove(303), comments.REMOVED)
        self.assertEqual(self.comment(303), comments.DUPLICATE)  # a late retry is not stored
        self.comment(301)
        self.assertEqual(self.remove(301), comments.REMOVED)
        self.assertEqual(
            list(InquiryComment.objects.order_by("pk").values_list("removed", "text", "author_name")),
            [(True, "", ""), (True, "", "")])
        self.assertEqual(InquiryPost.objects.count(), 1)
