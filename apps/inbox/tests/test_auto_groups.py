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

from apps.inbox import auto_groups, tasks
from apps.inbox.models import Contact, ContactGroup
from apps.inbox.tests import test_contacts_owner as base
from apps.inquiries import store_bulk
from apps.inquiries.models import InquirySmsOptOut
from apps.members import auto_groups as status_map
from apps.members.models import DistributorInvite, Member
from apps.pack import constants as C
from apps.pack.models import PackOrder

on = override_settings(SANTE_AUTO_GROUPS_ENABLED=True)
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

    def link(self, name, status, base_url=None):
        group = self.group(name, base=base_url)
        response = self.send("patch", (base_url or self.base) + f"groups/{group['id']}/auto-fill/", {"auto_fill": status})
        self.assertEqual(response.status_code, 200, response.content)
        return group["id"]

    def four(self):
        return {s: self.link(label, s) for s, label in
                (("member", "Members"), ("distributor", "Distributors"),
                 ("executive_director", "Executive Directors"), ("diamond_ed", "Diamond ED"))}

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

    def test_a_status_with_no_linked_group_puts_the_person_nowhere(self):
        only_members = self.link("Members", "member")
        dist = self.member(kind="distributor")
        self.run_changed(dist)
        self.assertEqual(self.mobiles_in(only_members), set())
        self.assertFalse(Contact.objects.filter(mobile=dist.mobile).exists())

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
        self.run_changed(stranger)  # Ben has no linked group: nothing is made, and nothing reaches Ana's store
        self.assertFalse(Contact.objects.filter(mobile=stranger.mobile).exists())
        self.assertEqual(self.mobiles_in(groups["member"]), set())
        theirs = self.post(ben_base + "groups/", {"name": "Theirs"}, client=ben).json()
        with self.captureOnCommitCallbacks(execute=True):
            linked = self.send("patch", ben_base + f"groups/{theirs['id']}/auto-fill/", {"auto_fill": "member"}, client=ben)
        self.assertEqual(linked.status_code, 200, linked.content)
        self.assertEqual(self.mobiles_in(theirs["id"]), {stranger.mobile})
        self.assertEqual(self.mobiles_in(groups["member"]), set())  # Ana's Members group gains nothing from Ben's store
        self.assertEqual(Contact.objects.get(mobile=stranger.mobile).site, ben_site)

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
class LinkTests(MapCase):
    def test_linking_fills_the_group_replacing_its_contacts(self):
        member = self.member(pack=True)
        dist = self.member(kind="distributor")
        stray = self.add(base.ANA)
        group = self.group("Members")
        ContactGroup.objects.get(public_id=group["id"]).contacts.add(Contact.objects.get(public_id=stray["id"]))
        self.link_to(group["id"], "member")
        self.assertEqual(self.mobiles_in(group["id"]), {member.mobile})
        self.assertFalse(Contact.objects.filter(mobile=dist.mobile).exists())  # no linked Distributors group yet
        self.assertTrue(Contact.objects.filter(public_id=stray["id"]).exists())  # the contact itself stays

    def link_to(self, group_id, status):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.send("patch", self.base + f"groups/{group_id}/auto-fill/", {"auto_fill": status})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_the_row_carries_the_fields_and_the_list_too(self):
        group = self.group("Members")
        row = self.link_to(group["id"], "member")
        self.assertEqual((row["auto_fill"], row["auto_fill_label"]), ("member", "Members"))
        listed = self.get(self.base + "groups/").json()
        self.assertEqual([(g["auto_fill"], g["auto_fill_label"]) for g in listed], [("member", "Members")])
        plain = self.group("Plain")
        self.assertEqual(self.get(self.base + "groups/").json()[1]["auto_fill"], "")
        self.assertNotIn("auto_fill", plain)

    def test_labels(self):
        for status, label in (("member", "Members"), ("distributor", "Distributors"),
                              ("executive_director", "Executive Directors"), ("diamond_ed", "Diamond ED")):
            g = self.group(f"G {status}")
            self.assertEqual(self.link_to(g["id"], status)["auto_fill_label"], label)

    def test_a_taken_status_is_409_and_turning_it_off_frees_it(self):
        first, second = self.group("Distributors"), self.group("Dist 2")
        self.link_to(first["id"], "distributor")
        response = self.send("patch", self.base + f"groups/{second['id']}/auto-fill/", {"auto_fill": "distributor"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "auto_fill_taken")
        self.assertIn("Distributors already fills Distributors", response.json()["error"]["message"])
        self.link_to(first["id"], "")
        self.link_to(second["id"], "distributor")

    def test_same_value_is_a_no_op_and_an_unknown_value_is_400(self):
        group = self.group("Members")
        self.link_to(group["id"], "member")
        self.link_to(group["id"], "member")
        response = self.send("patch", self.base + f"groups/{group['id']}/auto-fill/", {"auto_fill": "vip"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_request")
        extra = self.send("patch", self.base + f"groups/{group['id']}/auto-fill/", {"auto_fill": "", "x": 1})
        self.assertEqual(extra.status_code, 400)

    def test_unlinking_keeps_the_contacts_as_ordinary_members(self):
        member = self.member(pack=True)
        group = self.group("Members")
        self.link_to(group["id"], "member")
        self.assertEqual(self.mobiles_in(group["id"]), {member.mobile})
        self.link_to(group["id"], "")
        self.assertEqual(self.mobiles_in(group["id"]), {member.mobile})
        self.run_changed(self.member(pack=True))  # nothing linked: nothing moves
        self.assertEqual(self.mobiles_in(group["id"]), {member.mobile})
        added = self.send("post", self.base, {**base.BEN, "groups": [group["id"]]})
        self.assertEqual(added.status_code, 201)  # manual editing is back

    def test_another_stores_group_is_404_and_non_site_groups_cannot_carry_it(self):
        ben, ben_base, _ = self.ben_site()
        theirs = self.post(ben_base + "groups/", {"name": "Theirs"}, client=ben).json()
        response = self.send("patch", self.base + f"groups/{theirs['id']}/auto-fill/", {"auto_fill": "member"})
        self.assertEqual(response.status_code, 404)
        from django.db import IntegrityError, transaction
        for kwargs in ({"owner_kind": "hq"},):
            with self.assertRaises(IntegrityError), transaction.atomic():
                ContactGroup.objects.create(name="Bad", auto_fill="member", **kwargs)

    def test_signed_out_is_refused(self):
        group = self.group("Members")
        self.client.cookies.clear()
        response = self.send("patch", self.base + f"groups/{group['id']}/auto-fill/", {"auto_fill": "member"})
        self.assertEqual(response.status_code, 401)


@on
class BlockTests(MapCase):
    def setUp(self):
        super().setUp()
        self.gid = self.link("Members", "member")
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

    def test_removing_a_linked_group_says_turn_off_auto_fill_first(self):
        self.assertBlocked(self.send("delete", self.base + f"groups/{self.gid}/"), "Turn off Auto-fill first.")
        self.assertTrue(ContactGroup.objects.filter(public_id=self.gid).exists())

    def test_deleting_a_contact_in_a_linked_group_is_refused(self):
        member = self.member(pack=True)
        auto = Contact.objects.create(
            owner_kind="site", site=self.site, first_name="Auto", mobile=member.mobile, created_by_account=self.site.account)
        auto.groups.add(ContactGroup.objects.get(public_id=self.gid))
        self.assertBlocked(self.send("delete", self.base + auto.public_id + "/"), "Turn off Auto-fill first.")
        self.assertTrue(Contact.objects.filter(pk=auto.pk).exists())
        self.assertEqual(self.send("delete", self.base + self.contact["id"] + "/").status_code, 204)  # an ordinary one

    def test_rename_is_allowed(self):
        response = self.send("patch", self.base + f"groups/{self.gid}/", {"name": "Our Members"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["auto_fill"], "member")

    def test_after_unlinking_everything_works_again(self):
        self.send("patch", self.base + f"groups/{self.gid}/auto-fill/", {"auto_fill": ""})
        self.assertEqual(self.send("post", self.base, {**base.BEN, "groups": [self.gid]}).status_code, 201)
        self.assertEqual(self.send("delete", self.base + f"groups/{self.gid}/").status_code, 204)


class SwitchOffTests(MapCase):
    def test_off_the_endpoint_is_404_the_fields_are_absent_and_hooks_do_nothing(self):
        group = self.group("Members")
        self.assertEqual(self.send("patch", self.base + f"groups/{group['id']}/auto-fill/", {"auto_fill": "member"}).status_code, 404)
        self.assertEqual(self.get(self.base + "groups/").json(), [{"id": group["id"], "name": "Members", "count": 0}])
        ContactGroup.objects.filter(public_id=group["id"]).update(auto_fill="member")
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
