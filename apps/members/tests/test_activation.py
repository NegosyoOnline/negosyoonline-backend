"""Set inactive / Reactivate (z8uq9mtbwh item 5): the store owner only; an inactive member cannot sign in or claim, her sessions are
revoked, each change is audited, and nothing else changes (referrer, downline, orders)."""
from django.test import override_settings

from apps.members import sessions
from apps.members.models import DistributorInvite, Member, MemberSession
from apps.members.tests.base import BINDING, HOST, MembersTestCase
from apps.members.tests.test_claim import MOBILE as INVITE_MOBILE, ClaimCase
from apps.members.tests.test_owner_routes import OwnerRoutesCase, new_member
from apps.operators.models import OperatorAuditEntry
from apps.sites.models import Site

INACTIVE = "This account is inactive. Please contact the store owner."


class OwnerActionTests(OwnerRoutesCase):
    def inactive(self, member=None, client=None):
        return self.send("post", self.url(f"{(member or self.member).public_id}/inactive/"), {}, client=client) if client else \
            self.send("post", self.url(f"{(member or self.member).public_id}/inactive/"), {})

    def reactivate(self, member=None):
        return self.send("post", self.url(f"{(member or self.member).public_id}/reactivate/"), {})

    def test_set_inactive_marks_revokes_sessions_and_audits_once(self):
        _, raw = sessions.create_session(self.site, self.member)
        self.assertIsNotNone(sessions.find_session(self.site, raw))
        response = self.inactive()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["inactive"], True)
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.deactivated_at)
        self.assertEqual(self.member.deactivated_by.email, self.site.account.email)
        self.assertIsNone(sessions.find_session(self.site, raw))
        self.assertEqual(MemberSession.objects.get(member=self.member).revoke_reason, "deactivated")
        entry = OperatorAuditEntry.objects.get(action="members_member_set_inactive")
        self.assertEqual((entry.target_type, entry.target_id), ("member", self.member.public_id))
        self.assertEqual(entry.detail, {"site": self.site.public_id, "via": "owner", "sessions_revoked": 1})
        self.inactive()  # idempotent: no second entry
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_member_set_inactive").count(), 1)

    def test_reactivate_clears_it_and_audits(self):
        self.inactive()
        response = self.reactivate()
        self.assertEqual((response.status_code, response.json()["inactive"]), (200, False))
        self.member.refresh_from_db()
        self.assertEqual((self.member.deactivated_at, self.member.deactivated_by), (None, None))
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_member_reactivated").count(), 1)
        self.reactivate()
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_member_reactivated").count(), 1)

    def test_nothing_else_changes(self):
        sponsor = new_member(self.site, name="Sponsor")
        Member.objects.filter(pk=self.member.pk).update(referred_by=sponsor, referral_username="zeeref")
        down = new_member(self.site, name="Down")
        Member.objects.filter(pk=down.pk).update(referred_by=self.member)
        invite = DistributorInvite.objects.create(site=self.site, username="Under1", mobile="+639170009901", sponsor_username="zeeref")
        self.inactive()
        self.member.refresh_from_db(), down.refresh_from_db(), invite.refresh_from_db()
        self.assertEqual((self.member.referred_by_id, self.member.referral_username, down.referred_by_id, invite.sponsor_username),
                         (sponsor.pk, "zeeref", self.member.pk, "zeeref"))

    def test_an_unclaimed_invite_can_be_set_inactive_and_back(self):
        invite = DistributorInvite.objects.create(site=self.site, username="Walk1", mobile="+639170009902")
        response = self.send("post", self.url(f"{invite.public_id}/inactive/"), {})
        self.assertEqual((response.status_code, response.json()["inactive"]), (200, True))
        invite.refresh_from_db()
        self.assertIsNotNone(invite.deactivated_at)
        self.assertEqual(OperatorAuditEntry.objects.get(action="members_member_set_inactive").target_type, "invite")
        self.send("post", self.url(f"{invite.public_id}/reactivate/"), {})
        invite.refresh_from_db()
        self.assertIsNone(invite.deactivated_at)

    def test_the_legacy_rows_carry_person_id_and_is_inactive(self):
        legacy = override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=self.site_id)
        legacy.enable()
        self.addCleanup(legacy.disable)
        unclaimed = DistributorInvite.objects.create(site=self.site, username="Leg1", mobile="+639170009903")
        claimed = DistributorInvite.objects.create(site=self.site, username="Leg2", mobile=self.member.mobile,
                                                   claimed_member=self.member, claimed_at=self.member.created_at)
        def rows():
            response = self.get(f"/v1/sites/{self.site_id}/members/distributors/")
            out = response.json()
            self.assertEqual(response.status_code, 200, out)
            return {r["invite_id"]: r for r in out["distributors"]}
        r = rows()
        self.assertEqual((r[unclaimed.public_id]["person_id"], r[unclaimed.public_id]["is_inactive"]), (unclaimed.public_id, False))
        self.assertEqual((r[claimed.public_id]["person_id"], r[claimed.public_id]["is_inactive"]), (self.member.public_id, False))
        self.inactive()
        self.send("post", self.url(f"{unclaimed.public_id}/inactive/"), {})
        r = rows()
        self.assertTrue(r[unclaimed.public_id]["is_inactive"] and r[claimed.public_id]["is_inactive"])

    def test_the_store_owner_cannot_be_set_inactive_and_their_legacy_row_has_no_person_id(self):
        legacy = override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=self.site_id)
        legacy.enable()
        self.addCleanup(legacy.disable)
        Site.objects.filter(pk=self.site.pk).update(owner_member=self.member)
        DistributorInvite.objects.create(site=self.site, username="Own1", mobile=self.member.mobile,
                                         claimed_member=self.member, claimed_at=self.member.created_at)
        response = self.inactive()
        self.assertEqual((response.status_code, response.json()["error"]["message"]), (403, "You can't set the store owner as inactive."))
        self.member.refresh_from_db()
        self.assertIsNone(self.member.deactivated_at)
        row = self.get(f"/v1/sites/{self.site_id}/members/distributors/").json()["distributors"][0]
        self.assertEqual((row["person_id"], row["can_deactivate"]), (None, False))

    def test_a_stranger_signed_out_and_another_sites_member_are_refused(self):
        ben = self.other_client()
        self.error(self.send("post", self.url(f"{self.member.public_id}/inactive/"), {}, client=ben), 404, "not_found")
        theirs = Site.objects.get(public_id=self.create_site(client=ben, subdomain="bens-store")["id"])
        stranger = new_member(theirs, name="Ben Buyer")
        self.error(self.inactive(stranger), 404, "not_found")
        self.error(self.reactivate(stranger), 404, "not_found")
        self.error(self.send("post", self.url("nope/inactive/"), {}), 404, "not_found")
        self.client.cookies.clear()
        self.assertEqual(self.inactive().status_code, 401)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.deactivated_at)


