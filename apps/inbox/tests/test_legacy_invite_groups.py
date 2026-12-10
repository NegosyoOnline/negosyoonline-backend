"""LEGACY-INVITE-GROUPS (z8uq9mry2j): flagged store groups drop contacts that match a Member of the same site.
Every name and number is made up."""
import io
from contextlib import redirect_stdout
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone

from apps.common.testing import eager_tasks
from apps.inbox import auto_groups, legacy_invite_groups as lig
from apps.inbox.models import Contact, ContactGroup, LegacyInviteRemoval
from apps.inbox.tests import test_auto_groups as ag
from apps.inquiries import store_bulk
from apps.members import services
from apps.members.models import Member


@eager_tasks
class DropCase(ag.MapCase):
    def setUp(self):
        super().setUp()
        self.flagged = self.mkgroup("TWC Inc Pro Subscribers", drop=True)
        self.other = self.mkgroup("Friends")

    def mkgroup(self, name, drop=False, site=None):
        return ContactGroup.objects.create(owner_kind="site", site=site or self.site, name=name, drop_members=drop)

    def contact(self, mobile, groups=(), site=None):
        site = site or self.site
        contact = Contact.objects.create(
            owner_kind="site", site=site, first_name="Ana", mobile=mobile, created_by_account=site.account)
        contact.groups.set(groups)
        return contact

    def acct(self, mobile="+639171110001", site=None):
        ag.MapCase.n += 1
        return Member.objects.create(
            site=site or self.site, full_name="Pia Reyes", mobile=mobile, email=f"l{ag.MapCase.n}@x.test",
            mobile_state="verified")

    def in_group(self, group):
        return set(Contact.objects.filter(groups=group).values_list("mobile", flat=True))

    def changed(self, member):
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(member)


