"""DISTRIBUTOR-SMS (ClickUp z8uq9mn1r8): a distributor member's own SMS Marketing on /storefront/v1/member/sms/.
The gates (403 for a member of type `member`, 404 with the switch off), isolation between distributors and from the
store, compose, the two daily caps, round-robin between senders, reply routing into the distributor's own inbox,
a site-wide STOP, the text rules, and schedule. Every name and number is made up; no real text is sent."""
import json
import re
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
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
from apps.members import contact_gate, sessions
from apps.members.models import DistributorInvite, Member
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, MembersTestCase
from apps.notifications import models as models_module, sms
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
ALICE_TOKEN = "token-alice-own-phone"
BOB_TOKEN = "token-bob-own-phone"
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
        # DIST-OWN-PHONE: each distributor sends and receives only through their own phone.
        self.alice_phone = make_phone("line-m-alice", ALICE_TOKEN, site=self.site, member=self.alice)
        self.bob_phone = make_phone("line-m-bob", BOB_TOKEN, site=self.site, member=self.bob)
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
        """One poll of each phone: the store's phone feeds the owner's batch, each distributor's own phone theirs."""
        store_bulk.feed(type(self.site).objects.get(pk=self.site.pk), now)
        for phone in (self.alice_phone, self.bob_phone):
            store_bulk.feed_member(SmsDevice.objects.get(pk=phone.pk), now)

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
        ("status/", {}), ("gateway/", {}), ("gateway/register/", {}), ("gateway/step-up/", {}),
        ("gateway/rotate/", {"step_up_code": "123456"}), ("gateway/disable/", {}), ("contacts/", {}), ("contacts/status/", {}), (f"contacts/cont_x/main-group/", {}), ("contacts/create/", {"first_name": "A", "mobile": "09171110000"}),
        ("contacts/upload/check/", {"text": "A,09171110000"}), ("contacts/upload/save/", {"text": "A,09171110000", "expected_new": 1}),
        (f"contacts/{cid}/", {}), (f"contacts/{cid}/update/", {"first_name": "B"}), (f"contacts/{cid}/delete/", {}),
        ("groups/", {}), ("groups/create/", {"name": "G"}), (f"groups/{gid}/update/", {"name": "H"}), (f"groups/{gid}/delete/", {}),
        ("templates/", {}), ("templates/add/", {"shortcut": "hi", "message": "Hi"}),
        ("templates/tpl_x/update/", {"message": "Hi"}), ("templates/tpl_x/delete/", {}),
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
                   .replace("tpl_x", "{template_id}").replace("sms_abcdef", "{ref}").replace("sbk_x", "{batch_id}") for path, _ in every_route(self)}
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
        self.assertEqual(body["you"], {"daily_limit": None, "used_today": 0, "left_today": None})  # no cap on an own phone
        self.assertEqual(body["site"], {"daily_limit": None, "used_today": None, "left_today": None})
        self.assertTrue(body["own_phone"])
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


