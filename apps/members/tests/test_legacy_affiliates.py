"""Legacy affiliates (Coach Ed, 2026-12-07, LEGACY-AFFILIATES-AND-AFFILIATE-SHOP): the identity slice. Fake data only.
The `affiliate` value is the constant types.AFFILIATE; it joins the model choices with a later, separately approved
migration (nothing here depends on the choices)."""
import csv
import tempfile
import time
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.members import distributor_import as di
from apps.members import types
from apps.members.models import DistributorInvite, Member
from apps.members.tests.base import BINDING, MembersTestCase
from apps.members.tests.test_claim import ClaimCase, TYPED, MOBILE
from apps.members.tests.test_owner_distributors import DistributorListCase
from apps.storefront.tests.base import SurfaceTestCase

TWC = "username,mobile,email,account_type,sponsor_username\n"


def mob(n):
    return f"+639{n:09d}"


def run(site, rows, only_type=None):
    counts, lines = di.new_tallies()
    with transaction.atomic():
        di.load(site, rows, counts, lines, only_type=only_type)
    return counts, lines


def parsed(text):
    return di.parse_text(text)


class TypesTests(MembersTestCase):
    def test_is_affiliate_is_only_for_the_affiliate_type(self):
        self.assertEqual(types.AFFILIATE, "affiliate")
        a = Member(membership_type="affiliate")
        self.assertTrue(types.is_affiliate(a))
        self.assertFalse(types.is_distributor(a))
        self.assertFalse(types.is_affiliate(Member(membership_type="member")))
        self.assertFalse(types.is_affiliate(Member(membership_type="distributor")))
        self.assertFalse(types.is_affiliate(None))

    def test_me_has_the_affiliate_capability(self):
        token = self.sign_in()
        me = self.post("me/", token=token, **{}).json()["member"]
        self.assertIs(me["capabilities"]["affiliate"], False)
        Member.objects.filter(pk=self.member.pk).update(membership_type="affiliate")
        me = self.post("me/", token=token).json()["member"]
        self.assertIs(me["capabilities"]["affiliate"], True)
        self.assertIs(me["capabilities"]["sms_marketing"], False)
        self.assertEqual(me["membership_type"], "affiliate")

    def test_an_affiliate_is_in_the_affiliates_group_only(self):  # MY-TEAM-AFFILIATE-FILTER: its own status, never Members or Distributors
        from apps.members import auto_groups

        self.assertEqual(auto_groups.status_of("affiliate", None, True, True), "affiliate")
        self.assertEqual(auto_groups.status_of("affiliate", None, False, False), "affiliate")
        Member.objects.filter(pk=self.member.pk).update(membership_type="affiliate")
        self.member.refresh_from_db()
        self.assertEqual(auto_groups.status(self.member), "affiliate")


@override_settings(DISTRIBUTOR_SMS_ENABLED=True, STORE_CONTACTS_ENABLED=True, PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True)
class GateTests(MembersTestCase):
    """Every member-only route refuses an affiliate with 403 affiliate_not_allowed (product-articles/, pic/ and training/ are open to
    an affiliate since AFFILIATE-MENU, 2026-12-20; see apps/training/tests/test_affiliate_menu.py); sign-in, Account, username and My
    Orders stay open."""
    ROUTES = ("partnership/", "account/sante-ref/", "notices/", "sales/", "media/", "home/", "pack/", "registration/", "sms/status/", "sms/contacts/")

    def setUp(self):
        super().setUp()
        self.token = self.sign_in()
        Member.objects.filter(pk=self.member.pk).update(membership_type="affiliate")

    def test_member_only_routes_refuse_an_affiliate(self):
        for path in self.ROUTES:
            with self.subTest(path=path):
                response = self.post(path, token=self.token)
                self.assertEqual(response.status_code, 403, (path, response.content))
                self.assertEqual(response.json()["error"]["code"], "affiliate_not_allowed")

    def test_the_same_routes_do_not_refuse_a_member_for_that_reason(self):
        Member.objects.filter(pk=self.member.pk).update(membership_type="member")
        for path in self.ROUTES:
            with self.subTest(path=path):
                response = self.post(path, token=self.token)
                body = response.json() if response.content else {}
                self.assertNotEqual((body.get("error") or {}).get("code"), "affiliate_not_allowed", path)

    def test_account_username_and_orders_stay_open(self):
        for path in ("me/", "account/profile/", "orders/", "account/", "preferences/read/"):
            with self.subTest(path=path):
                response = self.post(path, token=self.token)
                self.assertNotEqual(response.status_code, 403, (path, response.content))
                self.assertNotEqual(response.status_code, 401, (path, response.content))

    def test_my_orders_is_open(self):
        response = self.post("orders/", token=self.token)
        self.assertEqual(response.status_code, 200, response.content)


