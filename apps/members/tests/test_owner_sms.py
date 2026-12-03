"""S4 (ClickUp z8uq9mpued): the store owner's Store SMS routes of the Santé Dashboard,
/storefront/v1/member/owner/inquiries/sms/bulk/... They must give the dash's answers, behind the S0 owner gate,
as the site's Account, for the store's own batches and contacts only. No real text is sent: the gateway is the
test fake and the phone is the test phone. Every name and number is made up."""
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.inbox.models import Contact, ContactGroup
from apps.inquiries import store_bulk, store_bulk_schedule
from apps.inquiries.tests import test_store_bulk_schedule as sched
from apps.inquiries.tests.test_store_bulk import DAY, NIGHT, NUMBERS, TEXT
from apps.members import retention as member_retention, sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.notifications.models import SmsMessage, StoreBulkBatch
from apps.sites.models import Site
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
BASE = "/storefront/v1/member/owner/inquiries/sms/bulk/"
VIA = "(Santé Dashboard)"
LATER = sched.LATER


@override_settings(MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET, BILLING_ENABLED=True)
class OwnerSmsCase(sched.ScheduleCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    def o(self, tail, token=None, host=HOST, **fields):
        body = {"host": host, "token": self.token if token is None else token, **fields}
        return self.client.post(BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def ben_owner(self):
        owner = new_member(self.ben_site, name="Ben Owner", email="benowner@buyer.test")
        link(self.ben_site, owner)
        return sessions.create_session(self.ben_site, owner)[1]

    def ben_batch(self, scheduled=False):
        """One batch of Ben's store, made with the dash."""
        if not Contact.objects.filter(site=self.ben_site).exists():
            self.group_contact(self.ben_site, "+639181000009", "Ben's contact")
        if scheduled:
            body = {"text": TEXT, "audience": "all", "scheduled_at": LATER, "idempotency_key": "key-ben-sched1"}
            response = self.send("post", f"{self.ben_base}sms/bulk/scheduled/", body, client=self.ben)
        else:
            body = {"text": TEXT, "audience": "all", "idempotency_key": "key-ben-batch1", "confirm": True}
            from apps.notifications.tests.base import make_phone
            make_phone("ben-line", "token-ben-line", site=self.ben_site)
            response = self.send("post", f"{self.ben_base}sms/bulk/batches/", body, client=self.ben)
        self.assertIn(response.status_code, (200, 201), response.content)
        return response.json()["id"]

    def code(self, response):
        return response.status_code, response.json().get("error", {}).get("code")

    def ended(self):
        """One text sent, then the store put on hold: two are not sent because the batch ended."""
        body = self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-end1", confirm=True).json()
        self.feed()
        self.hand_in()
        Site.objects.filter(pk=self.site.pk).update(operator_hold=True)
        self.feed()
        Site.objects.filter(pk=self.site.pk).update(operator_hold=False)
        batch = StoreBulkBatch.objects.get(public_id=body["id"])
        self.assertEqual((batch.state, batch.end_reason, batch.sent, batch.not_sent), ("ended", "site_held", 1, 2))
        return batch


class GateTests(OwnerSmsCase):
    def routes(self):
        k = {"text": TEXT, "idempotency_key": "key-gate-0001"}
        bid = "sbk_" + "ab" * 12
        return [
            ("status/", {}), ("audience/", {"audience": "all"}), ("preview/", {"text": TEXT}), ("test/", k),
            ("batches/", {}), ("batches/create/", {**k, "audience": "all", "confirm": True}),
            (f"batches/{bid}/", {}), (f"batches/{bid}/stop/", {}), (f"batches/{bid}/continue/", {}),
            ("scheduled/", {}), ("scheduled/create/", {**k, "audience": "all", "scheduled_at": LATER}),
            (f"scheduled/{bid}/", {}), (f"scheduled/{bid}/update/", {"text": "Hi"}), (f"scheduled/{bid}/cancel/", {}),
        ]

    def assert_closed(self, response, label):
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), label)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        routes = self.routes()
        ben_token = self.ben_owner()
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
        self.assertFalse(StoreBulkBatch.objects.exists())
        self.assertFalse(self.records().exists())

    def test_the_server_credential_is_required(self):
        response = self.client.post(BASE + "status/", {"host": HOST, "token": self.token},
                                    content_type="application/json", secure=True)
        self.assertEqual(response.status_code, 401)

    def test_unknown_body_keys_are_refused_and_required_fields_for_the_owner_only(self):
        for tail, fields in self.routes():
            with self.subTest(route=tail):
                response = self.o(tail, surprise="x", **fields)
                self.assertEqual(self.code(response), (400, "invalid_request"), tail)
        mine = self.o("batches/create/")
        self.assertEqual(self.code(mine), (400, "invalid_request"))
        self.assertEqual(sorted(mine.json()["error"]["fields"]), ["idempotency_key", "text"])
        mine = self.o("scheduled/create/")
        self.assertEqual(sorted(mine.json()["error"]["fields"]), ["idempotency_key", "scheduled_at", "text"])
        self.assertEqual(sorted(self.o("test/").json()["error"]["fields"]), ["idempotency_key", "text"])
        self.assertEqual(sorted(self.o("preview/").json()["error"]["fields"]), ["text"])
        self.assert_closed(self.o("batches/create/", token="nope"), "stranger")  # the gate first
        self.assertFalse(StoreBulkBatch.objects.exists())

    def test_a_switch_that_is_off_answers_404_and_billing_only_403(self):
        for name in ("STORE_BULK_SMS_ENABLED", "INQUIRY_SMS_ENABLED", "SMS_GATEWAY_ENABLED", "SMS_SITE_LINES_ENABLED",
                     "INQUIRIES_ENABLED"):
            with self.subTest(name), override_settings(**{name: False}):
                for tail, fields in self.routes():
                    self.assertEqual(self.o(tail, **fields).status_code, 404, (name, tail))
        self.assertEqual(self.o("status/").status_code, 200)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            for tail, fields in self.routes():
                response = self.o(tail, **fields)
                self.assertEqual(self.code(response), (403, "billing_only"), tail)
            self.assertEqual(self.o("status/", token="nope").status_code, 404)  # the gate first
        self.assertFalse(StoreBulkBatch.objects.exists())

    def test_a_signed_in_dash_session_is_not_an_owner_session(self):
        self.assertEqual(self.o("status/", token=self.buyer_token).status_code, 404)


