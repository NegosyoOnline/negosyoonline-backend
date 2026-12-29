"""SMS campaigns in test mode: who is chosen, and that nothing is ever sent."""
import threading
from unittest import mock, skipUnless

from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.fraternity import gates, sms_campaigns
from apps.fraternity.models import (
    ADMIN, SUSPENDED, FraternityAudit, FraternityProfile, FraternitySmsCampaign, FraternitySmsRecipient,
)
from apps.inquiries.models import InquirySmsOptOut
from apps.members import services
from apps.members.models import FRATERNITY_CLAIM, PENDING, VERIFIED, Member
from apps.notifications.models import SmsMessage, StoreBulkBatch

from .base import NOT_FOUND, FraternityTestCase, make_fraternity

ADMIN_ROUTES = ("admin/sms/status/", "admin/sms/preview/", "admin/sms/send/", "admin/sms/campaigns/",
                "admin/sms/campaigns/open/")
TEXT = "Reunion on Saturday at 6 PM. See you there."
NONE = dict.fromkeys(sms_campaigns.LEFT_OUT, 0)


class SmsTestCase(FraternityTestCase):
    def setUp(self):
        super().setUp()
        self.boss = self.admin()  # not opted in

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def opted(self, **kwargs):
        return self.person(sms_opt_in=True, **kwargs)

    def preview(self, **body):
        return self.ok(self.as_(self.boss, "admin/sms/preview/", **{"text": TEXT, "audience": "all", **body}))

    def send(self, expected, request_id="req-1", **body):
        return self.as_(self.boss, "admin/sms/send/", **{
            "text": TEXT, "audience": "all", "request_id": request_id, "expected_count": expected,
            "confirm": True, **body})

    def assert_nothing_sent(self):
        self.assertFalse(SmsMessage.objects.exists())
        self.assertFalse(StoreBulkBatch.objects.exists())


class SelectionTests(SmsTestCase):
    def test_status_is_test_and_cannot_go_live(self):
        for live in (False, True):
            with override_settings(FRATERNITY_SMS_LIVE_ENABLED=live):
                found = self.ok(self.as_(self.boss, "admin/sms/status/"))
                self.assertEqual((found["mode"], found["can_live"]), ("test", False))
                self.assertTrue(found["reason"])

    def test_every_left_out_reason_is_counted_once_per_person(self):
        chosen = self.opted()
        FraternityProfile.objects.filter(pk=self.opted().pk).update(status=SUSPENDED)
        Member.objects.filter(pk=self.opted().member_id).update(deactivated_at=timezone.now())
        self.person()
        self.opted(verified=False)
        Member.objects.filter(pk=self.opted().member_id).update(mobile="+14155550100")
        stopped = self.opted()
        InquirySmsOptOut.objects.create(site=self.site, mobile=stopped.member.mobile)
        InquirySmsOptOut.objects.create(site=self.other_site, mobile=chosen.member.mobile)  # theirs, not ours
        self.opted(site=self.other_site)
        found = self.preview(text=f"  {TEXT}  ")
        self.assertEqual(found, {
            "will_send": 1, "text": TEXT, "length": len(TEXT),
            "left_out": {"suspended": 2, "not_opted_in": 2, "no_confirmed_mobile": 1, "not_philippine": 1,
                         "opted_out": 1, "duplicate": 0}})
        self.assert_nothing_sent()
        self.assertFalse(FraternitySmsCampaign.objects.exists())

    def test_a_repeated_number_is_counted_once(self):
        # One site cannot hold two members with one mobile, so the rule is checked on the rows themselves.
        first, second = self.opted(), self.opted()
        second.member.mobile = first.member.mobile
        chosen, left_out = sms_campaigns.split([first, second], set())
        self.assertEqual(chosen, [first])
        self.assertEqual(left_out, {**NONE, "duplicate": 1})

    def test_chosen_batches_only(self):
        self.opted(batch=1)
        self.opted(batch=35)
        self.opted(batch=20)
        self.assertEqual(self.preview(audience="batches", batches=[35, 1, 1])["will_send"], 2)
        self.assertEqual(self.preview()["will_send"], 3)

    def test_bad_batches_and_texts_are_refused(self):
        for body, field in (
            ({"audience": "batches", "batches": [0]}, "batches"),
            ({"audience": "batches", "batches": [36]}, "batches"),
            ({"audience": "batches", "batches": []}, "batches"),
            ({"audience": "batches"}, "batches"),
            ({"audience": "all", "batches": [1]}, "batches"),
            ({"text": "   "}, "text"),
            ({"text": "x" * 161}, "text"),
            ({"text": "Go to example.com now"}, "text"),
            ({"text": "Hello {first_name}"}, "text"),
        ):
            for path, extra in (("admin/sms/preview/", {}),
                                ("admin/sms/send/", {"request_id": "r", "expected_count": 0, "confirm": True})):
                response = self.as_(self.boss, path, **{"text": TEXT, "audience": "all", **body, **extra})
                self.assert_error(response, 400, "invalid_request")
                self.assertIn(field, response.json()["error"]["fields"], (path, body))
        for body in ({"audience": "everyone"}, {"audience": "batches", "batches": ["1"]}, {"extra": 1}):
            self.assert_error(
                self.as_(self.boss, "admin/sms/preview/", **{"text": TEXT, "audience": "all", **body}),
                400, "invalid_request")
        self.assertEqual(self.preview(text="x" * 160)["length"], 160)