class ImporterTests(MembersTestCase):
    def test_the_twcinc_header_layout_is_read(self):
        rows = parsed(TWC + "aff1,09170000001,a@x.test,affiliate,sp1\ndis1,09170000002,,distributor,sp1\n")
        counts, _ = run(self.site, rows)
        self.assertEqual((counts["new"], counts["refused"] if "refused" in counts else 0), (2, 0))
        aff = DistributorInvite.objects.get(username="aff1")
        self.assertEqual((aff.membership_type, aff.rank, aff.sponsor_username, aff.email), ("affiliate", None, "sp1", "a@x.test"))
        self.assertEqual(DistributorInvite.objects.get(username="dis1").membership_type, "distributor")

    def test_an_affiliate_row_never_carries_a_rank(self):
        rows = parsed("username,mobile,first_name,last_name,type,rank\nz,09170000003,Z,Z,affiliate,director\n")
        run(self.site, rows)
        self.assertIsNone(DistributorInvite.objects.get(username="z").rank)

    def test_rank_affiliate_means_type_affiliate_no_rank_with_sponsor_and_diamond(self):
        head = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\n"
        rows = parsed(head + "a1,09170000011,A,One,,Affiliate,sp1,dia1\na2,09170000012,A,Two,affiliate,  AFFILIATE ,sp2,\n"
                      "d1,09170000013,D,One,,Gold ED,sp1,dia1\n")
        counts, _ = run(self.site, rows)
        self.assertEqual(counts["new"], 3)
        a1 = DistributorInvite.objects.get(username="a1")
        self.assertEqual((a1.membership_type, a1.rank, a1.sponsor_username, a1.diamond_username), ("affiliate", None, "sp1", "dia1"))
        self.assertEqual(DistributorInvite.objects.get(username="a2").membership_type, "affiliate")
        d1 = DistributorInvite.objects.get(username="d1")
        self.assertEqual((d1.membership_type, d1.rank), ("distributor", "gold_ed"))

    def test_rank_affiliate_with_another_type_is_refused_with_a_reason(self):
        head = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\n"
        rows = parsed(head + "c1,09170000021,C,One,distributor,Affiliate,,\nc2,09170000022,C,Two,member,affiliate,,\n"
                      "ok,09170000023,O,K,,affiliate,,\n")
        counts, lines = run(self.site, rows)
        self.assertEqual((counts["new"], counts["conflicting_type"], lines["conflicting_type"]), (1, 2, [2, 3]))
        self.assertEqual(list(DistributorInvite.objects.values_list("username", flat=True)), ["ok"])
        self.assertIn("Affiliate", di.REASONS["conflicting_type"])
        from apps.members import services

        result = services.import_distributors(self.site, head + "c3,09170000024,C,Three,distributor,Affiliate,,\n", None)
        self.assertEqual(result["counts"]["refused"], 1)
        self.assertEqual(result["refused"][0]["reason"], di.REASONS["conflicting_type"])

    def test_a_real_rank_with_no_type_moves_an_unclaimed_affiliate_to_distributor(self):
        head = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\n"
        run(self.site, parsed(head + "x,09170000031,X,X,,Affiliate,sp,dia\n"))
        counts, _ = run(self.site, parsed(head + "x,09170000031,X,X,,Director,,\n"))
        self.assertEqual(counts["updated"], 1)
        x = DistributorInvite.objects.get(username="x")
        self.assertEqual((x.membership_type, x.rank, x.sponsor_username, x.diamond_username), ("distributor", "director", "sp", "dia"))
        counts, _ = run(self.site, parsed(head + "x,09170000031,X,X,,Affiliate,,\n"))
        x.refresh_from_db()
        self.assertEqual((counts["updated"], x.membership_type, x.rank), (1, "affiliate", None))

    def test_the_old_layouts_still_read(self):
        rows = parsed("a,09170000041,Name,a@x.test,director\n")  # old positional, no header
        run(self.site, rows)
        self.assertEqual(DistributorInvite.objects.get(username="a").rank, "director")
        rows = parsed(TWC + "r1,09170000042,,affiliate,sp\n")
        run(self.site, rows)
        self.assertEqual(DistributorInvite.objects.get(username="r1").membership_type, "affiliate")

    def test_the_type_filter_loads_one_type(self):
        rows = parsed(TWC + "aff1,09170000001,,affiliate,\ndis1,09170000002,,distributor,\n")
        counts, lines = run(self.site, rows, only_type="affiliate")
        self.assertEqual((counts["new"], counts["skipped_type"], lines["skipped_type"]), (1, 1, [3]))
        self.assertEqual(list(DistributorInvite.objects.values_list("username", flat=True)), ["aff1"])

    def test_overseas_mobiles_load_as_e164(self):
        rows = parsed(TWC + "o1,+971501234567,,affiliate,\no2,00971501234568,,affiliate,\nbad,12345,,affiliate,\n"
                      "ph,09170000001,,affiliate,\nbadph,+63691040460,,affiliate,\n")
        counts, lines = run(self.site, rows)
        self.assertEqual(counts["new"], 3)
        self.assertEqual(counts["invalid_mobile"], 2)  # a corrupt number and a corrupt +63 (never overseas)
        self.assertNotIn("overseas_mobile", counts)
        self.assertEqual(sorted(DistributorInvite.objects.values_list("mobile", flat=True)),
                         ["+639170000001", "+971501234567", "+971501234568"])

    def test_the_first_row_with_a_mobile_loads_and_later_ones_are_duplicate_mobile(self):
        rows = parsed(TWC + "a1,09170000001,,affiliate,\na2,09170000001,,affiliate,\na3,09170000001,,affiliate,\n")
        counts, lines = run(self.site, rows)
        self.assertEqual((counts["new"], counts["duplicate_mobile"], lines["duplicate_mobile"]), (1, 2, [3, 4]))
        self.assertEqual(list(DistributorInvite.objects.values_list("username", flat=True)), ["a1"])
        self.assertIn("fix it in Edit", di.REASONS["duplicate_mobile"])

    def test_a_rerun_is_unchanged_and_a_claimed_row_is_never_touched(self):
        rows = parsed(TWC + "a1,09170000001,,affiliate,s\n")
        run(self.site, rows)
        counts, _ = run(self.site, rows)
        self.assertEqual((counts["new"], counts["updated"], counts["unchanged"]), (0, 0, 1))
        DistributorInvite.objects.update(claimed_at=timezone.now(), claimed_member=self.member)
        counts, _ = run(self.site, parsed(TWC + "a1,09170000001,,affiliate,other\n"))
        self.assertEqual(counts["already_claimed"], 1)

    def test_unknown_account_type_is_refused(self):
        counts, _ = run(self.site, parsed(TWC + "a1,09170000001,,partner,\n"))
        self.assertEqual(counts["unknown_type"], 1)