class ReadParityTests(OwnerSmsCase):
    def same(self, tail, dash_url, **fields):
        mine = self.o(tail, **fields)
        theirs = self.get(dash_url)
        self.assertEqual((mine.status_code, mine.json()), (theirs.status_code, theirs.json()), tail)
        self.assertEqual(mine["Cache-Control"], "no-store")

    def test_status_audience_preview_and_lists_are_the_dash_answers(self):
        self.same("status/", self.root + "status/")
        mine = self.o("audience/", audience="all")
        theirs = self.send("post", self.root + "audience/", {"audience": "all"})
        self.assertEqual((mine.status_code, mine.json()), (200, theirs.json()))
        self.assertEqual(mine.json()["will_send"], 3)
        mine = self.o("preview/", text=TEXT)
        self.assertEqual((mine.status_code, mine.json()), (200, self.preview().json()))
        self.start()
        batch = StoreBulkBatch.objects.get()
        self.same("batches/", self.root + "batches/")
        self.same(f"batches/{batch.public_id}/", f"{self.root}batches/{batch.public_id}/")
        self.same(f"batches/{batch.public_id}/", f"{self.root}batches/{batch.public_id}/?limit=2", limit=2)
        self.same("scheduled/", self.sroot)
        made = self.make(key="key-sched-0007")
        self.same("scheduled/", self.sroot)
        self.same(f"scheduled/{made.public_id}/", f"{self.sroot}{made.public_id}/")
        self.assertEqual(len(self.o("scheduled/").json()["items"]), 1)

    def test_the_dash_refusals_pass_through(self):
        for value in ("promo", "", "ALL"):
            self.assertEqual(self.code(self.o("audience/", audience=value)), (400, "invalid_audience"))
        self.assertEqual(self.code(self.o("audience/")), (400, "invalid_audience"))
        self.assertEqual(self.o("batches/", cursor="bad!").status_code, 422)
        self.assertEqual(self.o("batches/sbk_missing/").status_code, 404)
        self.assertEqual(self.o("batches/create/", text="See https://x.example", audience="all", idempotency_key="key-link-0001",
                                confirm=True).status_code, 422)
        self.assertEqual(self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-conf-0001").status_code, 422)
        self.assertEqual(self.o("batches/create/", text=TEXT, audience="all", idempotency_key="short",
                                confirm=True).status_code, 422)
        self.assertEqual(self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-neg-00001",
                                confirm=True, expected_count=-1).status_code, 422)
        self.assertFalse(StoreBulkBatch.objects.exists())


