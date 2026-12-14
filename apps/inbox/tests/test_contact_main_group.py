"""MAIN-GROUP-IN-EDIT (z8uq9mn888): the owner changes a Legacy person's main group (one of the four built-in Santé
groups) from the contact edit. Every name and number is made up."""
from django.test import override_settings

from apps.inbox.models import Contact
from apps.inbox.tests import test_auto_groups as auto
from apps.members import auto_groups as status_map
from apps.members.models import DistributorInvite, Member
from apps.operators.models import OperatorAuditEntry

members_on = override_settings(MEMBERS_ENABLED=True)
CODES = ["member", "distributor", "director", "senior_director", "executive_director", "gold_ed", "platinum_ed", "diamond_ed"]
WRITES = {  # CONTACT-PANEL-EDIT: a main group is written as one of three kinds; code: (invite type, invite rank)
    "member": ("member", None), "distributor": ("distributor", None), "affiliate": ("affiliate", None),
}


@members_on
@auto.on
class MainGroupCase(auto.MapCase):
    def contact_of(self, mobile, site=None):
        return Contact.objects.create(
            owner_kind="site", site=site or self.site, first_name="Pia", mobile=mobile,
            created_by_account=(site or self.site).account,
        )

    def detail(self, contact, base=None):
        return self.get((base or self.base) + f"{contact.public_id}/").json()["main_group"]

    def save(self, contact, data, client=None, base=None):
        return self.send("patch", (base or self.base) + f"{contact.public_id}/", data, client=client)

    def pick(self, contact, code, base=None, **extra):
        return self.save(contact, {"main_group": code, **extra}, base=base)

    def legacy(self, kind="distributor", rank=None, claimed=True):
        """(contact, invite, member or None) for a Legacy person."""
        if claimed:
            member = self.member(kind=kind, rank=rank)
            if kind == "member":
                invite = DistributorInvite.objects.create(
                    site=self.site, username=f"cl{member.pk}", mobile=member.mobile, claimed_member=member,
                    membership_type="member", rank=rank)
            else:
                invite = DistributorInvite.objects.get(claimed_member=member)
            return self.contact_of(member.mobile), invite, member
        auto.MapCase.n += 1
        invite = DistributorInvite.objects.create(
            site=self.site, username=f"un{auto.MapCase.n}", mobile=f"+63918{auto.MapCase.n:07d}", rank=rank, membership_type=kind)
        return self.contact_of(invite.mobile), invite, None


