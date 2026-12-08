"""The Diamond and Sponsor on the owner's registration card (ClickUp z8uq9mqwt1)."""
from django.test import Client
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.members.models import DistributorInvite, Member
from apps.pack.tests.test_registered_notice import RegistrationBase, make_registration

_n = [0]


class DiamondTests(RegistrationBase):
    def sponsor(self, *, rank=None, diamond="", username="sponsor1", name="Sponsor Name", invite=True):
        _n[0] += 1
        m = Member.objects.create(site=self.site, full_name=name, mobile=f"+6395500{_n[0]:05d}", email=f"s{_n[0]}@b.test",
                                  mobile_state="verified", email_state="verified")
        if invite:
            DistributorInvite.objects.create(site=self.site, username=username, mobile=m.mobile, full_name=name,
                                             rank=rank, diamond_username=diamond, claimed_member=m)
        return m

    def row(self, sponsor):
        reg = make_registration(self.site)
        if sponsor is not None:
            reg.member.referred_by = sponsor
            reg.member.save(update_fields=["referred_by"])
        rows = self.listed()
        return next(r for r in rows if r["id"] == reg.member.public_id)

    def test_sponsor_is_the_diamond(self):
        r = self.row(self.sponsor(rank="diamond_ed", username="DiamondEd", name="Dee Ed"))
        self.assertEqual((r["sponsor_username"], r["sponsor_name"], r["diamond_username"], r["diamond_name"]),
                         ("DiamondEd", "Dee Ed", "DiamondEd", "Dee Ed"))

    def test_diamond_from_the_invite_with_a_known_name(self):
        DistributorInvite.objects.create(site=self.site, username="TopDiamond", mobile="+639170009999", full_name="Top Diamond")
        r = self.row(self.sponsor(diamond="topdiamond", username="Spons", name="Spon Sor"))
        self.assertEqual((r["sponsor_username"], r["sponsor_name"], r["diamond_username"], r["diamond_name"]),
                         ("Spons", "Spon Sor", "topdiamond", "Top Diamond"))

    def test_diamond_name_unknown(self):
        r = self.row(self.sponsor(diamond="ghost"))
        self.assertEqual((r["diamond_username"], r["diamond_name"]), ("ghost", None))

    def test_diamond_name_is_not_taken_from_another_site(self):
        _, other, *_ = self.other_site()
        DistributorInvite.objects.create(site=other, username="ghost", mobile="+639170008888", full_name="Elsewhere")
        r = self.row(self.sponsor(diamond="ghost"))
        self.assertIsNone(r["diamond_name"])

    def test_no_referrer(self):
        r = self.row(None)
        self.assertEqual((r["sponsor_username"], r["sponsor_name"], r["diamond_username"], r["diamond_name"]),
                         (None, None, None, None))

    def test_sponsor_without_an_invite_has_no_diamond(self):
        r = self.row(self.sponsor(invite=False, name="Plain Sponsor"))
        self.assertEqual((r["sponsor_name"], r["diamond_username"], r["diamond_name"]), ("Plain Sponsor", None, None))

    def test_sponsor_invite_without_diamond_username(self):
        r = self.row(self.sponsor())
        self.assertEqual((r["sponsor_username"], r["diamond_username"]), ("sponsor1", None))

    def test_list_query_count_does_not_grow_with_rows(self):
        def count(n):
            for _ in range(n):
                self.row(self.sponsor(diamond="ghost", username=f"u{_n[0]}x"))
            with CaptureQueriesContext(connection) as ctx:
                self.listed()
            return len(ctx)
        base = count(1)
        self.assertLessEqual(count(4), base + 1)

    def test_owner_only(self):
        self.row(self.sponsor(rank="diamond_ed"))
        r = Client().get(self.url("?filter=all"), secure=True)
        self.assertIn(r.status_code, (401, 403, 404))
        self.assertNotIn(b"diamond_username", r.content)

    def test_first_and_last_name_split_from_the_full_name(self):
        from apps.pack.api_owner import split_name
        self.assertEqual(split_name("Maria Santos"), ("Maria", "Santos"))
        self.assertEqual(split_name("Maria Cruz dela Santos"), ("Maria Cruz dela", "Santos"))
        self.assertEqual(split_name("Cher"), ("Cher", ""))
        self.assertEqual(split_name(""), ("", ""))
        r = self.row(None)
        self.assertEqual(f'{r["first_name"]} {r["last_name"]}', r["name"])


