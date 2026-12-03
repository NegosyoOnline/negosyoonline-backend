"""The sante_owner_backfill command (ClickUp z8uq9mptyy, plan section 12)."""
from datetime import timedelta
from io import StringIO

from django.apps import apps as django_apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from apps.members.models import Member
from apps.members.tests.base import HOST, OTHER_HOST, MembersTestCase
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_referral import make_order, make_visit, member_order
from apps.pack.models import PackOrder, PackVisit
from apps.sites.models import OwnerAttributionBackfill


def run(*args):
    out = StringIO()
    call_command("sante_owner_backfill", *args, stdout=out)
    return out.getvalue()


def run_id_of(text):
    return text.split("run id ")[1].split(":")[0].strip()


@override_settings(MEMBERS_ENABLED=True, SMS_GATEWAY_ENABLED=False)
class BackfillTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.new_member(email="owner@buyer.test", mobile="09170000001", name="Olive Owner")
        self.buyer = self.new_member(email="buyer@buyer.test", mobile="09170000002", name="Bea Buyer")
        self.ref = self.new_member(email="ref@buyer.test", mobile="09170000003", name="Rey Referrer")
        self.linked_at = timezone.now() - timedelta(days=1)
        self.old = self.linked_at - timedelta(days=5)
        link(self.site, self.owner, self.linked_at)
        self.n = 200
        # a direct visit before the link, a direct order, and the (already created) direct members
        self.visit = make_visit(self.site, "a", landed_at=self.old, contact_name="Pia P", contact_mobile="09179999999")
        self.order = self.make_member_order(self.buyer)

    def make_member_order(self, member, **fields):
        self.n += 1
        return member_order(member, self.n, **fields)

    def fresh(self, obj):
        return type(obj).objects.get(pk=obj.pk)

    def test_a_dry_run_writes_nothing_and_prints_counts_and_ids(self):
        text = run("--site", HOST)
        self.assertIn("DRY RUN", text)
        self.assertIn("visits: 1", text)
        self.assertIn("orders: 1", text)
        self.assertIn(str(self.visit.pk), text)
        self.assertIsNone(self.fresh(self.visit).referrer_id)
        self.assertIsNone(self.fresh(self.order).referred_by_id)
        self.assertIsNone(self.fresh(self.buyer).referred_by_id)
        self.assertEqual(OwnerAttributionBackfill.objects.count(), 0)

    def test_the_output_has_no_name_email_or_mobile(self):
        text = run("--site", HOST) + run("--site", HOST, "--apply")
        for secret in ("Pia", "Bea", "Olive", "buyer.test", "0917", "+639"):
            self.assertNotIn(secret, text)

    def test_apply_sets_only_the_null_rows_and_logs_each(self):
        text = run("--site", HOST, "--apply")
        rid = run_id_of(text)
        self.assertEqual(self.fresh(self.visit).referrer_id, self.owner.pk)
        self.assertEqual(self.fresh(self.order).referred_by_id, self.owner.pk)
        self.assertEqual(self.fresh(self.buyer).referred_by_id, self.owner.pk)
        self.assertEqual(self.fresh(self.ref).referred_by_id, self.owner.pk)  # a member with no referrer (no order)
        logged = set(OwnerAttributionBackfill.objects.filter(site=self.site, run_id=rid).values_list("kind", "object_id"))
        self.assertIn(("visit", self.visit.pk), logged)
        self.assertIn(("order", self.order.pk), logged)
        self.assertIn(("member", self.buyer.pk), logged)
        self.assertEqual(self.fresh(self.owner).referred_by_id, None)

    def test_referred_rows_are_unchanged(self):
        referred_visit = make_visit(self.site, "b", landed_at=self.old, referrer=self.ref)
        other_buyer = self.new_member(email="o2@buyer.test", mobile="09170000004", name="Tom Two")
        Member.objects.filter(pk=other_buyer.pk).update(referred_by=self.ref)
        referred_order = self.make_member_order(other_buyer, referred_by=self.ref)
        # an order whose linked visit carries another member's referral stays too
        via_visit = make_order(self.site, 900)
        make_visit(self.site, "c", landed_at=self.old, referrer=self.ref, order=via_visit)
        run("--site", HOST, "--apply")
        self.assertEqual(self.fresh(referred_visit).referrer_id, self.ref.pk)
        self.assertEqual(self.fresh(referred_order).referred_by_id, self.ref.pk)
        self.assertEqual(self.fresh(other_buyer).referred_by_id, self.ref.pk)
        self.assertIsNone(self.fresh(via_visit).referred_by_id)

    def test_the_owners_self_rows_are_skipped(self):
        own_visit = make_visit(self.site, "d", landed_at=self.old, contact_mobile="09170000001")
        own_order = self.make_member_order(self.owner)
        guest_order = make_order(self.site, 901, buyer_mobile="+639170000001")
        run("--site", HOST, "--apply")
        self.assertIsNone(self.fresh(own_visit).referrer_id)
        self.assertIsNone(self.fresh(own_order).referred_by_id)
        self.assertIsNone(self.fresh(guest_order).referred_by_id)
        self.assertIsNone(self.fresh(self.owner).referred_by_id)

    def test_an_erased_member_is_skipped(self):
        erased = self.new_member(email="gone@buyer.test", mobile="09170000007", name="Gone Girl")
        Member.objects.filter(pk=erased.pk).update(full_name="")
        run("--site", HOST, "--apply")
        self.assertIsNone(self.fresh(erased).referred_by_id)

    def test_a_second_run_changes_nothing(self):
        run("--site", HOST, "--apply")
        count = OwnerAttributionBackfill.objects.count()
        self.assertGreater(count, 0)
        text = run("--site", HOST, "--apply")
        self.assertIn("visits: 0", text)
        self.assertIn("orders: 0", text)
        self.assertIn("members: 0", text)
        self.assertEqual(OwnerAttributionBackfill.objects.count(), count)

    def test_revert_restores_only_logged_rows_still_on_the_owner(self):
        rid = run_id_of(run("--site", HOST, "--apply"))
        # a logged order was meanwhile handed to someone else: revert must not touch it
        PackOrder.objects.filter(pk=self.order.pk).update(referred_by=self.ref)
        # a row not in the log that points to the owner stays too
        genuine = self.make_member_order(self.new_member(email="g@buyer.test", mobile="09170000008", name="Gus G"),
                                         referred_by=self.owner)
        text = run("--site", HOST, "--revert", rid)
        self.assertIn("Reverted run", text)
        self.assertIsNone(self.fresh(self.visit).referrer_id)
        self.assertIsNone(self.fresh(self.buyer).referred_by_id)
        self.assertEqual(self.fresh(self.order).referred_by_id, self.ref.pk)
        self.assertEqual(self.fresh(genuine).referred_by_id, self.owner.pk)
        self.assertGreater(OwnerAttributionBackfill.objects.filter(run_id=rid).count(), 0)  # the log is kept

    def test_revert_of_an_older_run_leaves_rows_a_later_run_set(self):
        first = run_id_of(run("--site", HOST, "--apply"))
        run("--site", HOST, "--revert", first)
        second = run_id_of(run("--site", HOST, "--apply"))
        self.assertNotEqual(first, second)
        run("--site", HOST, "--revert", first)
        self.assertEqual(self.fresh(self.visit).referrer_id, self.owner.pk)
        run("--site", HOST, "--revert", second)
        self.assertIsNone(self.fresh(self.visit).referrer_id)

    def test_revert_needs_a_known_run_of_this_site(self):
        with self.assertRaises(CommandError):
            run("--site", HOST, "--revert", "no-such-run")
        rid = run_id_of(run("--site", HOST, "--apply"))
        link(self.other_site, self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120",
                                              name="Ben Cruz"))
        with self.assertRaises(CommandError):
            run("--site", OTHER_HOST, "--revert", rid)
        self.assertEqual(self.fresh(self.visit).referrer_id, self.owner.pk)

    def test_another_site_is_untouched(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        buyer_b = self.new_member(self.other_site, email="bb@buyer.test", mobile="09175550121", name="Bo Buyer")
        visit_b = make_visit(self.other_site, "z", landed_at=self.old)
        order_b = member_order(buyer_b, 950)
        run("--site", HOST, "--apply")
        self.assertIsNone(self.fresh(visit_b).referrer_id)
        self.assertIsNone(self.fresh(order_b).referred_by_id)
        self.assertIsNone(self.fresh(buyer_b).referred_by_id)
        self.assertIsNone(self.fresh(ben).referred_by_id)
        self.assertFalse(OwnerAttributionBackfill.objects.filter(site=self.other_site).exists())

    def test_a_post_link_visit_is_not_rewritten(self):
        late = make_visit(self.site, "e", landed_at=timezone.now())
        run("--site", HOST, "--apply")
        self.assertIsNone(self.fresh(late).referrer_id)

    def test_no_billing_or_credit_rows_change(self):
        models = [m for label in ("billing", "ledger") for m in django_apps.get_app_config(label).get_models()]

        def snapshot():
            return {m: list(m.objects.order_by("pk").values()) for m in models}

        before = snapshot()
        rid = run_id_of(run("--site", HOST, "--apply"))
        run("--site", HOST, "--revert", rid)
        self.assertEqual(snapshot(), before)

    def test_it_refuses_without_an_owner_link_in_every_mode(self):
        link(self.site, None)
        for extra in ([], ["--apply"], ["--revert", "x"]):
            with self.assertRaisesMessage(CommandError, "no owner link"):
                run("--site", HOST, *extra)
        self.assertIsNone(self.fresh(self.visit).referrer_id)
        self.assertEqual(OwnerAttributionBackfill.objects.count(), 0)

    def test_it_refuses_for_an_erased_owner_and_an_unknown_site(self):
        Member.objects.filter(pk=self.owner.pk).update(full_name="")
        with self.assertRaises(CommandError):
            run("--site", HOST, "--apply")
        with self.assertRaisesMessage(CommandError, "No such site"):
            run("--site", "nowhere.negosyotest.com")

    def test_the_site_is_required_and_apply_with_revert_is_refused(self):
        with self.assertRaises(CommandError):
            call_command("sante_owner_backfill")
        with self.assertRaises(CommandError):
            run("--site", HOST, "--apply", "--revert", "x")

    def test_a_failure_mid_apply_leaves_nothing_behind(self):
        from unittest import mock

        with mock.patch("apps.members.owner_backfill.OwnerAttributionBackfill.objects.bulk_create",
                        side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                run("--site", HOST, "--apply")
        self.assertIsNone(self.fresh(self.visit).referrer_id)
        self.assertEqual(PackVisit.objects.filter(referrer__isnull=False).count(), 0)