class BlockTests(MainGroupCase):
    def test_a_claimed_distributor_shows_the_editable_block(self):
        contact, invite, _ = self.legacy(rank="gold_ed")
        block = self.detail(contact)
        self.assertEqual((block["editable"], block["choice"], block["choice_label"], block["group"]),
                         (True, "gold_ed", "Gold ED", "Executive Directors"))
        self.assertEqual([g["group"] for g in block["choices"]], ["Members", "Distributors", "Executive Directors", "Diamond EDs"])
        self.assertEqual([o["code"] for g in block["choices"] for o in g["options"]], CODES)
        self.assertEqual(block["choices"][1]["options"][0], {"code": "distributor", "label": "Distributor"})

    def test_no_rank_is_distributor_and_type_member_is_member(self):
        contact, _, _ = self.legacy(rank=None)
        self.assertEqual((self.detail(contact)["choice"], self.detail(contact)["group"]), ("distributor", "Distributors"))
        contact, _, _ = self.legacy(kind="member")
        self.assertEqual((self.detail(contact)["choice"], self.detail(contact)["group"]), ("member", "Members"))

    def test_an_unclaimed_invite_by_mobile_is_editable(self):
        contact, _, _ = self.legacy(rank="director", claimed=False)
        self.assertEqual(self.detail(contact)["choice"], "director")
        contact, _, _ = self.legacy(kind="member", claimed=False)
        self.assertEqual(self.detail(contact)["choice"], "member")

    def test_an_unclaimed_invite_is_flagged_pending_with_the_note(self):  # z8uq9mphbm
        contact, _, _ = self.legacy(rank="director", claimed=False)
        block = self.detail(contact)
        self.assertIs(block["pending_claim"], True)
        self.assertEqual(block["note"], "Applies when they claim from the Legacy list")
        self.assertTrue(block["editable"])

    def test_a_claimed_invite_is_not_pending_and_has_no_note(self):  # z8uq9mphbm
        contact, _, _ = self.legacy(rank="director")
        block = self.detail(contact)
        self.assertIs(block["pending_claim"], False)
        self.assertNotIn("note", block)

    def test_a_pack_only_member_is_locked_with_a_note(self):
        member = self.member(kind="member", pack=True)
        block = self.detail(self.contact_of(member.mobile))
        self.assertEqual(block, {"invite_id": None, "member_id": member.public_id, "username": member.referral_username,
                                 "editable": False, "choice": "member", "choice_label": "Member", "group": "Members",
                                 "note": "Becomes a distributor by claiming from the Legacy list",
                                 "kind": "member", "kind_label": "Member", "rank": None,
                                 "kinds": [{"code": "prospect", "label": "Prospect", "disabled": True,
                                            "disabled_note": "This person already has an account."},
                                           {"code": "affiliate", "label": "Affiliate", "disabled": False},
                                           {"code": "member", "label": "Member", "disabled": False},
                                           {"code": "distributor", "label": "Distributor", "disabled": False}],
                                 "upline": {"sponsor_username": "", "sponsor_name": None, "diamond_username": "", "diamond_name": None}})

    def test_everyone_else_is_a_prospect(self):
        for contact in (self.contact_of("+639170009002"), self.contact_of(self.member(kind="member").mobile)):  # no pack, no invite
            self.assertEqual(self.prospect(contact)["rank"], None)
        pending = self.member(kind="member")
        self.buy(pending, verified=False)
        self.prospect(self.contact_of(pending.mobile))

    def prospect(self, contact):
        block = self.detail(contact)
        self.assertEqual((block["kind"], block["kind_label"], block["choice"], block["editable"]), ("prospect", "Prospect", "", False))
        self.assertEqual([(k["code"], k["disabled"]) for k in block["kinds"]],
                         [("prospect", False), ("affiliate", False), ("member", False), ("distributor", False)])
        return block

    def test_prospect_is_derived_and_a_noop_or_refused_on_write(self):
        contact = self.contact_of("+639170009020")
        self.assertEqual(self.pick(contact, "prospect").status_code, 200)  # a prospect asked for prospect: nothing written
        self.assertEqual(self.pick(contact, "member").status_code, 400)  # today's refusal for a plain contact stays
        self.assertFalse(OperatorAuditEntry.objects.filter(action="members_distributor_main_group_changed").exists())
        for kind in ("member", "affiliate", "distributor"):
            legacy, invite, _ = self.legacy(kind=kind, claimed=False)
            self.assertNotEqual(self.detail(legacy)["kind"], "prospect")
            self.assertTrue(self.detail(legacy)["kinds"][0]["disabled"])
            response = self.pick(legacy, "prospect")
            self.assertEqual(response.status_code, 400, kind)
            self.assertEqual(response.json()["error"]["fields"]["main_group"], ["This person already has an account."])
            invite.refresh_from_db()
            self.assertEqual(invite.membership_type, kind)

    def test_rank_is_only_for_a_distributor(self):
        self.assertEqual(self.detail(self.legacy(rank="gold_ed")[0])["rank"], "gold_ed")
        self.assertEqual(self.detail(self.legacy(kind="member")[0])["rank"], None)
        self.assertEqual(self.pick(self.contact_of("+639170009021"), "prospect", rank="gold_ed").status_code, 400)  # unknown field

    def test_another_sites_invite_does_not_count(self):
        _, _, ben_site = self.ben_site()
        DistributorInvite.objects.create(site=ben_site, username="b1", mobile="+639170009003")
        self.assertEqual(self.detail(self.contact_of("+639170009003"))["kind"], "prospect")

    def test_a_non_sante_store_has_none(self):
        contact, _, _ = self.legacy(rank="gold_ed")
        from unittest import mock
        with mock.patch("apps.inbox.contact_main_group._on", return_value=False):  # a store that is not Santé
            self.assertIsNone(self.detail(contact))
            self.assertEqual(self.pick(contact, "member").status_code, 400)

    def test_members_switch_off_has_none(self):
        contact, _, _ = self.legacy(rank="director")
        with override_settings(MEMBERS_ENABLED=False):
            self.assertIsNone(self.detail(contact))
            self.assertEqual(self.pick(contact, "member").status_code, 400)


