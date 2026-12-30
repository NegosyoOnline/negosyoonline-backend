"""Broadcast row locks (ClickUp z8uq9n1e3m): the same broadcast reached from two connections at once. These need
real row locks, so they run on PostgreSQL only. Meta is faked at `messenger._transport`."""
import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.common.errors import ApiError
from apps.inquiries import broadcast, crypto, limiter, messenger, messenger_inbox
from apps.inquiries.models import (
    InquiryBroadcast, InquiryConnection, InquiryConversation, InquiryMessage,
)
from apps.inquiries.tests.base import KEY, switched_on
from apps.inquiries.tests.test_broadcast import BROADCAST_ON, TEXT, ScriptedMeta
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, event, messenger_on
from apps.sites.tests.base import make_account, make_site
from apps.sites.tests.test_concurrency import run_together


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@switched_on
@messenger_on
@BROADCAST_ON
class BroadcastRaceTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.account = make_account()
        self.site = make_site(self.account, "race-one", "Race One")
        with override_settings(INQUIRIES_CREDENTIALS_KEY=KEY):
            self.row = InquiryConnection.objects.create(
                site=self.site, provider="messenger", status="active", external_page_id=PAGE_A,
                token_encrypted=crypto.encrypt(PAGE_TOKEN))
        now = timezone.now()
        self.people = [InquiryConversation.objects.create(
            site=self.site, connection=self.row, provider="messenger", psid=f"psid-{n}", page_id=PAGE_A,
            external_id=f"fm_{n:024d}", stores_history=True, last_inbound_at=now - timedelta(hours=10 - n),
            last_message_at=now) for n in range(1, 6)]
        self.meta = ScriptedMeta()
        for target in (
            mock.patch.object(messenger, "_transport", self.meta),
            mock.patch.object(limiter, "acquire_bulk", lambda pk: True),
            mock.patch("apps.inquiries.tasks.broadcast_drain.delay"),
            mock.patch("apps.inquiries.profile.schedule"),
        ):
            target.start()
            self.addCleanup(target.stop)

    def confirm(self, key):
        listed = broadcast.audience(self.site)

        def call():
            try:
                return broadcast.create(
                    self.site, self.account, list_id=listed["list_id"], request_id=key, text=TEXT, all_except=[])
            except ApiError as error:
                return error
        return call

    def test_two_confirms_with_one_key_make_one_broadcast(self):
        results = run_together(self.confirm("key-00000001"), self.confirm("key-00000001"))
        self.assertEqual(sorted(created for _, created in results), [False, True], results)
        self.assertEqual(results[0][0]["id"], results[1][0]["id"])
        self.assertEqual(InquiryBroadcast.objects.count(), 1)

    def test_two_confirms_with_different_keys_make_one_active_broadcast(self):
        results = run_together(self.confirm("key-00000001"), self.confirm("key-00000002"))
        refused = [r for r in results if isinstance(r, ApiError)]
        self.assertEqual([(r.status, r.code) for r in refused], [(409, "broadcast_running")], results)
        self.assertEqual(InquiryBroadcast.objects.count(), 1)

    def test_two_runs_without_the_cache_lock_send_each_person_once(self):
        row_id = self.confirm("key-00000001")()[0]["id"]
        pk = InquiryBroadcast.objects.get(public_id=row_id).pk
        with mock.patch.object(broadcast.cache, "add", return_value=True):
            run_together(lambda: broadcast.drain(pk), lambda: broadcast.drain(pk))
        self.assertEqual(sorted(s["psid"] for s in self.meta.sends), [f"psid-{n}" for n in range(1, 6)])
        row = InquiryBroadcast.objects.get(pk=pk)
        self.assertEqual((row.state, row.sent, row.failed), ("finished", 5, 0))

    def test_stop_waits_for_the_claim_and_nothing_more_goes(self):
        row_id = self.confirm("key-00000001")()[0]["id"]
        pk = InquiryBroadcast.objects.get(public_id=row_id).pk

        def answer(send):
            thread = threading.Thread(target=self.in_own_connection,
                                      args=(lambda: broadcast.stop(self.site, self.account, row_id),))
            thread.start()
            thread.join(10)
            self.assertFalse(thread.is_alive())  # no lock is held while Meta is being called

        self.meta.script = [answer]
        broadcast.drain(pk)
        row = InquiryBroadcast.objects.get(pk=pk)
        self.assertEqual((row.state, row.sent, len(self.meta.sends)), ("stopped", 1, 1))

    def in_own_connection(self, call):
        try:
            call()
        finally:
            connection.close()

    def test_an_echo_arriving_while_the_result_is_being_saved_leaves_one_message(self):
        row_id = self.confirm("key-00000001")()[0]["id"]
        pk = InquiryBroadcast.objects.get(public_id=row_id).pk
        started, threads = threading.Event(), []
        real = broadcast._message

        def echo():
            payload = event(psid="psid-1", mid="m_out_1", text=TEXT, echo=True)
            payload["entry"][0]["messaging"][0]["message"]["metadata"] = f"bc:{row_id}:0"
            started.set()
            messenger_inbox.receive(payload)

        def message(*args):
            if not threads:  # inside _record, holding the broadcast's lock
                threads.append(threading.Thread(target=self.in_own_connection, args=(echo,)))
                threads[0].start()
                started.wait(5)
                threads[0].join(1)
                self.assertTrue(threads[0].is_alive())  # the echo waits for the lock
            return real(*args)

        with mock.patch.object(broadcast, "_message", message):
            broadcast.drain(pk)
        threads[0].join(10)
        self.assertEqual(InquiryMessage.objects.filter(conversation=self.people[0]).count(), 1)
        self.assertEqual(InquiryBroadcast.objects.get(pk=pk).recipients.get(position=0).message.external_id, "m_out_1")