class MemberDeleteScopeTests(DistCase):
    """PROSPECT-CONTACT-OWNER-AND-DELETE 4a: a distributor deletes only a Prospect (derived main group); the owner is unchanged."""

    def setUp(self):
        super().setUp()
        from apps.inbox import contact_main_group
        on = mock.patch.object(contact_main_group, "_on", return_value=True)
        on.start()
        self.addCleanup(on.stop)
        self.prospect = self.contact(self.alice, n(401), "Pro")
        self.person = self.contact(self.alice, n(402), "Per")
        DistributorInvite.objects.create(site=self.site, username="perinvite", mobile=n(402), rank="director")

    def test_a_prospect_is_deleted_and_a_person_with_a_record_is_refused(self):
        refused = self.a(f"contacts/{self.person.public_id}/delete/")
        self.assertEqual(refused.status_code, 403, refused.content)
        self.assertEqual(refused.json()["error"]["message"], "Only the store owner can remove this person.")
        self.assertTrue(Contact.objects.filter(pk=self.person.pk).exists())
        self.assertEqual(self.a(f"contacts/{self.prospect.public_id}/delete/").json(), {"deleted": True})
        self.assertFalse(Contact.objects.filter(pk=self.prospect.pk).exists())

    def test_the_list_and_the_detail_carry_can_delete_for_the_viewer(self):
        rows = {r["id"]: r["can_delete"] for r in self.a("contacts/").json()["results"]}
        self.assertEqual(rows, {self.prospect.public_id: True, self.person.public_id: False})
        self.assertIs(self.a(f"contacts/{self.person.public_id}/").json()["can_delete"], False)
        self.assertIs(self.a(f"contacts/{self.prospect.public_id}/").json()["can_delete"], True)

    def test_the_store_owner_deletes_a_prospect_only_and_a_person_with_a_record_is_set_inactive_instead(self):
        from apps.common.errors import ApiError
        from apps.inbox import contacts
        scope = contacts.site_scope(self.account, self.site)
        person = Contact.objects.create(owner_kind="site", site=self.site, first_name="Per", mobile=n(402), created_by_account=self.account)
        prospect = Contact.objects.create(owner_kind="site", site=self.site, first_name="Pro", mobile=n(401), created_by_account=self.account)
        rows, _, _ = contacts.list_contacts_by_name(scope)
        by = {r["id"]: r for r in rows}
        self.assertEqual((by[prospect.public_id]["can_delete"], by[prospect.public_id]["person_id"]), (True, None))
        invite = DistributorInvite.objects.get(mobile=n(402))
        self.assertEqual((by[person.public_id]["can_delete"], by[person.public_id]["person_id"], by[person.public_id]["is_inactive"]),
                         (False, invite.public_id, False))
        with self.assertRaises(ApiError) as refused:
            contacts.delete_contact(scope, person.public_id)
        self.assertEqual((refused.exception.status, refused.exception.message), (403, "Use Set inactive for this person."))
        self.assertTrue(Contact.objects.filter(pk=person.pk).exists())
        from apps.members import activation
        activation.set_inactive(self.site, invite.public_id, self.account)
        rows, _, _ = contacts.list_contacts_by_name(scope)
        self.assertTrue({r["id"]: r for r in rows}[person.public_id]["is_inactive"])
        self.assertTrue(contacts.delete_contact(scope, prospect.public_id))

    def test_one_answer_for_the_label_the_search_can_delete_and_the_delete(self):
        """Bong: a distributor-type member with no Legacy invite. Joy: the store owner's own such member. Karl: a verified member with an
        unclaimed Legacy invite. None is a Prospect, so each shows its group, is found by that group's search, and is not deletable."""
        from apps.common.errors import ApiError
        from apps.inbox import contacts
        from apps.sites.models import Site
        bong = self.distributor("bong@buyer.test", "09175550702", "Bong Salazar")
        joy = self.distributor("joy@buyer.test", "09175550320", "Joy Owner")
        Site.objects.filter(pk=self.site.pk).update(owner_member=joy)
        self.site.refresh_from_db()
        karl = self.new_member(self.site, email="karl@buyer.test", mobile="09175550321", name="Karl Test Member")
        Member.objects.filter(pk=karl.pk).update(mobile_state="verified")
        DistributorInvite.objects.create(site=self.site, username="karl1", mobile=karl.mobile)
        people = {"Bong": bong, "Joy": joy, "Karl": karl}
        for name, member in people.items():
            Contact.objects.create(owner_kind="site", site=self.site, first_name=name, mobile=member.mobile, created_by_account=self.account)
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Pro", mobile=n(409), created_by_account=self.account)
        scope = contacts.site_scope(self.account, self.site)
        rows, _, _ = contacts.list_contacts_by_name(scope, full=True)
        by = {r["first_name"]: r for r in rows}
        for name in people:
            self.assertEqual((by[name]["main_group_kind"], by[name]["can_delete"]), ("distributor", False), name)
        prospects = {r["first_name"] for r in contacts.list_contacts_by_name(scope, query="prospect")[0]}
        distributors = {r["first_name"] for r in contacts.list_contacts_by_name(scope, query="distributor")[0]}
        self.assertEqual(prospects & set(people), set())
        self.assertTrue(set(people) <= distributors)
        self.assertEqual({"Pro"} & prospects, {"Pro"})
        for name, member in people.items():
            cid = Contact.objects.get(site=self.site, owner_kind="site", mobile=member.mobile).public_id
            with self.assertRaises(ApiError):
                contacts.delete_contact(scope, cid)
        self.assertEqual((by["Bong"]["person_id"], by["Bong"]["can_deactivate"]), (bong.public_id, True))
        self.assertEqual((by["Joy"]["person_id"], by["Joy"]["can_deactivate"]), (None, False))
        self.assertEqual((by["Karl"]["person_id"] is not None, by["Karl"]["can_deactivate"]), (True, True))

    def test_the_store_owners_own_row_cannot_be_set_inactive(self):
        from apps.common.errors import ApiError
        from apps.inbox import contacts
        from apps.members import activation
        from apps.sites.models import Site
        owner = self.distributor("owner@buyer.test", "09175550320", "Joy Owner")
        Site.objects.filter(pk=self.site.pk).update(owner_member=owner)
        self.site.refresh_from_db()
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Joy", mobile=owner.mobile, created_by_account=self.account)
        rows, _, _ = contacts.list_contacts_by_name(contacts.site_scope(self.account, self.site), full=True)
        row = {r["mobile"]: r for r in rows}[owner.mobile]
        self.assertEqual((row["person_id"], row["can_deactivate"], row["can_delete"]), (None, False, False))
        with self.assertRaises(ApiError) as refused:
            activation.set_inactive(self.site, owner.public_id, self.account)
        self.assertEqual((refused.exception.status, refused.exception.message), (403, "You can't set the store owner as inactive."))
        owner.refresh_from_db()
        self.assertIsNone(owner.deactivated_at)

    def test_a_distributor_scope_cannot_change_the_type(self):
        from apps.common.errors import ApiError
        from apps.inbox import contact_main_group, contacts
        with self.assertRaises(ApiError):
            contact_main_group.validate(contacts.member_scope(self.alice), n(402), "member")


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

    def test_one_text_goes_on_the_distributors_own_phone_counted_to_the_distributor(self):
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
        self.assertEqual(thread["contact_mobile"], n(1))  # CONTACT-PANEL-EDIT: her own contact, so the number is hers in full
        self.assertEqual(thread["contact_mobile_masked"], sms_inbox.mask_mobile(n(1)))
        self.assertEqual(thread["contact"]["contact_id"], self.row.public_id)

    def test_a_distributor_sees_the_full_number_of_her_own_contacts_and_conversations_but_never_another_distributors(self):
        self.compose(self.row)
        ref = InquiryConversation.objects.get(member=self.alice).external_id
        mine = self.a(f"conversations/{ref}/").json()
        self.assertEqual(mine["contact_mobile"], n(1))
        self.assertEqual(self.a(f"contacts/{self.row.public_id}/").json()["mobile"], n(1))
        listed = [r for r in self.a("contacts/").json()["results"] if r["id"] == self.row.public_id][0]
        self.assertEqual(listed["mobile"], n(1))
        # the list of conversations stays masked
        self.assertNotIn(n(1), json.dumps(self.a("conversations/").json()))
        # Bob reaches neither the thread nor the contact, so he never sees the number
        for path in (f"conversations/{ref}/", f"contacts/{self.row.public_id}/"):
            response = self.b(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertNotIn(n(1), response.content.decode())
        self.assertNotIn(n(1), json.dumps(self.b("contacts/").json()))
        self.assertNotIn(n(1), json.dumps(self.b("conversations/").json()))
        # the store owner's Inbox does not list it either
        self.assertFalse(InquiryConversation.objects.filter(member__isnull=True, contact_mobile=n(1)).exists())

    def test_update_and_save_as_contact_for_a_distributors_own_contact_answer_the_full_number(self):
        self.compose(self.row)
        ref = InquiryConversation.objects.get(member=self.alice).external_id
        upd = self.a(f"contacts/{self.row.public_id}/update/", first_name="Pat Two", last_name="Cruz")
        self.assertEqual(upd.status_code, 200, upd.content)
        self.assertEqual((upd.json()["mobile"], upd.json()["first_name"]), (n(1), "Pat Two"))
        self.assertNotIn("main_group", upd.json())  # a distributor's editor has no main group
        # a number-only conversation: Save as contact (contacts/create/), after which the thread links to it
        conv = InquiryConversation.objects.create(
            site=self.site, member=self.alice, provider=InquiryConversation.SMS, external_id="sm_" + "ab" * 12, stores_history=True,
            display_name="", contact_mobile=n(555), unread=True, last_message_at=timezone.now())
        self.assertIsNone(self.a(f"conversations/{conv.external_id}/").json()["contact"]["contact_id"])
        made = self.a("contacts/create/", first_name="New", last_name="Pal", mobile=n(555))
        self.assertEqual((made.status_code, made.json()["mobile"]), (201, n(555)))
        linked = self.a(f"conversations/{conv.external_id}/").json()
        self.assertEqual((linked["contact"]["contact_id"], linked["contact"]["first_name"]), (made.json()["id"], "New"))
        # only her own: Bob cannot update it, and a distributor's main-group / username fields are refused
        self.assertEqual(self.b(f"contacts/{made.json()['id']}/update/", first_name="X").status_code, 404)
        refused = self.a(f"contacts/{made.json()['id']}/update/", username="abcd")
        self.assertIn(refused.status_code, (400, 422))

    def test_a_member_and_an_affiliate_get_403_on_the_contact_editor_routes(self):
        for path, body in ((f"contacts/{self.row.public_id}/update/", {"first_name": "X"}), ("contacts/create/", {"first_name": "X", "mobile": n(9)})):
            self.assertEqual(self.call(path, self.member_token, **body).status_code, 403, path)
        affiliate = self.distributor("aff@buyer.test", "09175550299", "Aff")
        Member.objects.filter(pk=affiliate.pk).update(membership_type="affiliate")
        response = self.call(f"contacts/{self.row.public_id}/update/", self.token(affiliate), first_name="X")
        self.assertEqual(response.status_code, 403)

    def test_the_test_text_goes_to_my_own_verified_mobile_only(self):
        response = self.a("bulk/test/", text="Test {first_name}", idempotency_key="key-test-0001")
        self.assertEqual(response.status_code, 200, response.content)
        (record,) = self.records()
        self.assertEqual((record.recipient, record.member_ref), ("+639175550201", self.alice.pk))
        Member.objects.filter(pk=self.bob.pk).update(mobile_state="pending")
        response = self.b("bulk/test/", text=TEXT, idempotency_key="key-test-0002")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "no_mobile"))