class CommandTests(SurfaceTestCase):
    def setUp(self):
        super().setUp()
        self.site = make_subscription().site
        get_user_model().objects.create_user("opie", "o@example.test", "pw", is_staff=True)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_cmd(self, text, *extra):
        path = self.dir / "list.csv"
        path.write_text(text, encoding="utf-8")
        out = StringIO()
        call_command("members_import_distributors", "--site", self.site.public_id, "--file", str(path), *extra, stdout=out)
        return out.getvalue()

    TEXT = (TWC + "aff1,09170000001,,affiliate,\naff2,12345,,affiliate,\naff3,09170000001,,affiliate,\n"
            "dis1,09170000002,,distributor,\n")

    def test_dry_run_by_default_then_apply_with_a_summary(self):
        out = self.run_cmd(self.TEXT)
        self.assertIn("Dry run", out)
        self.assertIn("Summary: created 2, updated 0, unchanged 0, refused 2", out)
        self.assertIn("refused invalid_mobile: 1", out)
        self.assertIn("refused duplicate_mobile: 1", out)
        self.assertEqual(DistributorInvite.objects.count(), 0)
        out = self.run_cmd(self.TEXT, "--apply", "--operator", "opie")
        self.assertIn("Applied", out)
        self.assertEqual(DistributorInvite.objects.count(), 2)

    def test_type_filter_and_refused_csv_without_mobiles(self):
        report = self.dir / "refused.csv"
        out = self.run_cmd(self.TEXT, "--type", "affiliate", "--apply", "--operator", "opie", "--refused-csv", str(report))
        self.assertIn("skipped by --type 1", out)
        self.assertEqual(list(DistributorInvite.objects.values_list("username", flat=True)), ["aff1"])
        rows = list(csv.reader(report.open()))
        self.assertEqual(rows[0], ["line", "username", "reason"])
        self.assertEqual(sorted(r[1:] for r in rows[1:]), [["aff2", "invalid_mobile"], ["aff3", "duplicate_mobile"]])
        self.assertNotIn("0917", report.read_text())
        self.assertNotIn("12345", report.read_text())

    def test_the_type_option_only_takes_the_two_types(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self.run_cmd(self.TEXT, "--type", "member")

    def test_49k_synthetic_rows_load_in_sane_time(self):
        n = 49_000
        lines = [TWC.rstrip("\n")]
        for i in range(n):
            kind = "affiliate" if i % 20 else "distributor"
            lines.append(f"fake{i:06d},+639{i + 100000000:09d},f{i}@fake.test,{kind},sp{i % 500}")
        for i in range(0, 200):  # some refusals mixed in
            lines.append(f"ov{i},+9715{i:08d}zz,,affiliate,")
        text = "\n".join(lines) + "\n"
        started = time.monotonic()
        out = self.run_cmd(text, "--type", "affiliate", "--apply", "--operator", "opie")
        seconds = time.monotonic() - started
        print(f"\n49k import: {seconds:.1f}s")
        self.assertIn("refused invalid_mobile: 200", out)
        self.assertEqual(DistributorInvite.objects.filter(membership_type="affiliate").count(), n - (n + 19) // 20)
        self.assertLess(seconds, 120)
        started = time.monotonic()
        out = self.run_cmd(text, "--type", "affiliate")  # a dry re-run: all unchanged
        self.assertIn("unchanged", out)
        self.assertLess(time.monotonic() - started, 120)


class ClaimTests(ClaimCase):
    def _claim(self, existing_type=None):
        DistributorInvite.objects.filter(pk=self.invite.pk).update(membership_type="affiliate", mobile=MOBILE)
        if existing_type:
            m = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
            Member.objects.filter(pk=m.pk).update(membership_type=existing_type)
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        return self.finish(ticket, email="x@example.test")

    def test_an_affiliate_invite_makes_a_new_affiliate(self):
        done = self._claim()
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["member"]["membership_type"], "affiliate")
        self.assertIs(done.json()["kept_type"], False)
        self.assertIs(done.json()["member"]["capabilities"]["affiliate"], True)

    def _affiliate_ticket(self, **invite):
        DistributorInvite.objects.filter(pk=self.invite.pk).update(membership_type="affiliate", mobile=MOBILE, **invite)
        return self.to_ticket()

    def test_an_affiliate_verify_says_no_username_step_and_offers_no_prefill(self):
        verified = self._affiliate_ticket()
        self.assertIs(verified["username_step"], False)
        self.assertEqual(verified["username"], "")

    def test_a_distributor_verify_still_says_username_step(self):
        verified = self.to_ticket()
        self.assertIs(verified["username_step"], True)
        self.assertEqual(verified["username"], "TWC_Dist1")

    def _finish_without_username(self, **extra):
        ticket = self._affiliate_ticket()["ticket"]
        done = self.claim("finish/", ticket=ticket, full_name="Dina D", email="x@example.test", **extra)
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        self.assertEqual(member.membership_type, "affiliate")
        self.assertEqual(member.referral_username, "TWC_Dist1")  # the invite's username, assigned internally, never shown
        self.assertIsNotNone(member.username_confirmed_at)
        self.assertIs(done.json()["member"]["username_step"], False)

    def test_an_affiliate_finishes_with_the_username_missing(self):
        self._finish_without_username()

    def test_an_affiliate_finishes_with_the_username_blank(self):
        self._finish_without_username(username="")

    def test_an_affiliate_finishes_with_the_username_only_spaces(self):
        self._finish_without_username(username="   ")

    def test_an_affiliate_username_typed_anyway_is_ignored(self):
        ticket = self._affiliate_ticket()["ticket"]
        done = self.finish(ticket, email="x@example.test", username="Something Else")
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(Member.objects.get(site=self.site, mobile=MOBILE).referral_username, "TWC_Dist1")

    def test_an_affiliate_claim_whose_handle_is_held_by_another_member_still_succeeds_with_no_handle(self):
        holder = self.new_member(email="h@buyer.test", mobile="09170000099", name="Holder")
        Member.objects.filter(pk=holder.pk).update(referral_username="twc_dist1")
        ticket = self._affiliate_ticket()["ticket"]
        done = self.claim("finish/", ticket=ticket, full_name="Dina D", email="x@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        self.assertEqual(member.referral_username, "")
        self.assertIsNotNone(member.username_confirmed_at)

    def test_an_affiliate_who_later_becomes_a_member_is_never_asked_for_a_username(self):
        ticket = self._affiliate_ticket()["ticket"]
        self.claim("finish/", ticket=ticket, full_name="Dina D", email="x@example.test")
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        Member.objects.filter(pk=member.pk).update(membership_type="member")
        member.refresh_from_db()
        from apps.members import referral
        self.assertFalse(referral.username_step(member))

    def test_a_distributor_claim_without_a_username_is_still_refused(self):
        ticket = self.to_ticket()["ticket"]
        done = self.claim("finish/", ticket=ticket, full_name="Dina D", email="x@example.test")
        self.assertEqual((done.status_code, done.json()["error"]["code"]), (400, "invalid_request"))
        self.assertIn("username", done.json()["error"]["fields"])

    def test_a_kept_type_affiliate_claim_leaves_the_existing_handle_alone(self):
        m = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        Member.objects.filter(pk=m.pk).update(membership_type="member", referral_username="mine")
        ticket = self._affiliate_ticket()["ticket"]
        done = self.claim("finish/", ticket=ticket, full_name="Dina D", email="x@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        m.refresh_from_db()
        self.assertEqual((m.membership_type, m.referral_username), ("member", "mine"))

    def _never_downgrades(self, kind):
        done = self._claim(kind)
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["member"]["membership_type"], kind)
        self.assertIs(done.json()["kept_type"], True)
        self.assertEqual(Member.objects.get(site=self.site, mobile=MOBILE).membership_type, kind)
        invite = DistributorInvite.objects.get(pk=self.invite.pk)
        self.assertIsNotNone(invite.claimed_at)
        self.assertEqual(invite.claimed_member.membership_type, kind)

    def test_an_affiliate_invite_never_downgrades_a_member(self):
        self._never_downgrades("member")

    def test_an_affiliate_invite_never_downgrades_a_distributor(self):
        self._never_downgrades("distributor")

    def test_a_row_loaded_with_rank_affiliate_claims_as_an_affiliate_and_never_downgrades(self):
        from apps.members import services

        DistributorInvite.objects.filter(pk=self.invite.pk).delete()
        head = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\n"
        services.import_distributors(self.site, head + "TWC_Dist1,09170000001,Dina,D,,Affiliate,sp,dia\n", None)
        self.assertEqual(DistributorInvite.objects.get(username="TWC_Dist1").membership_type, "affiliate")
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        done = self.finish(ticket, email="x@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["member"]["membership_type"], "affiliate")

    def test_a_row_added_with_rank_affiliate_never_downgrades_a_distributor(self):
        from apps.members import services

        DistributorInvite.objects.filter(pk=self.invite.pk).delete()
        services.add_distributor(self.site, {"username": "TWC_Dist1", "mobile": TYPED, "rank": "Affiliate"}, None)
        m = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        Member.objects.filter(pk=m.pk).update(membership_type="distributor")
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        done = self.finish(ticket, email="x@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["member"]["membership_type"], "distributor")
        self.assertIs(done.json()["kept_type"], True)

    def test_a_distributor_invite_still_switches_a_member(self):
        m = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        self.finish(ticket, email="x@example.test")
        m.refresh_from_db()
        self.assertEqual(m.membership_type, "distributor")


class OwnerListTests(DistributorListCase):
    def make(self, username, kind, claimed_by=None):
        self.n += 1
        return DistributorInvite.objects.create(site=self.site, username=username, mobile=f"+63917{self.n:07d}",
                                                membership_type=kind, claimed_member=claimed_by,
                                                claimed_at=None if claimed_by is None else timezone.now())

    def test_one_list_holds_every_row_and_affiliates_show_rank_affiliate(self):
        self.make("d1", "distributor")
        self.make("m1", "member")
        self.make("a1", "affiliate")
        self.make("a2", "affiliate")
        body = self.data()
        self.assertEqual(sorted(r["username"] for r in body["distributors"]), ["a1", "a2", "d1", "m1"])
        self.assertEqual(body["counts"], {"invited": 4, "claimed": 0, "unclaimed": 4})
        self.assertNotIn("tabs", body)
        self.assertEqual(self.data("?type=affiliate")["counts"]["invited"], 4)  # the old filter is ignored
        rows = {r["username"]: r for r in body["distributors"]}
        self.assertEqual((rows["a1"]["rank"], rows["a1"]["rank_label"]), ("affiliate", "Affiliate"))
        self.assertEqual((rows["d1"]["rank"], rows["d1"]["rank_label"]), (None, None))
        self.assertEqual(body["ranks"][-1], {"code": "affiliate", "label": "Affiliate"})
        self.assertNotIn("affiliate", {c for c, _ in di.DISTRIBUTOR_RANKS})  # a UI value only, never a model rank

    def test_counts_cover_the_whole_site_and_claimed_affiliates(self):
        self.make("d1", "distributor")
        member = Member.objects.create(site=self.site, full_name="A", mobile="+639179999999", email="a@x.test",
                                       membership_type="affiliate")
        self.make("a2", "affiliate", claimed_by=member)
        self.assertEqual(self.data("?state=claimed")["counts"], {"invited": 2, "claimed": 1, "unclaimed": 1})

    def test_a_kept_type_claim_shows_already_a_member(self):
        member = Member.objects.create(site=self.site, full_name="M", mobile="+639178888888", email="m@x.test",
                                       membership_type="member")
        self.make("a1", "affiliate", claimed_by=member)
        row = self.data()["distributors"][0]
        self.assertEqual((row["membership_type"], row["already_member"]), ("member", True))

    def test_lists_page_and_counts_stay_cheap(self):
        DistributorInvite.objects.bulk_create(
            [DistributorInvite(site=self.site, username=f"u{i:05d}", mobile=f"+6391{i:08d}", membership_type="affiliate")
             for i in range(60)])
        body = self.data()
        self.assertEqual((len(body["distributors"]), body["has_more"], body["counts"]["invited"]), (20, True, 60))
        from apps.members import api_distributors

        with self.assertNumQueries(1):  # the counts: one aggregate query, whatever the size
            api_distributors._counts(self.site)
        self.assertEqual(len(self.data("?page=3")["distributors"]), 20)

    def test_add_with_rank_affiliate_stores_type_affiliate_and_no_rank(self):
        response = self.send("post", self.url(), {"username": "newaff", "mobile": "09171110000", "rank": "Affiliate",
                                                  "first_name": "N", "sponsor_username": "sp", "diamond_username": "dia"})
        self.assertEqual(response.status_code, 201, response.content)
        row = response.json()
        self.assertEqual((row["membership_type"], row["rank"], row["rank_label"]), ("affiliate", "affiliate", "Affiliate"))
        self.assertEqual((row["sponsor_username"], row["diamond_username"]), ("sp", "dia"))
        invite = DistributorInvite.objects.get(username="newaff")
        self.assertEqual((invite.membership_type, invite.rank), ("affiliate", None))

    def test_add_with_rank_affiliate_and_another_type_is_refused(self):
        response = self.send("post", self.url(), {"username": "x", "mobile": "09171110001", "rank": "affiliate",
                                                  "type": "distributor"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("rank", response.json()["error"]["fields"])
        self.assertFalse(DistributorInvite.objects.filter(username="x").exists())

    def test_edit_switches_an_unclaimed_row_between_affiliate_and_a_rank(self):
        invite = self.make("plain", "distributor")
        invite.rank = "director"
        invite.save()
        done = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": "affiliate", "sponsor_username": "boss"})
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual((done.json()["rank"], done.json()["membership_type"]), ("affiliate", "affiliate"))
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank, invite.sponsor_username), ("affiliate", None, "boss"))
        back = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": "gold_ed"})
        self.assertEqual(back.status_code, 200, back.content)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank), ("distributor", "gold_ed"))
        again = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": "affiliate"})
        self.assertEqual(again.status_code, 200)
        cleared = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": ""})
        self.assertEqual(cleared.status_code, 200)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank), ("distributor", None))

    def test_an_edit_that_leaves_rank_out_keeps_an_affiliate_an_affiliate(self):
        invite = self.make("aff", "affiliate")
        done = self.send("patch", self.url(f"{invite.public_id}/"), {"first_name": "New"})
        self.assertEqual(done.status_code, 200, done.content)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.full_name), ("affiliate", "New"))

    def test_edit_with_rank_affiliate_and_a_distributor_type_is_refused(self):
        invite = self.make("plain", "distributor")
        response = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": "affiliate", "type": "distributor"})
        self.assertEqual(response.status_code, 400)

    def test_the_rank_route_still_refuses_a_rank_for_an_affiliate(self):
        invite = self.make("aff", "affiliate")
        refused = self.send("post", self.url(f"{invite.public_id}/rank/"), {"rank": "director"})
        self.assertEqual(refused.status_code, 400)

    def test_a_claimed_affiliate_row_is_never_switched(self):
        member = Member.objects.create(site=self.site, full_name="A", mobile="+639176666666", email="a6@x.test",
                                       membership_type="affiliate")
        invite = self.make("ca", "affiliate", claimed_by=member)
        refused = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": "director"})
        self.assertEqual(refused.status_code, 400)
        same = self.send("patch", self.url(f"{invite.public_id}/"), {"rank": "affiliate", "sponsor_username": "s2"})
        self.assertEqual(same.status_code, 200, same.content)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.sponsor_username), ("affiliate", "s2"))
        dist_member = Member.objects.create(site=self.site, full_name="D", mobile="+639175555555", email="d5@x.test",
                                            membership_type="distributor")
        d = self.make("cd", "distributor", claimed_by=dist_member)
        self.assertEqual(self.send("patch", self.url(f"{d.public_id}/"), {"rank": "affiliate"}).status_code, 400)
        d.refresh_from_db()
        self.assertEqual(d.membership_type, "distributor")

    def test_explicit_type_affiliate_still_works_for_old_callers(self):
        response = self.send("post", self.url(), {"username": "newaff", "mobile": "09171110000", "type": "affiliate",
                                                  "first_name": "N", "rank": "director"})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual((response.json()["membership_type"], response.json()["rank"]), ("affiliate", "affiliate"))
        invite = DistributorInvite.objects.get(username="newaff")
        self.assertIsNone(invite.rank)

    def test_add_takes_an_overseas_mobile_and_refuses_a_corrupt_one(self):
        response = self.send("post", self.url(), {"username": "ov", "mobile": "+971501234567", "type": "affiliate"})
        self.assertEqual(response.status_code, 201, response.content)
        response = self.send("post", self.url(), {"username": "ov2", "mobile": "+63691040460", "type": "affiliate"})
        self.assertEqual(response.status_code, 400)

    def test_a_claimed_row_keeps_its_type(self):
        member = Member.objects.create(site=self.site, full_name="M", mobile="+639177777777", email="m2@x.test",
                                       membership_type="distributor")
        invite = self.make("c1", "distributor", claimed_by=member)
        response = self.send("patch", self.url(f"{invite.public_id}/"), {"type": "affiliate"})
        self.assertEqual(response.status_code, 400)


