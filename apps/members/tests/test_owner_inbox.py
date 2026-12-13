"""S3 (ClickUp z8uq9mpu7f): the store owner's Inbox routes of the Santé Dashboard,
/storefront/v1/member/owner/inquiries/... and members/. They must give the dash's answers, behind the S0 owner
gate, as the site's Account, for the store's own conversations only."""
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.inbox.tests.base import inbox_on
from apps.inquiries.models import (
    InquiryComment, InquiryConversation, InquiryMessage, InquiryReply, InquirySmsSettings,
)
from apps.inquiries.tests.base import REPLY_TEXT, WC_REF, make_stored
from apps.inquiries.tests.test_comments import COMMENT, CommentsTestCase
from apps.inbox.models import Contact
from apps.inquiries.tests.test_sms_inbox import make_member
from apps.members import retention as member_retention, sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.notifications.tests.base import gateway_on, online_phone
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
BEN_HOST = "ben-store.negosyotest.com"
BASE = "/storefront/v1/member/owner/"
BEN_REF = "wc_" + "0f1e2d3c4b5a" * 2
DIST_REF = "sms_" + "ab" * 12


@inbox_on
@gateway_on
@override_settings(
    BILLING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET,
    INQUIRY_SMS_ENABLED=True,
)
class OwnerInboxCase(CommentsTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        later = mock.patch("apps.operators.background.run_later")
        later.start()
        self.addCleanup(later.stop)
        online_phone(forwards_incoming=True)
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]
        self.dash_base = f"/v1/sites/{self.site_id}/"
        InquirySmsSettings.objects.create(site=self.site, enabled=True)
        self.conv = make_stored(self.site, text="Do you deliver to Cebu?")

    def o(self, tail, token=None, host=HOST, **fields):
        body = {"host": host, "token": self.token if token is None else token, **fields}
        return self.client.post(BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def dash_get(self, tail):
        return self.get(self.dash_base + tail)

    def dash_post(self, tail, data=None):
        return self.post(self.dash_base + tail, data or {})

    def ben(self):
        """Ben's site with its own linked owner and one stored conversation."""
        site = self.other_site()
        owner = new_member(site, name="Ben Owner", email="benowner@buyer.test")
        link(site, owner)
        token = sessions.create_session(site, owner)[1]
        make_stored(site, ref=BEN_REF, name="Ben's visitor")
        return site, token

    def comment(self):
        return self.stored()  # a stored Facebook comment on this site (webhook, fake Meta)

    def distributor_conversation(self):
        distributor = make_member(self.site, mobile="+639170000999", name="Dina Dist")
        Member.objects.filter(pk=distributor.pk).update(membership_type="distributor")
        conv = InquiryConversation.objects.create(
            site=self.site, member=distributor, provider=InquiryConversation.SMS, external_id=DIST_REF,
            stores_history=True, display_name="Dist customer", contact_mobile="+639170000777", unread=True,
            last_message_at=timezone.now(),
        )
        InquiryMessage.objects.create(
            site=self.site, conversation=conv, direction=InquiryMessage.IN, sender_kind=InquiryMessage.CUSTOMER,
            body="for the distributor only",
        )
        return conv


class GateTests(OwnerInboxCase):
    def routes(self):
        c = self.comment()
        k = {"text": "ok", "idempotency_key": "key-12345678"}
        ref, cref = WC_REF, c.ref
        return [
            ("inquiries/conversations/", {}), ("inquiries/unread/", {}), (f"inquiries/conversations/{ref}/", {}),
            (f"inquiries/conversations/{ref}/reply/", k), (f"inquiries/conversations/{ref}/close/", {}),
            (f"inquiries/conversations/{ref}/reopen/", {}), (f"inquiries/conversations/{ref}/read/", {}),
            ("inquiries/bulk-close/", {"refs": [ref]}), ("inquiries/channels/", {}), ("inquiries/channels/update/", {"sms_enabled": True}),
            ("inquiries/sms/status/", {}),
            ("inquiries/sms/compose/", {"member_id": "mem_x", **k}),
            ("inquiries/comments/status/", {}), ("inquiries/comments/", {}), (f"inquiries/comments/{cref}/", {}),
            (f"inquiries/comments/{cref}/read/", {}), (f"inquiries/comments/{cref}/reply/", k),
            (f"inquiries/comments/{cref}/private-reply/", k), (f"inquiries/comments/{cref}/hide/", {}),
            ("members/", {"q": "Bea"}),
        ]

    def assert_closed(self, response, label):
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), label)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        routes = self.routes()
        ben_site, ben_token = self.ben()
        cases = {
            "signed out": {"token": ""}, "garbage token": {"token": "nope"},
            "non-owner member": {"token": self.buyer_token}, "another site's owner": {"token": ben_token},
            "unknown host": {"host": "nowhere.negosyotest.com"},
        }
        for label, kwargs in cases.items():
            for tail, fields in routes:
                with self.subTest(case=label, route=tail):
                    self.assert_closed(self.o(tail, **kwargs, **fields), f"{label} {tail}")
        link(self.site, None)
        for tail, fields in routes:
            with self.subTest(case="unlinked", route=tail):
                self.assert_closed(self.o(tail, **fields), f"unlinked {tail}")
        link(self.site, self.owner)
        member_retention.blank_members([self.site], only_member=self.owner, ignore_switch=True)
        for tail, fields in routes:
            with self.subTest(case="erased", route=tail):
                self.assert_closed(self.o(tail, **fields), f"erased {tail}")
        self.assertFalse(InquiryReply.objects.exists())

    def test_the_server_credential_is_required(self):
        response = self.client.post(BASE + "inquiries/conversations/", {"host": HOST, "token": self.token},
                                    content_type="application/json", secure=True)
        self.assertEqual(response.status_code, 401)

    def test_unknown_body_keys_are_refused_and_required_fields_for_the_owner_only(self):
        for tail, fields in self.routes():
            with self.subTest(route=tail):
                response = self.o(tail, surprise="x", **fields)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"), tail)
        mine = self.o(f"inquiries/conversations/{WC_REF}/reply/")
        self.assertEqual((mine.status_code, mine.json()["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(sorted(mine.json()["error"]["fields"]), ["idempotency_key", "text"])
        self.assert_closed(self.o(f"inquiries/conversations/{WC_REF}/reply/", token="nope"), "stranger")

    def test_a_switch_that_is_off_answers_404_and_billing_only_403(self):
        with override_settings(INQUIRIES_ENABLED=False):
            for tail in ("inquiries/conversations/", "inquiries/unread/", "inquiries/channels/",
                         "inquiries/comments/status/"):
                self.assertEqual(self.o(tail).status_code, 404, tail)
            self.assertEqual(self.o("members/", q="Bea").status_code, 200)
        with override_settings(INQUIRY_COMMENTS_ENABLED=False):
            self.assertEqual(self.o("inquiries/comments/status/").status_code, 404)
            self.assertEqual(self.o("inquiries/conversations/").status_code, 200)
        with override_settings(INQUIRY_SMS_ENABLED=False):
            self.assertEqual(self.o("inquiries/sms/status/").status_code, 404)
        with override_settings(MEMBERS_ENABLED=False):
            self.assertEqual(self.o("members/", q="Bea").status_code, 404)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            for tail in ("inquiries/conversations/", "inquiries/comments/status/", "members/"):
                response = self.o(tail)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"), tail)
            self.assertEqual(self.o("inquiries/conversations/", token="nope").status_code, 404)  # the gate first


class ReadParityTests(OwnerInboxCase):
    def test_list_unread_thread_and_channels_are_the_dash_answers(self):
        make_stored(self.site, ref="wc_" + "11" * 12, name="Second", status="closed", unread=False)
        for fields, query in [
            ({}, ""), ({"status": "closed"}, "?status=closed"), ({"unread": "1"}, "?unread=1"),
            ({"q": "Maria"}, "?q=Maria"), ({"answered": "unanswered"}, "?answered=unanswered"),
            ({"channel": "nosms"}, "?channel=nosms"),
        ]:
            with self.subTest(fields=fields):
                mine = self.o("inquiries/conversations/", **fields)
                theirs = self.dash_get("inquiries/conversations/" + query)
                self.assertEqual((mine.status_code, mine.json()), (200, theirs.json()))
                self.assertEqual(mine["Cache-Control"], "no-store")
        self.assertEqual(self.o("inquiries/unread/").json(), self.dash_get("inquiries/unread/").json())
        self.assertEqual(self.o("inquiries/unread/", channel="sms").json(), {"count": 0})
        self.assertEqual(self.o(f"inquiries/conversations/{WC_REF}/").json(),
                         self.dash_get(f"inquiries/conversations/{WC_REF}/").json())
        self.assertEqual(self.o("inquiries/channels/").json(), self.dash_get("inquiries/channels/").json())
        self.assertEqual(self.o("inquiries/sms/status/").json(), self.dash_get("inquiries/sms/status/").json())

    def test_the_sms_thread_gives_the_owner_the_full_number_and_a_non_owner_gets_404(self):  # CONTACT-PANEL-EDIT
        conv = InquiryConversation.objects.create(
            site=self.site, provider=InquiryConversation.SMS, external_id="sm_" + "cd" * 12, stores_history=True,
            display_name="Walk in", contact_mobile="+639170000888", unread=True, last_message_at=timezone.now())
        InquiryMessage.objects.create(site=self.site, conversation=conv, direction=InquiryMessage.IN,
                                      sender_kind=InquiryMessage.CUSTOMER, body="hello")
        mine = self.o(f"inquiries/conversations/{conv.external_id}/").json()
        self.assertEqual((mine["contact_mobile"], mine["contact_mobile_masked"]), ("+639170000888", "+63917***0888"))
        self.assertIsNone(mine["contact"]["contact_id"])
        self.assertEqual(mine, self.dash_get(f"inquiries/conversations/{conv.external_id}/").json())
        stranger = self.o(f"inquiries/conversations/{conv.external_id}/", token=self.buyer_token)
        self.assertEqual(stranger.status_code, 404)
        self.assertNotIn("0888", stranger.content.decode())

    def test_the_sms_only_list_and_the_channel_switches_are_the_dashs(self):
        only = self.o("inquiries/conversations/", channel="sms")
        self.assertEqual((only.status_code, only.json()), (200, self.dash_get("inquiries/conversations/?channel=sms").json()))
        self.assertEqual(only.json()["items"], [])  # the stored web chat is not a text
        mine = self.o("inquiries/channels/update/", sms_enabled=False)
        self.assertEqual((mine.status_code, mine.json()["sms_enabled"]), (200, False))
        self.assertFalse(InquirySmsSettings.objects.get(site=self.site).enabled)
        self.assertEqual(self.o("inquiries/channels/").json()["sms_enabled"], False)
        self.assertEqual(self.o("inquiries/channels/update/", sms_enabled=True).json()["sms_enabled"], True)
        refused = self.o("inquiries/channels/update/", paused_until="2020-01-01T00:00:00Z")
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (422, "invalid"))
        stranger = self.o("inquiries/channels/update/", token="nope", sms_enabled=False)
        self.assertEqual((stranger.status_code, stranger.json()), (404, NOT_FOUND))

    def test_the_dash_refusals_pass_through(self):
        for fields, code in [({"q": "a"}, "invalid_query"), ({"status": "x"}, "invalid_status"),
                             ({"unread": "x"}, "invalid_unread"), ({"answered": "x"}, "invalid_answered"),
                             ({"channel": "x"}, "invalid_channel")]:
            mine = self.o("inquiries/conversations/", **fields)
            self.assertEqual((mine.status_code, mine.json()["error"]["code"]), (422, code))
        self.assertEqual(self.o("inquiries/conversations/", stored_cursor="bad!").status_code, 422)
        self.assertEqual(self.o("inquiries/conversations/wc_missing/").status_code, 404)
        self.assertEqual(self.o("inquiries/conversations/not-a-ref/").status_code, 404)

    def test_paging_uses_the_dash_cursor(self):
        from apps.inquiries.stored import LIST_LIMIT
        for n in range(LIST_LIMIT + 2):
            make_stored(self.site, ref="wc_" + f"{n:024x}")
        first = self.o("inquiries/conversations/").json()
        self.assertEqual(len(first["items"]), LIST_LIMIT)
        second = self.o("inquiries/conversations/", stored_cursor=first["stored_next_cursor"]).json()
        dash = self.dash_get(f"inquiries/conversations/?stored_cursor={first['stored_next_cursor']}").json()
        self.assertEqual(second, dash)

    def test_the_member_search_is_the_dash_answer(self):
        self.assertEqual(self.o("members/", q="Bea").json(), self.dash_get("members/?q=Bea").json())
        self.assertEqual(self.o("members/", q="Bea").json()["members"][0]["full_name"], "Bea Buyer")
        self.assertEqual(self.o("members/", promo="1").status_code, 400)  # the promo filter is S4, not here


class WriteTests(OwnerInboxCase):
    def test_a_reply_is_recorded_as_the_sites_account_like_a_dash_reply(self):
        mine = self.o(f"inquiries/conversations/{WC_REF}/reply/", text=REPLY_TEXT, idempotency_key="key-owner-1")
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine["Cache-Control"], "no-store")
        row = InquiryReply.objects.get(idempotency_key="key-owner-1")
        self.assertEqual((row.site_id, row.author_id), (self.site.pk, self.site.account_id))  # the audit actor
        message = InquiryMessage.objects.filter(conversation=self.conv, direction="out").get()
        self.assertEqual(message.body, REPLY_TEXT)
        # the same call on the dash answers the same shape and codes
        theirs = self.dash_post(f"inquiries/conversations/{WC_REF}/reply/", {"text": REPLY_TEXT, "idempotency_key": "key-dash-1"})
        self.assertEqual((theirs.status_code, set(theirs.json())), (mine.status_code, set(mine.json())))
        self.assertEqual(InquiryReply.objects.get(idempotency_key="key-dash-1").author_id, row.author_id)
        again = self.o(f"inquiries/conversations/{WC_REF}/reply/", text=REPLY_TEXT, idempotency_key="key-owner-1")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(InquiryReply.objects.filter(idempotency_key="key-owner-1").count(), 1)

    def test_reply_refusals_are_the_dash_ones(self):
        k = {"idempotency_key": "key-owner-2"}
        self.assertEqual(self.o(f"inquiries/conversations/{WC_REF}/reply/", text="  ", **k).status_code, 422)
        self.assertEqual(self.o(f"inquiries/conversations/{WC_REF}/reply/", text="x" * 2001, **k).status_code, 422)
        self.assertEqual(self.o(f"inquiries/conversations/{WC_REF}/reply/", text="x", idempotency_key="no").status_code, 422)
        self.o(f"inquiries/conversations/{WC_REF}/close/")
        closed = self.o(f"inquiries/conversations/{WC_REF}/reply/", text="x", **k)
        self.assertEqual((closed.status_code, closed.json()["error"]["code"]), (409, "closed"))

    def test_close_reopen_and_read_are_the_dash_answers(self):
        self.assertEqual(self.o(f"inquiries/conversations/{WC_REF}/read/").json(),
                         {"ref": WC_REF, "status": "open", "unread": False})
        closed = self.o(f"inquiries/conversations/{WC_REF}/close/")
        self.assertEqual((closed.status_code, closed.json()["status"]), (200, "closed"))
        self.assertEqual(self.dash_get(f"inquiries/conversations/{WC_REF}/").json()["status"], "closed")
        reopened = self.o(f"inquiries/conversations/{WC_REF}/reopen/")
        self.assertEqual((reopened.status_code, reopened.json()["status"]), (200, "open"))
        self.assertEqual(self.o("inquiries/conversations/wc_" + "ee" * 12 + "/close/").status_code, 404)

    def test_bulk_close_closes_many_as_the_dash_does(self):
        second, third = "wc_" + "11" * 12, "wc_" + "22" * 12
        for ref in (second, third):
            make_stored(self.site, ref=ref, name=ref)
        InquiryConversation.objects.filter(external_id=third).update(status="closed")
        ben_site, ben_token = self.ben()
        refs = [WC_REF, WC_REF, second, third, BEN_REF, "bad ref", "wc_" + "ee" * 12]
        with mock.patch("apps.inquiries.stored.live.publish") as publish:
            response = self.o("inquiries/bulk-close/", refs=refs)
        self.assertEqual((response.status_code, response.json()), (200, {"closed": 2, "skipped": 4}))
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(publish.call_count, 2)
        self.assertEqual(InquiryConversation.objects.get(external_id=BEN_REF).status, "open")
        self.assertEqual(self.dash_get(f"inquiries/conversations/{WC_REF}/").json()["status"], "closed")
        for bad in ([], ["wc_" + "%024d" % i for i in range(101)]):
            with self.subTest(refs=len(bad)):
                self.assertEqual(self.o("inquiries/bulk-close/", refs=bad).status_code, 422)
        self.assertEqual(self.o("inquiries/bulk-close/", refs="wc_x").status_code, 400)  # not a list: the schema's 400

    def test_bulk_close_switch_off_and_billing_only(self):
        with override_settings(INQUIRIES_ENABLED=False):
            self.assertEqual(self.o("inquiries/bulk-close/", refs=[WC_REF]).status_code, 404)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=mock.Mock(billing_only=True)):
            response = self.o("inquiries/bulk-close/", refs=[WC_REF])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"))
        self.assertEqual(InquiryConversation.objects.get(external_id=WC_REF).status, "open")

    def test_a_text_compose_and_reply_work_as_the_dash(self):
        member = make_member(self.site)
        body = {"member_id": member.public_id, "text": "Your order is ready.", "idempotency_key": "key-compose-1"}
        mine = self.o("inquiries/sms/compose/", **body)
        self.assertEqual(mine.status_code, 200)
        ref = mine.json()["ref"]
        theirs = self.dash_post("inquiries/sms/compose/", {**body, "idempotency_key": "key-compose-2"})
        self.assertEqual((theirs.status_code, theirs.json()["ref"]), (200, ref))
        self.assertEqual(InquiryReply.objects.filter(conversation__external_id=ref).count(), 2)
        self.assertEqual(set(InquiryReply.objects.filter(conversation__external_id=ref).values_list("author_id", flat=True)),
                         {self.site.account_id})
        self.assertEqual(self.o("inquiries/sms/compose/", member_id="mem_x", contact_id="c", text="x",
                                idempotency_key="key-compose-3").status_code, 422)
        self.assertEqual(self.o("inquiries/sms/compose/", text="x", idempotency_key="key-compose-3").status_code, 422)
        self.assertEqual(self.o("inquiries/sms/compose/", member_id="mem_missing", text="x",
                                idempotency_key="key-compose-4").status_code, 404)
        self.assertEqual(self.o(f"inquiries/conversations/{ref}/").json(), self.dash_get(f"inquiries/conversations/{ref}/").json())

    def test_a_text_compose_to_a_prospect_number_works_through_the_owner_proxy(self):
        from apps.pack.models import PackVisit
        PackVisit.objects.create(site=self.site, visitor_ref="p" * 16, contact_mobile="+639175550777")
        body = {"prospect_mobile": "+639175550777", "text": "Hello.", "idempotency_key": "key-prospect-1"}
        self.assertEqual(self.o("inquiries/sms/compose/", **body).status_code, 200)
        self.assertEqual(self.o("inquiries/sms/compose/", **{**body, "prospect_mobile": "+639175550778",
                                                             "idempotency_key": "key-prospect-2"}).status_code, 404)

    def test_a_text_compose_to_any_valid_number_works_through_the_owner_proxy(self):
        body = {"mobile": "0964 189 6268", "text": "Hello.", "idempotency_key": "key-number-1"}
        self.assertEqual(self.o("inquiries/sms/compose/", **body).status_code, 200)
        self.assertEqual(self.o("inquiries/sms/compose/", **{**body, "mobile": "12345", "idempotency_key": "key-number-2"}).status_code, 422)

    @override_settings(STORE_CONTACTS_ENABLED=True)
    def test_compose_refuses_another_sites_member_and_contacts_that_are_not_the_stores(self):
        ben_site, _ = self.ben()
        ben_member = make_member(ben_site, mobile="+639170000777", name="Ben's member")
        ben_contact = Contact.objects.create(owner_kind="site", site=ben_site, first_name="Bo", mobile="+639170000778",
                                             created_by_account=ben_site.account)
        own_member_contact = Contact.objects.create(owner_kind="member", site=self.site, member=self.owner,
                                                    first_name="Mel", mobile="+639170000779")
        mine = Contact.objects.create(owner_kind="site", site=self.site, first_name="Ana", mobile="+639170000780",
                                      created_by_account=self.site.account)
        for n, fields in enumerate([{"member_id": ben_member.public_id}, {"contact_id": ben_contact.public_id},
                                    {"contact_id": own_member_contact.public_id}]):
            with self.subTest(fields=fields):
                refused = self.o("inquiries/sms/compose/", text="Hello", idempotency_key=f"key-refuse-{n}", **fields)
                self.assertEqual(refused.status_code, 404, refused.content)
        self.assertFalse(InquiryConversation.objects.filter(site=ben_site).exclude(external_id=BEN_REF).exists())
        self.assertFalse(InquiryReply.objects.filter(idempotency_key__startswith="key-refuse-").exists())
        ok = self.o("inquiries/sms/compose/", contact_id=mine.public_id, text="Hello", idempotency_key="key-refuse-ok")
        self.assertEqual(ok.status_code, 200, ok.content)  # the control: the store's own contact is sendable