class WriteParityTests(OwnerSmsCase):
    def test_test_send_goes_to_the_account_mobile_only(self):
        mine = self.o("test/", text=TEXT, idempotency_key="key-test-0001")
        self.assertEqual((mine.status_code, mine.json()), (200, {"state": "queued", "repeated": False}))
        again = self.o("test/", text=TEXT, idempotency_key="key-test-0001")
        self.assertEqual(again.json(), {"state": "queued", "repeated": True})
        self.assertEqual(self.test(key="key-test-0002").json(), {"state": "queued", "repeated": False})  # the dash alike
        sent = SmsMessage.objects.filter(category="storebulk")
        self.assertEqual(sent.count(), 2)
        self.assertEqual({m.recipient for m in sent}, {"+639175550000"})  # the account's own mobile (OWN_MOBILE)

    def test_confirm_stop_continue_work_as_the_dash(self):
        response = self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0001", confirm=True)
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["state"], body["size"], body["audience"], body["text"]), ("waiting", 3, "all", TEXT))
        self.assertEqual(response["Cache-Control"], "no-store")
        again = self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0001", confirm=True)
        self.assertEqual((again.status_code, again.json()["id"]), (200, body["id"]))
        self.assertEqual(self.code(self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0002",
                                          confirm=True)), (409, "batch_running"))
        self.assertEqual(self.code(self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0003",
                                          confirm=True, expected_count=1)), (409, "batch_running"))
        batch = StoreBulkBatch.objects.get(public_id=body["id"])
        self.assertEqual(batch.created_by, self.account)  # the site's Account is the actor
        stopped = self.o(f"batches/{batch.public_id}/stop/")
        self.assertEqual((stopped.status_code, stopped.json()["state"]), (200, "stopped"))
        self.assertEqual(self.code(self.o(f"batches/{batch.public_id}/stop/")), (409, "not_running"))
        self.assertEqual(self.code(self.o(f"batches/{batch.public_id}/continue/")), (409, "not_ended"))

    def test_continue_sends_the_rest_as_the_dash(self):
        batch = self.ended()
        back = self.o(f"batches/{batch.public_id}/continue/")
        self.assertEqual((back.status_code, back.json()["state"], back.json()["waiting"]), (200, "waiting", 2), back.content)
        self.pump(3)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.sent, batch.not_sent), ("finished", 3, 0))
        self.assertEqual([r.recipient for r in self.records()], NUMBERS)

    def test_a_changed_count_and_an_empty_audience_are_the_dash_refusals(self):
        response = self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0004", confirm=True,
                          expected_count=2)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], {"code": "audience_changed", "message": mock.ANY, "will_send": 3})
        Contact.objects.filter(site=self.site).delete()
        self.assertEqual(self.code(self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0005",
                                          confirm=True)), (409, "empty_audience"))

    def test_the_six_am_window_and_the_opt_outs_are_unchanged(self):
        from apps.inquiries.models import InquirySmsOptOut
        InquirySmsOptOut.objects.create(site=self.site, mobile=NUMBERS[0])
        body = self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-owner-0006", confirm=True).json()
        self.assertEqual((body["size"], body["left_out"]["opted_out"]), (2, 1))
        self.feed(NIGHT)
        self.assertFalse(self.records().exists())  # outside 06:00 to 22:00 nothing leaves the phone
        self.feed(DAY)
        self.assertEqual([r.recipient for r in self.records()], NUMBERS[1:2])

    def test_scheduling_works_as_the_dash_and_the_window_rules_apply(self):
        mine = self.o("scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-sched-0100")
        self.assertEqual(mine.status_code, 201, mine.content)
        self.assertEqual((mine.json()["state"], mine.json()["size"]), ("scheduled", 3))
        again = self.o("scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-sched-0100")
        self.assertEqual((again.status_code, again.json()["id"]), (200, mine.json()["id"]))
        for at, code in (("2026-11-25T22:00:00+08:00", "outside_window"), ("2026-11-24T09:09:00+08:00", "too_soon"),
                         ("soon", "invalid")):
            response = self.o("scheduled/create/", text=TEXT, audience="all", scheduled_at=at, idempotency_key="key-sched-0101")
            self.assertEqual(self.code(response), (422, code), at)
        batch_id = mine.json()["id"]
        edited = self.o(f"scheduled/{batch_id}/update/", text="New text.", scheduled_at="2026-11-25T11:00:00+08:00")
        self.assertEqual((edited.status_code, edited.json()["text"]), (200, "New text."))
        self.assertEqual(self.code(self.o(f"scheduled/{batch_id}/update/", text=None, scheduled_at="2026-11-25T23:00:00+08:00")),
                         (422, "outside_window"))
        kept = self.o(f"scheduled/{batch_id}/update/", text=None)  # null text is "not sent", as the dash PATCH
        self.assertEqual(kept.json()["text"], "New text.")
        cancelled = self.o(f"scheduled/{batch_id}/cancel/")
        self.assertEqual((cancelled.status_code, cancelled.json()["state"]), (200, "cancelled"))
        self.assertEqual(self.o(f"scheduled/{batch_id}/cancel/").json()["state"], "cancelled")
        self.assertEqual(self.code(self.o(f"scheduled/{batch_id}/update/", text="x")), (409, "already_started"))

    def test_the_dash_edit_still_works_after_the_glue_was_extracted(self):
        made = self.make()
        response = self.send("patch", f"{self.sroot}{made.public_id}/", {"text": "From the dash."})
        self.assertEqual((response.status_code, response.json()["text"]), (200, "From the dash."))
        self.assertEqual(self.send("post", f"{self.sroot}{made.public_id}/cancel/").json()["state"], "cancelled")


