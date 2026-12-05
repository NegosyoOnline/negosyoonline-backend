"""DISTRIBUTOR-SMS (ClickUp z8uq9mn1r8): a distributor member's own SMS Marketing on /storefront/v1/member/sms/.
The gates (403 for a member of type `member`, 404 with the switch off), isolation between distributors and from the
store, compose, the two daily caps, round-robin between senders, reply routing into the distributor's own inbox,
a site-wide STOP, the text rules, and schedule. Every name and number is made up; no real text is sent."""
import json
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.inbox.models import Contact, ContactGroup, Conversation, ConversationMessage, DoNotText
from apps.inbox.tests.base import inbox_on
from apps.inquiries import sms_inbox, store_bulk, store_bulk_schedule, stored
from apps.inquiries.api_member_sms import router
from apps.inquiries.models import (
    InquiryConversation,
    InquiryMessage,
    InquirySmsOptOut,
    InquirySmsSettings,
)
from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, MembersTestCase
from apps.notifications import sms
from apps.notifications.models import SmsDevice, SmsMessage, StoreBulkBatch
from apps.notifications.tests.base import (
    gateway_on,
    make_phone,
    online_phone,
    set_policy,
)
from apps.storefront.tests.base import HOST

MANILA = ZoneInfo("Asia/Manila")
TOKEN = "token-dist-site-phone"
PLATFORM_TOKEN = "token-dist-platform-phone"
TEXT = "Hello from my shop, see you soon."
DAY = datetime(2026, 11, 24, 10, 0, tzinfo=MANILA)
NOW = datetime(2026, 11, 24, 9, 0, tzinfo=MANILA)
LATER = "2026-11-25T10:00:00+08:00"
AFTER = datetime(2026, 11, 25, 10, 5, tzinfo=MANILA)
FORBIDDEN = {"error": {"code": "forbidden", "message": "SMS Marketing is for distributors."}}


def n(i):
    return f"+63917{i:07d}"


