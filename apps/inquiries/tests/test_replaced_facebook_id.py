"""A deletion request also finds the connections another person later replaced (task z8uq9n2hhf): the
table InquiryPastConnector and attribution by time. Recorded fake Meta payloads only."""
import time
from datetime import timedelta
from unittest import mock

from django.apps import apps
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.common import retention as registry
from apps.inquiries import comment_media, messenger_inbox, profile, retention, switch
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryComment, InquiryCommentAction, InquiryConnection,
    InquiryConversation, InquiryMessage, InquiryMessageImage, InquiryPost, InquiryReply,
)
from apps.inquiries.tests.picture_base import use_memory_store
from apps.inquiries.tests.test_deletion_after_disconnect import AfterDisconnectCase
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_B
from apps.sites.models import Site

A, B, C = "fbuser-1", "fbuser-2", "fbuser-3"
TABLE = "inquiries_inquirypastconnector"


def past_model():
    return apps.get_model("inquiries", "InquiryPastConnector")


class ReplacedCase(AfterDisconnectCase):
    def take_over(self, user, page=PAGE_A, site=None):
        """The real connect step as another person. The pause keeps a webhook's millisecond time, which is cut
        down, on the right side of the change."""
        row = self.connect(site or self.site, page, user)
        time.sleep(0.003)
        return row

    def past(self, site=None):
        return list(past_model().objects.filter(connection__site=site or self.site)
                    .order_by("ended_at", "pk").values_list("meta_user_id", flat=True))

    def texts(self, site=None):
        return sorted(InquiryMessage.objects.filter(site=site or self.site).values_list("body", flat=True))

    def comments(self, site=None):
        return sorted(InquiryComment.objects.filter(site=site or self.site).values_list("external_id", flat=True))

    def state(self, site=None):
        row = self.row_of(site)
        return row.status, row.external_page_id, row.meta_user_id, bool(row.token_encrypted)

    def broadcast(self, key, state=InquiryBroadcast.FINISHED, **fields):
        return InquiryBroadcast.objects.create(
            site=self.site, created_by=self.account, connection=self.row, page_id=PAGE_A, request_id=key,
            text="Sale today", state=state, **fields)