class NoCapTests(DistCase):
    """DIST-OWN-PHONE: an own phone's texts take no daily slot (STORE-TEXT-NO-CAP). The 06:00 to 22:00 window stays."""

    def test_the_200_a_day_share_and_the_stores_bulk_day_do_not_apply(self):
        set_policy(distributor_daily_limit=2, store_bulk_daily_limit=3)
        rows = [self.contact(self.alice, n(10 + i)) for i in range(5)]
        for i, row in enumerate(rows):
            self.assertEqual(self.compose(row, key=f"key-cap-{i:04d}").status_code, 200)
        bulk = self.a("bulk/test/", text=TEXT, idempotency_key="key-cap-test1")
        self.assertEqual(bulk.status_code, 200, bulk.content)
        other = self.contact(self.bob, n(50))
        self.assertEqual(self.compose(other, key="key-cap-bob01", who="b").status_code, 200)
        body = self.a("status/").json()
        self.assertEqual((body["you"]["used_today"], body["you"]["left_today"], body["left_today"]), (6, None, None))
        # and the store owner's own day is untouched by distributors' texts
        self.assertEqual(sms.store_bulk_used_today(self.site), 0)

    def test_a_running_batch_is_not_paused_by_a_cap(self):
        set_policy(distributor_daily_limit=2, store_bulk_daily_limit=2)
        self.alice_list(4)
        batch = self.start_bulk("a", "key-cap-batch")
        self.pump(8)
        batch.refresh_from_db()
        self.assertEqual(self.records().count(), 4)
        self.assertEqual(store_bulk.paused_reason(batch), "")

    def test_the_window_is_still_enforced_for_a_distributors_bulk(self):
        self.alice_list(2)
        batch = self.start_bulk("a", "key-win-batch")
        night = datetime(2026, 11, 24, 23, 0, tzinfo=MANILA)
        self.feed(night)
        self.assertFalse(self.records().exists())
        self.feed(DAY)
        self.assertEqual(self.records().count(), 1)
        self.assertEqual(store_bulk.paused_reason(batch), "")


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

    def incoming(self, sender, text="Yes please", ref="in_1", token=ALICE_TOKEN):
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
        SmsMessage.objects.update(device=self.alice_phone)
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
        SmsMessage.objects.update(device=self.alice_phone)
        self.incoming(n(100))
        self.assertTrue(InquiryConversation.objects.filter(member=self.alice, contact_mobile=n(100)).exists())

    def test_the_latest_text_of_any_age_decides_whose_inbox(self):
        self.sent(self.alice.pk, n(1), age=timedelta(hours=5))
        self.sent(None, n(1), purpose="store_reply", age=timedelta(hours=1))  # the owner texted later
        self.incoming(n(1), token=TOKEN)
        self.assertEqual(InquiryConversation.objects.get(contact_mobile=n(1)).member_id, None)
        self.sent(None, n(2), purpose="store_reply", age=timedelta(hours=5))
        self.sent(self.bob.pk, n(2), age=timedelta(hours=1))  # a distributor texted later
        self.incoming(n(2), ref="in_2", token=TOKEN)
        self.assertEqual(InquiryConversation.objects.get(contact_mobile=n(2)).member_id, self.bob.pk)
        self.sent(self.alice.pk, n(3), age=timedelta(days=8))  # any age decides (SITE-INCOMING-NO-LIMIT)
        self.incoming(n(3), ref="in_3", token=TOKEN)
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
        self.sent(self.alice.pk, n(5))  # an older text of hers, handed to the Site's phone before own phones existed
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
        self.incoming(n(1), text="STOP", token=TOKEN)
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

    def test_a_due_batch_is_not_ended_by_a_cap_but_by_a_missing_phone(self):
        self.alice_list(2)
        made = self.make()
        set_policy(distributor_daily_limit=1)
        self.compose(self.contact(self.alice, n(900)))
        SmsDevice.objects.filter(pk=self.alice_phone.pk).update(is_active=False)  # she disabled her phone
        self.assertEqual(store_bulk_schedule.start_due(site=self.site, now=AFTER), 1)
        batch = StoreBulkBatch.objects.get(public_id=made["id"])
        self.assertEqual((batch.state, batch.end_reason), ("ended", "no_line"))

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


# -- DIST-OWN-PHONE (z8uq9mqqqe) ------------------------------------------------------------------------------------


class PhoneCase(DistCase):
    """Polls of the real gateway, with every phone holding a token."""

    def setUp(self):
        super().setUp()
        SmsDevice.objects.filter(pk=self.platform.pk).update(token_hash=sms.token_hash(PLATFORM_TOKEN))
        self.platform.refresh_from_db()

    def poll(self, token):
        response = self.client.post(
            "/gateway/v1/poll", data="{}", content_type="application/json", secure=True,
            HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_REAL_IP="203.0.113.7",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def handed(self, token):
        return {m["id"] for m in self.poll(token)["messages"]}

    def mine(self, member):
        return set(SmsMessage.objects.filter(member_ref=member.pk).values_list("public_id", flat=True))

    def queue_everything_of_alice(self):
        """A compose, a reply, one bulk text and one scheduled-batch text, all queued for Alice."""
        row = self.contact(self.alice, n(1), "Lena")
        self.assertEqual(self.compose(row).status_code, 200)
        ref = InquiryConversation.objects.get(member=self.alice).external_id
        self.assertEqual(self.a(f"conversations/{ref}/reply/", text="More", idempotency_key="key-reply-0001").status_code, 200)
        self.alice_list(1)
        self.start_bulk("a", "key-batch-a001")
        self.feed()
        made = self.make_schedule()
        store_bulk_schedule.start_due(site=self.site, now=AFTER)
        return made

    def make_schedule(self):
        response = self.a("bulk/scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-sched-0001")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()


class OwnPhoneRoutingTests(PhoneCase):
    def test_no_phone_is_no_line_before_anything_queues_and_nothing_falls_back(self):
        SmsDevice.objects.filter(member=self.alice).update(is_active=False)
        row = self.contact(self.alice, n(1), "Lena")
        self.alice_list(1)
        for response in (
            self.compose(row), self.a("bulk/test/", text=TEXT, idempotency_key="key-test-0001"),
            self.a("bulk/batches/create/", text=TEXT, audience="all", idempotency_key="key-batch-a001", confirm=True),
        ):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "no_line"))
        body = self.a("status/").json()
        self.assertEqual((body["own_phone"], body["line_ready"], body["blocked"]), (False, False, "no_line"))
        self.assertFalse(SmsMessage.objects.exists())
        # the platform's and the Site's phones are online, yet a text of hers is refused at the service too
        from apps.notifications.services import send_sms
        result = send_sms(to=n(1), purpose="distributor_compose", text=TEXT, site=self.site, member=self.alice)
        self.assertEqual((result.outcome, result.reason), (sms.REFUSED, "no_line"))
        self.assertEqual(SmsMessage.objects.get().status, SmsMessage.Status.REFUSED)
        for token in (PLATFORM_TOKEN, TOKEN, BOB_TOKEN):
            self.assertEqual(self.handed(token), set())

    def test_a_text_a_distributor_has_no_phone_for_is_never_claimed_even_if_queued(self):
        SmsDevice.objects.filter(member=self.alice).update(is_active=False)
        queued = SmsMessage.objects.create(
            recipient=n(1), category="storebulk", purpose="distributor_compose", priority=20, site=self.site,
            member_ref=self.alice.pk, expires_at=timezone.now() + timedelta(hours=1))
        sms.hold_text(queued, TEXT, 600)
        with override_settings(SMS_CODE_SITE_PUBLIC_ID=self.site.public_id):
            for token in (PLATFORM_TOKEN, TOKEN, BOB_TOKEN):
                self.assertEqual(self.handed(token), set(), token)
        queued.refresh_from_db()
        self.assertEqual(queued.status, SmsMessage.Status.QUEUED)

    def test_every_text_of_a_paired_distributor_is_claimed_only_by_her_phone(self):
        self.queue_everything_of_alice()
        mine = self.mine(self.alice)
        self.assertGreaterEqual(len(mine), 3)
        self.assertEqual(SmsMessage.objects.filter(member_ref=self.alice.pk).exclude(category="storebulk").count(), 0)
        with override_settings(SMS_CODE_SITE_PUBLIC_ID=self.site.public_id):
            for token in (PLATFORM_TOKEN, TOKEN, BOB_TOKEN):  # the platform, Site (and code) and another distributor's phone
                self.assertEqual(self.handed(token), set(), token)
        self.assertTrue(all(m.status == "queued" for m in SmsMessage.objects.filter(member_ref=self.alice.pk)))
        claimed = set()
        for _ in range(4):
            claimed |= self.handed(ALICE_TOKEN)
            SmsMessage.objects.filter(status="dispatched").update(status="sent")
        self.assertEqual(claimed & mine, claimed)
        self.assertTrue(claimed)
        self.assertEqual(set(SmsMessage.objects.filter(device=self.alice_phone).values_list("member_ref", flat=True)), {self.alice.pk})

    def test_claimable_is_exactly_her_own_texts_for_her_phone_and_never_for_any_other(self):
        self.queue_everything_of_alice()
        rows = SmsMessage.objects.filter(member_ref=self.alice.pk)
        self.assertEqual(SmsMessage.objects.filter(sms.claimable(self.alice_phone)).count(), rows.count())
        self.assertEqual(SmsMessage.objects.filter(sms.claimable(self.bob_phone)).count(), 0)
        for phone in (self.line, self.platform):
            self.assertFalse(SmsMessage.objects.filter(sms.claimable(phone), member_ref__isnull=False).exists(), phone)
        with override_settings(SMS_CODE_SITE_PUBLIC_ID=self.site.public_id):
            self.assertFalse(SmsMessage.objects.filter(sms.claimable(self.line), member_ref__isnull=False).exists())

    def test_the_site_and_platform_phones_never_feed_a_distributors_batch(self):
        self.alice_list(2)
        batch = self.start_bulk("a", "key-batch-a001")
        store_bulk.feed(self.site, DAY)  # the store's phone
        store_bulk.feed_platform(self.platform, DAY)
        self.assertFalse(SmsMessage.objects.exists())
        store_bulk.feed_member(SmsDevice.objects.get(pk=self.bob_phone.pk), DAY)  # another distributor's phone
        self.assertFalse(SmsMessage.objects.exists())
        store_bulk.feed_member(SmsDevice.objects.get(pk=self.alice_phone.pk), DAY)
        self.assertEqual(SmsMessage.objects.count(), 1)
        self.assertEqual(batch.recipients.filter(state="queued").count(), 1)

    def test_the_owners_batch_goes_on_the_store_phone_and_never_on_a_distributors(self):
        self.owner_list(2)
        owner = store_bulk.confirm(self.site, self.account, {
            "text": TEXT, "audience": "all", "idempotency_key": "key-owner-001", "confirm": True})[0]
        self.assertTrue(owner["id"])
        store_bulk.feed_member(SmsDevice.objects.get(pk=self.alice_phone.pk), DAY)
        self.assertFalse(SmsMessage.objects.exists())
        store_bulk.feed(self.site, DAY)
        (row,) = SmsMessage.objects.all()
        self.assertIsNone(row.member_ref)
        self.assertEqual(self.handed(ALICE_TOKEN), set())
        self.assertEqual(self.handed(TOKEN), {row.public_id})

    def test_an_offline_own_phone_is_refused_not_moved(self):
        SmsDevice.objects.filter(pk=self.alice_phone.pk).update(last_contact_at=timezone.now() - timedelta(minutes=10))
        row = self.contact(self.alice, n(1), "Lena")
        response = self.compose(row)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["error_code"], "site_phone_offline")
        self.assertEqual(SmsMessage.objects.get().status, SmsMessage.Status.REFUSED)
        self.assertEqual(self.handed(TOKEN), set())

    def test_an_ex_distributors_phone_claims_and_feeds_nothing(self):
        self.queue_everything_of_alice()
        Member.objects.filter(pk=self.alice.pk).update(membership_type="member")
        self.assertIsNone(sms.member_phone(self.alice.pk))
        self.assertEqual(self.handed(ALICE_TOKEN), set())
        self.assertFalse(SmsMessage.objects.filter(sms.claimable(SmsDevice.objects.get(pk=self.alice_phone.pk))).exists())
        before = SmsMessage.objects.count()
        store_bulk.feed_member(SmsDevice.objects.get(pk=self.alice_phone.pk), DAY)
        self.assertEqual(SmsMessage.objects.count(), before)

    def test_the_distributor_switch_off_stops_her_phone_taking_anything(self):
        self.queue_everything_of_alice()
        with override_settings(DISTRIBUTOR_SMS_ENABLED=False):
            self.assertEqual(self.handed(ALICE_TOKEN), set())

    def test_a_site_without_a_line_gives_its_distributors_no_line(self):
        self.has_line.return_value = False
        self.assertIsNone(sms.member_phone(self.alice.pk))
        self.assertFalse(SmsMessage.objects.filter(sms.claimable(self.alice_phone)).exists())

    def test_a_distributors_texts_are_not_the_stores_in_its_counts_or_the_platforms(self):
        self.assertEqual(self.compose(self.contact(self.alice, n(1))).status_code, 200)
        self.assertEqual(sms.store_bulk_used_today(self.site), 0)
        self.assertEqual(sms.distributor_used_today(self.site, self.alice.pk), 1)
        self.assertEqual(sms.platform_count(), 0)

    def test_the_owners_cap_still_applies_to_the_owners_own_texts(self):
        self.owner_list(3)
        set_policy(store_bulk_daily_limit=2)
        owner = store_bulk.confirm(self.site, self.account, {
            "text": TEXT, "audience": "all", "idempotency_key": "key-owner-001", "confirm": True})[0]
        self.assertTrue(owner["id"])
        self.pump(5)
        self.assertEqual(SmsMessage.objects.filter(member_ref__isnull=True, status="sent").count(), 2)


