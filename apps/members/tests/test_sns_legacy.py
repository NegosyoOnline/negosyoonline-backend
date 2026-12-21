"""SNS list: legacy subscribers (DistributorInvite) on the list, and the move to the member at claim (z8uq9mv645)."""
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.utils import IntegrityError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.members import overview, sns
from apps.members.models import DISTRIBUTOR_TYPE, DistributorInvite, Member, SnsList, SnsListMember
from apps.members.tests.test_claim import MOBILE, TYPED, ClaimCase
from apps.members.tests.test_owner_overview import SnsTests, last_month, member
from apps.members.tests.base import MembersTestCase


def invite(site, username, mobile, name="", **kw):
    return DistributorInvite.objects.create(site=site, username=username, mobile=mobile, full_name=name, **kw)


@override_settings(PACK_ENABLED=True, SHOP_ENABLED=True)
class LegacyUploadTests(SnsTests):
    # Reuses SnsTests' owner fixtures (self.a Ana_Reyes, self.b bongbong, self.site); its own tests run again here.
    def setUp(self):
        super().setUp()
        self.legacy_u = invite(self.site, "Legacy_One", "+639181110001", "Lena Legacy")
        self.legacy_m = invite(self.site, "legacy_two", "+639181110002", "Mara Legacy")

    def answer(self, csv):
        r = self.up(csv)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_matches_by_username_and_by_mobile(self):
        body = self.answer(b"Username,Mobile,CV\nLEGACY_ONE,,15\n,09181110002,20\n")
        self.assertEqual((body["matched"], body["matched_legacy"], body["not_found"]), (0, 2, 0))
        self.assertEqual(set(SnsListMember.objects.values_list("invite_id", flat=True)),
                         {self.legacy_u.pk, self.legacy_m.pk})
        self.assertFalse(SnsListMember.objects.filter(member__isnull=False).exists())

    def test_member_wins_over_invite(self):
        invite(self.site, "ana_reyes_old", "+639171110001", "Ana Old")  # same mobile as member Ana
        body = self.answer(b"Username,Mobile,CV\n,09171110001,15\n")
        self.assertEqual((body["matched"], body["matched_legacy"]), (1, 0))
        self.assertEqual([m.member for m in SnsListMember.objects.all()], [self.a])
        invite(self.site, "bongbong2", "+639181110099")
        # a username that is a member's AND an invite's: the member
        DistributorInvite.objects.filter(pk=self.legacy_u.pk).update(username="bongbong_x")
        body = self.answer(b"Username,CV\nbongbong,15\n")
        self.assertEqual((body["matched"], body["matched_legacy"]), (1, 0))

    def test_claimed_invite_counts_as_its_member(self):
        DistributorInvite.objects.filter(pk=self.legacy_u.pk).update(claimed_member=self.b, claimed_at=timezone.now())
        body = self.answer(b"Username,CV\nlegacy_one,15\n")
        self.assertEqual((body["matched"], body["matched_legacy"], body["not_found"]), (1, 0, 0))
        entry = SnsListMember.objects.get()
        self.assertEqual((entry.member, entry.invite), (self.b, None))

    def test_deactivated_invite_is_not_found(self):
        DistributorInvite.objects.filter(pk=self.legacy_u.pk).update(deactivated_at=timezone.now())
        body = self.answer(b"Username,CV\nlegacy_one,15\n")
        self.assertEqual((body["matched"], body["matched_legacy"], body["not_found"], body["unmatched_rows"]),
                         (0, 0, 1, [2]))
        self.assertEqual(SnsListMember.objects.count(), 0)
        self.assertNotIn("legacy_one", str(body))

    def test_another_site_invite_never_matches(self):
        invite(self.site2, "elsewhere", "+639181110077", "Else Where")
        body = self.answer(b"Username,CV\nelsewhere,15\n")
        self.assertEqual((body["matched_legacy"], body["not_found"]), (0, 1))

    def test_dedupe_one_row_per_member_and_per_invite(self):
        # username row and mobile row are two people in the file but hit the same targets
        body = self.answer(b"Username,Mobile,CV\nlegacy_one,,15\n,09181110001,15\nana_reyes,,15\n,09171110001,15\n")
        self.assertEqual((body["matched"], body["matched_legacy"], body["not_found"]), (1, 1, 0))
        self.assertEqual(SnsListMember.objects.count(), 2)
        DistributorInvite.objects.filter(pk=self.legacy_m.pk).update(claimed_member=self.a, claimed_at=timezone.now())
        body = self.answer(b"Username,Mobile,CV\nana_reyes,,15\nlegacy_two,,15\n")  # claimed invite lands on Ana too
        self.assertEqual((body["matched"], SnsListMember.objects.count()), (1, 1))

    def test_summary_and_listing_include_legacy_rows(self):
        self.answer(b"Username,CV\nana_reyes,15\nlegacy_one,15\nlegacy_two,15\nbongbong,15\n")
        got = self.listed().json()
        self.assertEqual(got["items"], [
            {"name": "Ana Reyes", "username": "Ana_Reyes", "legacy": False},
            {"name": "Bong", "username": "bongbong", "legacy": False},
            {"name": "Lena Legacy", "username": "Legacy_One", "legacy": True},
            {"name": "Mara Legacy", "username": "legacy_two", "legacy": True}])
        self.assertEqual(overview.overview_kpis(self.site)["sns_last_month"]["count"], 4)
        self.assertEqual(sns.summary(self.site)["count"], 4)

    def test_answer_keys(self):
        body = self.answer(b"Username,CV\nlegacy_one,15\n")
        self.assertEqual(set(body), {"month", "month_label", "matched", "matched_legacy", "not_found",
                                     "unmatched_rows", "products"})

    def test_a_reupload_replaces_legacy_rows(self):
        self.answer(b"Username,CV\nlegacy_one,15\n")
        self.answer(b"Username,CV\nlegacy_two,15\n")
        self.assertEqual(list(SnsListMember.objects.values_list("invite_id", flat=True)), [self.legacy_m.pk])

    def test_row_constraints(self):
        sns_list = SnsList.objects.create(site=self.site, month=last_month())
        with self.assertRaises(IntegrityError):
            SnsListMember.objects.create(sns_list=sns_list)  # neither member nor invite