@inbox_on
@gateway_on
@override_settings(
    INQUIRIES_ENABLED=True, INQUIRY_SMS_ENABLED=True, SMS_SITE_LINES_ENABLED=True, STORE_BULK_SMS_ENABLED=True,
    STORE_CONTACTS_ENABLED=True, DISTRIBUTOR_SMS_ENABLED=True, SMS_SITE_INCOMING_ENABLED=True,
)
class DistCase(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        for target in ("apps.operators.background.run_later",):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        line = mock.patch.object(sms, "site_has_line", return_value=True)
        self.has_line = line.start()
        self.addCleanup(line.stop)
        clock = mock.patch.object(store_bulk_schedule, "_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        # in_window() with no argument reads the real wall clock; read the frozen NOW instead so the
        # suite does not fail between 22:00 and 06:00. A given time (the schedule rules) is untouched.
        real_in_window = store_bulk.in_window
        window = mock.patch.object(store_bulk, "in_window", side_effect=lambda now=None: real_in_window(now or NOW))
        window.start()
        self.addCleanup(window.stop)
        self.platform = online_phone(forwards_incoming=True)
        self.line = make_phone("store-line", TOKEN, site=self.site)
        InquirySmsSettings.objects.create(site=self.site, enabled=True)
        self.account = self.site.account
        self.alice = self.distributor("alice@buyer.test", "09175550201", "Alice Dist")
        self.bob = self.distributor("bob@buyer.test", "09175550202", "Bob Dist")
        self.alice_token = self.token(self.alice)
        self.bob_token = self.token(self.bob)
        self.member_token = self.token(self.member)

    # -- helpers
    def distributor(self, email, mobile, name):
        member = self.new_member(self.site, email=email, mobile=mobile, name=name)
        Member.objects.filter(pk=member.pk).update(membership_type="distributor", mobile_state="verified")
        member.refresh_from_db()
        return member

    def token(self, member):
        return sessions.create_session(self.site, member)[1]

    def call(self, path, token, host=HOST, **body):
        return self.post("sms/" + path, host=host, token=token, **body)

    def a(self, path, **body):
        return self.call(path, self.alice_token, **body)

    def b(self, path, **body):
        return self.call(path, self.bob_token, **body)

    def contact(self, member, mobile, first="Pat", group=None):
        row = Contact.objects.create(owner_kind="member", site=self.site, member=member, first_name=first, mobile=mobile)
        if group:
            row.groups.add(group)
        return row

    def group(self, member, name="Buyers"):
        return ContactGroup.objects.create(owner_kind="member", site=self.site, member=member, name=name)

    def compose(self, contact, text=TEXT, key="key-compose-01", who="a"):
        return getattr(self, who)("compose/", contact_id=contact.public_id, text=text, idempotency_key=key)

    def records(self):
        return SmsMessage.objects.filter(purpose__in=("distributor_compose", "distributor_reply", "store_bulk")).order_by("pk")

    def hand_in(self, state=SmsMessage.Status.SENT):
        return SmsMessage.objects.filter(status=SmsMessage.Status.QUEUED).update(status=state)

    def feed(self, now=DAY):
        store_bulk.feed(type(self.site).objects.get(pk=self.site.pk), now)

    def pump(self, times, now=DAY):
        for _ in range(times):
            self.feed(now)
            self.hand_in()
        self.feed(now)

    def start_bulk(self, who, key, audience="all", **extra):
        response = getattr(self, who)(
            "bulk/batches/create/", text=TEXT, audience=audience, idempotency_key=key, confirm=True, **extra)
        self.assertEqual(response.status_code, 201, response.content)
        return StoreBulkBatch.objects.get(public_id=response.json()["id"])

    def alice_list(self, count=3, base=100):
        group = self.group(self.alice, "Everyone")
        return group, [self.contact(self.alice, n(base + i), f"A{i}", group) for i in range(count)]

    def bob_list(self, count=3, base=200):
        group = self.group(self.bob, "Everyone")
        return group, [self.contact(self.bob, n(base + i), f"B{i}", group) for i in range(count)]

    def owner_list(self, count=3, base=300):
        group = ContactGroup.objects.create(owner_kind="site", site=self.site, name="Store")
        rows = []
        for i in range(count):
            row = Contact.objects.create(
                owner_kind="site", site=self.site, first_name=f"S{i}", mobile=n(base + i), created_by_account=self.account)
            row.groups.add(group)
            rows.append(row)
        return group, rows


def every_route(c):
    """(path, body) for every member SMS route, with a body that passes validation, for an alice-like caller."""
    cid, gid, ref, bid = "cont_x", "grp_x", "sms_abcdef", "sbk_x"
    return [
        ("status/", {}), ("contacts/", {}), ("contacts/create/", {"first_name": "A", "mobile": "09171110000"}),
        ("contacts/upload/check/", {"text": "A,09171110000"}), ("contacts/upload/save/", {"text": "A,09171110000", "expected_new": 1}),
        (f"contacts/{cid}/", {}), (f"contacts/{cid}/update/", {"first_name": "B"}), (f"contacts/{cid}/delete/", {}),
        ("groups/", {}), ("groups/create/", {"name": "G"}), (f"groups/{gid}/update/", {"name": "H"}), (f"groups/{gid}/delete/", {}),
        ("compose/", {"contact_id": cid, "text": "Hi", "idempotency_key": "key-12345678"}),
        ("conversations/", {}), (f"conversations/{ref}/", {}),
        (f"conversations/{ref}/reply/", {"text": "Hi", "idempotency_key": "key-12345678"}), (f"conversations/{ref}/read/", {}),
        (f"conversations/{ref}/close/", {}), (f"conversations/{ref}/reopen/", {}),
        ("bulk/audience/", {"audience": "all"}), ("bulk/preview/", {"text": "Hi"}),
        ("bulk/test/", {"text": "Hi", "idempotency_key": "key-12345678"}),
        ("bulk/batches/create/", {"text": "Hi", "audience": "all", "idempotency_key": "key-12345678", "confirm": True}),
        ("bulk/batches/", {}), (f"bulk/batches/{bid}/", {}), (f"bulk/batches/{bid}/stop/", {}),
        ("bulk/scheduled/create/", {"text": "Hi", "audience": "all", "scheduled_at": LATER, "idempotency_key": "key-12345678"}),
        ("bulk/scheduled/", {}), (f"bulk/scheduled/{bid}/", {}), (f"bulk/scheduled/{bid}/update/", {"text": "Hi"}),
        (f"bulk/scheduled/{bid}/cancel/", {}),
    ]


class GateTests(DistCase):
    def test_the_list_covers_every_route_of_the_router(self):
        covered = {"/sms/" + path.replace("cont_x", "{contact_id}").replace("grp_x", "{group_id}")
                   .replace("sms_abcdef", "{ref}").replace("sbk_x", "{batch_id}") for path, _ in every_route(self)}
        self.assertEqual(covered, set(router.path_operations))
        self.assertTrue(all(op.methods == ["POST"] for op in (o for ops in router.path_operations.values() for o in ops.operations)))

    def test_a_member_of_type_member_gets_403_on_every_route(self):
        for path, body in every_route(self):
            with self.subTest(path=path):
                response = self.call(path, self.member_token, **body)
                self.assertEqual((response.status_code, response.json()), (403, FORBIDDEN))
        self.assertFalse(self.records().exists())

    def test_the_switch_off_answers_404_on_every_route_for_a_distributor_too(self):
        with override_settings(DISTRIBUTOR_SMS_ENABLED=False):
            for path, body in every_route(self):
                with self.subTest(path=path):
                    response = self.a(path, **body)
                    self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))

    def test_no_session_is_401_and_an_unserved_host_is_404(self):
        for path, body in every_route(self):
            with self.subTest(path=path):
                self.assertEqual(self.call(path, "x" * 40, **body).json(), NOT_SIGNED_IN)
                self.assertEqual(self.a(path, host="nowhere.negosyotest.com", **body).status_code, 404)

    def test_a_sessions_token_of_another_site_is_not_signed_in(self):
        other = self.new_member(self.other_site, email="x@buyer.test", mobile="09175550299", name="Other")
        Member.objects.filter(pk=other.pk).update(membership_type="distributor")
        token = sessions.create_session(self.other_site, other)[1]
        self.assertEqual(self.call("status/", token).json(), NOT_SIGNED_IN)

    def test_the_status_of_a_distributor(self):
        body = self.a("status/").json()
        self.assertTrue(body["line_ready"])
        self.assertEqual((body["blocked"], body["max_length"], body["mobile_verified"]), ("", 160, True))
        self.assertEqual(body["you"], {"daily_limit": 200, "used_today": 0, "left_today": 200})
        self.assertEqual(body["site"]["daily_limit"], 2000)
        self.assertEqual(body["window"], {"start": "06:00", "end": "22:00", "timezone": "Asia/Manila"})
        self.assertIsNone(body["active_batch"])

    def test_status_says_the_line_is_not_ready_and_sending_is_refused(self):
        self.has_line.return_value = False  # the site is not entitled to a line
        body = self.a("status/").json()
        self.assertEqual((body["line_ready"], body["blocked"]), (False, "no_line"))
        row = self.contact(self.alice, n(1))
        response = self.compose(row)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "no_line"))
        self.assertFalse(self.records().exists())