class TakeoverTests(ReplacedCase):
    def two_people(self, page=PAGE_A, disconnect=False):
        self.fill()
        if disconnect:
            self.disconnect()
        self.take_over(B, page)
        self.fill(page=page, n=2)

    def assert_each_request(self, page):
        self.meta.calls.clear()
        before = self.state()
        self.erase(A)
        self.assertEqual(self.texts(), ["customer 2"])
        self.assertEqual(self.comments(), [f"{page}_302"])
        self.assertEqual(self.held(), (1, 1, 1, 1, 1))
        self.assertEqual(self.state(), before)  # B's connection is untouched
        self.assertEqual(self.meta.calls, [])
        self.assertEqual(self.past(), [])
        self.erase(B)
        self.assertEqual(self.held(), (0, 0, 0, 0, 0))
        self.assertEqual(self.state(), ("unset", "", "", False))

    def test_a_then_b_on_the_same_page(self):
        self.two_people()
        self.assert_each_request(PAGE_A)

    def test_a_then_b_on_another_page(self):
        self.two_people(page=PAGE_B)
        self.assert_each_request(PAGE_B)

    def test_a_then_b_after_a_disconnect(self):
        self.two_people(disconnect=True)
        self.assert_each_request(PAGE_A)

    def test_the_second_persons_request_first_leaves_the_first_persons_items(self):
        self.two_people()
        self.erase(B)
        self.assertEqual(self.texts(), ["customer 1"])
        self.assertEqual(self.comments(), [f"{PAGE_A}_301"])
        self.assertEqual(self.held(), (1, 1, 1, 1, 1))
        self.assertEqual(self.state(), ("unset", "", "", False))
        self.assertEqual(self.past(), [A])
        self.erase(A)
        self.assertEqual(self.held(), (0, 0, 0, 0, 0))
        self.assertEqual(self.past(), [])

    def test_a_b_a(self):
        self.two_people()
        self.take_over(A)
        self.fill(n=3)
        self.assertEqual(self.past(), [A, B])
        self.erase(A)
        self.assertEqual(self.texts(), ["customer 2"])
        self.assertEqual(self.held(), (1, 1, 1, 1, 1))
        self.assertEqual(self.past(), [B])
        self.assertEqual(self.state(), ("unset", "", "", False))
        self.erase(B)
        self.assertEqual(self.held(), (0, 0, 0, 0, 0))
        self.assertEqual(self.past(), [])

    def test_a_b_a_the_person_in_the_middle(self):
        self.two_people()
        self.take_over(A)
        self.fill(n=3)
        before = self.state()
        self.erase(B)
        self.assertEqual(self.texts(), ["customer 1", "customer 3"])
        self.assertEqual(self.held(), (2, 2, 2, 2, 2))
        self.assertEqual(self.state(), before)
        self.assertEqual(self.past(), [A])

    def test_a_b_c(self):
        self.two_people()
        self.take_over(C)
        self.fill(n=3)
        self.erase(B)
        self.assertEqual(self.texts(), ["customer 1", "customer 3"])
        self.assertEqual(self.past(), [A])
        self.erase(A)
        self.assertEqual(self.texts(), ["customer 3"])
        self.assertEqual(self.held(), (1, 1, 1, 1, 1))
        self.erase(C)
        self.assertEqual(self.held(), (0, 0, 0, 0, 0))

    def test_two_stores(self):
        other = self.other_site()
        theirs = self.connect_row(site=other, page=PAGE_B, user=B)
        self.fill(site=other, row=theirs, page=PAGE_B, n=9)
        self.two_people()
        self.erase(A)
        self.assertEqual((self.texts(), self.texts(other)), (["customer 2"], ["customer 9"]))
        self.erase(B)
        self.assertEqual((self.held(), self.held(other)), ((0, 0, 0, 0, 0), (0, 0, 0, 0, 0)))

    def test_an_item_at_the_moment_of_the_change_is_the_newer_persons(self):
        self.two_people()
        ended = past_model().objects.get().ended_at
        InquiryMessage.objects.filter(body="customer 1").update(created_at=ended - timedelta(microseconds=1))
        InquiryMessage.objects.filter(body="customer 2").update(created_at=ended)
        InquiryComment.objects.filter(external_id=f"{PAGE_A}_301").update(received_at=ended - timedelta(microseconds=1))
        InquiryComment.objects.filter(external_id=f"{PAGE_A}_302").update(received_at=ended)
        InquiryBroadcast.objects.filter(request_id="key-broadcast-1").update(created_at=ended - timedelta(microseconds=1))
        InquiryBroadcast.objects.filter(request_id="key-broadcast-2").update(created_at=ended)
        self.erase(A)
        self.assertEqual(self.texts(), ["customer 2"])
        self.assertEqual(self.comments(), [f"{PAGE_A}_302"])
        self.assertEqual(list(InquiryBroadcast.objects.values_list("request_id", flat=True)), ["key-broadcast-2"])

    def test_a_conversation_spanning_the_change_keeps_the_customer(self):
        self.inbound(mid="m_old", text="old")
        self.take_over(B)
        self.inbound(mid="m_new", text="new")
        conversation = InquiryConversation.objects.get()
        InquiryConversation.objects.filter(pk=conversation.pk).update(display_name="Maria Santos")
        cache.set(profile.avatar_key(conversation.pk), "https://x.fbsbx.com/p.jpg", 600)
        self.erase(A)
        conversation.refresh_from_db()
        self.assertEqual((self.texts(), conversation.psid, conversation.display_name), (["new"], "psid-customer-1", "Maria Santos"))
        self.assertIsNotNone(cache.get(profile.avatar_key(conversation.pk)))
        self.erase(B)
        self.assertFalse(InquiryConversation.objects.exists())
        self.assertIsNone(cache.get(profile.avatar_key(conversation.pk)))

    def test_a_past_persons_conversation_with_a_reply_row_is_blanked(self):
        conversation = self.inbound()
        InquiryReply.objects.create(
            site=self.site, conversation=conversation, author=self.account, idempotency_key="key-77777777",
            body_length=3)
        cache.set(profile.avatar_key(conversation.pk), "https://x.fbsbx.com/p.jpg", 600)
        self.take_over(B)
        self.erase(A)
        conversation.refresh_from_db()
        self.assertEqual((conversation.psid, conversation.display_name, conversation.status), ("", "", "closed"))
        self.assertIsNone(cache.get(profile.avatar_key(conversation.pk)))

    def test_a_post_goes_only_when_no_comment_is_left_and_only_erased_photos_are_forgotten(self):
        post = f"{PAGE_A}_200"
        self.feed_in(comment_id=f"{PAGE_A}_301", post_id=post)
        self.take_over(B)
        self.feed_in(comment_id=f"{PAGE_A}_302", post_id=post)
        first, second = InquiryComment.objects.order_by("pk")
        for comment in (first, second):
            cache.set(comment_media.avatar_key(comment.pk), "https://x.fbsbx.com/p.jpg", 600)
        InquiryCommentAction.objects.create(site=self.site, comment=first, kind="private", state="sent", text="hi")
        self.erase(A)
        self.assertEqual((self.comments(), InquiryPost.objects.count()), ([f"{PAGE_A}_302"], 1))
        self.assertFalse(InquiryCommentAction.objects.exists())
        self.assertIsNone(cache.get(comment_media.avatar_key(first.pk)))
        self.assertIsNotNone(cache.get(comment_media.avatar_key(second.pk)))
        self.erase(B)
        self.assertEqual((self.comments(), InquiryPost.objects.count()), ([], 0))

    def test_a_post_of_the_first_person_stays_for_the_second_persons_comment(self):
        self.feed_in(comment_id=f"{PAGE_A}_301", post_id=f"{PAGE_A}_200")
        self.take_over(B)
        self.feed_in(comment_id=f"{PAGE_A}_302", post_id=f"{PAGE_A}_200")
        self.erase(B)
        self.assertEqual((self.comments(), InquiryPost.objects.count()), ([f"{PAGE_A}_301"], 1))

    def test_broadcasts_go_by_their_send_time_and_unfinished_ones_are_the_current_persons(self):
        self.broadcast("old")
        self.broadcast("waiting", InquiryBroadcast.WAITING)
        self.broadcast("scheduled", InquiryBroadcast.SCHEDULED, scheduled_at=timezone.now() + timedelta(days=1))
        sent_late = self.broadcast("sent-late")
        InquiryBroadcastRecipient.objects.create(broadcast=sent_late, position=0)
        self.take_over(B)
        InquiryBroadcast.objects.filter(pk=sent_late.pk).update(progress_at=timezone.now())
        self.erase(A)
        self.assertEqual(sorted(InquiryBroadcast.objects.values_list("request_id", flat=True)),
                         ["scheduled", "sent-late", "waiting"])
        self.assertEqual(InquiryBroadcastRecipient.objects.count(), 1)
        self.erase(B)
        self.assertFalse(InquiryBroadcast.objects.exists())
        self.assertFalse(InquiryBroadcastRecipient.objects.exists())

    def test_only_the_erased_messages_picture_files_are_removed(self):
        files = use_memory_store(self)

        def with_picture(key):
            InquiryMessage.objects.filter(external_id=key).update(attachment_types="image")
            message = InquiryMessage.objects.get(external_id=key)
            files.files[f"pictures/{key}"] = b"x"
            InquiryMessageImage.objects.create(
                site=self.site, message=message, storage_key=f"pictures/{key}", content_type="image/png",
                size=1, width=1, height=1)

        self.inbound(mid="m_old", text="old")
        with_picture("m_old")
        self.take_over(B)
        self.inbound(mid="m_new", text="new")
        with_picture("m_new")
        with self.captureOnCommitCallbacks(execute=True):
            self.erase(A)
        self.assertEqual(list(files.files), ["pictures/m_new"])
        self.assertEqual(list(InquiryMessageImage.objects.values_list("storage_key", flat=True)), ["pictures/m_new"])

    def test_deauthorize_and_disconnect_keep_the_past_rows(self):
        self.two_people()
        self.meta_post("deauthorize", A)  # a past person: nothing of B's changes
        self.assertEqual((self.state()[0], self.past()), ("active", [A]))
        self.meta_post("deauthorize", B)
        self.assertEqual((self.state()[0], self.past()), ("invalid", [A]))
        self.disconnect()
        self.assertEqual(self.past(), [A])
        self.erase(A)
        self.assertEqual(self.texts(), ["customer 2"])


