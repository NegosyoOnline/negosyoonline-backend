"""AUTO-GROUPS (z8uq9mn888): a store's Contacts groups that fill themselves from Santé member status.
Every name and number is made up."""
import io
import logging
from contextlib import redirect_stdout
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from apps.common.testing import eager_tasks
from apps.inbox import auto_groups, tasks
from apps.inbox.models import Contact, ContactGroup
from apps.inbox.tests import test_contacts_owner as base
from apps.inquiries import store_bulk
from apps.inquiries.models import InquirySmsOptOut
from apps.members import auto_groups as status_map
from apps.members.models import DistributorInvite, Member
from apps.pack import constants as C
from apps.pack.models import PackOrder


def on(cls):
    """Switch on, and run the follow-up Celery task inline: these tests read the groups straight after the event."""
    return eager_tasks(override_settings(SANTE_AUTO_GROUPS_ENABLED=True)(cls))


RANK_STATUS = {
    None: "distributor", "director": "distributor", "senior_director": "distributor",
    "executive_director": "executive_director", "gold_ed": "executive_director", "platinum_ed": "executive_director",
    "diamond_ed": "diamond_ed",
}


class MapCase(base.OwnerCase):
    n = 0

    def member(self, name="Pia Reyes", kind="member", rank=None, pack=False, site=None, mobile=None):
        MapCase.n += 1
        site = site or self.site
        member = Member.objects.create(
            site=site, full_name=name, mobile=mobile or f"+63917{MapCase.n:07d}", email=f"p{MapCase.n}@x.test",
            membership_type=kind, mobile_state="verified",
        )
        if kind == "distributor":
            DistributorInvite.objects.create(
                site=site, username=f"twc{MapCase.n}", mobile=member.mobile, rank=rank, claimed_member=member,
                claimed_at=timezone.now(),
            )
        if pack:
            self.buy(member, site)
        return member

    def buy(self, member, site=None, verified=True):
        MapCase.n += 1
        return PackOrder.objects.create(
            site=site or self.site, member=member, order_number=f"SMP8{MapCase.n:04d}", price_centavos=C.PRICE_CENTAVOS,
            buyer_name=member.full_name, payment_status=C.VERIFIED if verified else C.PENDING_REVIEW,
            idempotency_key=f"auto-{MapCase.n}", benefits_active_at=timezone.now() if verified else None,
        )

    def four(self, site=None):
        """The store's four built-in groups, made the way a first listing makes them: {status: public id}."""
        site = site or self.site
        auto_groups.ensure_builtin(site)
        return {g.auto_fill: g.public_id for g in ContactGroup.objects.filter(owner_kind="site", site=site).exclude(auto_fill="")}

    def mobiles_in(self, public_id):
        return set(Contact.objects.filter(groups__public_id=public_id).values_list("mobile", flat=True))

    def run_changed(self, member, old_mobile=None):
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(member, old_mobile)

    def refill(self):
        with self.captureOnCommitCallbacks(execute=True):
            tasks.fill_site_groups.delay(self.site.pk)


@on
class StatusTests(MapCase):
    def test_every_rank_maps_to_its_status(self):
        for rank, expected in RANK_STATUS.items():
            member = self.member(kind="distributor", rank=rank)
            self.assertEqual(status_map.status(member), expected, rank)
        self.assertEqual(set(RANK_STATUS) - {None}, set(dict(Member._meta.apps.get_model("members", "DistributorInvite")
                                                              ._meta.get_field("rank").choices)))

    def test_a_pack_member_is_a_member_only_once_verified(self):
        self.assertEqual(status_map.status(self.member(pack=True)), "member")
        pending = self.member()
        self.buy(pending, verified=False)
        self.assertIsNone(status_map.status(pending))
        self.assertIsNone(status_map.status(self.member()))

    def test_a_distributor_who_bought_a_pack_is_a_distributor(self):
        self.assertEqual(status_map.status(self.member(kind="distributor", pack=True, rank="gold_ed")), "executive_director")

    def test_the_site_read_matches_the_single_read(self):
        members = [self.member(kind="distributor", rank=r) for r in RANK_STATUS] + [
            self.member(pack=True), self.member()]
        by_site = status_map.statuses_for_site(self.site)
        for member in members:
            single = status_map.status(member)
            self.assertEqual(by_site.get(member.pk, (None, None, None))[2], single)


