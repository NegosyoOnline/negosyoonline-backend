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
        r = Client().get(self.url("?filter=all"))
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
