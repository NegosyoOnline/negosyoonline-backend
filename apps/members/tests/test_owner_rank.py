"""The owner sets a distributor's rank (ClickUp z8uq9mq7x3): the dash route and the Santé Dashboard route."""
from django.test import override_settings
from django.utils import timezone

from apps.members.models import DistributorInvite, Member
from apps.members.tests.test_owner_routes import new_member
from apps.members.tests.test_owner_contacts import OwnerContactsCase
from apps.members.tests.test_owner_distributors import DistributorListCase
from apps.operators.models import OperatorAuditEntry
from apps.members.tests.base import NOT_FOUND


class RankRouteTests(DistributorListCase):
    def rank_url(self, invite, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/distributors/{invite.public_id}/rank/"

    def audits(self):
        return OperatorAuditEntry.objects.filter(action="members_distributor_rank_changed")

    def test_sets_changes_and_clears_an_unclaimed_row(self):
        invite = self.invite("anna")
        response = self.post(self.rank_url(invite), {"rank": "gold_ed"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        row = response.json()
        self.assertEqual((row["invite_id"], row["rank"], row["rank_label"]), (invite.public_id, "gold_ed", "Gold ED"))
        self.assertEqual(set(row), set(self.data()["distributors"][0]))
        self.assertEqual(self.data()["distributors"][0]["rank"], "gold_ed")
        self.assertEqual(self.post(self.rank_url(invite), {"rank": "gold_ed"}).status_code, 200)  # unchanged
        self.assertEqual(self.audits().count(), 1)
        cleared = self.post(self.rank_url(invite), {"rank": ""}).json()
        self.assertEqual((cleared["rank"], cleared["rank_label"]), (None, None))
        invite.refresh_from_db()
        self.assertIsNone(invite.rank)
        self.assertEqual(self.audits().count(), 2)
        self.assertEqual(self.post(self.rank_url(invite), {"rank": None}).json()["rank"], None)

    def test_a_claimed_row_is_editable(self):
        invite = self.invite("mia", claimed=True)
        row = self.post(self.rank_url(invite), {"rank": "gold_ed"}).json()
        self.assertEqual((row["rank"], row["member_id"] is not None), ("gold_ed", True))
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "gold_ed")

    def test_audit_holds_ids_and_codes_only(self):
        invite = self.invite("secretname")
        self.post(self.rank_url(invite), {"rank": "gold_ed"})
        entry = self.audits().get()
        self.assertEqual(entry.detail, {"invite": invite.public_id, "old_rank": None, "new_rank": "gold_ed"})
        self.assertNotIn("secretname", str(entry.detail) + entry.target_id)

    def test_unknown_rank_is_400_and_changes_nothing(self):
        invite = self.invite("anna")
        body = self.error(self.post(self.rank_url(invite), {"rank": "emperor"}), 400, "invalid_request")
        self.assertIn("rank", body["fields"])
        invite.refresh_from_db()
        self.assertIsNone(invite.rank)
        self.assertEqual(self.audits().count(), 0)

    def test_missing_and_another_sites_invite_are_404(self):
        theirs = self.invite("ben1", site=self.ben_site)
        self.error(self.post(self.rank_url(theirs), {"rank": "gold_ed"}), 404, "not_found")
        self.error(self.post(f"/v1/sites/{self.site_id}/members/distributors/nope/rank/", {"rank": "gold_ed"}), 404,
                   "not_found")
        theirs.refresh_from_db()
        self.assertIsNone(theirs.rank)

    def test_another_owner_and_switch_off_are_refused(self):
        mine = self.invite("anna")
        self.error(self.post(self.rank_url(mine), {"rank": "gold_ed"}, client=self.ben), 404, "not_found")
        self.error(self.post(self.rank_url(mine, self.ben_site_id), {"rank": "gold_ed"}), 404, "not_found")
        self.client.cookies.clear()
        self.assertEqual(self.post(self.rank_url(mine), {"rank": "gold_ed"}).status_code, 401)
        mine.refresh_from_db()
        self.assertIsNone(mine.rank)

    def test_switch_off_is_404(self):
        mine = self.invite("anna")
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.post(self.rank_url(mine), {"rank": "gold_ed"}), 404, "not_found")


class OwnerRankRouteTests(OwnerContactsCase):
    def legacy_invite(self, site=None):
        return DistributorInvite.objects.create(site=site or self.site, username="Leg01", mobile="+639170000401")

    def test_the_santé_dashboard_route_answers_the_dash_row(self):
        invite = self.legacy_invite()
        response = self.o(f"members/distributors/{invite.public_id}/rank/", rank="gold_ed")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual((response.json()["rank"], response.json()["rank_label"]), ("gold_ed", "Gold ED"))
        listed = self.o("members/distributors/").json()["distributors"][0]
        self.assertEqual(listed, response.json())
        entry = OperatorAuditEntry.objects.get(action="members_distributor_rank_changed")
        self.assertEqual(entry.detail["new_rank"], "gold_ed")
        self.assertEqual(self.o(f"members/distributors/{invite.public_id}/rank/", rank="").json()["rank"], None)

    def test_unknown_rank_400_foreign_invite_404_non_owner_404(self):
        invite = self.legacy_invite()
        bad = self.o(f"members/distributors/{invite.public_id}/rank/", rank="emperor")
        self.assertEqual((bad.status_code, bad.json()["error"]["code"]), (400, "invalid_request"))
        ben_site, ben_token = self.ben()
        theirs = self.legacy_invite(ben_site)
        theirs.username = "Leg02"
        theirs.mobile = "+639170000402"
        theirs.save()
        r = self.o(f"members/distributors/{theirs.public_id}/rank/", rank="gold_ed")
        self.assertEqual((r.status_code, r.json()), (404, {"error": {"code": "not_found", "message": "Not found."}}))
        for token in ("", "nope", self.buyer_token, ben_token):
            r = self.o(f"members/distributors/{invite.public_id}/rank/", token=token, rank="gold_ed")
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), token)
        invite.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual((invite.rank, theirs.rank), (None, None))