class ClaimAttachTests(ClaimCase):
    def setUp(self):
        super().setUp()
        self.sns_list = SnsList.objects.create(site=self.site, month=last_month())
        self.entry = SnsListMember.objects.create(sns_list=self.sns_list, invite=self.invite)

    def test_claim_moves_the_row_to_the_new_member(self):
        done = self.finish(self.to_ticket()["ticket"])
        self.assertEqual(done.status_code, 200, done.content)
        entry = SnsListMember.objects.get()
        self.assertEqual((entry.pk, entry.invite_id), (self.entry.pk, self.invite.pk))
        self.assertEqual(entry.member, Member.objects.get(site=self.site, mobile=MOBILE))
        self.assertEqual(sns.summary(self.site)["count"], 1)
        self.assertEqual(sns.listing(self.site)["items"][0]["legacy"], False)

    def test_listing_and_count_after_claim_show_the_person_once(self):
        before = sns.summary(self.site)["count"]
        done = self.finish(self.to_ticket()["ticket"])
        self.assertEqual(done.status_code, 200, done.content)
        items = sns.listing(self.site)["items"]
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["legacy"])
        self.assertEqual(sns.summary(self.site)["count"], before)

    def test_attach_claimed_directly_lists_the_person_once(self):
        person = self.new_member(email="d@buyer.test", mobile="09170000055", name="Direct")
        sns.attach_claimed(self.invite, person)
        items = sns.listing(self.site)["items"]
        self.assertEqual([(i["name"], i["legacy"]) for i in items], [("Direct", False)])
        self.assertEqual(sns.summary(self.site)["count"], 1)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.invite_id, self.invite.pk)  # the origin is kept

    def test_claim_by_a_member_already_on_the_list_drops_the_invite_row(self):
        existing = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        SnsListMember.objects.create(sns_list=self.sns_list, member=existing)
        done = self.finish(self.to_ticket()["ticket"], email="x@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        entry = SnsListMember.objects.get()
        self.assertEqual((entry.member, entry.invite_id), (existing, None))

    def test_a_refused_claim_leaves_the_row_alone(self):
        Member.objects.filter(site=self.site).update(referral_username="x")
        holder = self.new_member(email="h@buyer.test", mobile="09170000099", name="Holder")
        Member.objects.filter(pk=holder.pk).update(referral_username="twc_dist1")
        verified = self.to_ticket()
        self.assertEqual(self.finish(verified["ticket"]).status_code, 400)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.member_id, self.entry.invite_id), (None, self.invite.pk))


class LinkOwnerAttachTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.site.owner_member = self.member
        self.site.owner_member_linked_at = timezone.now()
        self.site.save(update_fields=["owner_member", "owner_member_linked_at"])
        self.invite = invite(self.site, "Mariaboss", "+639170000099", "Maria", rank="diamond_ed",
                             membership_type=DISTRIBUTOR_TYPE)
        self.sns_list = SnsList.objects.create(site=self.site, month=last_month())
        self.entry = SnsListMember.objects.create(sns_list=self.sns_list, invite=self.invite)

    def run_cmd(self, *args):
        call_command("members_link_owner_invite", "--site", self.site.public_id, "--username", "mariaboss",
                     *args, stdout=StringIO())

    def test_dry_run_leaves_the_row(self):
        self.run_cmd()
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.member_id)

    def test_apply_attaches_the_row(self):
        self.run_cmd("--apply")
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.member, self.entry.invite), (self.member, self.invite))


@override_settings(BILLING_ENABLED=True)
class MigrationTests(TransactionTestCase):
    def migrate(self, target):
        MigrationExecutor(connection).migrate(target)

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_existing_rows_keep_their_member_across_back_and_forward(self):
        site = make_subscription().site
        a = member(site, 1, "ana", "+639171110001", "Ana")
        sns_list = SnsList.objects.create(site=site, month=last_month())
        SnsListMember.objects.create(sns_list=sns_list, member=a)
        self.migrate([("members", "0021_sns_product_total")])
        self.migrate([("members", "0022_sns_legacy_invites")])
        # The models read the newest schema, so go forward to the latest migration before reading them.
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        row = SnsListMember.objects.get()
        self.assertEqual((row.member, row.invite_id), (a, None))