@on
class SyncTests(MapCase):
    def test_creates_the_contact_with_the_split_name_and_puts_it_in_the_group(self):
        groups = self.four()
        member = self.member("Pia Maria Reyes", pack=True)
        self.run_changed(member)
        contact = Contact.objects.get(site=self.site, mobile=member.mobile)
        self.assertEqual((contact.first_name, contact.last_name, contact.auto_created), ("Pia Maria", "Reyes", True))
        self.assertEqual(contact.owner_kind, "site")
        self.assertEqual(contact.created_by_account, self.site.account)
        self.assertEqual(self.mobiles_in(groups["member"]), {member.mobile})

    def test_a_number_that_cannot_be_a_contact_is_skipped_by_the_store_paths(self):
        groups = self.four()
        long_one = self.member("Olga Overseas", pack=True, mobile="+447700900123456")  # overseas: Member allows it; auto-groups still place Philippine numbers only (inbox.0008 widened Contact.mobile to 16)
        fine = self.member("Pia Reyes", pack=True)
        self.assertFalse(auto_groups.placeable(long_one.mobile))
        with self.assertLogs("apps.inbox.auto_groups", level="INFO") as logged:
            self.run_changed(long_one)
            self.refill()
        self.assertFalse(Contact.objects.filter(mobile=long_one.mobile).exists())
        self.assertEqual(self.mobiles_in(groups["member"]), {fine.mobile})
        self.assertTrue(all(len(m) <= 13 for m in Contact.objects.values_list("mobile", flat=True)))
        self.assertNotIn(long_one.mobile, " ".join(logged.output))
        self.assertEqual(auto_groups.sync_member(long_one.pk), {"add": 0, "remove": 0, "move": 0, "create": 0})

    def test_an_existing_contact_keeps_its_name_and_matches_by_mobile(self):
        groups = self.four()
        member = self.member("Pia Reyes", pack=True)
        Contact.objects.create(
            owner_kind="site", site=self.site, first_name="Piaa", last_name="Typed", mobile=member.mobile,
            created_by_account=self.site.account,
        )
        self.run_changed(member)
        contact = Contact.objects.get(site=self.site, mobile=member.mobile)
        self.assertEqual((contact.first_name, contact.last_name, contact.auto_created), ("Piaa", "Typed", False))
        self.assertEqual(Contact.objects.filter(mobile=member.mobile).count(), 1)
        self.assertEqual(self.mobiles_in(groups["member"]), {member.mobile})

    def test_a_status_change_moves_the_person_and_it_is_idempotent(self):
        groups = self.four()
        member = self.member(kind="distributor", rank=None)
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["distributor"]), {member.mobile})
        DistributorInvite.objects.filter(claimed_member=member).update(rank="gold_ed")
        self.run_changed(member)
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["distributor"]), set())
        self.assertEqual(self.mobiles_in(groups["executive_director"]), {member.mobile})
        DistributorInvite.objects.filter(claimed_member=member).update(rank="diamond_ed")
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["diamond_ed"]), {member.mobile})
        self.assertEqual(Contact.objects.filter(mobile=member.mobile).count(), 1)

    def test_a_pack_member_who_upgrades_leaves_members(self):
        groups = self.four()
        member = self.member(pack=True)
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["member"]), {member.mobile})
        member.membership_type = "distributor"
        member.save()
        DistributorInvite.objects.create(site=self.site, username="up1", mobile=member.mobile, claimed_member=member,
                                         claimed_at=timezone.now())
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["member"]), set())
        self.assertEqual(self.mobiles_in(groups["distributor"]), {member.mobile})

    def test_an_unlinked_group_is_never_touched(self):
        groups = self.four()
        other = self.group("Regulars")
        member = self.member(pack=True)
        contact = Contact.objects.create(
            owner_kind="site", site=self.site, first_name="P", mobile=member.mobile, created_by_account=self.site.account)
        contact.groups.add(ContactGroup.objects.get(public_id=other["id"]))
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(other["id"]), {member.mobile})
        self.assertEqual(self.mobiles_in(groups["member"]), {member.mobile})

    def test_a_first_member_event_makes_the_built_in_groups_itself(self):
        member = self.member(pack=True)
        self.assertFalse(ContactGroup.objects.exclude(auto_fill="").exists())
        self.run_changed(member)
        groups = {g.auto_fill: g for g in ContactGroup.objects.filter(site=self.site).exclude(auto_fill="")}
        self.assertEqual(set(groups), set(status_map.STATUSES))
        self.assertEqual(self.mobiles_in(groups["member"].public_id), {member.mobile})

    def test_a_mobile_change_moves_the_old_number_out_and_the_new_one_in(self):
        groups = self.four()
        member = self.member(pack=True)
        old = member.mobile
        self.run_changed(member)
        member.mobile = "+639179990001"
        member.save()
        self.run_changed(member, old)
        self.assertEqual(self.mobiles_in(groups["member"]), {"+639179990001"})
        self.assertTrue(Contact.objects.filter(mobile=old).exists())  # the owner's row stays

    def test_member_left_removes_from_groups_and_keeps_the_contact(self):
        groups = self.four()
        member = self.member(pack=True)
        self.run_changed(member)
        auto_groups.member_left(member)
        self.assertEqual(self.mobiles_in(groups["member"]), set())
        self.assertTrue(Contact.objects.filter(mobile=member.mobile).exists())

    def test_site_isolation(self):
        groups = self.four()
        ben, ben_base, ben_site = self.ben_site()
        stranger = self.member("Sam Other", pack=True, site=ben_site)
        self.run_changed(stranger)  # lands in Ben's own built-in Members group, never in Ana's
        self.assertEqual(Contact.objects.get(mobile=stranger.mobile).site, ben_site)
        self.assertEqual(self.mobiles_in(groups["member"]), set())
        theirs = ContactGroup.objects.get(site=ben_site, auto_fill="member")
        self.assertEqual(self.mobiles_in(theirs.public_id), {stranger.mobile})
        self.assertNotEqual(theirs.pk, ContactGroup.objects.get(public_id=groups["member"]).pk)

    def test_a_deleted_member_makes_the_task_a_no_op(self):
        self.four()
        self.assertIsNone(auto_groups.sync_member(99999999))

    def test_member_owned_and_hq_contacts_are_never_auto_filled(self):
        groups = self.four()
        member = self.member(pack=True)
        hq = Contact.objects.create(owner_kind="hq", first_name="Hq", mobile=member.mobile, created_by=self.staff_user())
        self.run_changed(member)
        self.assertFalse(hq.groups.exists())
        self.assertEqual(self.mobiles_in(groups["member"]), {member.mobile})

    def test_stop_stays_untouched_and_a_bulk_send_still_skips_the_person(self):
        self.four()
        stopped, other = self.member("Stan Stopped", pack=True), self.member("Olga Open", pack=True)
        InquirySmsOptOut.objects.create(site=self.site, mobile=stopped.mobile)
        before = InquirySmsOptOut.objects.count()
        self.run_changed(stopped)
        self.run_changed(other)
        self.assertEqual(InquirySmsOptOut.objects.count(), before)
        self.assertTrue(Contact.objects.get(mobile=stopped.mobile).groups.exists())  # still placed in the group
        answer = store_bulk.audience(self.site, "all", self.site.account)
        self.assertEqual((answer["will_send"], answer["left_out"]["opted_out"]), (1, 1))

    def test_logs_hold_no_mobile_or_name(self):
        self.four()
        member = self.member("Zelda Quirkson", pack=True)
        with self.assertLogs("apps.inbox", level="DEBUG") as logs:
            logging.getLogger("apps.inbox.auto_groups").info("probe")
            self.run_changed(member)
            auto_groups.reconcile_all()
            tasks.fill_site_groups.delay(self.site.pk)
        text = " ".join(logs.output)
        self.assertNotIn(member.mobile, text)
        self.assertNotIn("Zelda", text)
        self.assertNotIn("Quirkson", text)


