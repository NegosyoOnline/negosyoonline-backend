"""USERNAME-CASCADE (ClickUp z8uq9mq8hm): a final username change rewrites the sponsor and diamond on the downline."""
from apps.members import referral
from apps.members.models import DistributorInvite, Member
from apps.members.tests.test_claim import MOBILE, ClaimCase
from apps.operators.models import OperatorAuditEntry


class CascadeCase(ClaimCase):
    def setUp(self):
        super().setUp()
        self.mk("Down1", "+639170000101", sponsor="twc_dist1")  # the old name, another case
        self.mk("Down2", "+639170000102", diamond="TWC_DIST1")
        self.mk("Down3", "+639170000103", sponsor="TWC_Dist1", diamond="Twc_Dist1")
        self.mk("Other1", "+639170000104", sponsor="SomeoneElse")
        self.theirs = DistributorInvite.objects.create(
            site=self.other_site, username="Theirs1", mobile="+639170000105", sponsor_username="TWC_Dist1",
            diamond_username="TWC_Dist1")

    def mk(self, username, mobile, sponsor="", diamond=""):
        return DistributorInvite.objects.create(
            site=self.site, username=username, mobile=mobile, sponsor_username=sponsor, diamond_username=diamond)

    def pairs(self, site=None):
        rows = DistributorInvite.objects.filter(site=site or self.site).exclude(pk=self.invite.pk)
        return {r.username: (r.sponsor_username, r.diamond_username) for r in rows}

    def entry(self):
        return OperatorAuditEntry.objects.filter(action="members_referral_username_changed").latest("pk")

    def assert_cascaded(self, new):
        self.assertEqual(self.pairs(), {
            "Down1": (new, ""), "Down2": ("", new), "Down3": (new, new), "Other1": ("SomeoneElse", "")})
        self.theirs.refresh_from_db()
        self.assertEqual((self.theirs.sponsor_username, self.theirs.diamond_username), ("TWC_Dist1", "TWC_Dist1"))

    def assert_audit(self, count=3):
        detail = self.entry().detail
        self.assertEqual(detail["invites_updated"], count)
        self.assertEqual(len(detail["invite_ids"]), count)
        self.assertEqual(set(detail), {"site", "via", "invites_updated", "invite_ids"})
        blob = str(self.entry().detail) + self.entry().target_id + str(self.entry().personal)
        for name in ("twc_dist1", "final_dina", "down1"):
            self.assertNotIn(name, blob.lower())

    def claimed(self):
        ticket = self.to_ticket()["ticket"]
        return self.finish(ticket, username="Final_Dina").json()["token"]


class ClaimPathTests(CascadeCase):
    def test_the_claim_final_username_rewrites_the_downline(self):
        self.assertEqual(self.finish(self.to_ticket()["ticket"], username="Final_Dina").status_code, 200)
        self.assert_cascaded("Final_Dina")
        self.assert_audit()
        self.assertEqual(self.entry().detail["via"], "claim")

    def test_claim_keeping_the_invite_name_changes_nothing(self):
        self.assertEqual(self.finish(self.to_ticket()["ticket"], username="TWC_Dist1").status_code, 200)
        self.assertEqual(self.pairs()["Down1"], ("twc_dist1", ""))  # same name: untouched, even in another case
        self.assertNotIn("invites_updated", self.entry().detail)

    def test_claim_with_another_case_of_the_name_rewrites_to_that_case(self):
        self.finish(self.to_ticket()["ticket"], username="twc_DIST1")
        self.assertEqual(self.pairs()["Down3"], ("twc_DIST1", "twc_DIST1"))


class ConfirmPathTests(CascadeCase):
    def test_confirm_rewrites_both_the_handle_and_the_invite_name(self):
        token = self.claimed()
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        # downline rows now carry the invite name (stale) and a previous handle
        self.mk("Down4", "+639170000106", sponsor="PrevHandle")
        Member.objects.filter(pk=member.pk).update(username_confirmed_at=None, referral_username="PrevHandle")
        DistributorInvite.objects.filter(site=self.site, sponsor_username="Final_Dina").update(sponsor_username="TWC_Dist1")
        DistributorInvite.objects.filter(site=self.site, diamond_username="Final_Dina").update(diamond_username="TWC_Dist1")
        response = self.post("me/username/confirm/", token=token, username="Confirmed1")
        self.assertEqual(response.status_code, 200)
        pairs = self.pairs()
        self.assertEqual(pairs["Down4"][0], "Confirmed1")
        self.assertEqual(pairs["Down2"][1], "Confirmed1")
        self.assertEqual(pairs["Other1"][0], "SomeoneElse")
        self.assertEqual(self.entry().detail["via"], "confirm")
        self.assertEqual(self.entry().detail["invites_updated"], len(self.entry().detail["invite_ids"]))
        self.assertNotIn("confirmed1", str(self.entry().detail).lower())

    def test_confirm_with_the_unchanged_name_is_a_no_op(self):
        token = self.claimed()
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        Member.objects.filter(pk=member.pk).update(username_confirmed_at=None)
        self.mk("Down5", "+639170000107", sponsor="Final_Dina")
        self.post("me/username/confirm/", token=token, username="Final_Dina")
        self.assertEqual(self.pairs()["Down5"], ("Final_Dina", ""))
        self.assertNotIn("invites_updated", self.entry().detail)


class OwnerPathTests(CascadeCase):
    def setUp(self):
        super().setUp()
        self.member = self.claimed_member()

    def claimed_member(self):
        self.finish(self.to_ticket()["ticket"], username="TWC_Dist1")
        return Member.objects.get(site=self.site, mobile=MOBILE)

    def test_owner_set_username_rewrites_the_downline(self):
        referral.owner_set_username(self.site, self.member.public_id, "OwnerNew1")
        self.assert_cascaded("OwnerNew1")
        self.assert_audit()
        self.assertEqual(self.entry().detail["via"], "owner")

    def test_owner_second_change_follows_the_previous_handle(self):
        referral.owner_set_username(self.site, self.member.public_id, "OwnerNew1")
        referral.owner_set_username(self.site, self.member.public_id, "OwnerNew2")
        self.assertEqual(self.pairs()["Down3"], ("OwnerNew2", "OwnerNew2"))

    def test_owner_set_to_the_same_name_is_a_no_op(self):
        OperatorAuditEntry.objects.all().delete()
        referral.owner_set_username(self.site, self.member.public_id, "TWC_Dist1")
        self.assertEqual(self.pairs()["Down1"], ("twc_dist1", ""))
        self.assertFalse(OperatorAuditEntry.objects.filter(action="members_referral_username_changed").exists())

    def test_owner_change_in_one_site_leaves_the_other_site_alone(self):
        referral.owner_set_username(self.site, self.member.public_id, "OwnerNew1")
        self.theirs.refresh_from_db()
        self.assertEqual((self.theirs.sponsor_username, self.theirs.diamond_username), ("TWC_Dist1", "TWC_Dist1"))

    def test_other_fields_stay(self):
        before = DistributorInvite.objects.get(site=self.site, username="Down3")
        referral.owner_set_username(self.site, self.member.public_id, "OwnerNew1")
        after = DistributorInvite.objects.get(pk=before.pk)
        for field in ("username", "mobile", "full_name", "email", "rank", "membership_type", "claimed_at", "claimed_member_id"):
            self.assertEqual(getattr(before, field), getattr(after, field))
