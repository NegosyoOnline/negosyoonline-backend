"""Partner HQ referral tracking (ClickUp z8uq9mnumq): resolving a username, the username a member or a
distributor gets, the partnership route and what erasing a member does to it."""
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.members import partnership, referral, retention as member_retention
from apps.members.models import DistributorInvite, Member
from apps.members.tests.base import MembersTestCase
from apps.pack import constants as C
from apps.pack.models import PackOrder, PackVisit, SanteRegistration


def make_visit(site, ref, **fields):
    return PackVisit.objects.create(site=site, visitor_ref=ref * 16, **fields)


def make_registration(member, desired="", alternate="", registered=True):
    order = PackOrder.objects.create(
        site=member.site, member=member, order_number=f"SMP{member.pk:05d}", price_centavos=C.PRICE_CENTAVOS,
        buyer_name=member.full_name, payment_status=C.VERIFIED, idempotency_key=f"k{member.pk}")
    return SanteRegistration.objects.create(
        site=member.site, member=member, pack_order=order, status="registered" if registered else "in_registration",
        desired_username=desired, alternate_username=alternate, date_of_birth=date(1990, 1, 1),
        registered_at=timezone.now() if registered else None)


def make_order(site, n, **fields):
    """An order with no member, as an unpaid Xendit order is."""
    return PackOrder.objects.create(
        site=site, order_number=f"SMP{n:05d}", price_centavos=C.PRICE_CENTAVOS, buyer_name=fields.pop("buyer_name", "X"),
        payment_method=C.XENDIT, xendit_external_id=f"ext-{site.pk}-{n}", payment_status=C.AWAITING_XENDIT,
        idempotency_key=f"k{n}", **fields)


def member_order(member, n, **fields):
    """A bank order of this member; paid when `verified_at` or `paid_at` is given."""
    return PackOrder.objects.create(
        site=member.site, member=member, order_number=f"SMM{n:05d}", price_centavos=C.PRICE_CENTAVOS,
        buyer_name=member.full_name, payment_status=fields.pop("payment_status", C.PENDING_REVIEW),
        idempotency_key=f"m{n}", **fields)


class ResolveTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        Member.objects.filter(pk=self.member.pk).update(referral_username="MariaS")
        self.ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        Member.objects.filter(pk=self.ben.pk).update(referral_username="BenC")

    def test_any_case_and_padding_finds_the_member_of_this_site(self):
        for typed in ("MariaS", "mariaS", " MARIAS "):
            self.assertEqual(referral.resolve(self.site, typed), self.member)

    def test_unknown_blank_other_site_and_overlong_find_nothing(self):
        for typed in ("nobody", "", "   ", None, "x" * 81, 5):
            self.assertIsNone(referral.resolve(self.site, typed))
        self.assertIsNone(referral.resolve(self.site, "BenC"))  # Ben's username on Ana's site
        self.assertEqual(referral.resolve(self.other_site, "benc"), self.ben)

    def test_an_erased_member_is_ignored(self):
        member_retention.blank_members([self.site], only_member=self.member, ignore_switch=True)
        self.assertIsNone(referral.resolve(self.site, "MariaS"))

    def test_self_is_the_same_member_or_the_same_mobile(self):
        self.assertTrue(referral.is_self(self.member, member=self.member))
        self.assertTrue(referral.is_self(self.member, mobile=self.member.mobile))
        self.assertFalse(referral.is_self(self.member, mobile="+639170000099"))
        self.assertFalse(referral.is_self(self.member, member=self.new_member(email="b@b.test", mobile="09170000011")))
        self.assertFalse(referral.is_self(None, mobile="+639170000099"))

    def test_the_index_refuses_a_second_holder_in_any_case_but_not_blank_or_another_site(self):
        other = self.new_member(email="c@b.test", mobile="09170000012")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Member.objects.filter(pk=other.pk).update(referral_username="mariaS")
        Member.objects.filter(pk=other.pk).update(referral_username="")  # blank is never a clash
        Member.objects.filter(pk=self.ben.pk).update(referral_username="mariaS")  # nor is another site