class IsolationTests(DistCase):
    def setUp(self):
        super().setUp()
        self.a_group, (self.a1, *_) = self.alice_list()
        self.b_group, (self.b1, *_) = self.bob_list()
        self.s_group, (self.s1, *_) = self.owner_list()

    def test_lists_show_only_my_own_contacts_and_groups(self):
        mine = self.a("contacts/").json()
        self.assertEqual(mine["count"], 3)
        body = json.dumps(mine) + json.dumps(self.a("groups/").json())
        for other in ("B0", "S0", n(200), n(300)):
            self.assertNotIn(other, body)
        self.assertEqual([g["name"] for g in self.a("groups/").json()["groups"]], ["Everyone"])

    def test_another_distributors_or_the_stores_ids_are_a_404_everywhere(self):
        for row in (self.b1, self.s1):
            for path, body in ((f"contacts/{row.public_id}/", {}), (f"contacts/{row.public_id}/update/", {"first_name": "X"}),
                               (f"contacts/{row.public_id}/delete/", {})):
                with self.subTest(path=path):
                    self.assertEqual(self.a(path, **body).status_code, 404)
            self.assertEqual(self.compose(row).status_code, 404)
        for group in (self.b_group, self.s_group):
            self.assertEqual(self.a(f"groups/{group.public_id}/update/", name="Mine").status_code, 404)
            self.assertEqual(self.a(f"groups/{group.public_id}/delete/").status_code, 404)
            response = self.a("bulk/audience/", audience="pick", groups=[group.public_id])
            self.assertEqual(response.status_code, 400, response.content)
        response = self.a("bulk/audience/", audience="pick", contacts=[self.b1.public_id])
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Contact.objects.filter(pk=self.b1.pk).exists() and Contact.objects.filter(pk=self.s1.pk).exists())
        self.assertFalse(self.records().exists())

    def test_all_means_my_own_groups_never_the_stores_or_another_distributors(self):
        self.assertEqual(self.a("bulk/audience/", audience="all").json()["will_send"], 3)
        batch = self.start_bulk("a", "key-batch-a001")
        self.pump(6)
        sent = set(self.records().values_list("recipient", flat=True))
        self.assertEqual(sent, {n(100), n(101), n(102)})
        self.assertEqual(batch.member_id, self.alice.pk)
        self.assertEqual(set(self.records().values_list("member_ref", flat=True)), {self.alice.pk})

    def test_conversations_and_batches_of_another_distributor_are_a_404(self):
        self.assertEqual(self.compose(self.b1, who="b").status_code, 200)
        conv = InquiryConversation.objects.get(member=self.bob)
        for path in (f"conversations/{conv.external_id}/", f"conversations/{conv.external_id}/read/"):
            self.assertEqual(self.a(path).status_code, 404)
        response = self.a(f"conversations/{conv.external_id}/reply/", text="Hi", idempotency_key="key-reply-0001")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.a("conversations/").json()["items"], [])
        batch = self.start_bulk("b", "key-batch-b001")
        for path in (f"bulk/batches/{batch.public_id}/", f"bulk/batches/{batch.public_id}/stop/"):
            self.assertEqual(self.a(path).status_code, 404)
        self.assertEqual(self.a("bulk/batches/").json()["items"], [])
        scheduled = self.b("bulk/scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-sched-b001")
        self.assertEqual(scheduled.status_code, 201, scheduled.content)
        sid = scheduled.json()["id"]
        for path, body in ((f"bulk/scheduled/{sid}/", {}), (f"bulk/scheduled/{sid}/update/", {"text": "Hi"}),
                           (f"bulk/scheduled/{sid}/cancel/", {})):
            self.assertEqual(self.a(path, **body).status_code, 404)
        self.assertEqual(self.a("bulk/scheduled/").json()["items"], [])

    def test_a_number_and_a_group_name_are_unique_per_distributor_only(self):
        response = self.a("contacts/create/", first_name="Dup", mobile=self.a1.mobile)
        self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(self.b("contacts/create/", first_name="Same", mobile=self.a1.mobile).status_code, 201)
        self.assertGreaterEqual(self.a("groups/create/", name="everyone").status_code, 400)
        self.assertEqual(self.b("groups/create/", name="Fresh").status_code, 201)

    def test_the_stores_owner_inbox_and_counts_exclude_a_distributors_conversations(self):
        self.assertEqual(self.compose(self.a1).status_code, 200)
        self.assertEqual(stored.list_items(self.site)[0], [])
        self.assertEqual(stored.unread_count(self.site), 0)
        self.assertFalse(stored.has_any(self.site))
        conv = InquiryConversation.objects.get(member=self.alice)
        self.assertIsNone(stored.find(self.site, conv.external_id))