class RuleTests(DropCase):
    def test_a_member_with_no_contact_does_nothing(self):
        self.changed(self.acct())
        self.assertEqual(LegacyInviteRemoval.objects.count(), 0)

    def test_trigger_removes_the_contact_from_the_flagged_group_only(self):
        c = self.contact("+639171110001", [self.flagged, self.other])
        keep = self.contact("+639171110002", [self.flagged])
        member = self.acct()
        self.changed(member)
        self.assertEqual(self.in_group(self.flagged), {"+639171110002"})
        self.assertEqual(self.in_group(self.other), {"+639171110001"})  # its other group stays
        self.assertTrue(Contact.objects.filter(pk=c.pk).exists() and Contact.objects.filter(pk=keep.pk).exists())
        row = LegacyInviteRemoval.objects.get()
        self.assertEqual((row.group, row.contact, row.member, row.source), (self.flagged, c, member, "trigger"))

    def test_an_already_removed_contact_gets_no_second_log_row(self):
        self.contact("+639171110001", [self.flagged])
        member = self.acct()
        self.changed(member)
        self.changed(member)
        auto_groups.reconcile_site(self.site)
        self.assertEqual(LegacyInviteRemoval.objects.count(), 1)

    def test_an_unflagged_group_is_untouched(self):
        self.contact("+639171110001", [self.other])
        self.changed(self.acct())
        self.assertEqual(self.in_group(self.other), {"+639171110001"})
        self.assertEqual(LegacyInviteRemoval.objects.count(), 0)

    def test_a_member_of_another_site_is_ignored(self):
        _, _, other_site = self.ben_site()
        self.contact("+639171110001", [self.flagged])
        self.changed(self.acct(site=other_site))
        auto_groups.reconcile_site(self.site)
        self.assertEqual(self.in_group(self.flagged), {"+639171110001"})
        self.assertEqual(LegacyInviteRemoval.objects.count(), 0)

    def test_a_flagged_group_of_another_site_is_not_touched_by_this_sites_member(self):
        _, _, other_site = self.ben_site()
        theirs_group = self.mkgroup("Theirs", drop=True, site=other_site)
        self.contact("+639171110001", [theirs_group], site=other_site)
        self.changed(self.acct())
        self.assertEqual(self.in_group(theirs_group), {"+639171110001"})

    def test_a_mobile_in_a_different_format_still_matches(self):
        self.contact("09171110001", [self.flagged])
        self.contact("639171110002", [self.flagged])
        self.contact("9171110003", [self.flagged])
        for number in ("+639171110001", "+639171110002", "+639171110003"):
            self.changed(self.acct(number))
        self.assertEqual(self.in_group(self.flagged), set())
        self.assertEqual(LegacyInviteRemoval.objects.count(), 3)

    def test_any_member_state_counts(self):
        self.contact("+639171110001", [self.flagged])
        member = self.acct()
        Member.objects.filter(pk=member.pk).update(mobile_state="pending")
        self.changed(member)
        self.assertEqual(self.in_group(self.flagged), set())

    def test_nightly_reconcile_site_heals_a_missed_trigger(self):
        self.contact("+639171110001", [self.flagged])
        self.acct()
        auto_groups.reconcile_site(self.site)
        self.assertEqual(self.in_group(self.flagged), set())
        self.assertEqual(LegacyInviteRemoval.objects.get().source, "nightly")

    @override_settings(SANTE_AUTO_GROUPS_ENABLED=True)
    def test_it_works_with_auto_groups_on_and_sync_member_directly(self):
        self.contact("+639171110001", [self.flagged])
        member = self.acct()
        auto_groups.sync_member(member.pk)
        self.assertEqual(self.in_group(self.flagged), set())
        self.assertEqual(LegacyInviteRemoval.objects.get().source, "trigger")

    def test_it_never_raises_into_the_caller(self):
        self.contact("+639171110001", [self.flagged])
        member = self.acct()
        with mock.patch.object(lig, "plan", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.inbox.legacy_invite_groups", level="WARNING"):
                self.assertEqual(lig.drop_for_member(member), 0)
                self.assertEqual(lig.drop_for_site(self.site), 0)

    def test_creating_a_member_triggers_it(self):
        self.contact("+639171110001", [self.flagged])
        with self.captureOnCommitCallbacks(execute=True):
            services.create_member(self.site, full_name="New Person", mobile="+639171110001", email="new@x.test")
        self.assertEqual(self.in_group(self.flagged), set())

    def test_the_bulk_sms_group_count_and_preview_drop(self):
        self.contact("+639171110001", [self.flagged])
        self.contact("+639171110002", [self.flagged])
        picked = {"groups": [self.flagged.public_id]}
        _, _, before = store_bulk._select_pick(self.site, self.site.account, picked)
        self.assertEqual(before, 2)
        self.changed(self.acct())
        chosen, _, after = store_bulk._select_pick(self.site, self.site.account, picked)
        self.assertEqual((after, [m for _, _, m in chosen]), (1, ["+639171110002"]))


class CommandTests(DropCase):
    def run_cmd(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            call_command("inbox_legacy_invite_groups", "--site", self.site.public_id, *args, stdout=out)
        return out.getvalue()

    def fixture(self):
        self.pick = self.mkgroup("TWC Inc Basic Subscribers")
        self.contact("+639171110001", [self.pick, self.other])
        self.contact("09171110002", [self.pick])
        self.contact("+639171110003", [self.pick])
        self.acct("+639171110001")
        self.acct("+639171110002")

    def test_dry_run_changes_nothing(self):
        self.fixture()
        text = self.run_cmd("--group", self.pick.public_id)
        self.assertIn("before 3, to remove 2, after 1", text)
        self.assertNotIn("+63917", text)
        self.pick.refresh_from_db()
        self.assertFalse(self.pick.drop_members)
        self.assertEqual(len(self.in_group(self.pick)), 3)
        self.assertEqual(LegacyInviteRemoval.objects.count(), 0)

    def test_apply_flags_and_sweeps_then_undo_restores(self):
        self.fixture()
        self.run_cmd("--group", self.pick.public_id, "--apply")
        self.pick.refresh_from_db()
        self.assertTrue(self.pick.drop_members)
        self.assertEqual(self.in_group(self.pick), {"+639171110003"})
        self.assertEqual(self.in_group(self.other), {"+639171110001"})
        self.assertEqual(set(LegacyInviteRemoval.objects.values_list("source", flat=True)), {"sweep"})
        dry = self.run_cmd("--undo")
        self.assertIn("to restore 2, will be unflagged", dry)
        self.assertIn("2 removal(s) would be put back", dry)
        self.pick.refresh_from_db()
        self.assertTrue(self.pick.drop_members)
        self.assertEqual(len(self.in_group(self.pick)), 1)
        self.run_cmd("--undo", "--apply")
        self.assertEqual(self.in_group(self.pick), {"+639171110001", "09171110002", "+639171110003"})
        self.assertEqual(LegacyInviteRemoval.objects.filter(undone_at__isnull=True).count(), 0)
        self.assertIn("Put back 0", self.run_cmd("--undo", "--apply"))

    def test_undo_sticks_and_a_later_sync_does_not_remove_again(self):
        self.fixture()
        self.run_cmd("--group", self.pick.public_id, "--apply")
        self.run_cmd("--undo", "--apply")
        self.pick.refresh_from_db()
        self.assertFalse(self.pick.drop_members)
        member = Member.objects.filter(site=self.site).first()
        auto_groups.sync_member(member.pk)
        auto_groups.reconcile_site(self.site)
        self.assertEqual(len(self.in_group(self.pick)), 3)

    def test_group_scoped_undo_leaves_the_other_flagged_group_alone(self):
        self.fixture()
        self.contact("+639171110005", [self.flagged])
        self.acct("+639171110005")
        self.run_cmd("--group", self.pick.public_id, "--group", self.flagged.public_id, "--apply")
        self.assertEqual(self.in_group(self.flagged), set())
        text = self.run_cmd("--undo", "--apply", "--group", self.pick.public_id)
        self.assertIn(self.pick.public_id, text)
        self.assertNotIn(self.flagged.public_id, text)
        self.pick.refresh_from_db()
        self.flagged.refresh_from_db()
        self.assertEqual((self.pick.drop_members, self.flagged.drop_members), (False, True))
        self.assertEqual(len(self.in_group(self.pick)), 3)
        self.assertEqual(self.in_group(self.flagged), set())
        self.assertEqual(LegacyInviteRemoval.objects.filter(group=self.flagged, undone_at__isnull=True).count(), 1)

    def test_undo_since_only_restores_later_rows(self):
        self.fixture()
        self.run_cmd("--group", self.pick.public_id, "--apply")
        future = (timezone.now() + timedelta(days=1)).isoformat()
        self.assertIn("Put back 0", self.run_cmd("--undo", "--apply", "--since", future))
        self.assertEqual(len(self.in_group(self.pick)), 1)

    def test_a_non_site_or_foreign_group_is_refused(self):
        _, _, other_site = self.ben_site()
        theirs = self.mkgroup("Theirs", site=other_site)
        with self.assertRaises(CommandError):
            self.run_cmd("--group", theirs.public_id)
        hq = ContactGroup.objects.create(owner_kind="hq", name="HQ list")
        with self.assertRaises(CommandError):
            self.run_cmd("--group", hq.public_id)
        with self.assertRaises(CommandError):
            self.run_cmd("--group", "grp_nope")

    def test_the_flag_is_site_only_in_the_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ContactGroup.objects.create(owner_kind="hq", name="HQ x", drop_members=True)
