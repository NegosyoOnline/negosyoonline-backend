"""Meta's deletion request still works after a Page was disconnected or the app removed
(task z8uq9n2dvx): the connecting person's app-scoped id stays on the unset row until there is nothing
of theirs left. Recorded fake Meta payloads only."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.common import retention as registry
from apps.inquiries import api_messenger, crypto, messenger_inbox, retention
from apps.inquiries.models import (
    InquiryBroadcast, InquiryComment, InquiryConnection, InquiryConversation, InquiryMessage, InquiryPost, InquiryReply,
)
from apps.inquiries.tests.test_comments import CommentsTestCase
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_B, PAGE_TOKEN, signed_request
from apps.sites.models import Site


class AfterDisconnectCase(CommentsTestCase):
    def setUp(self):
        super().setUp()
        self.row = self.ready()
        self.messenger_base = f"/v1/sites/{self.site_id}/inquiries/messenger/"

    def fill(self, site=None, row=None, page=PAGE_A, n=1):
        """One customer conversation, one comment (with its post) and one finished broadcast on a row."""
        site, row = site or self.site, row or self.row
        before = self.held(site)
        self.inbound(page=page, psid=f"psid-{n}", mid=f"m_{n}", text=f"customer {n}")
        self.feed_in(page=page, comment_id=f"{page}_{300 + n}", post_id=f"{page}_{200 + n}")
        InquiryBroadcast.objects.create(
            site=site, created_by=site.account, connection=row, page_id=page, request_id=f"key-broadcast-{n}",
            text="Sale today", state=InquiryBroadcast.FINISHED,
        )
        self.assertEqual(self.held(site), tuple(count + 1 for count in before))  # one of each really stored

    def held(self, site=None):
        """(messages, conversations naming a customer, comments, posts, broadcasts) a store still holds."""
        site = site or self.site
        return (
            InquiryMessage.objects.filter(site=site).count(),
            InquiryConversation.objects.filter(site=site).exclude(psid="").count(),
            InquiryComment.objects.filter(site=site).count(),
            InquiryPost.objects.filter(site=site).count(),
            InquiryBroadcast.objects.filter(site=site).count(),
        )

    def row_of(self, site=None):
        return InquiryConnection.objects.get(site=site or self.site)

    def disconnect(self):
        self.assertEqual(self.send("delete", self.messenger_base + "connection/").status_code, 204)

    def meta_post(self, path, user="fbuser-1"):
        response = self.client.post(
            f"/v1/webhooks/messenger/{path}/", {"signed_request": signed_request(user)}, secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def erase(self, user="fbuser-1"):
        return self.meta_post("data-deletion", user)

    def connect(self, site, page, user):
        """The owner picks `page` after logging in to Facebook as `user`: the real connect step."""
        cache.set(messenger_inbox.pick_key(site, site.account), {
            "pages": [{"id": page, "name": "Some Page", "token": crypto.encrypt(PAGE_TOKEN)}],
            "user_id": user, "comments_ok": False,
        }, 600)
        api_messenger.connect_out(site, site.account, page, False)
        return InquiryConnection.objects.get(site=site)


class DeletionRequestTests(AfterDisconnectCase):
    def assert_erased(self, site=None):
        self.assertEqual(self.held(site), (0, 0, 0, 0, 0))
        self.assertEqual(self.row_of(site).meta_user_id, "")

    def test_a_deletion_request_after_a_disconnect_erases_without_calling_meta(self):
        self.fill()
        self.disconnect()
        self.meta.calls.clear()
        self.erase()
        self.assert_erased()
        self.assertEqual(self.meta.calls, [])

    def test_a_deletion_request_after_a_deauthorize_erases_without_calling_meta(self):
        self.fill()
        self.meta_post("deauthorize")
        self.meta.calls.clear()
        self.erase()
        self.assert_erased()
        self.assertEqual(self.meta.calls, [])

    def test_a_disconnect_keeps_only_the_user_id_and_frees_the_page(self):
        self.disconnect()
        row = self.row_of()
        self.assertEqual(
            (row.token_encrypted, row.external_page_id, row.label, row.meta_user_id, row.status),
            ("", "", "", "fbuser-1", "unset"))
        shown = self.get(self.messenger_base + "connection/").json()
        self.assertEqual((shown["status"], shown["page_id"], shown["page_name"]), ("unset", None, None))
        self.assertNotIn("fbuser-1", str(shown))
        other = self.other_site()
        self.assertEqual(self.connect(other, PAGE_A, "fbuser-2").external_page_id, PAGE_A)

    def test_deauthorize_after_the_stores_own_disconnect_leaves_it_unset(self):
        self.disconnect()
        self.meta_post("deauthorize")
        row = self.row_of()
        self.assertEqual((row.status, row.meta_user_id), ("unset", "fbuser-1"))

    def test_a_page_moved_to_another_store_by_another_person_is_erased_per_store(self):
        self.fill()
        self.disconnect()
        other = self.other_site()
        theirs = self.connect(other, PAGE_A, "fbuser-2")
        self.fill(site=other, row=theirs, n=2)
        self.erase("fbuser-1")
        self.assert_erased()
        self.assertEqual(self.held(other), (1, 1, 1, 1, 1))
        self.erase("fbuser-2")
        self.assert_erased(other)

    def test_one_person_with_two_stores_has_both_erased(self):
        other = self.other_site()
        theirs = self.connect_row(site=other, page=PAGE_B)  # the same Facebook user
        self.fill()
        self.fill(site=other, row=theirs, page=PAGE_B, n=2)
        self.disconnect()
        self.erase()
        self.assert_erased()
        self.assert_erased(other)

    def test_a_reconnect_by_the_same_person_erases_old_and_new_conversations(self):
        self.fill()
        self.disconnect()
        self.connect(self.site, PAGE_A, "fbuser-1")
        self.fill(n=2)
        self.assertEqual(self.held()[0], 2)
        self.erase()
        self.assert_erased()

    def test_known_limit_another_person_takes_over_the_same_store(self):
        """KNOWN LIMIT, not the wanted behaviour: the row holds one user id, so a takeover on the same store
        replaces the first person's. Their request then matches nothing, and the second person's erases
        everything on the row, the first person's time included. Fix 2 (a table of takeovers) changes this."""
        self.fill()
        self.disconnect()
        self.connect(self.site, PAGE_A, "fbuser-2")
        self.fill(n=2)
        before = self.held()
        self.erase("fbuser-1")
        self.assertEqual(self.held(), before)
        self.erase("fbuser-2")
        self.assert_erased()

    def test_a_reply_audit_conversation_is_blanked_not_deleted_after_a_disconnect(self):
        conversation = self.inbound()
        InquiryReply.objects.create(
            site=self.site, conversation=conversation, author=self.account, idempotency_key="key-77777777",
            body_length=3)
        self.disconnect()
        self.erase()
        conversation.refresh_from_db()
        self.assertEqual((conversation.psid, conversation.display_name, conversation.status), ("", "", "closed"))
        self.assertFalse(InquiryMessage.objects.exists())

    def test_a_repeated_request_and_an_unknown_person_are_answered(self):
        self.fill()
        self.disconnect()
        self.erase()
        self.assert_erased()
        self.erase()
        self.erase("nobody")
        self.meta_post("deauthorize")
        self.meta_post("deauthorize", "nobody")

    def test_a_connect_at_the_same_moment_is_not_cleared(self):
        self.fill()
        real = messenger_inbox.unsubscribe_row

        def takeover(row):  # between erase_user's first read and its transaction
            real(row)
            self.connect(self.site, PAGE_A, "fbuser-2")  # the same Page: connect_out calls no unsubscribe

        with mock.patch.object(messenger_inbox, "unsubscribe_row", takeover):
            messenger_inbox.erase_user("fbuser-1")
        row = self.row_of()
        self.assertEqual((row.status, row.external_page_id, row.meta_user_id), ("active", PAGE_A, "fbuser-2"))
        self.assertNotEqual(row.token_encrypted, "")
        self.assertEqual(self.held()[0], 0)  # the first person's data still went

    @override_settings(RETENTION_ENABLED=False)
    def test_with_retention_off_a_request_still_erases_and_the_rule_changes_nothing(self):
        self.fill()
        self.disconnect()
        self.assertEqual(registry.run_all(only=["inquiry_connection_ids"]).switched_off, ["inquiry_connection_ids"])
        self.assertEqual(retention.old_connection_ids(timezone.now(), False), 0)
        self.assertEqual(self.row_of().meta_user_id, "fbuser-1")
        self.erase()
        self.assert_erased()