class GetRouteTests(MainGroupCase):
    def test_returns_the_block_and_writes_no_audit(self):
        from apps.accounts.models import AccountAuditEvent
        contact, _, _ = self.legacy(rank="gold_ed")
        before = AccountAuditEvent.objects.count()
        response = self.get(self.base + f"{contact.public_id}/main-group/")
        self.assertEqual((response.status_code, response.json()["main_group"]["choice"]), (200, "gold_ed"))
        self.assertEqual(AccountAuditEvent.objects.count(), before)

    def test_null_unknown_and_foreign(self):
        plain = self.contact_of("+639170009010")
        self.assertEqual(self.get(self.base + f"{plain.public_id}/main-group/").json()["main_group"]["kind"], "prospect")
        self.assertEqual(self.get(self.base + "cont_00000000000000000000/main-group/").status_code, 404)
        _, ben_base, ben_site = self.ben_site()
        theirs = self.contact_of("+639170009011", site=ben_site)
        self.assertEqual(self.get(self.base + f"{theirs.public_id}/main-group/").status_code, 404)

    def test_the_old_rank_route_is_gone(self):
        contact, _, _ = self.legacy(rank="gold_ed")
        self.assertEqual(self.get(self.base + f"{contact.public_id}/rank/").status_code, 404)
        self.assertIn(self.send("patch", self.base + f"{contact.public_id}/rank/", {"rank": None}).status_code, (404, 405))