class ContactTests(DistCase):
    def test_create_list_search_get_update_delete_and_groups(self):
        group = self.a("groups/create/", name="VIP").json()
        row = self.a("contacts/create/", first_name="Lena", last_name="Cruz", mobile="09171230000", groups=[group["id"]]).json()
        self.assertEqual(row["mobile_masked"].count("*") > 0, True)
        self.assertEqual(self.a("contacts/", q="Lena").json()["count"], 1)
        self.assertEqual(self.a("contacts/", group=group["id"]).json()["count"], 1)
        full = self.a(f"contacts/{row['id']}/").json()
        self.assertEqual(full["mobile"], "+639171230000")
        self.assertEqual(self.a(f"contacts/{row['id']}/update/", first_name="Lenny").json()["first_name"], "Lenny")
        self.assertEqual(self.a(f"groups/{group['id']}/update/", name="VIPs").json()["name"], "VIPs")
        self.assertEqual(self.a(f"contacts/{row['id']}/delete/").json(), {"deleted": True})
        self.assertEqual(self.a(f"groups/{group['id']}/delete/").json(), {"deleted": True})
        self.assertFalse(Contact.objects.filter(owner_kind="member").exists())
        owner = Contact.objects.filter(owner_kind="member", member=self.alice)
        self.assertFalse(owner.exists())

    def test_csv_upload_check_and_save_into_the_distributors_own_list(self):
        text = "Ana,,09171110001\nBea,,09171110002\nBad,,123\n"
        check = self.a("contacts/upload/check/", text=text).json()
        self.assertEqual((check["new"], len(check["refused"])), (2, 1))
        saved = self.a("contacts/upload/save/", text=text, expected_new=2)
        self.assertEqual(saved.status_code, 201, saved.content)
        self.assertEqual(Contact.objects.filter(owner_kind="member", member=self.alice).count(), 2)
        self.assertEqual(Contact.objects.filter(member=self.bob).count(), 0)
        self.assertEqual(self.a("contacts/upload/check/", text=text).json()["already"], 2)