class PickAndIsolationTests(OwnerSmsCase):
    def test_another_sites_ids_and_distributor_batches_are_404(self):
        batch_id, sched_id = self.ben_batch(), self.ben_batch(scheduled=True)
        for tail in (f"batches/{batch_id}/", f"batches/{batch_id}/stop/", f"batches/{batch_id}/continue/",
                     f"scheduled/{sched_id}/", f"scheduled/{sched_id}/update/", f"scheduled/{sched_id}/cancel/",
                     f"batches/{sched_id}/", f"scheduled/{batch_id}/"):
            with self.subTest(tail=tail):
                self.assertEqual(self.o(tail).status_code, 404)
        self.assertEqual(StoreBulkBatch.objects.get(public_id=batch_id).state, "waiting")
        self.assertEqual(StoreBulkBatch.objects.get(public_id=sched_id).state, "scheduled")
        self.assertEqual(self.o("batches/")["Cache-Control"], "no-store")
        self.assertEqual(self.o("batches/").json()["items"], [])  # none of Ben's in the list
        self.assertEqual(self.o("scheduled/").json()["items"], [])

    def test_a_distributors_batch_is_never_reached(self):
        dist = new_member(self.site, name="Dina Dist", email="dina@buyer.test")
        Member.objects.filter(pk=dist.pk).update(membership_type="distributor")
        batch = StoreBulkBatch.objects.create(site=self.site, member=dist, request_id="dist-key-1", text=TEXT, audience="all",
                                              size=1, state="waiting")
        sched_batch = StoreBulkBatch.objects.create(
            site=self.site, member=dist, request_id="dist-key-2", text=TEXT, audience="all", size=1, state="scheduled",
            scheduled_at=sched.LATER_AT)
        for tail in (f"batches/{batch.public_id}/", f"batches/{batch.public_id}/stop/", f"batches/{batch.public_id}/continue/",
                     f"scheduled/{sched_batch.public_id}/", f"scheduled/{sched_batch.public_id}/cancel/",
                     f"scheduled/{sched_batch.public_id}/update/"):
            self.assertEqual(self.o(tail).status_code, 404, tail)
        self.assertEqual(self.o("batches/").json()["items"], [])
        self.assertEqual(self.o("scheduled/").json()["items"], [])

    def test_only_the_stores_own_groups_and_contacts_can_be_picked(self):
        mine = ContactGroup.objects.create(owner_kind="site", site=self.site, name="VIP")
        mine_contact = Contact.objects.create(owner_kind="site", site=self.site, first_name="Vi", mobile="+639171000050",
                                              created_by_account=self.account)
        mine_contact.groups.add(mine)
        ben_group = ContactGroup.objects.create(owner_kind="site", site=self.ben_site, name="Ben VIP")
        ben_contact = Contact.objects.create(owner_kind="site", site=self.ben_site, first_name="Bo", mobile="+639181000051",
                                             created_by_account=self.account)
        dist_group = ContactGroup.objects.create(owner_kind="member", site=self.site, member=self.owner, name="My own list")
        dist_contact = Contact.objects.create(owner_kind="member", site=self.site, member=self.owner, first_name="Di", mobile="+639171000052")
        dist_contact.groups.add(dist_group)
        acct_group = ContactGroup.objects.create(owner_kind="account", account=self.account, name="Account list")
        ok = self.o("audience/", audience="pick", groups=[mine.public_id])
        self.assertEqual((ok.status_code, ok.json()["will_send"]), (200, 1))
        ok = self.o("audience/", audience="pick", contacts=[mine_contact.public_id], groups=[mine.public_id])
        self.assertEqual(ok.json()["will_send"], 1)
        for label, fields in {
            "another site's group": {"groups": [ben_group.public_id]},
            "another site's contact": {"contacts": [ben_contact.public_id]},
            "the owner's own group": {"groups": [dist_group.public_id]},
            "the owner's own contact": {"contacts": [dist_contact.public_id]},
            "the account's own group": {"groups": [acct_group.public_id]},
            "an unknown id": {"groups": ["grp_" + "00" * 12]},
        }.items():
            for tail, extra in (("audience/", {}), ("batches/create/", {"text": TEXT, "idempotency_key": "key-pick-0001", "confirm": True}),
                                ("scheduled/create/", {"text": TEXT, "idempotency_key": "key-pick-0002", "scheduled_at": LATER})):
                with self.subTest(label=label, route=tail):
                    response = self.o(tail, audience="pick", **fields, **extra)
                    self.assertEqual(self.code(response), (400, "invalid_audience"), response.content)
        self.assertFalse(StoreBulkBatch.objects.exists())
        # a pick batch from the owner texts only the store's contacts
        made = self.o("batches/create/", text=TEXT, audience="pick", groups=[mine.public_id], idempotency_key="key-pick-0003",
                      confirm=True)
        self.assertEqual((made.status_code, made.json()["size"]), (201, 1))

    def test_all_groups_never_reads_the_owners_distributor_contacts(self):
        dist_group = ContactGroup.objects.create(owner_kind="member", site=self.site, member=self.owner, name="My own list")
        Contact.objects.create(owner_kind="member", site=self.site, member=self.owner, first_name="Di", mobile="+639171000052").groups.add(dist_group)
        self.assertEqual(self.o("audience/", audience="all").json()["total_members"], 3)