class SaveTests(MainGroupCase):
    def test_each_choice_writes_the_right_type_and_rank_claimed_and_unclaimed(self):
        for claimed in (True, False):
            for code, (kind, rank) in WRITES.items():
                contact, invite, member = self.legacy(kind="distributor" if code == "member" else "member", rank=None, claimed=claimed)
                self.assertNotEqual(self.detail(contact)["kind"], code)
                response = self.pick(contact, code)
                self.assertEqual(response.status_code, 200, (code, response.content))
                invite.refresh_from_db()
                self.assertEqual((invite.membership_type, invite.rank), (kind, rank), (code, claimed))
                if member:
                    member.refresh_from_db()
                    self.assertEqual(member.membership_type, kind, code)
                self.assertEqual(self.detail(contact)["kind"], code)

    def test_a_rank_reads_as_distributor_keeps_its_rank_and_is_not_migrated(self):
        contact, invite, member = self.legacy(rank="gold_ed")
        block = self.detail(contact)
        self.assertEqual((block["kind"], block["kind_label"], block["choice"], block["choice_label"]),
                         ("distributor", "Distributor", "gold_ed", "Gold ED"))
        self.assertEqual([k["code"] for k in block["kinds"]], ["prospect", "affiliate", "member", "distributor"])
        self.assertEqual(self.pick(contact, "distributor").status_code, 200)  # the form sends what it shows: nothing changes
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank), ("distributor", "gold_ed"))
        self.assertFalse(OperatorAuditEntry.objects.filter(action="members_distributor_main_group_changed").exists())
        self.assertEqual(self.pick(contact, "member").status_code, 200)  # a real change clears the rank

    def test_only_three_main_groups_are_written(self):
        contact, invite, _ = self.legacy(rank="director")
        for code in ("director", "senior_director", "executive_director", "gold_ed", "platinum_ed", "diamond_ed", "king"):
            response = self.pick(contact, code)
            self.assertEqual(response.status_code, 400, code)
            self.assertIn("main_group", response.json()["error"]["fields"])
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "director")

    def test_after_a_save_the_read_still_carries_pending_claim(self):  # z8uq9mphbm
        contact, invite, _ = self.legacy(claimed=False)
        self.assertEqual(self.pick(contact, "member").status_code, 200)
        block = self.get(self.base + f"{contact.public_id}/main-group/").json()["main_group"]
        self.assertEqual((block["choice"], block["pending_claim"], block["note"]),
                         ("member", True, "Applies when they claim from the Legacy list"))
        claimed, _, _ = self.legacy(claimed=True)
        self.assertEqual(self.pick(claimed, "member").status_code, 200)
        block = self.get(self.base + f"{claimed.public_id}/main-group/").json()["main_group"]
        self.assertEqual((block["pending_claim"], "note" in block), (False, False))

    def test_it_is_saved_with_the_other_fields_in_one_request(self):
        contact, invite, _ = self.legacy(rank="director")
        response = self.pick(contact, "member", first_name="Pia Maria")
        self.assertEqual(response.status_code, 200, response.content)
        contact.refresh_from_db()
        invite.refresh_from_db()
        self.assertEqual((contact.first_name, invite.membership_type, invite.rank), ("Pia Maria", "member", None))

    def test_a_refused_edit_leaves_the_main_group_alone(self):
        contact, invite, _ = self.legacy(rank="director")
        response = self.pick(contact, "member", mobile="not a number")
        self.assertEqual(response.status_code, 400)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank), ("distributor", "director"))

    def test_audits_ids_and_codes_only(self):
        contact, invite, member = self.legacy(rank="director")
        self.pick(contact, "member")
        entry = OperatorAuditEntry.objects.get(action="members_distributor_main_group_changed")
        self.assertEqual(entry.detail, {"invite": invite.public_id, "old_type": "distributor", "new_type": "member",
                                        "old_rank": "director", "new_rank": None})
        self.assertNotIn(member.mobile, str(entry.detail))
        self.pick(contact, "member")  # no change, no second entry
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_distributor_main_group_changed").count(), 1)

    def test_the_groups_follow_at_once(self):
        groups = self.four()
        contact, invite, member = self.legacy(rank="director")
        self.run_changed(member)
        self.assertIn(member.mobile, self.mobiles_in(groups["distributor"]))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.pick(contact, "member").status_code, 200)  # B1: a claimed Legacy Member counts as a member without a pack
        self.assertNotIn(member.mobile, self.mobiles_in(groups["distributor"]))
        self.assertIn(member.mobile, self.mobiles_in(groups["member"]))
        with self.captureOnCommitCallbacks(execute=True):
            self.pick(contact, "distributor")
        self.assertIn(member.mobile, self.mobiles_in(groups["distributor"]))
        self.assertNotIn(member.mobile, self.mobiles_in(groups["member"]))

    def test_own_groups_without_main_group_leave_the_built_in_alone(self):
        groups = self.four()
        contact, invite, member = self.legacy(rank="gold_ed")
        self.run_changed(member)
        own = self.group("Regulars")
        built_in = groups["executive_director"]
        response = self.save(contact, {"groups": [own["id"], built_in]})
        self.assertEqual(response.status_code, 200, response.content)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank), ("distributor", "gold_ed"))
        self.assertIn(member.mobile, self.mobiles_in(built_in))
        self.assertEqual(self.save(contact, {"groups": [built_in]}).status_code, 200)
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "gold_ed")
        self.assertIn(member.mobile, self.mobiles_in(built_in))

    def test_unknown_code_is_400(self):
        contact, invite, _ = self.legacy(rank="director")
        response = self.pick(contact, "king")
        self.assertEqual(response.status_code, 400)
        self.assertIn("main_group", response.json()["error"]["fields"])

    def test_a_pack_only_member_and_a_plain_contact_are_400(self):
        member = self.member(kind="member", pack=True)
        self.assertEqual(self.pick(self.contact_of(member.mobile), "distributor").status_code, 400)
        self.assertEqual(self.pick(self.contact_of("+639170009004"), "member").status_code, 400)
        self.assertEqual(Member.objects.get(pk=member.pk).membership_type, "member")

    def test_unknown_contact_is_404(self):
        self.assertEqual(self.send("patch", self.base + "cont_00000000000000000000/", {"main_group": "member"}).status_code, 404)

    def test_another_owners_contact_is_404_and_unchanged(self):
        ben, ben_base, ben_site = self.ben_site()
        invite = DistributorInvite.objects.create(site=ben_site, username="b2", mobile="+639170009005", rank="director")
        theirs = self.contact_of(invite.mobile, site=ben_site)
        self.assertEqual(self.pick(theirs, "member", base=self.base).status_code, 404)
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "director")

    def test_a_site_cannot_reach_another_sites_invite_by_mobile(self):
        _, _, ben_site = self.ben_site()
        invite = DistributorInvite.objects.create(site=ben_site, username="b3", mobile="+639170009006", rank="director")
        mine = self.contact_of(invite.mobile)  # same number, this owner's contact
        self.assertEqual(self.pick(mine, "member").status_code, 400)
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "director")


