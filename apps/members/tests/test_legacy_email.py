"""LEGACY-EMAIL-FIELD (Coach Ed, 2026-12-16): an optional email on a Legacy Subscribers row. Add takes it; an unclaimed
row's edit sets or clears it (lowercased, validated, 400 on fields.email); a claimed row keeps its email; the audit holds
the field name only; the invite's email still prefills the claim's email step."""
from apps.members import services
from apps.members.models import DistributorInvite, Member, MemberContactAudit
from apps.members.tests.test_claim import ClaimCase
from apps.members.tests.test_owner_distributors_add import FULL, AddCase
from apps.operators.models import OperatorAuditEntry
from django.utils import timezone


class LegacyEmailTests(AddCase):
    def edit_url(self, invite):
        return f"/v1/sites/{self.site_id}/members/distributors/{invite.public_id}/"

    def row(self, **kw):
        return DistributorInvite.objects.create(site=self.site, username="Tom01", mobile="+639170000101", full_name="Tom Old",
                                                membership_type="distributor", **kw)

    def test_add_with_an_email_stores_it_lowercase_and_the_row_shows_it(self):
        response = self.post(self.add_url(), {**FULL, "email": "  Anna.Cruz@Example.TEST "})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["email"], "anna.cruz@example.test")
        self.assertEqual(DistributorInvite.objects.get(username="Anna01").email, "anna.cruz@example.test")
        self.assertEqual(self.data()["distributors"][0]["email"], "anna.cruz@example.test")

    def test_add_without_an_email_is_unchanged(self):
        row = self.post(self.add_url(), FULL).json()
        self.assertEqual(row["email"], "")

    def test_a_bad_email_is_a_field_error_on_add_and_edit_and_writes_nothing(self):
        body = self.error(self.post(self.add_url(), {**FULL, "email": "not-an-email"}), 400, "invalid_request")
        self.assertIn("email", body["fields"])
        self.assertEqual(DistributorInvite.objects.count(), 0)
        invite = self.row()
        body = self.error(self.patch(self.edit_url(invite), {"email": "a@b"}), 400, "invalid_request")
        self.assertIn("email", body["fields"])
        invite.refresh_from_db()
        self.assertEqual(invite.email, "")
        self.assertEqual(self.audits("members_distributor_edited"), 0)

    def test_edit_on_an_unclaimed_row_sets_then_clears_the_email_and_audits_the_field_name_only(self):
        invite = self.row()
        response = self.patch(self.edit_url(invite), {"email": " Tom@Example.test "})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["email"], "tom@example.test")
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(entry.detail, {"invite": invite.public_id, "fields": ["email"]})
        self.assertNotIn("tom@example.test", str(entry.detail) + str(entry.target_id))
        self.assertEqual(self.patch(self.edit_url(invite), {"email": "tom@example.test"}).status_code, 200)
        self.assertEqual(self.audits("members_distributor_edited"), 1, "the same email is no change")
        response = self.patch(self.edit_url(invite), {"email": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["email"], "")
        invite.refresh_from_db()
        self.assertEqual(invite.email, "")
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_distributor_edited").last().detail["fields"], ["email"])

    def test_an_edit_that_omits_the_email_keeps_it(self):
        invite = self.row(email="keep@example.test")
        self.assertEqual(self.patch(self.edit_url(invite), {"first_name": "Tomas", "last_name": "Reyes"}).status_code, 200)
        invite.refresh_from_db()
        self.assertEqual(invite.email, "keep@example.test")

    def test_a_claimed_row_cannot_clear_its_email_and_its_own_values_change_nothing(self):
        member = Member.objects.create(site=self.site, full_name="Mia", mobile="+639170000009", email="m@x.test", membership_type="distributor")
        invite = DistributorInvite.objects.create(site=self.site, username="mia", mobile="+639170000009", full_name="Mia",
                                                  email="mia@legacy.test", claimed_at=timezone.now(), claimed_member=member)
        body = self.error(self.patch(self.edit_url(invite), {"email": ""}), 400, "invalid_request")
        self.assertEqual(body["fields"]["email"], ["A claimed row keeps its email."])
        invite.refresh_from_db()
        self.assertEqual(invite.email, "mia@legacy.test")
        self.assertEqual(self.audits("members_distributor_edited"), 0)
        for same in ("mia@legacy.test", "m@x.test"):  # the list entry, the member's (the row shows it)
            self.assertEqual(self.patch(self.edit_url(invite), {"email": same, "first_name": "Mia", "last_name": "Q"}).status_code, 200)
        self.assertEqual(MemberContactAudit.objects.count(), 0)


class ClaimPrefillStillWorks(ClaimCase):
    def test_an_email_the_owner_set_on_the_invite_still_prefills_the_claim_email_step(self):
        services.edit_distributor(self.site, self.invite.public_id, {"email": " New.Owner@Example.TEST "}, None)
        self.assertEqual(self.ask().status_code, 200)
        verified = self.claim("verify/", code=self.sent[-1][1])
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertEqual(verified.json()["email"], "new.owner@example.test")