class AuditTests(OwnerSmsCase):
    def events(self, name):
        return list(AccountAuditEvent.objects.filter(event=name))

    def test_owner_calls_carry_the_label_and_dash_calls_do_not(self):
        self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-audit-0001", confirm=True)
        (event,) = self.events("store_bulk_confirmed")
        self.assertEqual((event.detail["via"], event.account_id), (VIA, self.account.pk))
        dump = str(event.detail)
        for secret in (TEXT, *NUMBERS, "+639", "Olive"):
            self.assertNotIn(secret, dump)
        batch = StoreBulkBatch.objects.get()
        self.o(f"batches/{batch.public_id}/stop/")
        (stopped,) = self.events("store_bulk_stopped")
        self.assertEqual(stopped.detail["via"], VIA)
        self.assertEqual(self.events("store_bulk_continued"), [])
        batch.delete()
        batch = self.ended()
        self.assertEqual(self.o(f"batches/{batch.public_id}/continue/").status_code, 200)
        (cont,) = self.events("store_bulk_continued")
        self.assertEqual(cont.detail["via"], VIA)
        made = self.o("scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-audit-0002")
        # one batch is active, so the schedule is still allowed (a schedule only needs the count)
        self.assertEqual(made.status_code, 201, made.content)
        bid = made.json()["id"]
        self.o(f"scheduled/{bid}/update/", text="Changed.")
        self.o(f"scheduled/{bid}/cancel/")
        for name in ("store_bulk_scheduled", "store_bulk_schedule_edited", "store_bulk_schedule_cancelled"):
            (event,) = self.events(name)
            self.assertEqual(event.detail["via"], VIA, name)

    def test_the_dash_calls_have_no_label(self):
        self.start()
        made = self.make()
        self.send("patch", f"{self.sroot}{made.public_id}/", {"text": "Edit."})
        self.send("post", f"{self.sroot}{made.public_id}/cancel/")
        batch = StoreBulkBatch.objects.exclude(scheduled_at__isnull=False).get()
        self.send("post", f"{self.root}batches/{batch.public_id}/stop/")
        self.send("post", f"{self.root}batches/{batch.public_id}/continue/")
        events = AccountAuditEvent.objects.filter(event__startswith="store_bulk_")
        self.assertTrue(events.exists())
        for event in events:
            self.assertNotIn("via", event.detail, event.event)

    def test_the_runner_adds_no_label(self):
        self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-audit-0003", confirm=True)
        self.pump(3)
        (ended,) = self.events("store_bulk_ended")
        self.assertNotIn("via", ended.detail)


class NoStoreTests(OwnerSmsCase):
    def test_every_answer_is_no_store(self):
        made = self.o("batches/create/", text=TEXT, audience="all", idempotency_key="key-ns-00001", confirm=True)
        sched_made = self.o("scheduled/create/", text=TEXT, audience="all", scheduled_at=LATER, idempotency_key="key-ns-00002")
        bid, sid = made.json()["id"], sched_made.json()["id"]
        for tail, fields in [("status/", {}), ("audience/", {"audience": "all"}), ("preview/", {"text": TEXT}),
                             ("test/", {"text": TEXT, "idempotency_key": "key-ns-00003"}), ("batches/", {}),
                             (f"batches/{bid}/", {}), (f"batches/{bid}/stop/", {}), (f"batches/{bid}/continue/", {}),
                             ("scheduled/", {}), (f"scheduled/{sid}/", {}), (f"scheduled/{sid}/update/", {"text": "Hi."}),
                             (f"scheduled/{sid}/cancel/", {})]:
            response = self.o(tail, **fields)
            self.assertEqual(response["Cache-Control"], "no-store", tail)
        self.assertEqual(made["Cache-Control"], "no-store")