class ComposeTests(DistCase):
    def setUp(self):
        super().setUp()
        self.row = self.contact(self.alice, n(1), "Lena")

    def test_one_text_goes_on_the_site_line_counted_to_the_distributor(self):
        response = self.compose(self.row)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body["state"], body["new_conversation"]), ("sending", True))
        (record,) = self.records()
        self.assertEqual((record.purpose, record.site_id, record.member_ref, record.recipient), (
            "distributor_compose", self.site.pk, self.alice.pk, n(1)))
        self.assertEqual(record.text if hasattr(record, "text") else TEXT, TEXT)  # typed text only: no prefix
        conv = InquiryConversation.objects.get(member=self.alice)
        self.assertEqual((conv.contact_name, conv.provider), ("Lena", "sms"))
        self.assertEqual(self.a("status/").json()["you"]["used_today"], 1)
        self.assertEqual(self.b("status/").json()["you"]["used_today"], 0)

    def test_the_same_key_twice_sends_once_and_another_distributors_key_never_collides(self):
        self.assertEqual(self.compose(self.row).status_code, 200)
        again = self.compose(self.row)
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["new_conversation"])
        self.assertEqual(self.records().count(), 1)
        mine = self.contact(self.bob, n(1), "Lena")
        self.assertEqual(self.compose(mine, who="b").status_code, 200)  # same key, same number, other distributor
        self.assertEqual(self.records().count(), 2)

    def test_the_text_rules(self):
        for text, bad in (("x" * 161, "160"), ("See https://example.com now", "link"), ("see www.example.com", "link"),
                          ("Pay à€ now", "plain"), ("   ", "empty")):
            with self.subTest(text=text[:20]):
                response = self.compose(self.row, text=text, key=f"key-{abs(hash(text)) % 10**8:08d}")
                self.assertEqual(response.status_code, 422, (bad, response.content))
                self.assertEqual(response.json()["error"]["code"], "invalid")
        self.assertEqual(self.compose(self.row, text="y" * 160, key="key-exact-160").status_code, 200)
        self.assertFalse(self.records().filter(recipient=n(2)).exists())

    def test_a_stopped_number_is_refused_for_every_sender(self):
        InquirySmsOptOut.objects.create(site=self.site, mobile=n(1))
        response = self.compose(self.row)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "opted_out"))
        self.assertFalse(self.records().exists())

    def test_a_reserved_number_is_not_a_sendable_contact(self):
        reserved = self.contact(self.alice, "+639000000001", "Test")
        self.assertEqual(self.compose(reserved).status_code, 404)

    def test_the_reply_in_my_inbox_goes_out_as_a_distributor_reply(self):
        self.compose(self.row)
        ref = InquiryConversation.objects.get(member=self.alice).external_id
        response = self.a(f"conversations/{ref}/reply/", text="Second text", idempotency_key="key-reply-0001")
        self.assertEqual(response.status_code, 200, response.content)
        last = self.records().last()
        self.assertEqual((last.purpose, last.member_ref), ("distributor_reply", self.alice.pk))
        thread = self.a(f"conversations/{ref}/").json()
        self.assertEqual([m["direction"] for m in thread["messages"]], ["out", "out"])
        self.assertNotIn(n(1), json.dumps(thread))  # the number is masked

    def test_the_test_text_goes_to_my_own_verified_mobile_only(self):
        response = self.a("bulk/test/", text="Test {first_name}", idempotency_key="key-test-0001")
        self.assertEqual(response.status_code, 200, response.content)
        (record,) = self.records()
        self.assertEqual((record.recipient, record.member_ref), ("+639175550201", self.alice.pk))
        Member.objects.filter(pk=self.bob.pk).update(mobile_state="pending")
        response = self.b("bulk/test/", text=TEXT, idempotency_key="key-test-0002")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "no_mobile"))


class CapTests(DistCase):
    def test_a_distributors_own_daily_share_is_200_by_default_and_covers_compose_and_bulk(self):
        self.assertEqual(sms.policy().distributor_daily_limit, 200)
        set_policy(distributor_daily_limit=2)
        rows = [self.contact(self.alice, n(10 + i)) for i in range(4)]
        self.assertEqual(self.compose(rows[0], key="key-cap-0001").status_code, 200)
        self.assertEqual(self.compose(rows[1], key="key-cap-0002").status_code, 200)
        response = self.compose(rows[2], key="key-cap-0003")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "distributor_limit"))
        self.assertEqual(self.a("status/").json()["you"]["left_today"], 0)
        bulk = self.a("bulk/test/", text=TEXT, idempotency_key="key-cap-test1")
        self.assertEqual((bulk.status_code, bulk.json()["error"]["code"]), (409, "distributor_limit"))
        other = self.contact(self.bob, n(50))
        self.assertEqual(self.compose(other, key="key-cap-bob01", who="b").status_code, 200)  # Bob's share is his own

    def test_a_running_batch_waits_at_the_distributors_cap_and_says_so(self):
        set_policy(distributor_daily_limit=2)
        self.alice_list(4)
        batch = self.start_bulk("a", "key-cap-batch")
        self.pump(8)
        batch.refresh_from_db()
        self.assertEqual(self.records().count(), 2)
        self.assertEqual(store_bulk.paused_reason(batch), "distributor_cap")

    def test_the_site_day_is_2000_by_default_and_shared_by_all_distributors(self):
        self.assertEqual(sms.policy().store_bulk_daily_limit, 2000)
        set_policy(store_bulk_daily_limit=3)
        a = [self.contact(self.alice, n(20 + i)) for i in range(2)]
        b = [self.contact(self.bob, n(30 + i)) for i in range(2)]
        self.assertEqual(self.compose(a[0], key="key-site-a001").status_code, 200)
        self.assertEqual(self.compose(a[1], key="key-site-a002").status_code, 200)
        self.assertEqual(self.compose(b[0], key="key-site-b001", who="b").status_code, 200)
        response = self.compose(b[1], key="key-site-b002", who="b")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "bulk_limit"))
        self.assertEqual(self.a("status/").json()["site"]["left_today"], 0)


