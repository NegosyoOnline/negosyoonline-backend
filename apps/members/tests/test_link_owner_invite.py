"""members_link_owner_invite: link a store owner's Member to their own unclaimed Legacy invite (one-off, audited)."""
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.members import services, sessions
from apps.members.models import DISTRIBUTOR_TYPE, MEMBER_TYPE, DistributorInvite
from apps.members.tests.base import BASE, HOST, MembersTestCase
from apps.operators.models import OperatorAuditEntry
from apps.storefront.tests.base import SECRET


class LinkOwnerInviteTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.site.owner_member = self.member
        self.site.owner_member_linked_at = timezone.now()
        self.site.save(update_fields=["owner_member", "owner_member_linked_at"])
        self.invite = DistributorInvite.objects.create(
            site=self.site, username="Mariaboss", mobile="+639170000099", rank="diamond_ed",
            membership_type=DISTRIBUTOR_TYPE)

    def run_cmd(self, *args, username="mariaboss", site=None):
        out = StringIO()
        call_command("members_link_owner_invite", "--site", site or self.site.public_id, "--username", username,
                     *args, stdout=out)
        return out.getvalue()

    def refused(self, *args, **kw):
        with self.assertRaises(CommandError) as ctx:
            self.run_cmd(*args, **kw)
        self.assertIn("nothing was written", str(ctx.exception))
        self.invite.refresh_from_db()
        return str(ctx.exception)

    def audit(self, action):
        return OperatorAuditEntry.objects.filter(action=action)

    def my_rank(self):
        _, raw = sessions.issue_session(self.site, self.member)
        response = self.client.post(
            BASE + "me/", {"host": HOST, "token": raw}, content_type="application/json", secure=True,
            HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
        return response.json()["member"]["rank"]

    def test_dry_run_writes_nothing(self):
        out = self.run_cmd()
        self.assertIn("DRY RUN", out)
        self.assertIn(self.invite.public_id, out)
        self.assertIn("invite.rank unchanged: diamond_ed", out)
        self.assertIn("member.membership_type: 'member' -> 'distributor'", out)
        self.assertIn("NOT done without --as-claim", out)
        self.invite.refresh_from_db()
        self.member.refresh_from_db()
        self.assertIsNone(self.invite.claimed_member_id)
        self.assertIsNone(self.invite.claimed_at)
        self.assertEqual(self.member.membership_type, MEMBER_TYPE)
        self.assertFalse(self.audit("members_distributor_owner_linked").exists())

    def test_apply_links_and_the_rank_shows(self):
        self.assertIsNone(self.my_rank())
        self.run_cmd("--apply")
        self.invite.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual(self.invite.claimed_member_id, self.member.pk)
        self.assertIsNotNone(self.invite.claimed_at)
        self.assertEqual(self.invite.rank, "diamond_ed")
        self.assertEqual(self.member.membership_type, MEMBER_TYPE)  # member side untouched without --as-claim
        self.assertEqual(self.member.referral_username, "")
        self.assertIsNone(self.member.username_confirmed_at)
        self.assertEqual(self.my_rank(), "diamond_ed")
        row = self.audit("members_distributor_owner_linked").get()
        self.assertEqual((row.target_type, row.target_id), ("site", self.site.public_id))
        self.assertEqual(row.detail, {"invite": self.invite.public_id, "member": self.member.public_id,
                                      "as_claim": False, "previous": {}, "new": {}})
        self.assertNotIn("0099", str(row.detail))

    def test_apply_refreshes_auto_groups(self):
        from unittest import mock

        with mock.patch.object(services, "_auto_groups") as groups:
            self.run_cmd()
            groups.assert_not_called()
            self.run_cmd("--apply")
        groups.assert_called_once()

    def test_already_linked_to_the_same_member_exits_zero(self):
        self.run_cmd("--apply")
        out = self.run_cmd("--apply")
        self.assertIn("already linked", out)
        self.assertEqual(self.audit("members_distributor_owner_linked").count(), 1)

    def test_refusals(self):
        self.assertIn("no invite", self.refused(username="nobody"))
        # claimed by someone else
        other = self.new_member(email="x@buyer.test", mobile="09170000055", name="Other Person")
        self.invite.claimed_member, self.invite.claimed_at = other, timezone.now()
        self.invite.save()
        self.assertIn("claimed by someone else", self.refused("--apply"))
        self.assertEqual(self.invite.claimed_member_id, other.pk)
        # the member claimed another invite on this site
        self.invite.claimed_member = self.invite.claimed_at = None
        self.invite.save()
        second = DistributorInvite.objects.create(
            site=self.site, username="second", mobile="+639170000098", claimed_member=self.member,
            claimed_at=timezone.now())
        self.assertIn(second.public_id, self.refused("--apply"))
        self.assertIsNone(self.invite.claimed_member_id)
        self.assertFalse(self.audit("members_distributor_owner_linked").exists())

    def test_no_owner_and_wrong_site_owner_are_refused(self):
        foreign = self.new_member(site=self.other_site, email="f@buyer.test", mobile="09170000066")
        self.site.owner_member = foreign
        self.site.save(update_fields=["owner_member"])
        self.assertIn("does not belong", self.refused("--apply"))
        self.site.owner_member = None
        self.site.save(update_fields=["owner_member"])
        self.assertIn("no owner member", self.refused("--apply"))
        with self.assertRaises(CommandError):
            self.run_cmd(site="site_missing")

    def test_another_sites_invite_is_never_found(self):
        DistributorInvite.objects.create(site=self.other_site, username="elsewhere", mobile="+639170000077")
        self.assertIn("no invite", self.refused(username="elsewhere"))

    def test_warnings_for_mobile_and_username_mismatch(self):
        out = self.run_cmd()
        self.assertIn("WARNING: the member's mobile differs", out)
        self.assertIn("WARNING: the member's username differs", out)
        self.assertNotIn("0099", out)

    def test_no_warning_when_they_match(self):
        self.member.mobile = self.invite.mobile
        self.member.referral_username = "mariaboss"
        self.member.save()
        self.assertNotIn("WARNING", self.run_cmd())

    def test_as_claim_applies_the_member_side_and_reverse_restores_it(self):
        out = self.run_cmd("--apply", "--as-claim")
        self.assertIn("included by --as-claim", out)
        self.member.refresh_from_db()
        self.assertEqual(self.member.membership_type, DISTRIBUTOR_TYPE)
        self.assertEqual(self.member.referral_username, "Mariaboss")
        self.assertIsNotNone(self.member.username_confirmed_at)
        row = self.audit("members_distributor_owner_linked").get()
        self.assertTrue(row.detail["as_claim"])
        self.assertEqual(row.detail["previous"]["membership_type"], MEMBER_TYPE)
        self.assertNotIn("Mariaboss", str(row.detail))
        self.run_cmd("--reverse", "--apply")
        self.member.refresh_from_db()
        self.invite.refresh_from_db()
        self.assertEqual(self.member.membership_type, MEMBER_TYPE)
        self.assertEqual(self.member.referral_username, "")
        self.assertIsNone(self.member.username_confirmed_at)
        self.assertIsNone(self.invite.claimed_member_id)
        self.assertIsNone(self.invite.claimed_at)
        self.assertEqual(self.invite.rank, "diamond_ed")
        self.assertEqual(self.audit("members_distributor_owner_unlinked").get().detail["restored"],
                         ["membership_type", "referral_username", "username_confirmed_at"])

    def test_reverse_is_a_dry_run_by_default_and_unlinks(self):
        self.run_cmd("--apply")
        self.assertIn("DRY RUN", self.run_cmd("--reverse"))
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.claimed_member_id, self.member.pk)
        self.run_cmd("--reverse", "--apply")
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.claimed_member_id)
        self.assertIsNone(self.my_rank())
        self.assertEqual(self.audit("members_distributor_owner_unlinked").count(), 1)
        self.assertIn("not linked", self.run_cmd("--reverse", "--apply"))

    def test_reverse_refuses_a_claim_this_command_did_not_make(self):
        self.invite.claimed_member, self.invite.claimed_at = self.member, timezone.now()
        self.invite.save()
        self.assertIn("not made by this command", self.refused("--reverse", "--apply"))
        self.assertEqual(self.invite.claimed_member_id, self.member.pk)