@on
class BuiltinTests(MapCase):
    LABELS = ["Members", "Distributors", "Executive Directors", "Diamond EDs", "Affiliates"]  # Affiliates: MY-TEAM-AFFILIATE-FILTER

    def listed(self, **kw):
        response = self.get(self.base + "groups/", **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_a_first_listing_makes_the_built_ins_in_funnel_order_then_the_owners_own(self):
        self.group("Zebra club")
        self.group("Apple club")
        rows = self.listed()
        self.assertEqual([r["name"] for r in rows], self.LABELS + ["Apple club", "Zebra club"])
        self.assertEqual([r["builtin"] for r in rows], [True] * 5 + [False] * 2)
        for row in rows:
            self.assertNotIn("auto_fill", row)
            self.assertNotIn("auto_fill_label", row)
        self.assertEqual(self.listed(), rows)  # a second listing changes nothing
        self.assertEqual(ContactGroup.objects.filter(site=self.site).count(), 7)

    def test_a_new_group_made_by_the_owner_is_not_built_in(self):
        row = self.group("Mine")
        self.assertIs(row["builtin"], False)

    def test_takeover_ignores_case_and_spaces_and_makes_no_duplicates(self):
        old = {name: self.group(name) for name in ("  members ", "DISTRIBUTORS", "executive   directors", "Diamond ED")}
        ids = {ContactGroup.objects.get(public_id=g["id"]).pk for g in old.values()}
        rows = self.listed()
        self.assertEqual([r["name"] for r in rows], self.LABELS)
        self.assertEqual({g["id"] for g in old.values()} - {r["id"] for r in rows}, set())  # the same four rows, not new ones (plus Affiliates)
        self.assertEqual({ContactGroup.objects.get(public_id=r["id"]).pk for r in rows} & ids, ids)
        self.assertEqual(ContactGroup.objects.filter(site=self.site).count(), 5)
        self.assertEqual(
            [ContactGroup.objects.get(public_id=r["id"]).auto_fill for r in rows],
            ["member", "distributor", "executive_director", "diamond_ed", "affiliate"],
        )

    def test_an_owner_made_affiliates_group_is_renamed_never_taken_over_and_audited(self):
        from apps.operators.models import OperatorAuditEntry

        mine = self.group("Affiliate")
        group = ContactGroup.objects.get(public_id=mine["id"])
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Kept", mobile="+639170009999",
                               created_by_account=self.site.account).groups.add(group)
        rows = self.listed()
        self.assertEqual([r["name"] for r in rows], self.LABELS + ["Affiliate (mine)"])
        row = self.group_row(rows, mine["id"])
        self.assertEqual(row["builtin"], False)
        self.assertEqual(row["count"], 1)  # her contacts stay in her group
        fresh = ContactGroup.objects.get(site=self.site, auto_fill="affiliate")
        self.assertNotEqual(fresh.pk, group.pk)
        self.assertEqual((fresh.name, group.auto_fill), ("Affiliates", ""))
        entry = OperatorAuditEntry.objects.get(action="auto_group_owner_group_renamed")
        self.assertEqual(entry.detail, {"group": mine["id"], "status": "affiliate"})
        self.assertEqual(self.listed(), rows)  # once only
        self.assertEqual(OperatorAuditEntry.objects.filter(action="auto_group_owner_group_renamed").count(), 1)

    def test_the_four_older_statuses_are_still_taken_over(self):
        old = self.group("Members")
        rows = self.listed()
        self.assertEqual(rows[0]["id"], old["id"])

    def test_diamond_eds_wins_over_diamond_ed_and_the_other_stays_plain(self):
        keep = self.group("Diamond EDs")
        other = self.group("diamond ed")
        rows = self.listed()
        self.assertEqual(rows[3]["id"], keep["id"])
        self.assertEqual(self.group_row(rows, other["id"])["builtin"], False)
        self.assertEqual(ContactGroup.objects.filter(site=self.site).count(), 6)

    def group_row(self, rows, public_id):
        return next(r for r in rows if r["id"] == public_id)

    def test_a_taken_over_group_keeps_its_people_and_is_then_reconciled(self):
        group = self.group("Members")
        stray = self.add(base.ANA)
        ContactGroup.objects.get(public_id=group["id"]).contacts.add(Contact.objects.get(public_id=stray["id"]))
        member = self.member(pack=True)
        with self.captureOnCommitCallbacks(execute=True):
            self.listed()
        self.assertEqual(self.mobiles_in(group["id"]), {member.mobile})  # the stray is out, the member is in
        self.assertTrue(Contact.objects.filter(public_id=stray["id"]).exists())

    def test_running_it_twice_changes_nothing(self):
        self.group("Members")
        self.assertTrue(auto_groups.ensure_builtin(self.site))
        before = sorted(ContactGroup.objects.values_list("pk", "name", "auto_fill"))
        self.assertFalse(auto_groups.ensure_builtin(self.site))
        self.assertEqual(sorted(ContactGroup.objects.values_list("pk", "name", "auto_fill")), before)

    def test_a_lost_race_is_not_an_error(self):
        from django.db import IntegrityError

        with mock.patch.object(ContactGroup.objects, "create", side_effect=IntegrityError("taken")):
            self.assertFalse(auto_groups.ensure_builtin(self.site))

    def test_a_listing_that_made_groups_queues_one_fill(self):
        member = self.member(pack=True)
        with self.captureOnCommitCallbacks(execute=True):
            self.listed()
        self.assertEqual(self.mobiles_in(ContactGroup.objects.get(site=self.site, auto_fill="member").public_id), {member.mobile})

    def test_a_rank_change_moves_the_person_between_built_ins(self):
        groups = self.four()
        member = self.member(kind="distributor", rank="director")
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["distributor"]), {member.mobile})
        DistributorInvite.objects.filter(claimed_member=member).update(rank="gold_ed")
        self.run_changed(member)
        self.assertEqual(self.mobiles_in(groups["distributor"]), set())
        self.assertEqual(self.mobiles_in(groups["executive_director"]), {member.mobile})

    def test_the_nightly_pass_makes_the_groups_for_every_store(self):
        ben, _, ben_site = self.ben_site()
        auto_groups.reconcile_all()
        for site in (self.site, ben_site):
            self.assertEqual(ContactGroup.objects.filter(site=site).exclude(auto_fill="").count(), 5)

    def test_one_stores_groups_are_not_shared_with_another(self):
        ben, ben_base, ben_site = self.ben_site()
        mine = {r["id"] for r in self.listed()}
        theirs = {r["id"] for r in self.get(ben_base + "groups/", client=ben).json()}
        self.assertEqual(len(theirs), 5)
        self.assertFalse(mine & theirs)
        self.assertEqual(self.send("patch", self.base + f"groups/{next(iter(theirs))}/", {"name": "X"}).status_code, 404)

    def test_a_non_santé_row_cannot_carry_a_built_in_marker(self):
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            ContactGroup.objects.create(name="Bad", auto_fill="member", owner_kind="hq")

    def test_signed_out_is_refused(self):
        self.client.cookies.clear()
        self.assertEqual(self.get(self.base + "groups/").status_code, 401)

    def test_the_auto_fill_route_is_gone(self):
        group = self.group("Members")
        self.assertIn(self.send("patch", self.base + f"groups/{group['id']}/auto-fill/", {"auto_fill": "member"}).status_code, (404, 405))