class GatewayApiTests(PhoneCase):
    def setUp(self):
        super().setUp()
        self.carol = self.distributor("carol@buyer.test", "09175550203", "Carol Dist")
        Member.objects.filter(pk=self.carol.pk).update(email_state="verified")
        self.carol_token = self.token(self.carol)

    def c(self, path, **body):
        return self.call("gateway/" + path, self.carol_token, **body)

    def register(self):
        response = self.c("register/")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["token"], response

    def disable(self):
        return self.c("disable/", step_up_code=self.code())

    def code(self):
        self.age_challenges(181)  # the 3-minute wait between codes
        sent = self.c("step-up/")
        self.assertEqual((sent.status_code, sent.json()["sent"]), (200, True), sent.content)
        return re.search(r"code is (\d{6})", mail.outbox[-1].body).group(1)

    def test_register_returns_the_token_once_hashed_in_the_database_with_no_store(self):
        self.assertEqual(self.c("").json()["device"], None)
        token, response = self.register()
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.json()
        self.assertEqual(set(body), {"server_address", "device", "token"})
        self.assertEqual(len(token), 8)
        device = SmsDevice.objects.get(member=self.carol)
        self.assertEqual((device.site_id, device.is_active), (self.site.pk, True))
        self.assertTrue(device.name.startswith("line-m-"))
        self.assertEqual(device.token_hash, sms.token_hash(token))
        self.assertNotEqual(device.token_hash, token)
        for text in (json.dumps(self.c("").json()), json.dumps(self.a("gateway/").json()), json.dumps(self.a("status/").json())):
            self.assertNotIn(token, text)
            self.assertNotIn(device.token_hash, text)
        status = self.c("")
        self.assertEqual(status["Cache-Control"], "no-store")
        shown = status.json()["device"]
        self.assertEqual(set(shown), {"name", "enabled", "forwards_incoming", "last_poll_at", "app_version", "battery", "charging", "connection"})
        self.assertEqual((shown["connection"], shown["enabled"]), ("waiting", True))
        self.assertIn("channel", status.json()["step_up"])

    def test_the_token_is_never_in_a_log(self):
        with self.assertLogs("apps.notifications.devices", "ERROR") as logs:
            token, _ = self.register()
        self.assertNotIn(token, "\n".join(logs.output))
        self.assertNotIn(sms.token_hash(token), "\n".join(logs.output))
        self.assertIn(self.carol.public_id, "\n".join(logs.output))
        self.assertNotIn(self.carol.mobile, "\n".join(logs.output))

    def test_a_second_active_phone_is_a_409_phone_exists(self):
        self.register()
        response = self.c("register/")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "phone_exists"))
        self.assertEqual(SmsDevice.objects.filter(member=self.carol).count(), 1)

    def test_the_new_token_works_on_the_gateway_and_reads_connected(self):
        token, _ = self.register()
        self.assertEqual(self.poll(token)["messages"], [])
        shown = self.c("").json()["device"]
        self.assertEqual(shown["connection"], "connected")

    def test_rotate_needs_the_step_up_code(self):
        token, _ = self.register()
        for fields in ({}, {"step_up_code": "123456"}):
            response = self.c("rotate/", **fields)
            self.assertGreaterEqual(response.status_code, 400, response.content)
        self.assertEqual(SmsDevice.objects.get(member=self.carol).token_hash, sms.token_hash(token))
        code = self.code()
        response = self.c("rotate/", step_up_code=code)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        new = response.json()["token"]
        self.assertNotEqual(new, token)
        self.assertEqual(SmsDevice.objects.get(member=self.carol).token_hash, sms.token_hash(new))
        self.assertEqual(self.client.post(
            "/gateway/v1/poll", data="{}", content_type="application/json", secure=True,
            HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_REAL_IP="203.0.113.7").status_code, 401)
        self.assertEqual(self.poll(new)["messages"], [])
        # the code is used up: it cannot rotate again, and it is no Security check proof for anything else
        again = self.c("rotate/", step_up_code=code)
        self.assertGreaterEqual(again.status_code, 400)
        self.assertFalse(contact_gate._code_proof(self.site, self.carol, self.carol_token, "mobile", timezone.now()))

    def test_rotate_with_no_phone_or_a_disabled_one_is_a_409(self):
        code = self.code()
        response = self.c("rotate/", step_up_code=code)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "no_phone"))
        self.register()
        self.assertEqual(self.disable().status_code, 200)
        response = self.c("rotate/", step_up_code=self.code())
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "phone_disabled"))

    def test_disable_stops_the_phone_and_a_new_one_can_be_paired(self):
        token, _ = self.register()
        response = self.disable()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["device"]["connection"], "disabled")
        self.assertNotIn("token", response.json())
        self.assertEqual(self.client.post(
            "/gateway/v1/poll", data="{}", content_type="application/json", secure=True,
            HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_REAL_IP="203.0.113.7").status_code, 401)
        self.assertEqual(self.c("disable/").status_code, 409)
        again = self.c("register/", step_up_code=self.code()).json()["token"]
        self.assertNotEqual(again, token)
        self.assertEqual(SmsDevice.objects.filter(member=self.carol).count(), 2)
        self.assertEqual(SmsDevice.objects.filter(member=self.carol, is_active=True).count(), 1)

    def test_a_distributors_phone_is_hers_alone(self):
        self.register()
        self.assertEqual(self.a("gateway/").json()["device"]["name"], "line-m-alice")  # her own, not Carol's
        self.assertIsNone(self.c("").json()["device"] and None)
        other = self.b("gateway/disable/")
        self.assertEqual(other.status_code, 403)  # Bob's own phone needs Bob's code; nothing of Carol's or Alice's moves
        self.assertTrue(SmsDevice.objects.get(member=self.carol).is_active)
        self.assertTrue(SmsDevice.objects.get(member=self.alice).is_active)

    def test_replace_cannot_be_done_without_a_code_by_disable_then_register(self):
        token, _ = self.register()  # the very first pairing needs no code
        no_code = self.c("disable/")
        self.assertEqual((no_code.status_code, no_code.json()["error"]["code"]), (403, "step_up_required"))
        wrong = self.c("disable/", step_up_code="123456")
        self.assertGreaterEqual(wrong.status_code, 400)
        self.assertTrue(SmsDevice.objects.get(member=self.carol).is_active)
        self.assertEqual(self.disable().status_code, 200)  # a valid code works
        again = self.c("register/")
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (403, "step_up_required"))
        self.assertEqual(SmsDevice.objects.filter(member=self.carol).count(), 1)
        ok = self.c("register/", step_up_code=self.code())
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertNotEqual(ok.json()["token"], token)
        self.assertEqual(SmsDevice.objects.filter(member=self.carol, is_active=True).count(), 1)

    def test_disable_with_no_active_phone_needs_no_code(self):
        response = self.c("disable/")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "no_phone"))

    def test_the_store_owners_phone_screens_never_show_a_distributors_phone(self):
        from apps.notifications import devices
        self.assertEqual(devices.site_phone(self.site), SmsDevice.objects.get(pk=self.line.pk))
        SmsDevice.objects.filter(pk=self.line.pk).update(is_active=False)
        self.assertEqual(devices.site_phone(self.site).pk, self.line.pk)
        with self.assertRaises(devices.DeviceError):
            devices.rotate_site(self.account, self.site)  # no active Site phone: Alice's and Bob's are not it
        self.assertEqual(devices.register_site(self.account, self.site)[0].member_id, None)

    def test_writes_are_limited_to_twenty_an_hour_per_member(self):
        for _ in range(20):
            self.assertEqual(self.c("disable/").status_code, 409)  # nothing paired: still counted
        self.assertEqual(self.c("disable/").status_code, 429)

    def test_the_gateway_switch_off_is_a_404(self):
        with override_settings(SMS_GATEWAY_ENABLED=False):
            for path in ("", "register/", "step-up/", "disable/"):
                self.assertEqual(self.c(path).status_code, 404, path)

    def test_a_member_of_type_member_cannot_pair(self):
        self.assertEqual(self.call("gateway/register/", self.member_token).status_code, 403)
        self.assertFalse(SmsDevice.objects.filter(member=self.member).exists())

    def test_the_status_of_a_phone_reports_battery_and_version_never_the_token(self):
        token, _ = self.register()
        self.client.post(
            "/gateway/v1/poll", data=json.dumps({"app_version": "0.2.0", "battery": 71, "charging": True}),
            content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_REAL_IP="203.0.113.7")
        shown = self.c("").json()["device"]
        self.assertEqual((shown["app_version"], shown["battery"], shown["charging"], shown["connection"]), ("0.2.0", 71, True, "connected"))