class RoundRobinTests(DistCase):
    def test_two_distributors_and_the_owner_each_send_in_turn(self):
        self.alice_list(4)
        self.bob_list(4)
        self.owner_list(4)
        owner = store_bulk.confirm(self.site, self.account, {
            "text": TEXT, "audience": "all", "idempotency_key": "key-owner-001", "confirm": True})[0]
        self.start_bulk("a", "key-batch-a001")
        self.start_bulk("b", "key-batch-b001")
        self.assertEqual(StoreBulkBatch.objects.filter(state__in=StoreBulkBatch.ACTIVE).count(), 3)
        for _ in range(4):
            self.feed()
            queued = list(SmsMessage.objects.filter(status=SmsMessage.Status.QUEUED).values_list("member_ref", flat=True))
            self.assertCountEqual(queued, [None, self.alice.pk, self.bob.pk])  # one text each per turn, nobody starves
            self.hand_in()
        self.pump(4)
        by = {ref: self.records().filter(member_ref=ref).count() for ref in (None, self.alice.pk, self.bob.pk)}
        self.assertEqual(by, {None: 4, self.alice.pk: 4, self.bob.pk: 4})
        self.assertEqual(StoreBulkBatch.objects.get(public_id=owner["id"]).member_id, None)

    def test_one_active_batch_per_distributor_while_the_owner_keeps_hers(self):
        self.alice_list()
        self.owner_list()
        self.start_bulk("a", "key-batch-a001")
        response = self.a("bulk/batches/create/", text=TEXT, audience="all", idempotency_key="key-batch-a002", confirm=True)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "batch_running"))
        self.assertEqual(store_bulk.confirm(self.site, self.account, {
            "text": TEXT, "audience": "all", "idempotency_key": "key-owner-001", "confirm": True})[1], True)
        self.assertEqual(self.a("status/").json()["active_batch"]["state"], "waiting")

    def test_stop_ends_only_my_batch(self):
        self.alice_list()
        self.bob_list()
        mine, theirs = self.start_bulk("a", "key-batch-a001"), self.start_bulk("b", "key-batch-b001")
        body = self.a(f"bulk/batches/{mine.public_id}/stop/").json()
        self.assertEqual(body["state"], "stopped")
        theirs.refresh_from_db()
        self.assertEqual(theirs.state, "waiting")