@on
class BlockTests(MapCase):
    def setUp(self):
        super().setUp()
        self.gid = self.four()["member"]
        self.plain = self.group("Regulars")["id"]
        self.contact = self.add({**base.ANA, "groups": [self.plain]})

    def assertBlocked(self, response, tail=None):
        self.assertEqual(response.status_code, 400, response.content)
        body = response.json()["error"]
        self.assertEqual(body["code"], "auto_group")
        self.assertIn("Members fills itself from your Santé members", body["message"])
        if tail:
            self.assertIn(tail, body["message"])

    def test_a_manual_add_into_a_linked_group_is_refused(self):
        self.assertBlocked(self.send("post", self.base, {**base.BEN, "groups": [self.gid]}))
        self.assertFalse(Contact.objects.filter(mobile="+639170000202").exists())

    def test_an_edit_that_adds_or_removes_the_linked_group_is_refused(self):
        url = self.base + self.contact["id"] + "/"
        self.assertBlocked(self.send("patch", url, {"groups": [self.plain, self.gid]}))
        member = self.member(pack=True)
        auto = Contact.objects.create(
            owner_kind="site", site=self.site, first_name="Auto", mobile=member.mobile, created_by_account=self.site.account)
        auto.groups.add(ContactGroup.objects.get(public_id=self.gid))
        auto_url = self.base + auto.public_id + "/"
        self.assertBlocked(self.send("patch", auto_url, {"groups": []}))

    def test_an_edit_that_keeps_the_linked_group_still_works(self):
        member = self.member(pack=True)
        auto = Contact.objects.create(
            owner_kind="site", site=self.site, first_name="Auto", mobile=member.mobile, created_by_account=self.site.account)
        auto.groups.add(ContactGroup.objects.get(public_id=self.gid))
        auto_url = self.base + auto.public_id + "/"
        self.assertEqual(self.send("patch", auto_url, {"first_name": "Renamed"}).status_code, 200)
        keep = self.send("patch", auto_url, {"first_name": "Again", "groups": [self.gid, self.plain]})
        self.assertEqual(keep.status_code, 200, keep.content)  # the linked membership is unchanged, an ordinary one is added
        ok = self.send("patch", auto_url, {"first_name": "Again", "groups": [self.gid]})
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_an_upload_into_a_linked_group_is_refused_before_the_file_is_read(self):
        for path in ("upload/check/", "upload/save/"):
            body = {"text": "0917 000 0555", "group": self.gid, **({"expected_new": 1} if "save" in path else {})}
            self.assertBlocked(self.send("post", self.base + path, body))
        self.assertFalse(Contact.objects.filter(mobile="+639170000555").exists())

    def test_deleting_a_built_in_is_refused_with_clear_text(self):
        self.assertBlocked(self.send("delete", self.base + f"groups/{self.gid}/"), "You can't delete it.")
        self.assertTrue(ContactGroup.objects.filter(public_id=self.gid).exists())

    def test_renaming_a_built_in_is_refused(self):
        self.assertBlocked(self.send("patch", self.base + f"groups/{self.gid}/", {"name": "Our Members"}), "You can't rename it.")
        self.assertEqual(ContactGroup.objects.get(public_id=self.gid).name, "Members")

    def test_deleting_a_contact_in_a_built_in_is_refused(self):
        member = self.member(pack=True)
        auto = Contact.objects.create(
            owner_kind="site", site=self.site, first_name="Auto", mobile=member.mobile, created_by_account=self.site.account)
        auto.groups.add(ContactGroup.objects.get(public_id=self.gid))
        response = self.send("delete", self.base + auto.public_id + "/")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "auto_group"))
        self.assertTrue(Contact.objects.filter(pk=auto.pk).exists())
        self.assertEqual(self.send("delete", self.base + self.contact["id"] + "/").status_code, 204)  # an ordinary one

    def test_an_owner_group_can_still_be_renamed_and_deleted(self):
        response = self.send("patch", self.base + f"groups/{self.plain}/", {"name": "Our Regulars"})
        self.assertEqual((response.status_code, response.json()["builtin"]), (200, False))
        self.assertEqual(self.send("delete", self.base + f"groups/{self.plain}/").status_code, 204)


