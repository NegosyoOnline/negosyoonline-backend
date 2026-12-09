"""The Diamond and Sponsor from the buyer's own legacy subscriber row (ClickUp z8uq9mrbmj). FAKE data only."""
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.members.models import DistributorInvite, Member
from apps.pack.models import PackVisit
from apps.pack.tests.test_registered_notice import RegistrationBase, make_registration

_n = [0]
LEGACY = "Legacy subscriber list"
FALLBACK = "Store owner (no referral link)"


class LegacyRowTests(RegistrationBase):
    def owner(self):
        _n[0] += 1
        m = Member.objects.create(site=self.site, full_name="Owner Store", mobile=f"+6395600{_n[0]:05d}",
                                  email=f"o{_n[0]}@b.test", mobile_state="verified", email_state="verified")
        DistributorInvite.objects.create(site=self.site, username="OwnerDia", mobile=m.mobile, full_name="Owner Store",
                                         rank="diamond_ed", claimed_member=m)
        self.site.owner_member = m
        self.site.save(update_fields=["owner_member"])
        return m

    def reg(self, *, referred_by=None, visit_referrer=None, visit=False, site=None):
        reg = make_registration(site or self.site)
        if referred_by is not None:
            reg.member.referred_by = referred_by
            reg.member.save(update_fields=["referred_by"])
            reg.pack_order.referred_by = referred_by
            reg.pack_order.save(update_fields=["referred_by"])
        if visit:
            _n[0] += 1
            PackVisit.objects.create(site=self.site, visitor_ref=f"w{_n[0]:030d}", order=reg.pack_order,
                                     funnel="pack_page", referrer=visit_referrer)
        return reg

    def card(self, reg):
        return next(r for r in self.listed() if r["id"] == reg.member.public_id)

    def invite(self, username, mobile, **kw):
        return DistributorInvite.objects.create(site=self.site, username=username, mobile=mobile, **kw)

    def test_claimed_row_wins_over_the_store_owner(self):
        owner = self.owner()
        reg = self.reg(referred_by=owner)
        self.invite("OwnSp", "+639170001001", full_name="Own Sponsor")
        self.invite("OwnDia", "+639170001002", full_name="Own Diamond")
        self.invite("buyer1", reg.member.mobile, sponsor_username="OwnSp", diamond_username="OwnDia", claimed_member=reg.member)
        r = self.card(reg)
        self.assertEqual((r["sponsor_username"], r["sponsor_name"], r["diamond_username"], r["diamond_name"]),
                         ("OwnSp", "Own Sponsor", "OwnDia", "Own Diamond"))
        self.assertEqual((r["source"]["kind"], r["source"]["label"]), ("legacy_list", LEGACY))

    def test_unclaimed_row_matched_by_mobile(self):
        reg = self.reg()
        self.invite("buyer2", reg.member.mobile, sponsor_username="SpX", diamond_username="DiaX")
        r = self.card(reg)
        self.assertEqual((r["sponsor_username"], r["diamond_username"], r["source"]["label"]), ("SpX", "DiaX", LEGACY))

    def test_name_only_match_is_ignored(self):
        owner = self.owner()
        reg = self.reg(referred_by=owner)
        self.invite("sameName", "+639170002001", full_name=reg.member.full_name, sponsor_username="NopeSp", diamond_username="NopeDia")
        r = self.card(reg)
        self.assertNotEqual(r["diamond_username"], "NopeDia")
        self.assertEqual(r["source"]["label"], FALLBACK)

    def test_diamond_ed_row_with_blank_diamond_is_its_own_diamond(self):
        reg = self.reg()
        self.invite("SelfDia", reg.member.mobile, rank="diamond_ed", full_name="Self Dia", sponsor_username="")
        r = self.card(reg)
        self.assertEqual((r["diamond_username"], r["diamond_name"], r["sponsor_username"]), ("SelfDia", "Self Dia", None))

    def test_names_not_on_the_list_are_none(self):
        reg = self.reg()
        self.invite("buyer3", reg.member.mobile, sponsor_username="GhostSp", diamond_username="GhostDia")
        r = self.card(reg)
        self.assertEqual((r["sponsor_username"], r["sponsor_name"], r["diamond_username"], r["diamond_name"]),
                         ("GhostSp", None, "GhostDia", None))

    def test_affiliate_row_same_sponsor_and_diamond_username(self):
        owner = self.owner()
        reg = self.reg(referred_by=owner)
        self.invite("SAN000000001", "+639170003001", full_name="Test Diamond")
        self.invite("buyer4", reg.member.mobile, rank="affiliate", membership_type="affiliate",
                    sponsor_username="SAN000000001", diamond_username="SAN000000001")
        r = self.card(reg)
        self.assertEqual((r["sponsor_username"], r["sponsor_name"], r["diamond_username"], r["diamond_name"]),
                         ("SAN000000001", "Test Diamond", "SAN000000001", "Test Diamond"))
        self.assertNotEqual(r["diamond_username"], "OwnerDia")  # the Start registration partner URL is built from this
        self.assertEqual(r["source"]["label"], LEGACY)

    def test_store_owner_fallback_with_no_row(self):
        owner = self.owner()
        r = self.card(self.reg(referred_by=owner))
        self.assertEqual((r["source"]["kind"], r["source"]["label"]), ("store_owner", FALLBACK))
        self.assertEqual((r["diamond_username"], r["diamond_name"]), (None, None))
        self.assertEqual(r["sponsor_username"], "OwnerDia")

    def test_store_owner_fallback_on_a_funnel_visit_without_a_referrer(self):
        owner = self.owner()
        r = self.card(self.reg(referred_by=owner, visit=True))
        self.assertEqual(r["source"]["label"], FALLBACK)
        self.assertIsNone(r["diamond_username"])

    def test_genuine_owner_ref_link_is_unchanged(self):
        owner = self.owner()
        r = self.card(self.reg(referred_by=owner, visit=True, visit_referrer=owner))
        self.assertEqual(r["source"]["kind"], "funnel_link")
        self.assertEqual(r["diamond_username"], "OwnerDia")

    def test_funnel_with_another_sponsor_and_no_row_is_unchanged(self):
        self.owner()
        _n[0] += 1
        sp = Member.objects.create(site=self.site, full_name="Other Sp", mobile=f"+6395700{_n[0]:05d}", email=f"x{_n[0]}@b.test",
                                   mobile_state="verified", email_state="verified")
        self.invite("OtherSp", sp.mobile, rank="diamond_ed", claimed_member=sp, full_name="Other Sp")
        r = self.card(self.reg(referred_by=sp, visit=True, visit_referrer=sp))
        self.assertEqual((r["source"]["kind"], r["diamond_username"]), ("funnel_link", "OtherSp"))

    def test_another_sites_row_with_the_same_mobile_is_ignored(self):
        owner = self.owner()
        reg = self.reg(referred_by=owner)
        _, other, *_ = self.other_site()
        DistributorInvite.objects.create(site=other, username="elsewhere", mobile=reg.member.mobile,
                                         sponsor_username="ElseSp", diamond_username="ElseDia")
        r = self.card(reg)
        self.assertEqual(r["source"]["label"], FALLBACK)
        self.assertIsNone(r["diamond_username"])

    def test_list_query_count_stays_fixed(self):
        owner = self.owner()

        def count(n):
            for _ in range(n):
                reg = self.reg(referred_by=owner)
                self.invite(f"b{_n[0]}{reg.pk}", reg.member.mobile, sponsor_username="GhostSp", diamond_username="GhostDia")
                self.reg(referred_by=owner)
            with CaptureQueriesContext(connection) as ctx:
                self.listed()
            return len(ctx)
        base = count(1)
        self.assertLessEqual(count(4), base)