class ClaimedMemberMapTests(MainGroupCase):
    """B1: a claimed Legacy person of Type Member is a member without a verified pack."""

    def test_status_and_the_site_read_agree(self):
        claimed = self.member(kind="member")
        DistributorInvite.objects.create(site=self.site, username="cm1", mobile=claimed.mobile, claimed_member=claimed,
                                         membership_type="member")
        plain = self.member(kind="member")
        unclaimed = DistributorInvite.objects.create(site=self.site, username="cm2", mobile=plain.mobile, membership_type="member")
        self.assertEqual(status_map.status(claimed), "member")
        self.assertIsNone(status_map.status(plain))  # an unclaimed row stays out
        by_site = status_map.statuses_for_site(self.site)
        self.assertEqual(by_site[claimed.pk][2], "member")
        self.assertNotIn(plain.pk, by_site)
        self.assertIsNone(unclaimed.claimed_member)

    def test_another_sites_claim_does_not_count(self):
        _, _, ben_site = self.ben_site()
        member = self.member(kind="member")
        DistributorInvite.objects.create(site=ben_site, username="cm3", mobile=member.mobile, claimed_member=member,
                                         membership_type="member")
        self.assertIsNone(status_map.status(member))
        self.assertNotIn(member.pk, status_map.statuses_for_site(self.site))