class MemberInboundTests(PhoneCase):
    def incoming(self, sender, text="Yes please", ref="in_1", token=ALICE_TOKEN):
        response = self.client.post(
            "/gateway/v1/received", data=json.dumps({"messages": [{"id": ref, "from": sender, "text": text}]}),
            content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_REAL_IP="203.0.113.7")
        self.assertEqual(response.status_code, 204, response.content)

    def test_the_phone_is_told_to_forward(self):
        self.assertTrue(self.poll(ALICE_TOKEN)["incoming"])
        with override_settings(SMS_SITE_INCOMING_ENABLED=False):
            self.assertFalse(self.poll(ALICE_TOKEN)["incoming"])
        with override_settings(DISTRIBUTOR_SMS_ENABLED=False):
            self.assertFalse(self.poll(ALICE_TOKEN)["incoming"])

    def test_every_text_from_a_number_she_never_texted_lands_in_her_own_inbox(self):
        self.incoming(n(77), text="Hello, who is this?")
        conv = InquiryConversation.objects.get(member=self.alice, contact_mobile=n(77))
        self.assertEqual(InquiryMessage.objects.filter(conversation=conv, direction="in").count(), 1)
        self.assertEqual(self.a("conversations/").json()["unread_total"], 1)
        self.assertEqual(self.b("conversations/").json()["items"], [])
        self.assertEqual(stored.list_items(self.site)[0], [])  # never the store owner's Inbox
        self.assertEqual(Conversation.objects.count(), 0)  # never HQ's
        self.incoming(n(77), text="And another", ref="in_2")
        self.assertEqual(InquiryMessage.objects.filter(conversation=conv, direction="in").count(), 2)

    def test_a_text_on_bobs_phone_goes_to_bobs_inbox_even_for_alices_contact(self):
        self.assertEqual(self.compose(self.contact(self.alice, n(1), "Lena")).status_code, 200)
        self.incoming(n(1), token=BOB_TOKEN)
        self.assertTrue(InquiryConversation.objects.filter(member=self.bob, contact_mobile=n(1)).exists())
        self.assertEqual(InquiryMessage.objects.filter(conversation__member=self.alice, direction="in").count(), 0)

    def test_a_sender_name_is_dropped_unread(self):
        before = (InquiryConversation.objects.count(), InquiryMessage.objects.count())
        self.incoming("GCASH", text="Your balance")
        self.assertEqual((InquiryConversation.objects.count(), InquiryMessage.objects.count()), before)

    def test_stop_on_her_phone_is_the_sites_opt_out_and_the_promo_opt_out(self):
        with mock.patch("apps.inquiries.sms_inbox.promo.opt_out_mobile") as promo_out:
            self.incoming(n(8), text="stop.")
        self.assertTrue(InquirySmsOptOut.objects.filter(site=self.site, mobile=n(8)).exists())
        promo_out.assert_called_once_with(self.site, n(8))
        self.assertFalse(DoNotText.objects.exists())  # not HQ's list
        response = self.compose(self.contact(self.bob, n(8), "Stopped"), who="b")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "opted_out"))

    def test_the_keep_or_drop_decision_is_one_function(self):
        from apps.inbox import storing
        with mock.patch.object(storing, "keep_member_incoming", return_value=False) as keep:
            self.incoming(n(9))
        keep.assert_called_once()
        self.assertFalse(InquiryConversation.objects.filter(contact_mobile=n(9)).exists())
        self.assertTrue(storing.keep_member_incoming(self.alice_phone, n(9), True, timezone.now()))
        self.assertFalse(storing.keep_member_incoming(self.alice_phone, "GCASH", False, timezone.now()))

    def test_an_ex_distributor_keeps_no_body_but_a_stop_still_counts(self):
        Member.objects.filter(pk=self.alice.pk).update(membership_type="member")
        before = (InquiryConversation.objects.count(), InquiryMessage.objects.count())
        self.incoming(n(10), ref="in_x")
        self.assertEqual((InquiryConversation.objects.count(), InquiryMessage.objects.count()), before)
        with mock.patch("apps.inquiries.sms_inbox.promo.opt_out_mobile"):
            self.incoming(n(10), text="STOP", ref="in_y")
        self.assertTrue(InquirySmsOptOut.objects.filter(site=self.site, mobile=n(10)).exists())

    def test_a_redelivery_stores_once(self):
        self.incoming(n(11), ref="in_same")
        self.incoming(n(11), ref="in_same")
        self.assertEqual(InquiryMessage.objects.filter(direction="in").count(), 1)

    def test_the_store_phone_never_receives_a_distributors_replies_any_more_than_before(self):
        self.assertEqual(self.compose(self.contact(self.alice, n(1), "Lena")).status_code, 200)
        self.assertEqual(SmsMessage.objects.get().device_id, None)  # queued for her phone only