class SwitchOffTests(MapCase):
    def test_off_nothing_is_made_the_flag_is_absent_and_hooks_do_nothing(self):
        group = self.group("Members")
        self.assertEqual(self.get(self.base + "groups/").json(), [{"id": group["id"], "name": "Members", "count": 0}])
        self.assertFalse(auto_groups.ensure_builtin(self.site))
        self.assertEqual(ContactGroup.objects.filter(site=self.site).count(), 1)
        ContactGroup.objects.filter(public_id=group["id"]).update(auto_fill="member")
        self.assertEqual(self.send("patch", self.base + f"groups/{group['id']}/", {"name": "Our Members"}).status_code, 200)  # plain
        member = self.member(pack=True)
        self.run_changed(member)
        self.assertFalse(Contact.objects.filter(mobile=member.mobile).exists())
        self.assertEqual(self.send("post", self.base, {**base.BEN, "groups": [group["id"]]}).status_code, 201)  # dormant
        self.assertIsNone(auto_groups.reconcile_all())
        self.assertIsNone(auto_groups.sync_member(member.pk))
        with self.assertRaises(CommandError):
            call_command("members_fill_auto_groups", site=self.site.public_id, apply=True)

    def test_reconcile_task_is_gated_by_the_switch(self):
        ContactGroup.objects.create(owner_kind="site", site=self.site, name="Members", auto_fill="member")
        member = self.member(pack=True)
        with mock.patch.object(auto_groups, "reconcile_site") as site_run:
            tasks.reconcile_auto_groups()
            site_run.assert_not_called()
        with override_settings(SANTE_AUTO_GROUPS_ENABLED=True):
            tasks.reconcile_auto_groups()
        self.assertTrue(Contact.objects.filter(mobile=member.mobile).exists())