class ClaimedOnlyFilterTests(MainGroupCase):
    """MYTEAM-CLAIMED-ONLY (Coach Ed, 2026-12-05): the My Team kind and rank filters list real accounts only."""

    def matching(self, **kw):
        from apps.inbox import contact_main_group
        return set(contact_main_group.mobiles_matching(self.site, **kw))

    def test_unclaimed_rows_are_absent_from_kind_and_rank_filters_claimed_ones_present(self):
        _, un_d, _ = self.legacy(rank="director", claimed=False)
        _, un_m, _ = self.legacy(kind="member", claimed=False)
        _, cl_d, member_d = self.legacy(rank="director")
        _, cl_m, member_m = self.legacy(kind="member")
        pack = self.member(kind="member", pack=True)
        self.assertNotIn(un_d.mobile, self.matching(kind="distributor"))
        self.assertNotIn(un_d.mobile, self.matching(rank="director"))
        self.assertNotIn(un_m.mobile, self.matching(kind="member"))
        self.assertIn(member_d.mobile, self.matching(kind="distributor"))
        self.assertIn(member_d.mobile, self.matching(rank="director"))
        self.assertIn(member_m.mobile, self.matching(kind="member"))
        self.assertIn(pack.mobile, self.matching(kind="member"))

    def rows(self, scope=None, **kw):
        from apps.inbox import contacts, contacts_owner
        scope = scope or contacts.site_scope(self.site.account, self.site, via="test")
        out = contacts_owner.listing_out(scope, "", "", "", 50, None, full_mobile=True, **kw)
        return {r["id"]: r for r in out["results"]}

    def test_the_rank_chip_on_the_unfiltered_list_leaves_unclaimed_rows_untagged(self):
        # MYTEAM-TAG-CLAIMED-ONLY: the row tags follow the counters and filters (claimed people only)
        from apps.inbox import contact_main_group
        contact, invite, _ = self.legacy(rank="director", claimed=False)
        self.assertEqual(contact_main_group.mobiles_by_choice(self.site)[invite.mobile], "director")
        self.assertNotIn(invite.mobile, contact_main_group.mobiles_by_choice(self.site, claimed_only=True))
        row = self.rows()[contact.public_id]
        self.assertEqual((row["rank"], row["rank_label"]), ("", ""))

    def test_an_unclaimed_affiliate_invite_has_no_tag_and_a_claimed_verified_affiliate_has_one(self):
        un_contact, _, _ = self.legacy(kind="affiliate", claimed=False)
        member = self.member(kind="affiliate")
        DistributorInvite.objects.create(site=self.site, username=f"af{member.pk}", mobile=member.mobile, claimed_member=member,
                                         membership_type="affiliate")
        cl_contact = self.contact_of(member.mobile)
        self.assertEqual(member.mobile_state, "verified")
        rows = self.rows()
        self.assertEqual((rows[un_contact.public_id]["rank"], rows[un_contact.public_id]["rank_label"]), ("", ""))
        self.assertEqual((rows[cl_contact.public_id]["rank"], rows[cl_contact.public_id]["rank_label"]), ("affiliate", "Affiliate"))

    def test_an_unclaimed_legacy_distributor_or_member_invite_has_no_tag(self):
        d_contact, _, _ = self.legacy(rank="gold_ed", claimed=False)
        m_contact, _, _ = self.legacy(kind="member", claimed=False)
        rows = self.rows()
        for contact in (d_contact, m_contact):
            self.assertEqual((rows[contact.public_id]["rank"], rows[contact.public_id]["rank_label"]), ("", ""))

    def test_a_distributors_list_tags_her_claimed_referrals_only(self):
        from unittest import mock
        from apps.inbox import contacts, member_team
        un_contact, un_invite, _ = self.legacy(kind="affiliate", claimed=False)
        cl_contact, cl_invite, member = self.legacy(rank="director")
        distributor = self.member(kind="distributor")
        scope = contacts.member_scope(distributor)
        self.assertIsNotNone(scope)
        mobiles = {un_invite.mobile, member.mobile}
        with mock.patch.object(member_team, "referred", return_value=[]), \
                mock.patch.object(member_team, "mobiles", return_value=mobiles), \
                mock.patch.object(member_team, "overseas", return_value=[]):
            from apps.inbox import contacts_owner
            out = contacts_owner.listing_out(scope, "", "", "", 50, None, full_mobile=True, team=[])
        # her own contacts are the ones she created; give her both numbers as contacts of her own
        self.assertEqual(out["results"], [])
        from apps.inbox.models import Contact
        for mobile, first in ((un_invite.mobile, "Un"), (member.mobile, "Cl")):
            Contact.objects.create(owner_kind="member", site=self.site, member=distributor, first_name=first, mobile=mobile)
        with mock.patch.object(member_team, "referred", return_value=[]), \
                mock.patch.object(member_team, "mobiles", return_value=mobiles), \
                mock.patch.object(member_team, "overseas", return_value=[]):
            out = contacts_owner.listing_out(scope, "", "", "", 50, None, full_mobile=True, team=[])
        by = {r["first_name"]: r for r in out["results"]}
        self.assertEqual((by["Un"]["rank"], by["Un"]["rank_label"]), ("", ""))
        self.assertEqual((by["Cl"]["rank"], by["Cl"]["rank_label"]), ("director", "Director"))

    def test_another_sites_claimed_member_never_appears(self):
        _, _, ben_site = self.ben_site()
        member = self.member(kind="member")
        DistributorInvite.objects.create(site=ben_site, username="co1", mobile=member.mobile, claimed_member=member,
                                         membership_type="member")
        self.assertNotIn(member.mobile, self.matching(kind="member"))