class ConnectStepTests(ReplacedCase):
    def test_no_row_for_the_first_connect_or_the_same_person_again(self):
        other = self.other_site()
        self.connect(other, PAGE_B, A)
        self.connect(self.site, PAGE_A, A)
        self.disconnect()
        self.connect(self.site, PAGE_A, A)
        self.assertEqual(past_model().objects.count(), 0)

    def test_one_row_for_a_changed_person(self):
        before = timezone.now()
        self.connect(self.site, PAGE_A, B)
        row = past_model().objects.get()
        self.assertEqual((row.connection_id, row.meta_user_id), (self.row.pk, A))
        self.assertTrue(before <= row.ended_at <= timezone.now())

    def test_an_erased_blank_id_leaves_no_row(self):
        self.erase(A)
        self.connect(self.site, PAGE_A, B)
        self.assertEqual(past_model().objects.count(), 0)

    def test_a_lost_race_for_the_page_leaves_no_row_and_keeps_the_first_person(self):
        other = self.other_site()

        def lose(*args, **kwargs):  # another store takes the Page between our check and our save
            self.connect_row(site=other, page=PAGE_B, user=C)
            return messenger_inbox.messenger.Result("ok")

        with mock.patch.object(messenger_inbox.messenger, "subscribe_page", lose):
            with self.assertRaisesRegex(Exception, "already connected"):
                self.connect(self.site, PAGE_B, B)
        self.assertEqual(self.state(), ("active", PAGE_A, A, True))
        self.assertEqual(past_model().objects.count(), 0)

    def test_no_unsubscribe_when_another_person_connected_since_the_first_read(self):
        real = messenger_inbox.past_connector_table_exists

        def takeover():  # between erase_user's first read and its call to Meta
            self.connect(self.site, PAGE_A, B)
            self.meta.calls.clear()
            return real()

        with mock.patch.object(messenger_inbox, "past_connector_table_exists", takeover):
            messenger_inbox.erase_user(A)
        self.assertEqual([c for c in self.meta.calls if c[0] == "DELETE"], [])
        self.assertEqual(self.state(), ("active", PAGE_A, B, True))

    def test_the_overwrite_and_the_row_are_one_transaction(self):
        with mock.patch.object(past_model().objects, "create", side_effect=RuntimeError("no")):
            with self.assertRaises(RuntimeError):
                self.connect(self.site, PAGE_A, B)
        self.assertEqual(self.row_of().meta_user_id, A)