class SignInTests(MembersTestCase):
    def test_an_inactive_member_who_proves_the_code_is_refused_with_a_clear_message_and_no_session(self):
        self.request_code()
        code = self.last_code()
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=self.member.created_at)
        response = self.post("signin/verify/", host=HOST, binding=BINDING, code=code)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["error"], {"code": "member_inactive", "message": INACTIVE})
        self.assertFalse(MemberSession.objects.filter(member=self.member).exists())

    def test_an_open_session_is_cut_the_moment_the_owner_sets_the_member_inactive(self):
        """Fix 3: a browser already signed in is refused on every member call after Set inactive, and works again only after a new sign-in."""
        from apps.members import activation
        _, raw = sessions.create_session(self.site, self.member)
        for path in ("me/", "account/"):
            self.assertEqual(self.post(path, token=raw).status_code, 200, path)
        activation.set_inactive(self.site, self.member.public_id, self.site.account)
        for path in ("me/", "account/", "account/username/"):
            response = self.post(path, token=raw)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (401, "member_session_invalid"), path)
        self.assertFalse(sessions.recheck(MemberSession.objects.get(member=self.member).pk, self.member.pk))
        activation.reactivate(self.site, self.member.public_id, self.site.account)
        self.assertEqual(self.post("me/", token=raw).status_code, 401)  # revoked for good: she signs in again

    def test_a_reactivated_member_signs_in_again(self):
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=self.member.created_at)
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=None)
        self.assertTrue(self.sign_in())

    def test_a_session_issued_before_is_dead_even_if_it_was_not_revoked(self):
        _, raw = sessions.create_session(self.site, self.member)
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=self.member.created_at)
        self.assertIsNone(sessions.find_session(self.site, raw))
        self.assertEqual(self.post("me/", token=raw).status_code, 401)


class ClaimTests(ClaimCase):
    def test_an_inactive_invite_is_refused_at_the_code_step(self):
        self.assertEqual(self.ask().status_code, 200)
        DistributorInvite.objects.filter(pk=self.invite.pk).update(deactivated_at=self.invite.created_at)
        response = self.claim("verify/", code=self.sent[-1][1])
        self.assertEqual((response.status_code, response.json()["error"]["message"]), (403, INACTIVE))

    def test_an_inactive_invite_is_refused_at_finish(self):
        ticket = self.to_ticket()["ticket"]
        DistributorInvite.objects.filter(pk=self.invite.pk).update(deactivated_at=self.invite.created_at)
        response = self.finish(ticket)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "member_inactive"))
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.claimed_at)
        self.assertFalse(Member.objects.filter(mobile=INVITE_MOBILE).exists())

    def test_an_existing_inactive_member_cannot_claim_into_a_session(self):
        existing = self.new_member(self.site, email="exist@buyer.test", mobile="09170000001", name="Exist")
        ticket = self.to_ticket()["ticket"]
        Member.objects.filter(pk=existing.pk).update(deactivated_at=existing.created_at)
        response = self.finish(ticket)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "member_inactive"))
        self.assertFalse(MemberSession.objects.filter(member=existing).exists())