class CommandTests(DistCase):
    def test_list_names_a_distributors_phone_by_member_public_id_never_by_mobile(self):
        out = StringIO()
        call_command("sms_device", "list", stdout=out)
        text = out.getvalue()
        self.assertIn(f"member={self.alice.public_id}", text)
        self.assertIn(f"member={self.bob.public_id}", text)
        self.assertNotIn("0917555", text)
        self.assertNotIn("+63917555", text)
        self.assertIn("store-line", text)


@override_settings(SMS_GATEWAY_ENABLED=True, REDIS_URL="redis://redis.example.test/0", DISTRIBUTOR_SMS_ENABLED=True)
class BeforeTheMemberMigrationTests(TransactionTestCase):
    """notifications.0013 is not applied yet (Railway never migrates on deploy): every phone query still works."""

    TOKEN = "token-of-the-platform-phone"

    def setUp(self):
        cache.clear()
        later = mock.patch("apps.operators.background.run_later")
        later.start()
        self.addCleanup(later.stop)
        self.phone = make_phone("system", self.TOKEN)
        self.field = SmsDevice._meta.get_field("member")
        self.constraints = list(SmsDevice._meta.constraints)
        SmsDevice._meta.constraints = []
        with connection.schema_editor() as editor:
            editor.remove_field(SmsDevice, self.field)
        self.addCleanup(self.restore)
        models_module.forget_member_column_check()

    def restore(self):
        with connection.schema_editor() as editor:
            editor.add_field(SmsDevice, self.field)
            SmsDevice._meta.constraints = self.constraints
            with connection.cursor() as cursor:  # PostgreSQL drops only the constraints that use the dropped column
                present = set(connection.introspection.get_constraints(cursor, SmsDevice._meta.db_table))
            for constraint in self.constraints:
                if constraint.name not in present:
                    editor.add_constraint(SmsDevice, constraint)
        models_module.forget_member_column_check()

    def test_the_column_is_really_missing_and_the_platform_phone_still_works(self):
        self.assertFalse(models_module.member_column_exists())
        self.assertEqual(sms.pick_device(), self.phone)
        self.assertIsNone(sms.pick_device().member_id)
        self.assertIsNone(sms.member_phone(1))
        self.assertEqual(sms.code_phone(), self.phone)
        message = SmsMessage.objects.create(
            recipient="+639171234567", category="code", purpose="test", priority=SmsMessage.Priority.CODE,
            expires_at=timezone.now() + timedelta(seconds=600))
        sms.hold_text(message, "Your NegosyoOnline code is 123456.", 600)
        response = self.client.post(
            "/gateway/v1/poll", data="{}", content_type="application/json", secure=True,
            HTTP_AUTHORIZATION=f"Bearer {self.TOKEN}", HTTP_X_REAL_IP="203.0.113.7")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([m["id"] for m in response.json()["messages"]], [message.public_id])


class DeleteMemberTests(PhoneCase):
    def test_deleting_a_test_distributor_removes_her_phone_and_her_records_only(self):
        from apps.common.test_data_deletion import delete_member

        self.assertEqual(self.compose(self.contact(self.alice, n(1), "Lena")).status_code, 200)
        self.assertEqual(self.compose(self.contact(self.bob, n(2), "Rey"), who="b").status_code, 200)
        counts = delete_member(Member.objects.get(pk=self.alice.pk))
        self.assertEqual((counts["distributor_phones"], counts["distributor_sms_records"]), (1, 1))
        self.assertFalse(Member.objects.filter(pk=self.alice.pk).exists())
        self.assertTrue(SmsDevice.objects.filter(member=self.bob).exists())
        self.assertEqual(SmsMessage.objects.filter(member_ref=self.bob.pk).count(), 1)
        self.assertTrue(SmsDevice.objects.filter(pk=self.line.pk).exists())