@override_settings(RETENTION_ENABLED=True)
class PastRowRetentionTests(ReplacedCase):
    def run_rule(self, dry_run=False):
        return retention.old_connection_ids(timezone.now(), dry_run)

    def change(self):
        self.take_over(B)
        return past_model().objects.get()

    def assert_held_until(self, items):
        self.assertEqual(self.run_rule(), 0)
        self.assertEqual(self.past(), [A])
        items.delete()
        self.assertEqual(self.run_rule(dry_run=True), 1)
        self.assertEqual(self.past(), [A])
        self.assertEqual(self.run_rule(), 1)
        self.assertEqual(self.past(), [])
        self.assertEqual(self.row_of().meta_user_id, B)  # the current id stays: the row has a token

    def test_it_stays_while_a_message_of_that_time_remains(self):
        self.inbound(mid="m_old")
        self.change()
        self.inbound(mid="m_new")
        self.assert_held_until(InquiryMessage.objects.filter(external_id="m_old"))

    def test_it_stays_while_a_comment_or_post_of_that_time_remains(self):
        self.feed_in()
        self.change()
        self.assertEqual(self.run_rule(), 0)
        InquiryComment.objects.all().delete()
        self.assert_held_until(InquiryPost.objects.all())

    def test_an_old_post_that_keeps_getting_comments_does_not_hold_the_row(self):
        self.feed_in(comment_id=f"{PAGE_A}_301", post_id=f"{PAGE_A}_200")
        row = self.change()
        years = timezone.now() - timedelta(days=900)
        past_model().objects.filter(pk=row.pk).update(ended_at=years + timedelta(days=1))
        InquiryComment.objects.update(created_at=years, received_at=years)
        InquiryPost.objects.update(created_at=years)
        self.feed_in(comment_id=f"{PAGE_A}_302", post_id=f"{PAGE_A}_200")
        InquiryComment.objects.filter(external_id=f"{PAGE_A}_301").delete()
        self.assertEqual(self.run_rule(), 1)
        self.assertEqual(self.past(), [])

    def test_it_stays_while_a_finished_broadcast_of_that_time_remains(self):
        self.broadcast("old")
        self.broadcast("waiting", InquiryBroadcast.WAITING)  # the current person's: does not hold it
        self.change()
        self.assert_held_until(InquiryBroadcast.objects.filter(request_id="old"))

    def test_it_stays_while_a_customer_detail_of_that_time_remains(self):
        InquiryConversation.objects.create(
            site=self.site, connection=self.row, provider="messenger", external_id="fm_old", stores_history=True,
            psid="psid-9")
        self.change()
        self.assert_held_until(InquiryConversation.objects.all())

    def test_a_row_goes_at_once_when_nothing_of_its_time_was_ever_there(self):
        self.change()
        self.inbound(mid="m_new")
        self.assertEqual(self.run_rule(), 1)
        self.assertEqual(self.past(), [])

    @override_settings(RETENTION_ENABLED=False)
    def test_with_retention_off_the_rows_stay(self):
        self.change()
        self.assertEqual(self.run_rule(), 0)
        self.assertEqual(self.past(), [A])

    def test_one_daily_run_clears_old_content_and_then_the_row(self):
        self.fill()
        self.change()
        old = timezone.now() - timedelta(days=181)
        InquiryConversation.objects.update(last_message_at=old)
        InquiryComment.objects.update(created_at=old)
        InquiryPost.objects.update(created_at=old)
        InquiryBroadcast.objects.update(created_at=old)
        report = registry.run_all(only=[n for n in registry.names() if n.startswith("inquiry_")])
        self.assertEqual(report.errors, {})
        self.assertEqual(self.past(), [])


