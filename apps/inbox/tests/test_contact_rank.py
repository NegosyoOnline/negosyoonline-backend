"""AUTO-GROUPS follow-up (z8uq9mn888): the owner changes a Santé distributor's rank from the person's contact.
Every name and number is made up."""
from django.test import override_settings

from apps.inbox.models import Contact
from apps.inbox.tests import test_auto_groups as auto
from apps.members.models import DistributorInvite
from apps.operators.models import OperatorAuditEntry

members_on = override_settings(MEMBERS_ENABLED=True)
RANKS = ["director", "senior_director", "executive_director", "gold_ed", "platinum_ed", "diamond_ed"]


@members_on
@auto.on
class ContactRankCase(auto.MapCase):
    def contact_of(self, mobile, site=None):
        return Contact.objects.create(
            owner_kind="site", site=site or self.site, first_name="Pia", mobile=mobile,
            created_by_account=(site or self.site).account,
        )

    def url(self, contact, base=None):
        return (base or self.base) + f"{contact.public_id}/rank/"

    def rank(self, contact, rank, client=None, base=None):
        return self.send("patch", self.url(contact, base), {"rank": rank}, client=client)


class DetailTests(ContactRankCase):
    def test_a_claimed_verified_distributor_shows_the_block(self):
        member = self.member(kind="distributor", rank="gold_ed")
        contact = self.contact_of(member.mobile)
        block = self.get(self.base + f"{contact.public_id}/").json()["sante_rank"]
        invite = DistributorInvite.objects.get(claimed_member=member)
        self.assertEqual((block["invite_id"], block["rank"], block["rank_label"]), (invite.public_id, "gold_ed", "Gold ED"))
        self.assertEqual([r["code"] for r in block["ranks"]], RANKS)

    def test_an_unclaimed_invite_by_mobile_shows_the_block_not_ranked(self):
        contact = self.contact_of("+639170009001")
        DistributorInvite.objects.create(site=self.site, username="un1", mobile=contact.mobile)
        block = self.get(self.base + f"{contact.public_id}/").json()["sante_rank"]
        self.assertEqual((block["rank"], block["rank_label"]), (None, None))

    def test_a_plain_contact_or_a_plain_member_has_none(self):
        plain = self.contact_of("+639170009002")
        self.assertIsNone(self.get(self.base + f"{plain.public_id}/").json()["sante_rank"])
        member = self.member(kind="member")
        contact = self.contact_of(member.mobile)
        self.assertIsNone(self.get(self.base + f"{contact.public_id}/").json()["sante_rank"])

    def test_another_sites_invite_does_not_count(self):
        _, _, ben_site = self.ben_site()
        DistributorInvite.objects.create(site=ben_site, username="b1", mobile="+639170009003")
        contact = self.contact_of("+639170009003")
        self.assertIsNone(self.get(self.base + f"{contact.public_id}/").json()["sante_rank"])


class GetRankTests(ContactRankCase):
    def audits(self):
        from apps.accounts.models import AccountAuditEvent
        return AccountAuditEvent.objects.count()

    def test_returns_the_block_and_writes_no_audit(self):
        member = self.member(kind="distributor", rank="gold_ed")
        contact = self.contact_of(member.mobile)
        before = self.audits()
        response = self.get(self.url(contact))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["sante_rank"]["rank"], "gold_ed")
        self.assertEqual(self.audits(), before)

    def test_null_for_a_non_distributor(self):
        response = self.get(self.url(self.contact_of("+639170009010")))
        self.assertEqual((response.status_code, response.json()), (200, {"sante_rank": None}))

    def test_unknown_and_foreign_contacts_are_404(self):
        self.assertEqual(self.get(self.base + "cont_00000000000000000000/rank/").status_code, 404)
        _, ben_base, ben_site = self.ben_site()
        theirs = self.contact_of("+639170009011", site=ben_site)
        self.assertEqual(self.get(self.url(theirs)).status_code, 404)
        self.assertEqual(self.get(ben_base + f"{theirs.public_id}/rank/").status_code, 404)  # this owner's session on the other site


class PatchTests(ContactRankCase):
    def test_sets_and_clears_the_rank_and_audits_ids_only(self):
        member = self.member(kind="distributor", rank="director")
        contact = self.contact_of(member.mobile)
        response = self.rank(contact, "platinum_ed")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["rank"], response.json()["rank_label"]), ("platinum_ed", "Platinum ED"))
        self.assertEqual(DistributorInvite.objects.get(claimed_member=member).rank, "platinum_ed")
        entry = OperatorAuditEntry.objects.get(action="members_distributor_rank_changed")
        self.assertNotIn(member.mobile, str(entry.detail))
        self.assertIsNone(self.rank(contact, None).json()["rank"])

    def test_the_auto_groups_follow(self):
        groups = self.four()
        member = self.member(kind="distributor", rank="director", pack=True)
        self.run_changed(member)
        self.assertIn(member.mobile, self.mobiles_in(groups["distributor"]))
        contact = Contact.objects.get(owner_kind="site", site=self.site, mobile=member.mobile)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.rank(contact, "gold_ed")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(member.mobile, self.mobiles_in(groups["distributor"]))
        self.assertIn(member.mobile, self.mobiles_in(groups["executive_director"]))

    def test_unknown_code_is_400(self):
        member = self.member(kind="distributor")
        contact = self.contact_of(member.mobile)
        self.assertEqual(self.rank(contact, "king").status_code, 400)

    def test_a_non_distributor_contact_is_404(self):
        self.assertEqual(self.rank(self.contact_of("+639170009004"), "gold_ed").status_code, 404)
        member = self.member(kind="member")
        self.assertEqual(self.rank(self.contact_of(member.mobile), "gold_ed").status_code, 404)

    def test_unknown_contact_is_404(self):
        self.assertEqual(self.send("patch", self.base + "cont_00000000000000000000/rank/", {"rank": None}).status_code, 404)

    def test_another_owners_contact_is_404_and_unchanged(self):
        ben, ben_base, ben_site = self.ben_site()
        invite = DistributorInvite.objects.create(site=ben_site, username="b2", mobile="+639170009005", rank="director")
        theirs = self.contact_of(invite.mobile, site=ben_site)
        self.assertEqual(self.rank(theirs, "gold_ed", base=self.base).status_code, 404)
        self.assertEqual(self.send("patch", ben_base + f"{theirs.public_id}/rank/", {"rank": "gold_ed"}).status_code, 404)  # this owner's session on the other site
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "director")

    def test_members_switch_off_is_404_and_no_block(self):
        member = self.member(kind="distributor", rank="director")
        contact = self.contact_of(member.mobile)
        with override_settings(MEMBERS_ENABLED=False):
            self.assertEqual(self.rank(contact, "gold_ed").status_code, 404)
            self.assertIsNone(self.get(self.base + f"{contact.public_id}/").json()["sante_rank"])
        self.assertEqual(DistributorInvite.objects.get(claimed_member=member).rank, "director")