class SendTests(SmsTestCase):
    def test_a_test_send_records_masked_rows_and_sends_nothing_even_with_live_on(self):
        member, other = self.opted(batch=2), self.opted(batch=3)
        with override_settings(FRATERNITY_SMS_LIVE_ENABLED=True), \
                mock.patch("apps.notifications.services.send_sms", create=True) as send_sms:
            found = self.ok(self.send(2))["campaign"]
        send_sms.assert_not_called()
        self.assert_nothing_sent()
        self.assertEqual(
            (found["mode"], found["state"], found["text"], found["audience"], found["batches"],
             found["author_name"]),
            ("test", "test_not_sent", TEXT, "all", [], "Sample Admin"))
        self.assertEqual(found["counts"], {"test_not_sent": 2, **NONE, "not_opted_in": 1})
        opened = self.ok(self.as_(self.boss, "admin/sms/campaigns/open/", id=found["id"]))
        rows = opened["recipients"]["items"]
        self.assertEqual([r["state"] for r in rows], ["test_not_sent"] * 2)
        self.assertEqual(rows[0]["number"], f"{member.member.mobile[:6]}***{member.member.mobile[-4:]}")
        for profile in (member, other):
            self.assertNotIn(profile.member.mobile, str(opened))
            self.assertNotIn(profile.member.mobile, str(list(FraternitySmsRecipient.objects.values())))
        entry = FraternityAudit.objects.get(site=self.site, action="sms_test_recorded")
        self.assertEqual((entry.target, entry.detail), (found["id"], {"recipients": 2}))
        listed = self.ok(self.as_(self.boss, "admin/sms/campaigns/"))
        self.assertEqual((listed["total"], listed["items"][0]["id"]), (1, found["id"]))

    def test_confirm_and_count_are_required(self):
        self.opted()
        self.assert_error(self.send(1, confirm=False), 400, "invalid_request")
        self.assert_error(self.send(2), 409, "count_changed")
        self.assert_error(
            self.as_(self.boss, "admin/sms/send/", text=TEXT, audience="all", expected_count=1, confirm=True),
            400, "invalid_request")
        self.assert_error(self.send(0, audience="batches", batches=[9]), 409, "no_recipients")
        self.assertFalse(FraternitySmsCampaign.objects.exists())
        self.assertFalse(FraternityAudit.objects.exists())

    def test_the_same_request_id_answers_the_first_campaign(self):
        self.opted()
        first = self.ok(self.send(1))["campaign"]
        self.opted()  # the count has changed, but this is the same request
        again = self.ok(self.send(1, text="Another text"))["campaign"]
        self.assertEqual(again, first)
        self.assertEqual(FraternitySmsCampaign.objects.count(), 1)
        self.assertEqual(FraternityAudit.objects.count(), 1)

    def test_request_ids_belong_to_one_site(self):
        self.opted()
        self.ok(self.send(1))
        rival = self.admin(self.other_site, sms_opt_in=True)
        found = self.ok(self.as_(
            rival, "admin/sms/send/", text="Ours", audience="all", request_id="req-1", expected_count=1,
            confirm=True))["campaign"]
        self.assertEqual(found["text"], "Ours")
        self.assertEqual(FraternitySmsCampaign.objects.count(), 2)


class SmsAccessTests(SmsTestCase):
    body = {"admin/sms/preview/": {"text": TEXT, "audience": "all"},
            "admin/sms/send/": {"text": TEXT, "audience": "all", "request_id": "r", "expected_count": 1,
                                "confirm": True}}

    def test_members_get_404_and_suspended_admins_are_signed_out(self):
        member = self.opted()
        for path in ADMIN_ROUTES:
            response = self.as_(member, path, **self.body.get(path, {}))
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        token = self.token(self.boss)
        FraternityProfile.objects.filter(pk=self.boss.pk).update(status=SUSPENDED)
        for path in ADMIN_ROUTES:
            self.assert_error(self.post(path, token=token, **self.body.get(path, {})), 401, "signed_out")

    def test_another_sites_campaign_is_404(self):
        theirs = FraternitySmsCampaign.objects.create(
            site=self.other_site, text="Theirs", audience="all", state="test_not_sent", request_id="x")
        response = self.as_(self.boss, "admin/sms/campaigns/open/", id=theirs.public_id)
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual(self.ok(self.as_(self.boss, "admin/sms/campaigns/"))["total"], 0)


@skipUnless(connection.vendor == "postgresql", "needs two real connections")
@override_settings(
    MEMBERS_ENABLED=True, FRATERNITY_ENABLED=True, BILLING_ENABLED=True, SITE_PARENT_HOST="negosyotest.com")
class SendRaceTests(TransactionTestCase):
    def test_the_same_request_arriving_together_makes_one_campaign(self):
        site = make_fraternity("smsrace@example.test", "sms-race", "Race Clan")
        member = services.create_member(
            site, full_name="Sample Racer", email="racer@example.test", mobile="09171230000",
            source=FRATERNITY_CLAIM, email_state=PENDING)
        Member.objects.filter(pk=member.pk).update(mobile_state=VERIFIED)
        profile = FraternityProfile.objects.create(
            site=site, member=member, first_name="Sample", last_name="Racer", batch=1, sms_opt_in=True,
            role=ADMIN)
        gate = gates.Gate(site=site, profile=profile, session=None, token="")
        barrier, errors, made = threading.Barrier(4), [], []

        def run():
            try:
                barrier.wait(timeout=10)
                made.append(sms_campaigns.send_test(
                    gate, request_id="same", text=TEXT, audience="all", batches=[],
                    expected_count=1).public_id)
            except Exception as error:  # noqa: BLE001 - reported by the assertion below
                errors.append(repr(error))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(made)), 1)
        self.assertEqual(FraternitySmsCampaign.objects.count(), 1)
        self.assertEqual(FraternitySmsRecipient.objects.count(), 1)