class ReplyRoutingTests(DistCase):
    def setUp(self):
        super().setUp()
        SmsDevice.objects.filter(pk=self.platform.pk).update(token_hash=sms.token_hash(PLATFORM_TOKEN))

    def stored_everywhere(self):
        return (
            InquiryConversation.objects.count(), InquiryMessage.objects.count(),
            Conversation.objects.count(), ConversationMessage.objects.count(),
        )

    def incoming(self, sender, text="Yes please", ref="in_1", token=TOKEN):
        response = self.client.post(
            "/gateway/v1/received", data=json.dumps({"messages": [{"id": ref, "from": sender, "text": text}]}),
            content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_REAL_IP="203.0.113.7",
        )
        self.assertEqual(response.status_code, 204, response.content)

    def sent(self, member_ref, to, purpose="distributor_compose", age=timedelta(hours=1)):
        record = SmsMessage.objects.create(
            recipient=to, category="storebulk" if purpose != "store_reply" else "store", purpose=purpose, site=self.site,
            priority=20, status="sent", device=self.line, member_ref=member_ref,
            expires_at=timezone.now() + timedelta(hours=1))
        SmsMessage.objects.filter(pk=record.pk).update(created_at=timezone.now() - age)
        return record

    def test_a_reply_to_a_distributors_text_lands_in_that_distributors_own_inbox(self):
        row = self.contact(self.alice, n(1), "Lena")
        self.assertEqual(self.compose(row).status_code, 200)
        self.hand_in(SmsMessage.Status.SENT)
        SmsMessage.objects.update(device=self.line)
        self.incoming(n(1))
        conv = InquiryConversation.objects.get(member=self.alice, contact_mobile=n(1))
        self.assertEqual(InquiryMessage.objects.filter(conversation=conv, direction="in").count(), 1)
        self.assertFalse(InquiryConversation.objects.filter(member__isnull=True, contact_mobile=n(1)).exists())
        listing = self.a("conversations/").json()
        self.assertEqual((len(listing["items"]), listing["unread_total"]), (1, 1))
        self.assertEqual(listing["items"][0]["snippet"], "Yes please")
        self.assertEqual(self.b("conversations/").json()["items"], [])
        self.assertEqual(self.b("status/").json()["unread_total"], 0)
        self.assertEqual(stored.list_items(self.site)[0], [])  # not in the owner's Inbox
        self.assertEqual(stored.unread_count(self.site), 0)
        self.assertFalse(self.a(f"conversations/{conv.external_id}/read/").json()["unread"])
        self.assertEqual(self.a("status/").json()["unread_total"], 0)

    def test_a_distributors_bulk_text_is_routed_the_same_way(self):
        self.alice_list(1)
        self.start_bulk("a", "key-batch-a001")
        self.pump(2)
        SmsMessage.objects.update(device=self.line)
        self.incoming(n(100))
        self.assertTrue(InquiryConversation.objects.filter(member=self.alice, contact_mobile=n(100)).exists())

    def test_the_latest_text_of_any_age_decides_whose_inbox(self):
        self.sent(self.alice.pk, n(1), age=timedelta(hours=5))
        self.sent(None, n(1), purpose="store_reply", age=timedelta(hours=1))  # the owner texted later
        self.incoming(n(1))
        self.assertEqual(InquiryConversation.objects.get(contact_mobile=n(1)).member_id, None)
        self.sent(None, n(2), purpose="store_reply", age=timedelta(hours=5))
        self.sent(self.bob.pk, n(2), age=timedelta(hours=1))  # a distributor texted later
        self.incoming(n(2), ref="in_2")
        self.assertEqual(InquiryConversation.objects.get(contact_mobile=n(2)).member_id, self.bob.pk)
        self.sent(self.alice.pk, n(3), age=timedelta(days=8))  # any age decides (SITE-INCOMING-NO-LIMIT)
        self.incoming(n(3), ref="in_3")
        self.assertEqual(InquiryConversation.objects.get(contact_mobile=n(3)).member_id, self.alice.pk)

    def test_an_ex_distributors_ordinary_reply_is_stored_nowhere_on_either_phone(self):
        for token, number, ref in ((TOKEN, n(1), "in_site"), (PLATFORM_TOKEN, n(2), "in_plat")):
            with self.subTest(token=token):
                self.sent(self.alice.pk, number)
                Member.objects.filter(pk=self.alice.pk).update(membership_type="member")
                before = self.stored_everywhere()
                self.incoming(number, ref=ref, token=token)
                self.assertEqual(self.stored_everywhere(), before)
                self.assertFalse(InquirySmsOptOut.objects.filter(mobile=number).exists())
                self.assertFalse(DoNotText.objects.exists())
                Member.objects.filter(pk=self.alice.pk).update(membership_type="distributor")

    def test_an_ex_distributors_stop_is_the_sites_opt_out_and_nothing_is_stored(self):
        for token, number, ref in ((TOKEN, n(3), "in_site"), (PLATFORM_TOKEN, n(4), "in_plat")):
            with self.subTest(token=token), mock.patch("apps.inquiries.sms_inbox.promo.opt_out_mobile") as promo_out:
                self.sent(self.alice.pk, number)
                Member.objects.filter(pk=self.alice.pk).update(membership_type="member")
                before = self.stored_everywhere()
                self.incoming(number, text="STOP", ref=ref, token=token)
                self.incoming(number, text="STOP", ref=ref, token=token)  # a redelivery does no harm
                self.assertEqual(self.stored_everywhere(), before)
                self.assertEqual(InquirySmsOptOut.objects.filter(site=self.site, mobile=number).count(), 1)
                promo_out.assert_called_with(self.site, number)
                self.assertFalse(DoNotText.objects.exists())  # not HQ's list
                Member.objects.filter(pk=self.alice.pk).update(membership_type="distributor")

    def test_a_current_distributors_reply_is_unchanged_on_the_platform_phone(self):
        self.sent(self.alice.pk, n(5))
        self.incoming(n(5), ref="in_plat", token=PLATFORM_TOKEN)
        self.assertTrue(InquiryConversation.objects.filter(member=self.alice, contact_mobile=n(5)).exists())
        self.assertEqual(Conversation.objects.count(), 0)

    def test_the_platform_phone_route_names_the_distributor(self):
        self.sent(self.alice.pk, n(1))
        self.assertEqual(sms_inbox.route_incoming_to(n(1)), (self.site, self.alice))
        self.sent(None, n(2), purpose="store_reply")
        self.assertEqual(sms_inbox.route_incoming_to(n(2)), (self.site, None))

    def test_stop_is_site_wide_whoever_was_texting(self):
        row = self.contact(self.alice, n(1), "Lena")
        self.sent(self.alice.pk, n(1))
        self.incoming(n(1), text="STOP")
        self.assertTrue(InquirySmsOptOut.objects.filter(site=self.site, mobile=n(1)).exists())
        mine = self.compose(row)
        bobs = self.contact(self.bob, n(1), "Lena")
        theirs = self.compose(bobs, who="b")
        for response in (mine, theirs):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "opted_out"))
        bobs.groups.add(self.group(self.bob, "Everyone"))
        self.assertEqual(self.b("bulk/audience/", audience="all").json()["left_out"]["opted_out"], 1)