class CommentTests(OwnerInboxCase):
    def test_the_comment_reads_are_the_dash_answers(self):
        c = self.comment()
        self.assertEqual(self.o("inquiries/comments/status/").json(), self.dash_get("inquiries/comments/status/").json())
        for fields, query in [({}, ""), ({"scope": "post"}, "?scope=post"), ({"unread": "1"}, "?unread=1"),
                              ({"answered": "unanswered"}, "?answered=unanswered")]:
            with self.subTest(fields=fields):
                self.assertEqual(self.o("inquiries/comments/", **fields).json(), self.dash_get("inquiries/comments/" + query).json())
        self.assertEqual(self.o(f"inquiries/comments/{c.ref}/").json(),
                         self.dash_get(f"inquiries/comments/{c.ref}/").json())
        self.assertEqual(self.o("inquiries/comments/", scope="x").json()["error"]["code"], "invalid_scope")
        self.assertEqual(self.o("inquiries/comments/zzz_missing/").status_code, 404)

    def test_comment_read_reply_and_hide_follow_the_dash(self):
        c = self.comment()
        read = self.o(f"inquiries/comments/{c.ref}/read/")
        self.assertEqual(read.status_code, 200)
        reply = self.o(f"inquiries/comments/{c.ref}/reply/", text="Thank you!", idempotency_key="key-comment-1")
        dash = self.dash_post(f"inquiries/comments/{c.ref}/reply/", {"text": "Thank you!", "idempotency_key": "key-comment-2"})
        self.assertEqual(reply.status_code, dash.status_code)
        self.assertEqual(self.o(f"inquiries/comments/{c.ref}/reply/", text=" ", idempotency_key="key-comment-3").status_code, 422)
        self.assertEqual(self.o(f"inquiries/comments/{c.ref}/hide/").status_code, 200)
        again = self.dash_post(f"inquiries/comments/{c.ref}/hide/")  # the dash sees the owner's hide
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "already_hidden"))
        twice = self.o(f"inquiries/comments/{c.ref}/hide/")
        self.assertEqual((twice.status_code, twice.json()["error"]["code"]), (409, "already_hidden"))

    def test_another_sites_comment_is_never_reached(self):
        ben_site, ben_token = self.ben()
        c = self.comment()
        InquiryComment.objects.filter(pk=c.pk).update(site=ben_site)  # now Ben's comment, not this store's
        for tail, fields in [("", {}), ("read/", {}), ("hide/", {}), ("reply/", {"text": "Hi", "idempotency_key": "key-xsite-1"}),
                             ("private-reply/", {"text": "Hi", "idempotency_key": "key-xsite-2"})]:
            with self.subTest(tail=tail):
                self.assertEqual(self.o(f"inquiries/comments/{c.ref}/{tail}", **fields).status_code, 404)
        self.assertEqual(self.o("inquiries/comments/").json()["items"], [])
        self.assertEqual(self.o(f"inquiries/comments/{c.ref}/", host=BEN_HOST, token=ben_token).status_code, 200)