class PhonesTests(SurfaceTestCase):
    def test_normalise_mobile_is_e164_and_keeps_ph_forms(self):
        from apps.common.phones import normalise_mobile, normalise_ph_mobile

        for raw in ("09171234567", "9171234567", "639171234567", "+639171234567", "0917 123-4567"):
            self.assertEqual(normalise_mobile(raw), "+639171234567")
        self.assertEqual(normalise_mobile("+971 50 123 4567"), "+971501234567")
        self.assertEqual(normalise_mobile("00971501234567"), "+971501234567")
        for bad in ("", "12345", "+63691040460", "+0123456789", "+1234567", "+9715012345678901", "abc"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalise_mobile(bad)
        with self.assertRaises(ValueError):  # the PH-only normaliser stays PH-only for every other caller
            normalise_ph_mobile("+971501234567")

    def test_the_database_takes_an_overseas_number_but_not_junk(self):
        from django.db import IntegrityError

        site = make_subscription().site
        Member.objects.create(site=site, full_name="O", mobile="+971501234567", email="o@x.test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Member.objects.create(site=site, full_name="J", mobile="+12", email="j@x.test")

    def test_the_sms_queue_takes_an_overseas_recipient(self):
        from apps.notifications.models import SmsMessage
        from apps.notifications.services import normalise_mobile

        self.assertEqual(normalise_mobile("+971501234567"), "+971501234567")
        self.assertEqual(SmsMessage._meta.get_field("recipient").max_length, 16)


OVERSEAS = "+971501234567"


class OverseasClaimTests(ClaimCase):
    def setUp(self):
        super().setUp()
        DistributorInvite.objects.filter(pk=self.invite.pk).update(mobile=OVERSEAS, membership_type="affiliate")
        from django.core import mail

        self.mail = mail

    def ticket(self):
        # A claim code the old way (an SMS row for the overseas number): new claims email an overseas invite, but a
        # row already written by an SMS must still verify, and then still needs the email proof.
        from apps.members import otp

        _, code = otp.open_challenge(self.site, purpose="claim", channel="sms", target=OVERSEAS,
                                     requested=f"claim:{OVERSEAS}", binding_raw=BINDING, reuse_code=True)
        verified = self.claim("verify/", code=code)
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertIs(verified.json()["email_proof_required"], True)
        return verified.json()["ticket"]

    def email_code(self):
        import re

        return re.search(r"code is (\d{6})", self.mail.outbox[-1].body).group(1)

    def test_finish_is_refused_until_the_email_is_verified_by_code(self):
        ticket = self.ticket()
        refused = self.finish(ticket, email="abroad@example.test")
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (422, "claim_refused"))
        self.assertIsNone(DistributorInvite.objects.get(pk=self.invite.pk).claimed_at)
        sent = self.claim("email/send/", ticket=ticket, email="abroad@example.test")
        self.assertEqual(sent.status_code, 200, sent.content)
        self.assertEqual(self.mail.outbox[-1].to, ["abroad@example.test"])
        wrong = self.claim("email/verify/", ticket=ticket, code="000000")
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(self.finish(ticket, email="abroad@example.test").status_code, 422)
        ok = self.claim("email/verify/", ticket=ticket, code=self.email_code())
        self.assertEqual((ok.status_code, ok.json()["status"]), (200, "verified"))
        other = self.finish(ticket, email="someone-else@example.test")  # a different email than the one verified
        self.assertEqual(other.status_code, 422)
        done = self.finish(ticket, email="abroad@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=OVERSEAS)
        self.assertEqual((member.membership_type, member.email_state), ("affiliate", "verified"))
        self.assertIsNotNone(member.email_verified_at)
        self.assertIsNotNone(DistributorInvite.objects.get(pk=self.invite.pk).claimed_at)

    def test_an_email_held_by_another_member_gets_the_same_answer_and_no_mail(self):
        ticket = self.ticket()
        before = len(self.mail.outbox)
        sent = self.claim("email/send/", ticket=ticket, email=self.member.email)
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(len(self.mail.outbox), before)

    def test_a_philippine_claim_needs_no_email_step(self):
        DistributorInvite.objects.filter(pk=self.invite.pk).update(mobile=MOBILE)
        self.sent.clear()
        self.ask()
        verified = self.claim("verify/", code=self.sent[-1][1]).json()
        self.assertIs(verified["email_proof_required"], False)
        self.assertEqual(self.claim("email/send/", ticket=verified["ticket"], email="x@example.test").status_code, 422)


class OverseasSigninTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        Member.objects.filter(pk=self.member.pk).update(mobile=OVERSEAS, mobile_state="verified", email_state="verified")
        from apps.members import hooks

        self.sms = []
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=lambda c, code, cat: self.sms.append(code) or "queued",
                                     precheck=None)
        self.addCleanup(hooks._sms_transport.clear)

    def test_the_code_goes_to_the_verified_email_even_when_the_mobile_is_typed(self):
        from django.core import mail

        response = self.request_code(OVERSEAS)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.sms, [])
        self.assertEqual(mail.outbox[-1].to, [self.member.email])
        verified = self.post("signin/verify/", binding=BINDING, code=self.last_code())
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertEqual(self.request_code("+971509999999").json()["next"], "not_found")  # an unregistered number is told so

    def test_a_philippine_mobile_is_still_texted(self):
        from django.core import mail

        Member.objects.filter(pk=self.member.pk).update(mobile="+639171234567")
        before = len(mail.outbox)
        self.assertEqual(self.request_code("09171234567").status_code, 200)
        self.assertEqual((len(self.sms), len(mail.outbox)), (1, before))

    def test_an_overseas_mobile_with_no_verified_email_gets_the_no_email_answer(self):
        Member.objects.filter(pk=self.member.pk).update(email_state="pending")
        answer = self.request_code(OVERSEAS)
        self.assertEqual((answer.status_code, answer.json()["next"]), (200, "no_email"))
        self.assertEqual(self.sms, [])

    def _text_instead_answer(self, contact, binding, refused):
        from unittest import mock

        from apps.members import hooks, otp, signin

        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=lambda c, code, cat: self.sms.append(code) or "queued",
                                     precheck=None, would_refuse=lambda site: refused)
        self.request_code(contact, binding=binding)
        self.age_challenges()
        with mock.patch.object(otp, "throttle_signed_out", wraps=otp.throttle_signed_out) as throttle:
            answer = signin.text_instead(self.site, binding_raw=binding, ip="198.51.100.7")
        return answer, throttle

    def _check_text_instead_overseas(self, refused):
        from django.core import mail

        known, throttle = self._text_instead_answer(OVERSEAS, "overseas-binding-0123456789abcdefgh", refused)
        self.assertEqual(throttle.call_count, 1)  # the signed-out throttle counted once, with the ip
        self.assertEqual(throttle.call_args.args[1], "198.51.100.7")
        unknown, _ = self._text_instead_answer("+971509999999", "unknown-binding-0123456789abcdefghi", refused)
        self.assertEqual(known, unknown)  # no response difference between a member and a stranger
        self.assertEqual(self.sms, [])  # an overseas mobile is never texted
        self.assertEqual(mail.outbox[-1].to, [self.member.email])
        verified = self.post("signin/verify/", binding="overseas-binding-0123456789abcdefgh", code=self.last_code())
        self.assertEqual(verified.status_code, 200, verified.content)

    def test_text_instead_overseas_member_answers_like_an_unknown_input_sms_available(self):
        self._check_text_instead_overseas(refused=False)

    def test_text_instead_overseas_member_answers_like_an_unknown_input_sms_refused(self):
        self._check_text_instead_overseas(refused=True)
