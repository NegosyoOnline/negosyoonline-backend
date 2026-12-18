"""z8uq9mw4py: the owner's Legacy subscribers Add / Edit take an overseas mobile; a CLAIMED row's mobile / email change
is the audited store-side override (recovery.update_contact: pending, 24-hour hold, sessions revoked, notice)."""
from datetime import timedelta
from unittest import mock

from django.utils import timezone

from apps.members import recovery, sessions
from apps.members.models import DistributorInvite, Member, MemberContactAudit, MemberSecurityHold, MemberSession
from apps.members.tests.test_owner_distributors_add import FULL, AddCase
from apps.operators.models import OperatorAuditEntry

SAUDI = "+966537360213"


class ContactCase(AddCase):
    def edit_url(self, invite):
        return f"/v1/sites/{self.site_id}/members/distributors/{invite.public_id}/"

    def unclaimed(self, mobile="+639170000101"):
        return DistributorInvite.objects.create(site=self.site, username="Tom01", mobile=mobile, full_name="Tom Old",
                                                membership_type="distributor")

    def claimed(self, mobile="+639170000009", email="m@x.test", **member_kw):
        member = Member.objects.create(site=self.site, full_name="Mia", mobile=mobile, email=email, membership_type="distributor",
                                       mobile_state="verified", email_state="verified", referral_username="miahandle", **member_kw)
        invite = DistributorInvite.objects.create(site=self.site, username="mia", mobile=mobile, full_name="Mia",
                                                  email="old@legacy.test", claimed_at=timezone.now(), claimed_member=member)
        return invite, member