class IsolationTests(OwnerInboxCase):
    def test_a_distributors_conversation_is_never_reached(self):
        dist = self.distributor_conversation()
        items = self.o("inquiries/conversations/").json()["items"]
        self.assertEqual([i["ref"] for i in items], [WC_REF])
        self.assertEqual(self.o("inquiries/unread/").json(), {"count": 1})  # not 2: the distributor's is theirs
        for tail, fields in [("", {}), ("reply/", {"text": "hi", "idempotency_key": "key-dist-001"}), ("read/", {}),
                             ("close/", {}), ("reopen/", {})]:
            with self.subTest(tail=tail):
                self.assertEqual(self.o(f"inquiries/conversations/{dist.external_id}/{tail}", **fields).status_code, 404)
        dist.refresh_from_db()
        self.assertEqual((dist.unread, dist.status), (True, "open"))
        self.assertFalse(InquiryReply.objects.filter(conversation=dist).exists())

    def test_bulk_close_skips_a_distributors_conversation(self):
        dist = self.distributor_conversation()
        response = self.o("inquiries/bulk-close/", refs=[dist.external_id, WC_REF])
        self.assertEqual(response.json(), {"closed": 1, "skipped": 1})
        dist.refresh_from_db()
        self.assertEqual((dist.status, dist.unread), ("open", True))

    def test_two_sites_never_see_each_other(self):
        ben_site, ben_token = self.ben()
        mine = [i["ref"] for i in self.o("inquiries/conversations/").json()["items"]]
        theirs = [i["ref"] for i in self.o("inquiries/conversations/", host=BEN_HOST, token=ben_token).json()["items"]]
        self.assertEqual((mine, theirs), ([WC_REF], [BEN_REF]))
        self.assertEqual(self.o(f"inquiries/conversations/{BEN_REF}/").status_code, 404)
        self.assertEqual(self.o(f"inquiries/conversations/{BEN_REF}/close/").status_code, 404)
        self.assertEqual(self.o(f"inquiries/conversations/{BEN_REF}/reply/", text="x", idempotency_key="key-ben-001").status_code, 404)
        self.assertEqual(self.o(f"inquiries/conversations/{WC_REF}/", host=BEN_HOST, token=ben_token).status_code, 404)
        self.assertEqual(InquiryConversation.objects.get(external_id=BEN_REF).status, "open")
        self.assertEqual(InquiryComment.objects.filter(site=ben_site).count(), 0)