@override_settings(RETENTION_ENABLED=True)
class KeptIdRetentionTests(AfterDisconnectCase):
    def run_rule(self, dry_run=False):
        return retention.old_connection_ids(timezone.now(), dry_run)

    def assert_kept_until_gone(self, rows):
        self.assertEqual(self.run_rule(), 0)
        self.assertEqual(self.row_of().meta_user_id, "fbuser-1")
        rows.delete()
        self.assertEqual(self.run_rule(), 1)
        self.assertEqual(self.row_of().meta_user_id, "")

    def test_the_id_stays_while_a_message_remains(self):
        conversation = self.inbound()
        InquiryConversation.objects.filter(pk=conversation.pk).update(psid="", display_name="")
        self.disconnect()
        self.assert_kept_until_gone(InquiryMessage.objects.all())

    def test_the_id_stays_while_a_customer_detail_remains(self):
        self.disconnect()
        for field in retention.PERSONAL:
            with self.subTest(field=field):
                InquiryConnection.objects.filter(pk=self.row.pk).update(meta_user_id="fbuser-1")
                InquiryConversation.objects.create(
                    site=self.site, connection=self.row, provider="messenger", external_id=f"fm_{field}",
                    stores_history=True, **{field: "kept"})
                self.assert_kept_until_gone(InquiryConversation.objects.all())

    def test_a_blanked_conversation_kept_for_its_reply_row_does_not_hold_the_id(self):
        conversation = InquiryConversation.objects.create(
            site=self.site, connection=self.row, provider="messenger", external_id="fm_blank", stores_history=True)
        InquiryReply.objects.create(
            site=self.site, conversation=conversation, author=self.account, idempotency_key="key-77777777",
            body_length=3)
        self.disconnect()
        self.assertEqual(self.run_rule(), 1)

    def test_the_id_stays_while_a_comment_or_its_post_remains(self):
        self.feed_in()
        self.disconnect()
        self.assertEqual(self.run_rule(), 0)
        InquiryComment.objects.all().delete()
        self.assert_kept_until_gone(InquiryPost.objects.all())

    def test_the_id_stays_while_a_broadcast_remains(self):
        InquiryBroadcast.objects.create(
            site=self.site, created_by=self.account, connection=self.row, page_id=PAGE_A,
            request_id="key-broadcast-1", text="Sale today", state=InquiryBroadcast.FINISHED)
        self.disconnect()
        self.assert_kept_until_gone(InquiryBroadcast.objects.all())

    def test_a_row_with_a_token_is_never_touched_and_a_deauthorized_one_is(self):
        self.assertEqual(self.run_rule(), 0)  # active
        InquiryConnection.objects.filter(pk=self.row.pk).update(status=InquiryConnection.INVALID)
        self.assertEqual(self.run_rule(), 0)  # invalid, the token still there
        self.assertEqual(self.row_of().meta_user_id, "fbuser-1")
        self.meta_post("deauthorize")
        self.assertEqual(self.run_rule(), 1)
        self.assertEqual((self.row_of().meta_user_id, self.row_of().status), ("", "invalid"))

    def test_a_dry_run_counts_and_changes_nothing(self):
        self.disconnect()
        self.assertEqual(self.run_rule(dry_run=True), 1)
        self.assertEqual(self.row_of().meta_user_id, "fbuser-1")

    def test_the_update_itself_requires_no_token(self):
        """One conditional UPDATE, so a connect at the same moment is not wiped."""
        self.disconnect()
        with CaptureQueriesContext(connection) as queries:
            self.run_rule()
        updates = [q["sql"] for q in queries.captured_queries if q["sql"].startswith("UPDATE")]
        self.assertEqual(len(updates), 1)
        where = updates[0].split(" WHERE ", 1)[1]
        self.assertIn('"token_encrypted" = \'\'', where)
        self.assertIn("NOT EXISTS", where.upper())

    def test_it_does_nothing_before_the_tables_exist(self):
        self.disconnect()
        with mock.patch.object(retention, "stored_tables_exist", return_value=False):
            self.assertEqual(self.run_rule(), 0)

    def test_one_daily_run_clears_old_content_and_then_the_id(self):
        names = registry.names()
        for earlier in ("inquiry_messages", "inquiry_comments", "inquiry_broadcasts"):
            self.assertLess(names.index(earlier), names.index("inquiry_connection_ids"))
        self.fill()
        self.disconnect()
        old = timezone.now() - timedelta(days=181)
        InquiryConversation.objects.update(last_message_at=old)
        InquiryComment.objects.update(created_at=old)
        InquiryPost.objects.update(created_at=old)
        InquiryBroadcast.objects.update(created_at=old)
        report = registry.run_all(only=[n for n in names if n.startswith("inquiry_")])
        self.assertEqual(report.errors, {})
        self.assertEqual(self.row_of().meta_user_id, "")


class DisposalOfAKeptIdTests(AfterDisconnectCase):
    """Account closing (blank_inquiries_of) and site erasure (blank_inquiries), with nothing else left."""

    def check(self, dispose):
        InquiryConnection.objects.filter(pk=self.row.pk).update(
            token_encrypted="", status="unset", external_page_id="", label="")  # as a disconnect leaves it
        self.assertEqual(dispose(True)[retention.CONNECTIONS], 1)
        self.assertEqual(self.row_of().meta_user_id, "fbuser-1")
        self.assertEqual(dispose(False)[retention.CONNECTIONS], 1)
        self.assertEqual(self.row_of().meta_user_id, "")
        self.assertEqual(dispose(False), {})

    def test_account_closing_blanks_a_kept_id(self):
        self.check(lambda dry: retention.blank_inquiries_of(self.account, dry))

    def test_site_erasure_blanks_a_kept_id(self):
        self.check(lambda dry: retention.blank_inquiries(Site.objects.filter(pk=self.site.pk), dry))