class OwnerUsernameTests(DistributorListCase):
    def member_url(self, member, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/{member.public_id}/username/"

    def audits(self):
        return OperatorAuditEntry.objects.filter(action="members_referral_username_changed")

    def test_owner_sets_and_changes_a_handle_even_when_set(self):
        invite = self.invite("dist1", claimed=True)
        member = invite.claimed_member
        Member.objects.filter(pk=member.pk).update(referral_username="old1")
        response = self.post(self.member_url(member), {"username": "  New1 "})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {"member_id": member.public_id, "username": "New1"})
        member.refresh_from_db()
        self.assertEqual(member.referral_username, "New1")
        entry = self.audits().get()
        self.assertEqual((entry.target_id, entry.detail), (member.public_id, {"site": self.site.public_id, "via": "owner"}))
        self.assertNotIn("new1", (str(entry.detail) + entry.target_id + entry.reason).lower())
        self.assertEqual(self.post(self.member_url(member), {"username": "New1"}).status_code, 200)  # unchanged
        self.assertEqual(self.audits().count(), 1)

    def test_clean_and_taken_rules(self):
        invite = self.invite("dist1", claimed=True)
        member = invite.claimed_member
        other = self.invite("dist2", claimed=True).claimed_member
        Member.objects.filter(pk=other.pk).update(referral_username="Held1")
        self.invite("waiting1")
        for bad in ("", "  ", "x" * 81, "a\x00b"):
            body = self.error(self.post(self.member_url(member), {"username": bad}), 400, "invalid_request")
            self.assertIn("referral_username", body["fields"])
        for taken in ("held1", "WAITING1", "dist2"):
            body = self.error(self.post(self.member_url(member), {"username": taken}), 400, "invalid_request")
            self.assertEqual(body["fields"]["referral_username"], ["This username is already taken."], taken)
        self.assertEqual(self.post(self.member_url(member), {"username": "dist1"}).status_code, 200)  # own invite's name
        self.assertEqual(self.audits().count(), 1)

    def test_foreign_missing_member_and_non_owner(self):
        theirs = self.invite("ben1", site=self.ben_site, claimed=True).claimed_member
        self.error(self.post(self.member_url(theirs), {"username": "x1"}), 404, "not_found")
        self.error(self.post(f"/v1/sites/{self.site_id}/members/nope/username/", {"username": "x1"}), 404, "not_found")
        mine = self.invite("mine1", claimed=True).claimed_member
        self.error(self.post(self.member_url(mine), {"username": "x1"}, client=self.ben), 404, "not_found")
        self.error(self.post(self.member_url(mine, self.ben_site_id), {"username": "x1"}), 404, "not_found")
        self.client.cookies.clear()
        self.assertEqual(self.post(self.member_url(mine), {"username": "x1"}).status_code, 401)
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.post(self.member_url(mine), {"username": "x1"}), 404, "not_found")
        self.assertEqual(Member.objects.get(pk=theirs.pk).referral_username, "")
        self.assertEqual(self.audits().count(), 0)


class OwnerContactsUsernameTests(OwnerContactsCase):
    def test_santé_dashboard_route_and_the_ids_the_drawer_reads(self):
        member = new_member(self.site, name="Dina Dist", email="dina@buyer.test", mobile="+639170000555")
        Member.objects.filter(pk=member.pk).update(mobile_state="verified", referral_username="dina1",
                                                   membership_type="distributor")
        invite = DistributorInvite.objects.create(site=self.site, username="dina1", mobile="+639170000555",
                                                  full_name="Dina Dist", claimed_at=timezone.now(), claimed_member=member)
        response = self.o(f"members/{member.public_id}/username/", username="dina2")
        self.assertEqual((response.status_code, response.json()), (200, {"member_id": member.public_id, "username": "dina2"}))
        contact = self.add_via_owner({"first_name": "Dina", "last_name": "Dist", "mobile": "09170000555"})
        block = self.o(f"{contact['id']}/main-group/").json()["main_group"]
        self.assertEqual((block["invite_id"], block["member_id"], block["username"]),
                         (invite.public_id, member.public_id, "dina2"))
        row = self.o("members/distributors/").json()["distributors"][0]
        self.assertEqual((row["member_id"], row["referral_username"]), (member.public_id, "dina2"))
        for token in ("", "nope", self.buyer_token):
            r = self.o(f"members/{member.public_id}/username/", token=token, username="x1")
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), token)
        bad = self.o(f"members/{member.public_id}/username/", username="")
        self.assertEqual((bad.status_code, bad.json()["error"]["code"]), (400, "invalid_request"))
        ben_site, _ = self.ben()
        foreign = new_member(ben_site, name="Fay", email="fay@buyer.test", mobile="+639170000556")
        r = self.o(f"members/{foreign.public_id}/username/", username="x1")
        self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
