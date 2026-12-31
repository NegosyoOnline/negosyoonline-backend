"""Races of a connect, a deletion request and incoming events, with real connections (z8uq9n2hhf).
PostgreSQL only; Meta is a fake."""
import threading
import time
from unittest import mock, skipUnless

from django.apps import apps
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.inquiries import api_messenger, comments, crypto, messenger, messenger_inbox, profile
from apps.inquiries.models import (
    InquiryComment, InquiryConnection, InquiryConversation, InquiryMessage, InquiryPost,
)
from apps.inquiries.tests.base import KEY, switched_on
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, FakeMeta, messenger_on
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

    def connect(self, user):
        with override_settings(INQUIRIES_CREDENTIALS_KEY=KEY):
            cache.set(messenger_inbox.pick_key(self.site, self.account), {
                "pages": [{"id": PAGE_A, "name": "Page", "token": crypto.encrypt(PAGE_TOKEN)}],
                "user_id": user, "comments_ok": False,
            }, 600)
            api_messenger.connect_out(self.site, self.account, PAGE_A, False)

    def message(self, mid):
        return messenger_inbox._store_event(self.row, PAGE_A, {
            "sender": {"id": "psid-1"}, "recipient": {"id": PAGE_A},
            "timestamp": int(time.time() * 1000), "message": {"mid": mid, "text": mid},
        }, timezone.now())

    def comment(self, number):
        return comments._store(self.row, PAGE_A, {
            "item": "comment", "verb": "add", "comment_id": f"{PAGE_A}_{number}", "post_id": f"{PAGE_A}_200",
            "from": {"id": "999", "name": "Maria"}, "message": "hi",
        }, timezone.now())

    def test_two_people_connecting_at_once_leave_one_row_for_each_one_replaced(self):
        results = run_together(lambda: self.connect(B), lambda: self.connect(C))
        self.assertEqual([r for r in results if isinstance(r, Exception)], [])
        current = InquiryConnection.objects.get().meta_user_id
        self.assertIn(current, (B, C))
        self.assertEqual(self.past(), [A, C if current == B else B])

    def during_erase(self, other):
        """Run `other` in a second connection while erase_user(A) holds its locks, before it commits."""
        errors, started = [], threading.Event()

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
            started.set()
            return gone

        with mock.patch.object(messenger_inbox, "_erase_row", paused):
            messenger_inbox.erase_user(A)
        thread.join(timeout=30)
        self.assertTrue(started.is_set())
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