class EnsureUsernameTests(MembersTestCase):
    def test_a_registered_member_gets_the_desired_username(self):
        make_registration(self.member, "mariasantos90", "msantos1990")
        self.assertEqual(referral.ensure_username(self.member), "mariasantos90")
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "mariasantos90")

    def test_the_alternate_when_a_member_or_a_distributor_holds_the_desired(self):
        make_registration(self.member, "taken1", "free1")
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="TAKEN1")
        self.assertEqual(referral.ensure_username(self.member), "free1")
        other = self.new_member(email="o@b.test", mobile="09170000014")
        make_registration(other, "dist_name", "free2")
        DistributorInvite.objects.create(site=self.site, username="Dist_Name", mobile="+639170000050")  # unclaimed
        self.assertEqual(referral.ensure_username(other), "free2")

    def test_none_when_both_are_taken_and_none_before_the_member_is_registered(self):
        make_registration(self.member, "a1", "b1")
        for name, n in (("a1", 15), ("B1", 16)):
            holder = self.new_member(email=f"h{n}@b.test", mobile=f"091700000{n}")
            Member.objects.filter(pk=holder.pk).update(referral_username=name)
        self.assertEqual(referral.ensure_username(self.member), "")
        waiting = self.new_member(email="w@b.test", mobile="09170000017")
        make_registration(waiting, "later1", "", registered=False)
        self.assertEqual(referral.ensure_username(waiting), "")
        self.assertEqual(referral.ensure_username(self.new_member(email="n@b.test", mobile="09170000018")), "")

    def test_the_same_username_in_another_site_is_not_a_clash(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        Member.objects.filter(pk=ben.pk).update(referral_username="mariasantos90")
        make_registration(self.member, "mariasantos90")
        self.assertEqual(referral.ensure_username(self.member), "mariasantos90")

    def test_a_username_already_set_stays(self):
        make_registration(self.member, "new1")
        Member.objects.filter(pk=self.member.pk).update(referral_username="old1")
        self.member.refresh_from_db()
        self.assertEqual(referral.ensure_username(self.member), "old1")

    def test_a_claimed_invite_fills_a_blank_username_but_never_replaces_one(self):
        invite = DistributorInvite.objects.create(
            site=self.site, username="TWC_Dist1", mobile=self.member.mobile, claimed_at=timezone.now(),
            claimed_member=self.member)
        self.assertEqual(referral.ensure_username(self.member), invite.username)
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "TWC_Dist1")
        Member.objects.filter(pk=self.member.pk).update(referral_username="chosen")  # the member's own change
        self.member.refresh_from_db()
        self.assertEqual(referral.ensure_username(self.member), "chosen")
        self.assertEqual(referral.ensure_username(self.member, log_conflict=True), "chosen")
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "chosen")

    def test_an_invite_username_never_takes_it_from_a_member_who_holds_it(self):
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="twc_dist1")
        DistributorInvite.objects.create(
            site=self.site, username="TWC_Dist1", mobile=self.member.mobile, claimed_at=timezone.now(),
            claimed_member=self.member)
        with self.assertNoLogs("apps.members.referral", "WARNING"):  # a plain Partner HQ load never logs
            self.assertEqual(referral.ensure_username(self.member), "")
        with self.assertLogs("apps.members.referral", "WARNING") as logs:  # the claim does
            self.assertEqual(referral.ensure_username(self.member, log_conflict=True), "")
        holder.refresh_from_db()
        self.assertEqual(holder.referral_username, "twc_dist1")
        text = "\n".join(logs.output).lower()
        self.assertIn(holder.public_id, text)
        for secret in ("twc_dist1", self.member.mobile, holder.mobile):
            self.assertNotIn(secret.lower(), text)

    def test_an_invite_username_held_in_another_site_is_no_conflict(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        Member.objects.filter(pk=ben.pk).update(referral_username="TWC_Dist1")
        DistributorInvite.objects.create(
            site=self.site, username="TWC_Dist1", mobile=self.member.mobile, claimed_at=timezone.now(),
            claimed_member=self.member)
        self.assertEqual(referral.ensure_username(self.member), "TWC_Dist1")


class AssignChosenTests(MembersTestCase):
    def test_exactly_the_chosen_name_even_when_it_is_the_alternate(self):
        make_registration(self.member, "first1", "second1")
        self.assertEqual(referral.assign_chosen(self.member, "second1"), "second1")
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "second1")

    def test_a_mixed_case_registration_assigns_a_lowercase_handle(self):
        make_registration(self.member, "ESaron11", "EmmanuelSaron11")
        self.assertEqual(referral.assign_chosen(self.member, "ESaron11"), "esaron11")
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "esaron11")

    def test_a_mixed_case_choice_still_conflicts_with_a_holder_ignoring_case(self):
        make_registration(self.member, "ESaron11", "free1")
        holder = self.new_member(email="h2@b.test", mobile="09170000014")
        Member.objects.filter(pk=holder.pk).update(referral_username="eSARON11")
        self.assertEqual(referral.assign_chosen(self.member, "ESaron11"), "")

    def test_a_name_held_by_another_member_leaves_it_blank_and_logs_ids_only(self):
        make_registration(self.member, "taken1", "free1")
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="TAKEN1")
        with self.assertLogs("apps.members.referral", "WARNING") as logs:
            self.assertEqual(referral.assign_chosen(self.member, "taken1"), "")  # not the free alternate
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "")
        text = "\n".join(logs.output).lower()
        self.assertIn(self.member.public_id, text)
        self.assertIn(holder.public_id, text)
        for secret in ("taken1", self.member.mobile, holder.mobile):
            self.assertNotIn(secret.lower(), text)

    def test_another_site_holding_the_name_is_no_conflict(self):
        ben = self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben Cruz")
        Member.objects.filter(pk=ben.pk).update(referral_username="mine1")
        self.assertEqual(referral.assign_chosen(self.member, "mine1"), "mine1")

    def test_an_unclaimed_invite_naming_it_does_not_block_the_exact_name(self):
        DistributorInvite.objects.create(site=self.site, username="Dist_Name", mobile="+639170000050")
        self.assertEqual(referral.assign_chosen(self.member, "dist_name"), "dist_name")

    def _marked(self, code, desired="taken1", alternate="free1"):
        """A member registered after the choice was recorded: a T11+ event with the choice's reason_code."""
        from apps.pack.models import SanteRegistrationEvent

        reg = make_registration(self.member, desired, alternate)
        SanteRegistrationEvent.objects.create(
            site=self.site, registration=reg, edge="T11+", from_status="in_registration", to_status="registered",
            reason_code=code, actor_type="subscriber")
        return reg

    def test_a_chosen_name_conflict_stays_blank_on_every_load_and_is_not_swapped(self):
        self._marked("assigned_desired")
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="taken1")
        with self.assertNoLogs("apps.members.referral", "WARNING"):
            for _ in range(2):
                self.assertEqual(referral.ensure_username(self.member), "")  # not the free alternate
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "")

    def test_the_exact_chosen_name_comes_when_the_holder_lets_go(self):
        self._marked("assigned_alternate")
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="FREE1")
        self.assertEqual(referral.ensure_username(self.member), "")
        Member.objects.filter(pk=holder.pk).update(referral_username="")
        self.assertEqual(referral.ensure_username(self.member), "free1")
        self.member.refresh_from_db()
        self.assertEqual(self.member.referral_username, "free1")

    def test_a_mixed_case_recorded_choice_fills_a_lowercase_handle(self):
        self._marked("assigned_desired", desired="ESaron11", alternate="EmmanuelSaron11")
        self.assertEqual(referral.ensure_username(self.member), "esaron11")

    def test_a_member_registered_before_the_choice_was_recorded_keeps_the_fallback(self):
        self._marked("")  # a T11+ event with no assigned_* code
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="taken1")
        self.assertEqual(referral.ensure_username(self.member), "free1")

    def test_the_lazy_fill_without_a_choice_is_unchanged(self):
        make_registration(self.member, "taken1", "free1")
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        Member.objects.filter(pk=holder.pk).update(referral_username="taken1")
        self.assertEqual(referral.ensure_username(self.member), "free1")


class PartnershipRouteTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        Member.objects.filter(pk=self.member.pk).update(referral_username="MariaS")
        self.member.refresh_from_db()
        self.token = self.sign_in()

    def overview(self, token=None, host=None):
        fields = {"token": token or self.token}
        if host:
            fields["host"] = host
        return self.post("partnership/", **fields)

    def test_the_shape_with_nothing_yet(self):
        response = self.overview()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"referral_username": "MariaS", "prospects": [], "team": []})

    def test_a_visit_funnel_is_the_source_when_the_order_is_not_a_sale_package(self):
        make_visit(self.site, "p", referrer=self.member, funnel="pack_page")
        make_visit(self.site, "q", referrer=self.member, funnel="upgrade_sale")
        sources = sorted(r["source"] for r in self.overview().json()["prospects"])
        self.assertEqual(sources, ["pack_page", "upgrade_sale"])

    def test_a_prospect_whose_order_is_an_upgrade_sale_package_says_upgrade_sale(self):
        price = {pkg: C.price_of(pkg) for pkg in (C.REGULAR, C.SALE_A, C.SALE_B)}
        for n, package in enumerate((C.REGULAR, C.SALE_A, C.SALE_B)):
            buyer = Member.objects.create(site=self.site, full_name=f"Buyer {n}", mobile=f"+63917000010{n}",
                                          email=f"buyer{n}@buyer.test")
            order = PackOrder.objects.create(
                site=self.site, member=buyer, order_number=f"SMP7000{n}", price_centavos=price[package],
                package=package, buyer_name=f"Buyer {n}", idempotency_key=f"pk-{n}")
            make_visit(self.site, str(n), referrer=self.member, order=order, video_percent=10)
        make_visit(self.site, "z", referrer=self.member, video_percent=0)  # no order
        sources = sorted(r["source"] for r in self.overview().json()["prospects"])
        self.assertEqual(sources, ["pack_page", "pack_page", "upgrade_sale", "upgrade_sale"])

    def test_a_prospect_shows_a_short_name_the_stage_and_the_full_mobile_only(self):
        landed = make_visit(self.site, "a", referrer=self.member, contact_name="Ana Maria Reyes",
                            contact_mobile="+639171230099", contact_email="ana@secret.test", video_percent=0)
        make_visit(self.site, "b", referrer=self.member, started_watching_at=timezone.now(), video_percent=25)
        make_visit(self.site, "c", referrer=self.member, started_watching_at=timezone.now(),
                   done_watching_at=timezone.now(), video_percent=90)
        make_visit(self.site, "d", referrer=self.member, checkout_started_at=timezone.now(), video_percent=100)
        PackVisit.objects.filter(pk=landed.pk).update(last_activity_at=timezone.now() + timedelta(hours=1))
        response = self.overview()
        rows = response.json()["prospects"]
        self.assertEqual(rows[0]["stage"], "landing_page")  # the newest activity first
        self.assertEqual(sorted(r["stage"] for r in rows),
                         ["added_to_cart", "done_watching", "landing_page", "start_watching"])
        first = rows[0]
        self.assertEqual(first["name"], "Ana R.")
        self.assertEqual(first["mobile"], "+639171230099")
        self.assertEqual(first["source"], "pack_page")
        self.assertEqual(set(first), {"id", "name", "source", "video_percent", "stage", "last_activity", "mobile"})
        self.assertEqual({r["name"] for r in rows[1:]}, {"Visitor"})
        text = response.content.decode()
        for secret in ("ana@secret.test", "Maria Reyes", "a" * 16, "mobile_masked", "••••"):
            self.assertNotIn(secret, text)

    def test_an_unpaid_order_is_checked_out_and_a_paid_one_leaves_the_list(self):
        unpaid = make_order(self.site, 1, buyer_name="Rosa Dela Cruz", buyer_mobile="+639170001111")
        paid = make_order(self.site, 2, buyer_name="Paid Buyer", verified_at=timezone.now())
        paid_x = make_order(self.site, 3, buyer_name="Xen Paid", paid_at=timezone.now())
        make_visit(self.site, "a", referrer=self.member, order=unpaid, checkout_started_at=timezone.now())
        make_visit(self.site, "b", referrer=self.member, order=paid)
        make_visit(self.site, "c", referrer=self.member, order=paid_x)
        rows = self.overview().json()["prospects"]
        self.assertEqual([(r["name"], r["stage"], r["mobile"]) for r in rows],
                         [("Rosa C.", "checked_out", "+639170001111")])
        self.assertNotIn("SMP0000", str(rows))

    def test_the_team_lists_members_referred_by_me_with_their_type(self):
        a = self.new_member(email="a@b.test", mobile="09170000021", name="Ana Lim")
        b = self.new_member(email="b@b.test", mobile="09170000022", name="Bong")
        self.new_member(email="s@b.test", mobile="09170000023", name="Stranger Person")
        Member.objects.filter(pk__in=[a.pk, b.pk]).update(referred_by=self.member)
        Member.objects.filter(pk=b.pk).update(membership_type="distributor")
        member_order(a, 1, verified_at=timezone.now(), payment_status=C.VERIFIED)
        member_order(b, 2, paid_at=timezone.now(), payment_status=C.VERIFIED)
        team = self.overview().json()["team"]
        self.assertEqual({(r["name"], r["type"]) for r in team}, {("Ana L.", "member"), ("Bong", "distributor")})
        self.assertEqual(set(team[0]), {"id", "name", "type", "joined"})
        self.assertNotIn("Stranger", str(team))
        self.assertNotIn("a@b.test", str(team))
        self.assertNotIn(a.public_id, str(team))

    def test_the_team_is_only_the_members_who_paid_and_joined_is_the_first_payment(self):
        paid = self.new_member(email="a@b.test", mobile="09170000021", name="Ana Lim")
        unpaid = self.new_member(email="b@b.test", mobile="09170000022", name="Bong Unpaid")
        rejected = self.new_member(email="c@b.test", mobile="09170000024", name="Cora Rejected")
        Member.objects.filter(pk__in=[paid.pk, unpaid.pk, rejected.pk]).update(referred_by=self.member)
        first, later = timezone.now() - timedelta(days=3), timezone.now() - timedelta(days=1)
        member_order(paid, 1, paid_at=first, verified_at=later, payment_status=C.VERIFIED)
        member_order(unpaid, 3)  # placed, proof under review: a prospect-side person, not on the team
        member_order(rejected, 4, payment_status=C.REJECTED)
        team = self.overview().json()["team"]
        self.assertEqual([r["name"] for r in team], ["Ana L."])
        self.assertEqual(team[0]["joined"], first.isoformat())

    def test_nobody_is_in_both_lists(self):
        buyer = self.new_member(email="a@b.test", mobile="09170000021", name="Ana Lim")
        Member.objects.filter(pk=buyer.pk).update(referred_by=self.member)
        order = member_order(buyer, 1, verified_at=timezone.now(), payment_status=C.VERIFIED)
        make_visit(self.site, "a", referrer=self.member, order=order, contact_name="Ana Lim")
        body = self.overview().json()
        self.assertEqual(([r["name"] for r in body["team"]], body["prospects"]), (["Ana L."], []))

    def test_the_referrers_own_visits_are_not_prospects(self):
        # The referrer's mobile is +639171234567; each mobile form must match, on the visit, the order or its member.
        Member.objects.filter(pk=self.member.pk).update(mobile="+639175550001")
        self.member.refresh_from_db()
        make_visit(self.site, "a", referrer=self.member, contact_mobile="0917 555 0001", contact_name="Own Typed")
        make_visit(self.site, "b", referrer=self.member, contact_mobile="+639175550001", contact_name="Own Intl")
        make_visit(self.site, "c", referrer=self.member, order=make_order(self.site, 1, buyer_mobile="+639175550001"),
                   contact_name="Own Order")
        own_member_order = member_order(self.member, 2, payment_status=C.PENDING_REVIEW)
        make_visit(self.site, "d", referrer=self.member, order=own_member_order, contact_name="Own Member Order")
        make_visit(self.site, "e", referrer=self.member, contact_mobile="09175550002", contact_name="Real Prospect")
        make_visit(self.site, "f", referrer=self.member, contact_name="No Mobile")
        names = [r["name"] for r in self.overview().json()["prospects"]]
        self.assertEqual(sorted(names), ["No M.", "Real P."])

    def test_at_most_200_rows_each_newest_first(self):
        PackVisit.objects.bulk_create([
            PackVisit(site=self.site, visitor_ref=f"{n:016d}", referrer=self.member,
                      last_activity_at=timezone.now() - timedelta(minutes=n)) for n in range(205)])
        Member.objects.bulk_create([
            Member(site=self.site, full_name=f"Team {n}", mobile=f"+6391800{n:05d}", email=f"t{n}@b.test",
                   referred_by=self.member) for n in range(205)])
        for n, team_member in enumerate(Member.objects.filter(referred_by=self.member)):
            member_order(team_member, 100 + n, verified_at=timezone.now() - timedelta(minutes=n),
                         payment_status=C.VERIFIED)
        body = self.overview().json()
        self.assertEqual((len(body["prospects"]), len(body["team"])), (200, 200))
        stamps = [r["last_activity"] for r in body["prospects"]]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        joined = [r["joined"] for r in body["team"]]
        self.assertEqual(joined, sorted(joined, reverse=True))

    def test_the_first_load_fills_the_username_of_a_registered_member(self):
        other = self.new_member(email="r@b.test", mobile="09170000031", name="Rita Reyes")
        make_registration(other, "rita90", "rita91")
        token = self.sign_in("r@b.test")
        self.assertEqual(self.overview(token).json()["referral_username"], "rita90")

    def test_no_username_is_an_empty_string(self):
        self.new_member(email="q@b.test", mobile="09170000032")
        token = self.sign_in("q@b.test")
        self.assertEqual(self.overview(token).json()["referral_username"], "")

    def test_the_gates(self):
        self.assertEqual(self.post("partnership/", token="nope").status_code, 401)
        self.assertEqual(self.post("partnership/", token=self.token, secret=None).status_code, 401)
        self.assertEqual(self.post("partnership/", token=self.token, host="unknown.test").status_code, 404)

    def test_only_my_own_referrals_show(self):
        other = self.new_member(email="o@b.test", mobile="09170000041", name="Olga Other")
        make_visit(self.site, "z", referrer=other, contact_name="Zed Zulu")
        Member.objects.create(site=self.site, full_name="Not Mine", mobile="+639180000001", email="nm@b.test",
                              referred_by=other)
        body = self.overview().json()
        self.assertEqual((body["prospects"], body["team"]), ([], []))