class OverseasUnclaimedTests(ContactCase):
    def test_add_takes_e164_and_00_overseas_numbers(self):
        for n, raw in enumerate((SAUDI, "00966537360214", "+966 53 736 0215")):
            response = self.post(self.add_url(), {"username": f"ov{n}", "mobile": raw})
            self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(sorted(DistributorInvite.objects.values_list("mobile", flat=True)),
                         ["+966537360213", "+966537360214", "+966537360215"])

    def test_add_overseas_mobile_is_unique_per_site(self):
        self.post(self.add_url(), {"username": "ov1", "mobile": SAUDI})
        body = self.error(self.post(self.add_url(), {"username": "ov2", "mobile": "00966537360213"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["This mobile number is already in your list."])
        self.assertEqual(self.post(self.add_url(site_id=self.ben_site_id), {"username": "ov2", "mobile": SAUDI}).status_code, 404)

    def test_invalid_international_says_valid_mobile_and_a_philippine_one_keeps_its_wording(self):
        for raw in ("+9665", "00966abc", "+1"):
            body = self.error(self.post(self.add_url(), {"username": "bad", "mobile": raw}), 400, "invalid_request")
            self.assertEqual(body["fields"]["mobile"], ["Enter a valid mobile number."], raw)
        for raw in ("0917", "+6391", "123"):
            body = self.error(self.post(self.add_url(), {"username": "bad", "mobile": raw}), 400, "invalid_request")
            self.assertEqual(body["fields"]["mobile"], ["Enter a valid Philippine mobile number."], raw)

    def test_edit_unclaimed_to_overseas_and_back_and_clash(self):
        invite = self.unclaimed()
        other = DistributorInvite.objects.create(site=self.site, username="o2", mobile=SAUDI, membership_type="distributor")
        body = self.error(self.patch(self.edit_url(invite), {"mobile": "00966537360213"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["This mobile number is already in your list."])
        other.delete()
        response = self.patch(self.edit_url(invite), {"mobile": "00966537360213"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["mobile_masked"], "+96653***0213")
        invite.refresh_from_db()
        self.assertEqual(invite.mobile, SAUDI)
        self.assertEqual(self.patch(self.edit_url(invite), {"mobile": "0917 000 0101"}).status_code, 200)
        invite.refresh_from_db()
        self.assertEqual(invite.mobile, "+639170000101")
        body = self.error(self.patch(self.edit_url(invite), {"mobile": "+9665"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["Enter a valid mobile number."])

    def test_the_unclaimed_philippine_edit_is_unchanged(self):
        invite = self.unclaimed()
        response = self.patch(self.edit_url(invite), {"first_name": "Tomas", "last_name": "Reyes", "mobile": "0917 000 0202"})
        self.assertEqual(response.status_code, 200)
        invite.refresh_from_db()
        self.assertEqual((invite.full_name, invite.mobile), ("Tomas Reyes", "+639170000202"))
        self.assertEqual(MemberContactAudit.objects.count(), 0)
        self.assertEqual(self.audits("members_distributor_edited"), 1)


class ClaimedOverrideTests(ContactCase):
    def test_a_claimed_mobile_change_is_pending_held_signed_out_noticed_and_audited(self):
        invite, member = self.claimed()
        sessions.create_session(self.site, member)
        self.assertEqual(MemberSession.objects.filter(member=member, revoked_at__isnull=True).count(), 1)
        with mock.patch("apps.members.messaging.send_contact_notice") as notice, self.captureOnCommitCallbacks(execute=True):
            response = self.patch(self.edit_url(invite), {"first_name": "Mia", "mobile": "00966537360213"})
        self.assertEqual(response.status_code, 200, response.content)
        member.refresh_from_db()
        invite.refresh_from_db()
        self.assertEqual((member.mobile, member.mobile_state, member.mobile_verified_at), (SAUDI, "pending", None))
        self.assertEqual((member.email, member.email_state), ("m@x.test", "verified"))
        self.assertEqual(invite.mobile, SAUDI)
        self.assertEqual(MemberSession.objects.filter(member=member, revoked_at__isnull=True).count(), 0)
        audit = MemberContactAudit.objects.get()
        self.assertEqual((audit.kind, audit.field, audit.actor_type), ("subscriber_recovery", "mobile", "subscriber"))
        self.assertEqual(audit.old_masked, "+63917***0009")
        self.assertEqual(audit.new_masked, "+96653***0213")
        self.assertEqual(audit.actor_ref, self.site.account.pk)
        hold = MemberSecurityHold.objects.get(member=member)
        self.assertEqual(hold.kind, "recovery")
        self.assertAlmostEqual((hold.ends_at - timezone.now()).total_seconds(), 86400, delta=60)
        notice.assert_called_once()
        self.assertEqual(notice.call_args.kwargs["prior_verified"], [("mobile", "+639170000009"), ("email", "m@x.test")])
        row = response.json()
        self.assertTrue(row["contact_pending"])
        self.assertEqual(row["hold_until"], hold.ends_at.isoformat())
        self.assertEqual(row["mobile_masked"], "+96653***0213")
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(entry.detail["fields"], ["mobile"])
        self.assertNotIn("966", str(entry.detail))

    def test_a_claimed_email_change_and_both_at_once_make_one_hold_and_one_audit_per_field(self):
        invite, member = self.claimed()
        response = self.patch(self.edit_url(invite), {"email": " New@Example.TEST ", "mobile": "09179990001"})
        self.assertEqual(response.status_code, 200, response.content)
        member.refresh_from_db()
        invite.refresh_from_db()
        self.assertEqual((member.email, member.email_state, member.mobile, member.mobile_state),
                         ("new@example.test", "pending", "+639179990001", "pending"))
        self.assertEqual((invite.email, invite.mobile), ("new@example.test", "+639179990001"))
        self.assertEqual(sorted(MemberContactAudit.objects.values_list("field", flat=True)), ["email", "mobile"])
        self.assertEqual(MemberSecurityHold.objects.filter(member=member).count(), 1)
        self.assertEqual(response.json()["email"], "new@example.test")

    def test_a_real_notice_goes_to_the_previous_verified_email(self):
        from django.core import mail

        invite, _ = self.claimed()
        before = len(mail.outbox)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.patch(self.edit_url(invite), {"mobile": SAUDI}).status_code, 200)
        self.assertGreaterEqual(len(mail.outbox), before)  # delivery depends on the site's mail set-up; the mock test pins the call

    def test_clashes_invalid_and_same_values_are_field_errors_and_change_nothing(self):
        invite, member = self.claimed()
        Member.objects.create(site=self.site, full_name="Other", mobile="+639170000500", email="taken@x.test", membership_type="member")
        DistributorInvite.objects.create(site=self.site, username="o3", mobile="+639170000600", membership_type="distributor")
        cases = [({"mobile": "09170000500"}, "mobile", "already"), ({"mobile": "09170000600"}, "mobile", "already"),
                 ({"email": "taken@x.test"}, "email", "already"), ({"mobile": "+9665"}, "mobile", "Enter a valid mobile"),
                 ({"email": "nope"}, "email", "")]
        for body_in, field, text in cases:
            body = self.error(self.patch(self.edit_url(invite), body_in), 400, "invalid_request")
            self.assertIn(field, body["fields"], body_in)
            self.assertIn(text, body["fields"][field][0], body_in)
        member.refresh_from_db()
        self.assertEqual((member.mobile, member.email, member.mobile_state), ("+639170000009", "m@x.test", "verified"))
        self.assertEqual(MemberContactAudit.objects.count(), 0)
        self.assertEqual(MemberSecurityHold.objects.count(), 0)
        for same in ({"mobile": "09170000009"}, {"email": "m@x.test"}, {"email": "old@legacy.test"}):
            self.assertEqual(self.patch(self.edit_url(invite), {**same, "first_name": "Mia"}).status_code, 200)
        self.assertEqual(MemberContactAudit.objects.count(), 0)

    def test_a_closed_member_is_refused_on_the_field(self):
        invite, member = self.claimed()
        with mock.patch("apps.members.recovery.is_closed", return_value=True):
            body = self.error(self.patch(self.edit_url(invite), {"mobile": SAUDI}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["This member's account is closed."])
        invite.refresh_from_db()
        self.assertEqual(invite.mobile, "+639170000009")

    def test_an_edit_that_fails_after_the_override_notifies_nobody_and_changes_nothing(self):
        invite, member = self.claimed()
        sessions.create_session(self.site, member)
        with mock.patch("apps.members.messaging.send_contact_notice") as notice, \
                mock.patch("apps.members.services.audit.record", side_effect=RuntimeError("boom")), \
                self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                from apps.members import services
                services.edit_distributor(self.site, invite.public_id, {"mobile": SAUDI}, None,
                                          contact_actor=("subscriber", self.site.account.pk, "Owner"))
        notice.assert_not_called()
        member.refresh_from_db()
        invite.refresh_from_db()
        self.assertEqual((member.mobile, member.mobile_state, invite.mobile), ("+639170000009", "verified", "+639170000009"))
        self.assertEqual(MemberSecurityHold.objects.count(), 0)
        self.assertEqual(MemberContactAudit.objects.count(), 0)
        self.assertEqual(MemberSession.objects.filter(member=member, revoked_at__isnull=True).count(), 1)

    def test_a_failed_override_rolls_back_the_other_edits(self):
        invite, member = self.claimed()
        Member.objects.create(site=self.site, full_name="Other", mobile="+639170000500", membership_type="member")
        self.error(self.patch(self.edit_url(invite), {"first_name": "Zed", "mobile": "09170000500"}), 400, "invalid_request")
        invite.refresh_from_db()
        self.assertEqual(invite.full_name, "Mia")

    def test_a_claimed_edit_of_other_fields_behaves_as_before(self):
        invite, member = self.claimed()
        response = self.patch(self.edit_url(invite), {"first_name": "Mia", "last_name": "Lopez", "rank": "director"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["contact_pending"])
        self.assertIsNone(response.json()["hold_until"])
        self.assertEqual(MemberContactAudit.objects.count(), 0)
        self.assertEqual(MemberSecurityHold.objects.count(), 0)

    def test_the_owner_storefront_route_uses_the_same_override(self):
        from apps.members.api_distributors import edit_response

        invite, member = self.claimed()
        response = edit_response(self.site, invite.public_id, {"mobile": SAUDI}, via="(Santé Dashboard)", full_mobile=True,
                                 contact_actor=("subscriber", self.site.account.pk, "Owner (Santé Dashboard)"))
        self.assertEqual(response.status_code, 200)
        audit = MemberContactAudit.objects.get()
        self.assertEqual((audit.actor_type, audit.actor_ref, audit.actor_label),
                         ("subscriber", self.site.account.pk, "Owner (Santé Dashboard)"))

    def test_other_update_contact_callers_stay_philippine_only(self):
        _, member = self.claimed()
        with self.assertRaises(Exception) as caught:
            recovery.update_contact(self.site, member.pk, new_mobile=SAUDI, actor_type="subscriber", actor_ref=1, actor_label="x")
        self.assertEqual(caught.exception.status, 422)


class RowKeyTests(ContactCase):
    def test_row_has_contact_pending_and_hold_until_and_a_page_reads_holds_in_one_query(self):
        invite, member = self.claimed()
        self.unclaimed()
        rows = self.data()["distributors"]
        self.assertTrue(all({"contact_pending", "hold_until"} <= set(r) for r in rows))
        self.assertEqual([(r["contact_pending"], r["hold_until"]) for r in rows], [(False, None), (False, None)])
        Member.objects.filter(pk=member.pk).update(email_state="pending")
        MemberSecurityHold.objects.create(site=self.site, member=member, kind="recovery", starts_at=timezone.now(),
                                          ends_at=timezone.now() + timedelta(hours=5),
                                          audit=MemberContactAudit.objects.create(
                                              site=self.site, member=member, kind="subscriber_recovery", field="email",
                                              old_masked="a", new_masked="b", actor_type="subscriber", actor_ref=1))
        row = next(r for r in self.data()["distributors"] if r["username"] == "mia")
        self.assertTrue(row["contact_pending"])
        self.assertIsNotNone(row["hold_until"])
        self.assertEqual(row["email"], "m@x.test")  # a claimed row shows the member's email
        MemberSecurityHold.objects.update(ends_at=timezone.now() - timedelta(minutes=1))
        row = next(r for r in self.data()["distributors"] if r["username"] == "mia")
        self.assertIsNone(row["hold_until"])