@on
class CommandAndReconcileTests(MapCase):
    def run_command(self, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            call_command("members_fill_auto_groups", site=self.site.public_id, **kw)
        return out.getvalue()

    def setUp(self):
        super().setUp()
        self.groups = {}
        for status, label in (("member", "Members"), ("distributor", "Distributors")):
            group = ContactGroup.objects.create(owner_kind="site", site=self.site, name=label, auto_fill=status)
            self.groups[status] = group
        self.pia = self.member("Pia Reyes", pack=True)
        self.ana = self.member("Ana Cruz", kind="distributor")

    def test_dry_run_counts_and_writes_nothing_then_apply_does(self):
        text = self.run_command()
        self.assertIn("dry run", text)
        self.assertIn("add=2", text)
        self.assertIn("create_contacts=2", text)
        self.assertEqual(Contact.objects.count(), 0)
        for fragment in ("Pia", "Reyes", self.pia.mobile):
            self.assertNotIn(fragment, text)
        text = self.run_command(apply=True)
        self.assertIn("applied", text)
        self.assertEqual(self.mobiles_in(self.groups["member"].public_id), {self.pia.mobile})
        self.assertEqual(self.mobiles_in(self.groups["distributor"].public_id), {self.ana.mobile})
        self.assertIn("add=0", self.run_command(apply=True))  # idempotent

    def test_batches_of_five_hundred(self):
        for _ in range(3):
            self.member(pack=True)
        with mock.patch.object(auto_groups, "CHUNK", 2):
            self.run_command(apply=True)
        self.assertEqual(Contact.objects.filter(groups=self.groups["member"]).count(), 4)

    def test_reconcile_heals_a_missed_trigger_and_a_stray(self):
        stray = Contact.objects.create(
            owner_kind="site", site=self.site, first_name="Stray", mobile="+639170009999", created_by_account=self.site.account)
        stray.groups.add(self.groups["member"])
        self.assertIsNotNone(auto_groups.reconcile_all())
        self.assertEqual(self.mobiles_in(self.groups["member"].public_id), {self.pia.mobile})
        self.assertTrue(Contact.objects.filter(pk=stray.pk).exists())

    def test_an_unknown_site_is_an_error(self):
        with self.assertRaises(CommandError):
            call_command("members_fill_auto_groups", site="site_nope")