class ContactFilterTests(OwnerInboxCase):
    """FIX-2 F6 item 7: the Prospects drawer's exact contact_mobile / contact_email filters."""

    def setUp(self):
        super().setUp()
        self.sms_ref = "sms_" + "cd" * 12
        InquiryConversation.objects.create(
            site=self.site, provider=InquiryConversation.SMS, external_id=self.sms_ref, stores_history=True,
            display_name="Rizal", contact_mobile="+639171112222", contact_email="rizal@buyer.test",
            last_message_at=timezone.now(),
        )
        make_stored(self.site, ref=BEN_REF, name="Mail only", email="rizal@buyer.test")

    def refs(self, **fields):
        r = self.o("inquiries/conversations/", **fields)
        self.assertEqual(r.status_code, 200, r.content)
        return {i["ref"] for i in r.json()["items"]}

    def test_mobile_forms_are_normalised_and_exact(self):
        for form in ("+639171112222", "09171112222", "9171112222", "0917 111 2222"):
            self.assertEqual(self.refs(contact_mobile=form), {self.sms_ref}, form)
        self.assertEqual(self.refs(contact_mobile="09179999999"), set())

    def test_email_is_exact_and_case_insensitive_and_combines_with_channel(self):
        self.assertEqual(self.refs(contact_email="Rizal@Buyer.test"), {self.sms_ref, BEN_REF})
        self.assertEqual(self.refs(contact_email="rizal@buyer.test", channel="sms"), {self.sms_ref})
        self.assertEqual(self.refs(contact_email="rizal@buyer.test", contact_mobile="09171112222"), {self.sms_ref})
        self.assertEqual(self.refs(contact_email="riza@buyer.test"), set())

    def test_bad_values_are_422_and_no_filter_is_the_old_answer(self):
        for fields in ({"contact_mobile": "12345"}, {"contact_email": "not-an-email"}):
            r = self.o("inquiries/conversations/", **fields)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid"))
        self.assertIn(self.sms_ref, self.refs())
        self.assertIn(self.conv.external_id, self.refs(contact_mobile=""))

    def test_a_non_owner_still_gets_404(self):
        self.assertEqual(self.o("inquiries/conversations/", token=self.buyer_token, contact_mobile="09171112222").status_code, 404)