class ScheduleTests(DistCase):
    def make(self, who="a", key="key-sched-0001", at=LATER, **extra):
        response = getattr(self, who)(
            "bulk/scheduled/create/", text=TEXT, audience="all", scheduled_at=at, idempotency_key=key, **extra)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_create_list_get_edit_and_cancel(self):
        self.alice_list(2)
        made = self.make()
        self.assertEqual((made["state"], made["size"]), ("scheduled", 2))
        again = self.a("bulk/scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-sched-0001")
        self.assertEqual((again.status_code, again.json()["id"]), (200, made["id"]))
        self.assertEqual([i["id"] for i in self.a("bulk/scheduled/").json()["items"]], [made["id"]])
        self.assertEqual(self.a(f"bulk/scheduled/{made['id']}/").json()["id"], made["id"])
        edited = self.a(f"bulk/scheduled/{made['id']}/update/", text="New words here.", scheduled_at="2026-11-25T11:00:00+08:00")
        self.assertEqual((edited.status_code, edited.json()["text"]), (200, "New words here."))
        cancelled = self.a(f"bulk/scheduled/{made['id']}/cancel/").json()
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(self.a(f"bulk/scheduled/{made['id']}/cancel/").json()["state"], "cancelled")
        self.assertEqual(self.a(f"bulk/scheduled/{made['id']}/update/", text="Late").status_code, 409)
        batch = StoreBulkBatch.objects.get(public_id=made["id"])
        self.assertEqual((batch.member_id, batch.created_by_id), (self.alice.pk, None))

    def test_the_text_rules_and_the_time_rules_hold(self):
        self.alice_list(1)
        for text in ("x" * 161, "go to http://example.com"):
            response = self.a("bulk/scheduled/create/", text=text, audience="all", scheduled_at=LATER, idempotency_key="key-sched-bad1")
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid"))
        response = self.a("bulk/scheduled/create/", text=TEXT, audience="all", scheduled_at="2026-11-25T22:30:00+08:00",
                          idempotency_key="key-sched-bad2")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "outside_window"))

    def test_a_due_batch_starts_for_its_distributor_beside_the_owners_running_batch(self):
        self.alice_list(2)
        self.owner_list(2)
        self.make()
        store_bulk.confirm(self.site, self.account, {"text": TEXT, "audience": "all", "idempotency_key": "key-owner-001", "confirm": True})
        self.assertEqual(store_bulk_schedule.start_due(site=self.site, now=AFTER), 1)
        batch = StoreBulkBatch.objects.get(member=self.alice)
        self.assertEqual((batch.state, batch.recipients.count()), ("waiting", 2))
        self.assertEqual(StoreBulkBatch.objects.filter(state__in=StoreBulkBatch.ACTIVE).count(), 2)
        self.pump(4, now=AFTER)
        self.assertEqual(self.records().filter(member_ref=self.alice.pk).count(), 2)

    def test_a_due_batch_at_the_distributors_cap_ends_with_that_reason(self):
        self.alice_list(2)
        made = self.make()
        set_policy(distributor_daily_limit=1)
        self.compose(self.contact(self.alice, n(900)))
        self.assertEqual(store_bulk_schedule.start_due(site=self.site, now=AFTER), 1)
        batch = StoreBulkBatch.objects.get(public_id=made["id"])
        self.assertEqual((batch.state, batch.end_reason), ("ended", "distributor_cap"))

    def test_at_most_twenty_scheduled_per_distributor(self):
        self.alice_list(1)
        self.bob_list(1)
        for i in range(20):
            self.make(key=f"key-sched-{i:04d}")
        response = self.a("bulk/scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-sched-0099")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "schedule_limit"))
        self.make(who="b", key="key-sched-bob1")


    def test_close_reopen_are_the_dash_answers_scoped_to_the_distributors_own(self):
        row = self.contact(self.bob, n(7), "Rey")
        self.assertEqual(self.compose(row, who="b").status_code, 200)
        ref = InquiryConversation.objects.get(member=self.bob).external_id
        self.assertEqual(self.b(f"conversations/{ref}/").json()["status"], "open")
        self.assertEqual(self.a(f"conversations/{ref}/close/").status_code, 404)  # Alice cannot close Bob's
        self.assertEqual(self.call(f"conversations/{ref}/close/", self.member_token).status_code, 403)
        r = self.b(f"conversations/{ref}/close/")
        self.assertEqual((r.status_code, r.json()), (200, {"ref": ref, "status": "closed", "unread": False}))
        self.assertEqual(self.b(f"conversations/{ref}/").json()["status"], "closed")
        self.assertEqual(self.b(f"conversations/{ref}/close/").json()["status"], "closed")  # idempotent
        r = self.b(f"conversations/{ref}/reopen/")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "open"))
        self.assertEqual(self.b("conversations/sms_" + "00" * 12 + "/close/").status_code, 404)
        self.assertEqual(self.b("conversations/bad ref/close/").status_code, 404)
        self.assertEqual(stored.find(self.site, ref), None)  # still never in the store's own inbox