class ErasureTests(MembersTestCase):
    def test_erasing_a_member_clears_the_username_and_cuts_every_link_to_it(self):
        Member.objects.filter(pk=self.member.pk).update(referral_username="MariaS")
        other = self.new_member(email="o@b.test", mobile="09170000041", name="Olga Other")
        Member.objects.filter(pk=other.pk).update(referred_by=self.member, referral_username="olga1")
        visit = make_visit(self.site, "z", referrer=self.member)
        order = make_order(self.site, 1, referred_by=self.member)
        member_retention.blank_members([self.site], only_member=self.member, ignore_switch=True)
        self.member.refresh_from_db(), other.refresh_from_db(), visit.refresh_from_db(), order.refresh_from_db()
        self.assertEqual((self.member.referral_username, self.member.full_name), ("", ""))
        self.assertEqual((other.referred_by, other.referral_username), (None, "olga1"))
        self.assertEqual((visit.referrer, order.referred_by), (None, None))
        self.assertIn("referral_username", member_retention.MEMBER_PERSONAL)

    def test_the_foreign_keys_are_set_null(self):
        for model, name in ((Member, "referred_by"), (PackVisit, "referrer"), (PackOrder, "referred_by")):
            self.assertEqual(model._meta.get_field(name).remote_field.on_delete.__name__, "SET_NULL")

    def test_removing_a_test_member_leaves_what_they_referred_with_no_link(self):
        from apps.common.test_data_deletion import delete_member

        other = self.new_member(email="o@b.test", mobile="09170000041", name="Olga Other")
        Member.objects.filter(pk=other.pk).update(referred_by=self.member)
        visit = make_visit(self.site, "z", referrer=self.member)
        order = make_order(self.site, 1, referred_by=self.member)
        delete_member(self.member)
        self.assertFalse(Member.objects.filter(pk=self.member.pk).exists())
        other.refresh_from_db(), visit.refresh_from_db(), order.refresh_from_db()
        self.assertEqual((other.referred_by, visit.referrer, order.referred_by), (None, None, None))

    def test_partnership_helpers(self):
        self.assertEqual(partnership.short_name("Ana Maria Reyes", "Visitor"), "Ana R.")
        self.assertEqual(partnership.short_name("Ana", "Visitor"), "Ana")
        self.assertEqual(partnership.short_name("  ", "Visitor"), "Visitor")
        self.assertFalse(hasattr(partnership, "mask_mobile"))