class MainGroupSearchTests(MainGroupCase):
    """CONTACT-UPDATE-FIXES-2 (z8uq9mtbwh): a search that is a main-group label filters by main group."""

    def setUp(self):
        super().setUp()
        self.p1 = self.contact_of("+639190000001")
        self.p2 = self.contact_of("+639190000002")
        self.aff, _, _ = self.legacy(kind="affiliate", claimed=False)
        self.mem, _, _ = self.legacy(kind="member")
        self.dist, _, _ = self.legacy(rank="director")
        self.ed, _, _ = self.legacy(rank="diamond_ed", claimed=False)

    def ids(self, q, scope=None, **kw):
        from apps.inbox import contacts, contacts_owner
        scope = scope or contacts.site_scope(self.site.account, self.site, via="test")
        out = contacts_owner.listing_out(scope, "", q, "", 50, None, full_mobile=True, **kw)
        return {r["id"] for r in out["results"]}, out["count"]

    def test_each_label_singular_plural_any_case_owner_view(self):
        want = {
            "prospect": {self.p1, self.p2}, "Prospects": {self.p1, self.p2}, "  PROSPECT ": {self.p1, self.p2},
            "affiliate": {self.aff}, "affiliates": {self.aff}, "member": {self.mem}, "Members": {self.mem},
            "distributor": {self.dist, self.ed}, "DISTRIBUTORS": {self.dist, self.ed},
        }
        for q, contacts in want.items():
            ids, count = self.ids(q)
            self.assertEqual(ids, {c.public_id for c in contacts}, q)
            self.assertEqual(count, len(contacts), q)

    def test_prospect_excludes_every_non_prospect_and_a_limit_keeps_the_count(self):
        from apps.inbox import contacts, contacts_owner
        scope = contacts.site_scope(self.site.account, self.site, via="test")
        out = contacts_owner.listing_out(scope, "", "prospect", "", 1, None, full_mobile=True)
        self.assertEqual((len(out["results"]), out["count"]), (1, 2))
        self.assertIsNotNone(out["next"])

    def test_any_other_query_keeps_the_name_search(self):
        ids, _ = self.ids("Pia")
        self.assertIn(self.p1.public_id, ids)
        self.assertEqual(self.ids("prospec")[0], set())
        self.assertIn(self.p1.public_id, self.ids("0919 000 0001")[0])

    def test_a_distributor_sees_only_her_own_contacts(self):
        from unittest import mock
        from apps.inbox import contacts, member_team
        distributor = self.member(kind="distributor")
        scope = contacts.member_scope(distributor)
        mine = {c.mobile: Contact.objects.create(owner_kind="member", site=self.site, member=distributor, first_name="Own", mobile=c.mobile)
                for c in (self.p1, self.mem, self.aff)}
        team = {self.mem.mobile, self.aff.mobile}
        with mock.patch.object(member_team, "referred", return_value=[]), mock.patch.object(member_team, "mobiles", return_value=team), \
                mock.patch.object(member_team, "overseas", return_value=[]):
            pros = self.ids("prospects", scope, team=[])
            mems = self.ids("members", scope, team=[])
            dists = self.ids("distributor", scope, team=[])
        self.assertEqual(pros[0], {mine[self.p1.mobile].public_id})
        self.assertEqual(mems[0], {mine[self.mem.mobile].public_id})
        self.assertEqual(dists, (set(), 0))  # the store's other contacts never show

    def test_screen_off_falls_back_to_name_search(self):
        with override_settings(MEMBERS_ENABLED=False):
            self.assertEqual(self.ids("prospect"), (set(), 0))