class SourceTests(DiamondTests):
    """ORDER-REG-SHOW-SOURCE and the top rows (ORDER-REG-NAME-DIST-EMAIL): the card's name, distributor, email and source."""

    def reg_with(self, *, visit=None, sponsor_ref=None, member_sponsor=None, switch=False, funnel="pack_page", visit_referrer=None):
        from apps.pack import constants as C
        from apps.pack.models import PackVisit

        reg = make_registration(self.site)
        if member_sponsor is not None:
            reg.member.referred_by = member_sponsor
            reg.member.save(update_fields=["referred_by"])
        if sponsor_ref is not None:
            reg.pack_order.referred_by = sponsor_ref
            reg.pack_order.save(update_fields=["referred_by"])
        if visit:
            _n[0] += 1
            PackVisit.objects.create(site=self.site, visitor_ref=f"v{_n[0]:030d}", order=reg.pack_order, funnel=funnel, referrer=visit_referrer)
        if switch:
            reg.pack_order.add_event(C.EVENT_AFFILIATE_UPGRADED, actor_type="member")
        return reg

    def card(self, reg):
        return next(r for r in self.listed() if r["id"] == reg.member.public_id)

    def test_funnel_with_a_distributor_ref(self):
        ref = self.sponsor(username="Distro", name="Dis Tro")
        r = self.card(self.reg_with(visit=True, sponsor_ref=ref, visit_referrer=ref))
        self.assertEqual(r["source"], {"kind": "funnel_link", "label": "Funnel (link of Distro - Dis Tro), Membership Pack page", "funnel": "Membership Pack page"})
        self.assertEqual((r["sponsor_username"], r["sponsor_name"]), ("Distro", "Dis Tro"))

    def test_funnel_ref_from_the_visit_when_the_order_has_none(self):
        ref = self.sponsor(username="VisitRef", name="Vee Ref")
        r = self.card(self.reg_with(visit=True, visit_referrer=ref, funnel="upgrade_sale"))
        self.assertEqual(r["source"]["label"], "Funnel (link of VisitRef - Vee Ref), Upgrade Sale")
        self.assertEqual(r["sponsor_username"], "VisitRef")

    def test_funnel_store_link_has_no_distributor_even_if_the_member_has_a_sponsor(self):
        member_sponsor = self.sponsor(rank="diamond_ed", username="OtherDia", name="Other Dia")
        r = self.card(self.reg_with(visit=True, member_sponsor=member_sponsor))
        self.assertEqual((r["source"]["kind"], r["source"]["label"]), ("funnel_store", "Funnel (store link), Membership Pack page"))
        self.assertEqual((r["sponsor_username"], r["diamond_username"]), (None, None))

    def test_funnel_sponsor_wins_over_the_buyers_own_sponsor_and_drives_the_diamond(self):
        member_sponsor = self.sponsor(rank="diamond_ed", username="MemberDia", name="Member Dia")
        funnel_ref = self.sponsor(diamond="funneldia", username="FunnelDist", name="Funnel Dist")
        DistributorInvite.objects.create(site=self.site, username="FunnelDia", mobile="+639170007777", full_name="Funnel Dia")
        r = self.card(self.reg_with(visit=True, sponsor_ref=funnel_ref, member_sponsor=member_sponsor))
        self.assertEqual((r["sponsor_username"], r["diamond_username"], r["diamond_name"]), ("FunnelDist", "funneldia", "Funnel Dia"))

    def test_no_visit_keeps_the_buyers_sponsor_and_says_not_recorded(self):
        member_sponsor = self.sponsor(username="MemberSp", name="Member Sp")
        r = self.card(self.reg_with(member_sponsor=member_sponsor))
        self.assertEqual((r["source"]["kind"], r["source"]["label"]), ("not_recorded", "Source not recorded"))
        self.assertEqual(r["sponsor_username"], "MemberSp")

    def test_order_ref_without_a_visit_is_not_a_funnel(self):
        ref = self.sponsor(username="NoVisit")
        r = self.card(self.reg_with(sponsor_ref=ref))
        self.assertEqual(r["source"]["kind"], "not_recorded")

    def test_logged_in_member_only_where_an_upgrade_event_records_it(self):
        r = self.card(self.reg_with(switch=True))
        self.assertEqual((r["source"]["kind"], r["source"]["label"]), ("logged_in", "Logged-in member"))

    def test_email_is_the_buyers_while_the_row_is_worked_on_and_not_on_a_registered_row(self):
        reg = self.reg_with()
        self.assertEqual(self.card(reg)["buyer_email"], reg.member.email)
        self.assertEqual(self.card(reg)["name"], reg.member.full_name)
        reg.status = "registered"
        reg.save(update_fields=["status"])
        self.assertNotIn("buyer_email", next(r for r in self.listed("registered") if r["id"] == reg.member.public_id))

    def test_source_adds_no_queries_per_row(self):
        def count(n):
            for _ in range(n):
                ref = self.sponsor(username=f"s{_n[0]}y")
                self.reg_with(visit=True, sponsor_ref=ref, visit_referrer=ref, switch=True)
            with CaptureQueriesContext(connection) as ctx:
                self.listed()
            return len(ctx)
        base = count(1)
        self.assertLessEqual(count(4), base + 1)