class DisposalTests(ReplacedCase):
    def check(self, dispose):
        self.take_over(B)
        InquiryConnection.objects.filter(pk=self.row.pk).update(
            token_encrypted="", status="unset", external_page_id="", label="", meta_user_id="")
        self.assertEqual(dispose(True), {"inquiry_connections": 0, "inquiry_conversations": 0,
                                         "inquiry_messages": 0, "inquiry_channel_settings": 0,
                                         "inquiry_email_records": 0, "inquiry_past_connectors": 1})
        self.assertEqual(self.past(), [A])
        self.assertEqual(dispose(False)["inquiry_past_connectors"], 1)
        self.assertEqual(self.past(), [])
        self.assertEqual(dispose(False), {})

    def test_account_closing_when_only_a_past_row_is_left(self):
        self.check(lambda dry: retention.blank_inquiries_of(self.account, dry))

    def test_site_erasure_when_only_a_past_row_is_left(self):
        self.check(lambda dry: retention.blank_inquiries(Site.objects.filter(pk=self.site.pk), dry))

    def test_the_report_keeps_its_shape_without_a_past_row(self):
        counts = retention.blank_inquiries_of(self.account, True)
        self.assertNotIn("inquiry_past_connectors", counts)
        self.assertIn("inquiry_past_connectors", retention.blanked())


@override_settings(RETENTION_ENABLED=True)
class MissingTableTests(ReplacedCase):
    """Before inquiries.0016: nothing asks the table and every path does what it did."""

    def setUp(self):
        super().setUp()
        real = connection.introspection.table_names
        for patch in (
            mock.patch.object(connection.introspection, "table_names",
                              lambda *a, **k: [t for t in real(*a, **k) if t != TABLE]),
            mock.patch.object(switch, "_PAST_SEEN", False, create=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_every_path_behaves_as_before_without_touching_the_table(self):
        self.fill()
        with CaptureQueriesContext(connection) as queries:
            self.connect(self.site, PAGE_A, B)
            self.fill(n=2)
            self.erase(A)
            self.assertEqual(self.held(), (2, 2, 2, 2, 2))
            retention.old_connection_ids(timezone.now(), False)
            retention.blank_inquiries_of(self.account, True)
            self.erase(B)
            self.assertEqual(self.held(), (0, 0, 0, 0, 0))
            retention.blank_inquiries_of(self.account, False)
        self.assertEqual([q["sql"] for q in queries.captured_queries if TABLE in q["sql"]], [])

    def test_a_connect_during_the_erase_still_loses_the_first_persons_items(self):
        self.fill()
        real = messenger_inbox.unsubscribe_row

        def takeover(row):
            real(row)
            self.connect(self.site, PAGE_A, B)

        with mock.patch.object(messenger_inbox, "unsubscribe_row", takeover):
            messenger_inbox.erase_user(A)
        self.assertEqual(self.held(), (0, 0, 0, 0, 0))
        self.assertEqual(self.state(), ("active", PAGE_A, B, True))