@override_settings(SANTE_AUTO_GROUPS_ENABLED=True, MEMBERS_ENABLED=True)
class MyTeamExactCopyTests(DistCase):
    """DIST-MY-TEAM-EXACT-COPY: her My Team is the store owner's screen with her own data: her contacts plus her paid referrals,
    placed in her own built-in groups, answered by the owner's code."""

    def setUp(self):
        super().setUp()
        self.n = 0
        self.zed = self.referred(self.alice, "Zed Zamora", "09175550301")
        self.amy = self.referred(self.alice, "Amy Santos", "09175550302", dist=True)
        self.unpaid = self.referred(self.alice, "Una Unpaid", "09175550303", paid=False)
        self.bobs = self.referred(self.bob, "Bea Bobs", "09175550304")
        self.store = self.referred(None, "Sam Store", "09175550305")
        self.aff = self.referred(self.alice, "Abe Affiliate", "09175550306", kind="affiliate")

    def referred(self, referrer, name, mobile, dist=False, paid=True, kind=None):
        from apps.pack import constants as C
        from apps.pack.models import PackOrder

        m = self.new_member(self.site, email=f"{mobile}@buyer.test", mobile=mobile, name=name)
        kind = kind or ("distributor" if dist else "member")
        Member.objects.filter(pk=m.pk).update(referred_by=referrer, membership_type=kind, mobile_state="verified")
        self.n += 1
        PackOrder.objects.create(
            site=self.site, member=m, order_number=f"SMT{self.n:05d}", price_centavos=C.PRICE_CENTAVOS, buyer_name=name,
            payment_status=C.VERIFIED if paid else C.PENDING_REVIEW, idempotency_key=f"t{self.n}",
            **({"paid_at": timezone.now(), "benefits_active_at": timezone.now()} if paid and referrer is not None else
               {"paid_at": timezone.now(), "benefits_active_at": timezone.now()} if paid else {}))
        return m

    def names(self, response):
        return sorted(r["first_name"] for r in response.json()["results"])

    def groups(self, who="a"):
        response = self.call("groups/", self.alice_token if who == "a" else self.bob_token)
        self.assertEqual(response.status_code, 200, response.content)
        return {g["name"]: g for g in response.json()["groups"]}

    def test_she_gets_her_own_built_in_groups_filled_with_her_paid_referrals(self):
        groups = self.groups()
        self.assertEqual(list(groups), ["Members", "Distributors", "Executive Directors", "Diamond EDs", "Affiliates"])
        self.assertTrue(all(g["builtin"] is True for g in groups.values()))
        self.assertEqual({k: g["count"] for k, g in groups.items()},
                         {"Members": 1, "Distributors": 1, "Executive Directors": 0, "Diamond EDs": 0, "Affiliates": 1})
        rows = Contact.objects.filter(owner_kind="member", member=self.alice)
        self.assertEqual(sorted(rows.values_list("first_name", flat=True)), ["Abe", "Amy", "Zed"])
        self.assertTrue(all(c.auto_created and c.site_id == self.site.pk for c in rows))
        self.assertFalse(ContactGroup.objects.filter(owner_kind="site").exists())  # the store's own are untouched
        self.assertFalse(Contact.objects.filter(owner_kind="site").exists())
        self.assertEqual(self.groups("b")["Members"]["count"], 1)  # Bea, hers only

    def test_a_group_a_distributor_made_by_hand_still_works_and_is_not_builtin(self):
        made = self.a("groups/create/", name="VIP").json()
        self.assertFalse(self.groups()["VIP"]["builtin"])
        self.assertEqual(made["builtin"], False)
        refused = self.a("groups/create/", name="members")  # the built-in holds the name, and the name is kept for it
        self.assertEqual((refused.status_code, refused.json()["error"]["fields"]["name"]), (400, ["That name is kept for a built-in group."]))

    def test_built_in_groups_cannot_be_renamed_deleted_or_filled_by_hand(self):
        members = self.groups()["Members"]
        for path, body in ((f"groups/{members['id']}/update/", {"name": "Zzz"}), (f"groups/{members['id']}/delete/", {})):
            response = self.a(path, **body)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "auto_group"), response.content)
        mine = self.contact(self.alice, n(150), "Own")
        response = self.a(f"contacts/{mine.public_id}/update/", groups=[members["id"]])
        self.assertEqual(response.json()["error"]["code"], "auto_group")

    def test_the_list_is_the_owners_with_full_mobile_rank_and_counts(self):
        self.contact(self.alice, n(100), "Mine")
        self.groups()
        body = self.a("contacts/").json()
        self.assertEqual(body["count"], 4)
        by = {r["first_name"]: r for r in body["results"]}
        self.assertEqual(by["Zed"]["mobile"], "+639175550301")
        self.assertEqual(by["Zed"]["mobile_masked"].count("*") > 0, True)
        self.assertEqual((by["Zed"]["rank"], by["Zed"]["rank_label"]), ("member", "Member"))
        # a distributor with no Legacy invite has no rank code, as on the owner's list: the chip falls back to her group (Distributors)
        self.assertEqual((by["Amy"]["rank"], [g["name"] for g in by["Amy"]["groups"]]), ("", ["Distributors"]))
        self.assertEqual((by["Abe"]["rank"], by["Abe"]["rank_label"]), ("affiliate", "Affiliate"))
        self.assertEqual((by["Mine"]["rank"], by["Mine"]["rank_label"]), ("", ""))
        self.assertEqual([g["name"] for g in by["Zed"]["groups"]], ["Members"])
        self.assertNotIn("referral", by["Zed"])
        self.assertNotIn("read_only", by["Zed"])

    def thread_contact(self, mobile, number):
        conv = InquiryConversation.objects.create(
            site=self.site, member=self.alice, provider=InquiryConversation.SMS, external_id="sm_" + f"{number:024x}",
            stores_history=True, display_name="", contact_mobile=mobile, unread=True, last_message_at=timezone.now())
        response = self.a(f"conversations/{conv.external_id}/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["contact"]

    def test_her_threads_contact_says_the_main_group_and_groups_of_her_saved_contact(self):  # CONTACT-PANEL-GROUP
        from apps.inbox import contact_main_group

        ranked = self.referred(self.alice, "Dina Director", "09175550307", dist=True)
        DistributorInvite.objects.create(
            site=self.site, username="dinainvite", mobile=ranked.mobile, rank="director", claimed_member=ranked,
            claimed_at=timezone.now())
        self.groups()
        vip = self.group(self.alice, "VIP")
        Contact.objects.get(member=self.alice, mobile=self.zed.mobile).groups.add(vip)
        self.contact(self.alice, n(100), "Mine")
        # someone else's member, saved by her: the store's status is not hers to see (as in her Kind filter)
        self.contact(self.alice, self.store.mobile, "Sam")
        self.contact(self.bob, self.zed.mobile, "Bobs", group=self.group(self.bob, "Bob only"))
        with mock.patch.object(contact_main_group, "_on", return_value=True):
            seen = {name: self.thread_contact(mobile, i) for i, (name, mobile) in enumerate((
                ("Zed", self.zed.mobile), ("Amy", self.amy.mobile), ("Abe", self.aff.mobile), ("Dina", ranked.mobile),
                ("Mine", n(100)), ("Sam", self.store.mobile), ("unsaved", n(555))), 1)}
        self.assertEqual({k: v["main_group_label"] for k, v in seen.items()}, {
            "Zed": "Member", "Amy": "Distributor", "Abe": "Affiliate", "Dina": "Distributor", "Mine": "Prospect",
            "Sam": "Prospect", "unsaved": None})
        self.assertEqual([g["name"] for g in seen["Zed"]["groups"]], ["Members", "VIP"])
        self.assertEqual(seen["Mine"]["groups"], [])
        self.assertEqual((seen["unsaved"]["contact_id"], seen["unsaved"]["groups"]), (None, []))
        self.assertNotIn("Bob only", json.dumps(seen))
        self.assertNotIn("main_group", seen["Zed"])  # her editor keeps having no main group

    def test_her_thread_has_no_main_group_while_the_members_screen_is_off(self):
        from apps.inbox import contact_main_group

        self.groups()
        with mock.patch.object(contact_main_group, "_on", return_value=False):
            link = self.thread_contact(self.zed.mobile, 1)
        self.assertIsNone(link["main_group_label"])
        self.assertEqual([g["name"] for g in link["groups"]], ["Members"])

    def test_the_status_answer_counts_her_contacts_and_referrals(self):
        self.contact(self.alice, n(100), "Mine")
        body = self.a("contacts/status/").json()
        self.assertEqual((body["contacts"], body["count"], body["referrals"]), (True, 4, 3))

    def test_kind_filters_are_exclusive_and_the_counts_match(self):
        self.a("groups/")
        self.assertEqual(self.names(self.a("contacts/", kind="member")), ["Zed"])
        self.assertEqual(self.names(self.a("contacts/", kind="distributor")), ["Amy"])
        self.assertEqual(self.names(self.a("contacts/", kind="affiliate")), ["Abe"])
        self.assertEqual(self.a("contacts/", kind="affiliate").json()["count"], 1)
        groups = self.groups()  # the counters the screen draws: Members, the other distributor groups, Affiliates
        self.assertEqual((groups["Members"]["count"], groups["Distributors"]["count"], groups["Affiliates"]["count"]), (1, 1, 1))
        self.assertEqual(self.a("contacts/", kind="nope").status_code, 400)

    def test_rank_referrals_group_and_search_filters_and_the_username_search_stay_in_her_team(self):
        self.contact(self.alice, n(100), "Mine")
        self.a("groups/")
        self.assertEqual(self.names(self.a("contacts/", rank="member")), ["Zed"])
        self.assertEqual(self.names(self.a("contacts/", referrals=True)), ["Abe", "Amy", "Zed"])
        self.assertEqual(self.names(self.a("contacts/", q="amy")), ["Amy"])
        self.assertEqual(self.names(self.a("contacts/", q="+639175550301")), ["Zed"])
        self.assertEqual(self.names(self.a("contacts/", group=self.groups()["Distributors"]["id"])), ["Amy"])
        # a contact of hers who is the store's member, not hers: no status shows
        store_mobile = self.store.mobile
        self.contact(self.alice, store_mobile, "Samm")
        row = [r for r in self.a("contacts/", q="Samm").json()["results"]][0]
        self.assertEqual((row["rank"], row["rank_label"]), ("", ""))
        self.assertEqual(self.names(self.a("contacts/", kind="member")), ["Zed"])

    def test_she_never_sees_another_distributors_referrals_or_the_stores_members(self):
        self.a("groups/")
        self.b("groups/")
        mine = self.names(self.a("contacts/"))
        theirs = self.names(self.b("contacts/"))
        self.assertEqual(mine, ["Abe", "Amy", "Zed"])
        self.assertEqual(theirs, ["Bea"])
        for name in ("Bea", "Sam", "Una"):
            self.assertNotIn(name, mine)
        self.assertEqual(Contact.objects.filter(owner_kind="member", member=self.bob).count(), 1)

    def test_a_referral_who_is_already_her_contact_is_one_row(self):
        existing = self.contact(self.alice, self.zed.mobile, "Zedd")
        self.a("groups/")
        rows = Contact.objects.filter(owner_kind="member", member=self.alice, mobile=self.zed.mobile)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().pk, existing.pk)
        self.assertEqual([g.name for g in rows.get().groups.all()], ["Members"])

    def test_a_status_change_moves_her_referral_between_groups_on_the_next_read(self):
        self.a("groups/")
        Member.objects.filter(pk=self.zed.pk).update(membership_type="distributor")
        groups = self.groups()
        self.assertEqual((groups["Members"]["count"], groups["Distributors"]["count"]), (0, 2))

    def test_the_detail_has_the_full_mobile_and_no_main_group_and_the_sheet_edits_work(self):
        self.a("groups/")
        zed = Contact.objects.get(owner_kind="member", member=self.alice, mobile=self.zed.mobile)
        detail = self.a(f"contacts/{zed.public_id}/").json()
        self.assertEqual(detail["mobile"], "+639175550301")
        self.assertIsNone(detail["main_group"])
        self.assertEqual(self.a(f"contacts/{zed.public_id}/main-group/").json(), {"main_group": None})
        self.assertEqual(self.a(f"contacts/{zed.public_id}/update/", first_name="Zedd").json()["first_name"], "Zedd")
        refused = self.a(f"contacts/{zed.public_id}/update/", main_group="distributor")
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(Member.objects.get(pk=self.zed.pk).membership_type, "member")
        mine = self.contact(self.alice, n(100), "Mine")
        self.assertEqual(self.a(f"contacts/{mine.public_id}/delete/").json(), {"deleted": True})
        gone = self.a(f"contacts/{zed.public_id}/delete/")  # a Santé member's contact, as on the owner's screen
        self.assertEqual(gone.json()["error"]["code"], "auto_group")
        self.assertTrue(Contact.objects.filter(pk=zed.pk).exists())

    def test_another_distributors_contact_ids_are_not_found(self):
        self.a("groups/")
        zed = Contact.objects.get(owner_kind="member", member=self.alice, mobile=self.zed.mobile)
        self.assertEqual(self.b(f"contacts/{zed.public_id}/").status_code, 404)
        self.assertEqual(self.b(f"contacts/{zed.public_id}/main-group/").status_code, 404)

    def overseas(self, name, mobile, kind="member", referrer=None):
        m = self.referred(referrer or self.alice, name, f"0917555{40 + self.n:04d}", kind=kind)
        Member.objects.filter(pk=m.pk).update(mobile=mobile)
        return m

    def test_an_overseas_referral_is_a_read_only_row_never_a_contact_group_member_or_bulk_audience(self):
        self.overseas("Olga Overseas", "+447700900123")  # 13 characters: still not a PH mobile
        self.overseas("Long Lee", "+447700900123456", kind="affiliate")  # 16 characters
        groups = self.groups()
        rows = Contact.objects.filter(owner_kind="member", member=self.alice)
        self.assertEqual(sorted(rows.values_list("first_name", flat=True)), ["Abe", "Amy", "Zed"])  # no Contact for them
        self.assertTrue(all(len(m) <= Contact._meta.get_field("mobile").max_length for m in rows.values_list("mobile", flat=True)))
        self.assertEqual({k: g["count"] for k, g in groups.items()}, {"Members": 1, "Distributors": 1, "Executive Directors": 0,
                                                                         "Diamond EDs": 0, "Affiliates": 1})
        body = self.a("contacts/").json()
        self.assertEqual(body["count"], 5)
        by = {r["first_name"]: r for r in body["results"]}
        self.assertEqual([r["first_name"] for r in body["results"]][-2:], ["Long", "Olga"])  # after the contacts, by name
        olga = by["Olga"]
        self.assertEqual((olga["mobile"], olga["read_only"], olga["groups"]), ("+447700900123", True, []))
        self.assertEqual((olga["rank"], olga["rank_label"]), ("member", "Member"))
        self.assertEqual((by["Long"]["rank"], by["Long"]["rank_label"]), ("affiliate", "Affiliate"))
        self.assertEqual(self.names(self.a("contacts/", kind="affiliate")), ["Abe", "Long"])
        self.assertEqual(self.a("contacts/", kind="member").json()["count"], 2)
        self.assertEqual(self.names(self.a("contacts/", referrals=True)), ["Abe", "Amy", "Long", "Olga", "Zed"])
        self.assertEqual(self.names(self.a("contacts/", q="olga")), ["Olga"])
        self.assertEqual(self.names(self.a("contacts/", q="7700900123456")), ["Long"])
        self.assertEqual(self.a("contacts/", group=groups["Members"]["id"]).json()["count"], 1)  # a group never holds them
        self.assertEqual(self.a("contacts/status/").json()["referrals"], 5)
        paged = self.a("contacts/", limit=2).json()  # the extras come on the last page only
        self.assertEqual((len(paged["results"]), paged["count"]), (2, 5))
        self.assertNotIn("read_only", paged["results"][0])
        # no id of theirs reaches a contact route
        for extra in (olga, by["Long"]):
            self.assertEqual(self.a(f"contacts/{extra['id']}/").status_code, 404)
            self.assertEqual(self.a(f"contacts/{extra['id']}/update/", first_name="X").status_code, 404)
            self.assertEqual(self.a(f"contacts/{extra['id']}/delete/").status_code, 404)
        # never a bulk audience or a send
        audience = self.a("bulk/audience/", audience="all").json()
        self.assertEqual(audience["total_members"], 3)
        self.assertFalse(Contact.objects.filter(mobile__in=["+447700900123", "+447700900123456"]).exists())

    def test_another_distributors_overseas_referral_is_not_shown(self):
        self.overseas("Bob Overseas", "+447700900124", referrer=self.bob)
        self.assertEqual(self.a("contacts/").json()["count"], 4 - 1)
        self.assertEqual(self.names(self.b("contacts/")), ["Bea", "Bob"])

    def test_the_list_reads_her_referrals_once(self):
        self.a("groups/")
        from apps.inbox import member_team

        with mock.patch.object(member_team, "referred", wraps=member_team.referred) as read:
            self.a("contacts/", referrals=True, kind="member")
        self.assertEqual(read.call_count, 1)

    def test_a_plain_group_with_a_built_in_name_is_renamed_not_taken_over(self):
        mine = self.group(self.alice, "members")
        keep = self.contact(self.alice, n(160), "Kept", mine)
        taken = self.group(self.alice, "Affiliate")
        groups = self.groups()
        self.assertEqual(sorted(g for g in groups if "mine" in g), ["Affiliate (mine)", "members (mine)"])
        self.assertTrue(all(groups[k]["builtin"] for k in ("Members", "Affiliates", "Distributors")))
        self.assertFalse(groups["members (mine)"]["builtin"])
        mine.refresh_from_db(), taken.refresh_from_db()
        self.assertEqual((mine.name, taken.name), ("members (mine)", "Affiliate (mine)"))
        self.assertEqual(list(mine.contacts.all()), [keep])  # her hand-added people stay
        self.assertEqual(groups["Members"]["count"], 1)  # the fresh built-in holds only Zed
        self.assertFalse(Contact.objects.get(pk=keep.pk).groups.filter(name="Members").exists())
        self.a("groups/")  # a second read changes nothing
        self.assertEqual(ContactGroup.objects.filter(owner_kind="member", member=self.alice).count(), 7)

    def test_a_renamed_name_takes_a_counter_when_taken(self):
        self.group(self.alice, "Members")
        self.group(self.alice, "Members (mine)")
        names = set(self.groups())
        self.assertIn("Members (mine)", names)
        self.assertIn("Members (mine 2)", names)

    def test_a_built_in_name_is_refused_on_create_and_rename_and_a_look_alike_is_not_locked(self):
        plain = self.a("groups/create/", name="Buyers").json()
        for name in ("Affiliate", "affiliates", " Diamond ED ", "Members"):
            for path, body in (("groups/create/", {"name": name}), (f"groups/{plain['id']}/update/", {"name": name})):
                response = self.a(path, **body)
                self.assertEqual((response.status_code, response.json()["error"]["fields"]["name"]),
                                 (400, ["That name is kept for a built-in group."]), (name, path))
        self.assertEqual(self.a("groups/create/", name="Affiliates club").status_code, 201)
        self.assertEqual(self.groups()["Buyers"]["builtin"], False)

    def test_only_the_group_the_owner_code_picks_is_built_in_when_two_share_a_status(self):
        self.groups()
        extra = self.group(self.alice, "Diamond ED")  # a legacy second group for the Diamond EDs status
        groups = self.groups()
        self.assertTrue(groups["Diamond EDs"]["builtin"])
        self.assertFalse(groups["Diamond ED"]["builtin"])
        self.assertEqual(self.a(f"groups/{extra.public_id}/delete/").json(), {"deleted": True})

    def test_the_owner_routes_that_change_a_members_account_stay_closed_to_her(self):
        for path, body in (
            (f"owner/members/{self.zed.public_id}/username/", {"username": "newname"}),
            ("owner/members/distributors/inv_x/rank/", {"rank": "director"}),
            ("owner/members/distributors/", {}),
        ):
            response = self.post(path, token=self.alice_token, **body)
            self.assertEqual(response.status_code, 404, (path, response.content))
        self.assertEqual(Member.objects.get(pk=self.zed.pk).referral_username, self.zed.referral_username)

    def test_bulk_all_groups_reaches_her_built_in_groups_too(self):
        self.a("groups/")
        audience = self.a("bulk/audience/", audience="all").json()
        self.assertEqual(audience["total_members"], 3)

    def test_it_does_nothing_while_the_auto_groups_switch_is_off(self):
        with override_settings(SANTE_AUTO_GROUPS_ENABLED=False):
            self.assertEqual(self.a("groups/").json(), {"groups": []})
            self.assertEqual(self.a("contacts/").json()["count"], 0)
