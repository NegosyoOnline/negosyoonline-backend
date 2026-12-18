"""The Subscriber's read-only distributors list: gates, counts, filter, search, paging, masking, isolation."""
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.members.models import DistributorInvite, Member
from apps.sites.models import Site
from apps.sites.tests.api_base import SitesApiTestCase


@override_settings(MEMBERS_ENABLED=True)
class DistributorListCase(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        self.ben = self.other_client()
        self.ben_site_id = self.create_site(client=self.ben, subdomain="bens-store", display_name="Ben's")["id"]
        self.ben_site = Site.objects.get(public_id=self.ben_site_id)
        self.n = 0
        legacy = override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=self.site_id)  # the one store the tab is for
        legacy.enable()
        self.addCleanup(legacy.disable)

    def url(self, qs="", site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/distributors/{qs}"

    def invite(self, username, name="", site=None, claimed=False):
        self.n += 1
        mobile = f"+63917{self.n:07d}"
        member = None
        if claimed:
            member = Member.objects.create(site=site or self.site, full_name=name or "Claimed", mobile=mobile,
                                           email=f"c{self.n}@x.test", membership_type="distributor")
        return DistributorInvite.objects.create(
            site=site or self.site, username=username, mobile=mobile, full_name=name,
            claimed_at=timezone.now() if claimed else None, claimed_member=member)

    def data(self, qs="", **kw):
        response = self.get(self.url(qs), **kw)
        self.assertEqual(response.status_code, 200)
        return response.json()


class GateTests(DistributorListCase):
    def test_signed_out_is_401(self):
        self.client.cookies.clear()
        self.assertEqual(self.get(self.url()).status_code, 401)

    def test_another_sites_owner_gets_404(self):
        self.invite("anna")
        self.error(self.get(self.url(), client=self.ben), 404, "not_found")
        self.error(self.get(self.url(site_id=self.ben_site_id)), 404, "not_found")

    def test_switch_off_is_404(self):
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.get(self.url()), 404, "not_found")

    def test_non_sante_site_is_404(self):
        Site.objects.filter(pk=self.site.pk).update(template="other")
        self.error(self.get(self.url()), 404, "not_found")

    def test_not_cached(self):
        self.assertEqual(self.get(self.url())["Cache-Control"], "no-store")

    def test_read_only(self):
        self.assertEqual(self.send("put", self.url(), {}).status_code, 405)


class ListTests(DistributorListCase):
    def test_empty(self):
        body = self.data()
        self.assertEqual(body["counts"], {"invited": 0, "claimed": 0, "unclaimed": 0})
        self.assertEqual(body["distributors"], [])
        self.assertFalse(body["has_more"])

    def test_counts_cover_the_whole_site_whatever_the_filter(self):
        self.invite("a1", claimed=True)
        self.invite("a2")
        self.invite("a3")
        self.invite("other", site=self.ben_site)
        for qs in ("", "?state=claimed", "?state=unclaimed&q=a2"):
            self.assertEqual(self.data(qs)["counts"], {"invited": 3, "claimed": 1, "unclaimed": 2})

    def test_state_filter(self):
        self.invite("done", claimed=True)
        self.invite("todo")
        self.assertEqual([r["username"] for r in self.data("?state=claimed")["distributors"]], ["done"])
        self.assertEqual([r["username"] for r in self.data("?state=unclaimed")["distributors"]], ["todo"])
        self.assertEqual(len(self.data("?state=all")["distributors"]), 2)
        self.assertEqual(len(self.data("?state=bogus")["distributors"]), 2)

    def test_row_shape_and_masking(self):
        inv = self.invite("maria", name="Maria Santos", claimed=True)
        row = self.data()["distributors"][0]
        self.assertEqual(set(row), {"invite_id", "username", "name", "mobile_masked", "membership_type", "claimed_at",
                                    "member_id", "rank", "rank_label", "sponsor_username", "sponsor_name",
                                    "diamond_username", "diamond_name", "referral_username", "already_member", "person_id", "is_inactive", "can_deactivate", "email", "contact_pending", "hold_until"})
        self.assertEqual(row["invite_id"], inv.public_id)
        self.assertEqual((row["rank"], row["rank_label"]), (None, None))
        self.assertEqual(row["mobile_masked"], "+63917***" + inv.mobile[-4:])
        self.assertNotIn(inv.mobile, str(self.data()))
        self.assertEqual(row["member_id"], inv.claimed_member.public_id)
        self.assertIsNotNone(row["claimed_at"])
        self.invite("pending")
        todo = next(r for r in self.data()["distributors"] if r["username"] == "pending")
        self.assertIsNone(todo["claimed_at"])
        self.assertIsNone(todo["member_id"])

    def test_membership_type_label(self):
        self.invite("claimeddist", claimed=True)
        plain = self.invite("claimedplain", claimed=True)
        Member.objects.filter(pk=plain.claimed_member_id).update(membership_type="member")
        self.invite("waiting")
        types = {r["username"]: r["membership_type"] for r in self.data()["distributors"]}
        self.assertEqual(types, {"claimeddist": "distributor", "claimedplain": "member", "waiting": "distributor"})

    def test_search_username_or_name_case_insensitive(self):
        self.invite("Zed99", name="Juan Dela Cruz")
        self.invite("pedro1", name="Pedro Reyes")
        self.assertEqual([r["username"] for r in self.data("?q=zed")["distributors"]], ["Zed99"])
        self.assertEqual([r["username"] for r in self.data("?q=DELA")["distributors"]], ["Zed99"])
        self.assertEqual(self.data("?q=nobody")["distributors"], [])

    def test_search_never_matches_another_site(self):
        self.invite("shared", site=self.ben_site)
        self.assertEqual(self.data("?q=shared")["distributors"], [])

    def test_mobile_search_every_input_form_finds_the_row(self):  # LEGACY-LIST-MOBILE-SEARCH
        DistributorInvite.objects.create(site=self.site, username="anna", mobile="+639531030043", full_name="Anna")
        DistributorInvite.objects.create(site=self.site, username="other", mobile="+639531030044", full_name="Other")
        for q in ("09531030043", "639531030043", "%2B639531030043", "0953%201030043", "0953-103-0043", "9531030043"):
            self.assertEqual([r["username"] for r in self.data(f"?q={q}")["distributors"]], ["anna"], q)
        for q in ("0953103", "953103", "09531030099", "+1"):
            self.assertEqual(self.data(f"?q={q}")["distributors"], [], q)

    def test_mobile_search_finds_a_claimed_invite_by_the_members_mobile(self):
        invite = self.invite("claimed1", claimed=True)
        invite.claimed_member.mobile = "+639531030043"
        invite.claimed_member.save(update_fields=["mobile"])
        self.assertEqual([r["username"] for r in self.data("?q=09531030043")["distributors"]], ["claimed1"])
        self.assertEqual([r["username"] for r in self.data("?q=09531030043&state=claimed")["distributors"]], ["claimed1"])
        self.assertEqual(self.data("?q=09531030043&state=unclaimed")["distributors"], [])

    def test_mobile_search_respects_the_state_filter(self):
        DistributorInvite.objects.create(site=self.site, username="waiting", mobile="+639531030043")
        self.assertEqual(len(self.data("?q=09531030043&state=unclaimed")["distributors"]), 1)
        self.assertEqual(self.data("?q=09531030043&state=claimed")["distributors"], [])

    def test_mobile_search_never_matches_another_site(self):
        DistributorInvite.objects.create(site=self.ben_site, username="bens", mobile="+639531030043")
        self.assertEqual(self.data("?q=09531030043")["distributors"], [])

    def test_a_username_that_looks_like_a_mobile_still_matches_and_non_mobiles_are_unchanged(self):
        self.invite("09531030043")
        self.invite("zed99", name="Juan")
        self.assertEqual([r["username"] for r in self.data("?q=09531030043")["distributors"]], ["09531030043"])
        self.assertEqual([r["username"] for r in self.data("?q=juan")["distributors"]], ["zed99"])

    def test_username_order_and_paging(self):
        for i in range(25):
            self.invite(f"user{i:02d}")
        first = self.data()
        self.assertEqual(len(first["distributors"]), 20)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["distributors"][0]["username"], "user00")
        second = self.data("?page=2")
        self.assertEqual([r["username"] for r in second["distributors"]], [f"user{i:02d}" for i in range(20, 25)])
        self.assertFalse(second["has_more"])
        self.assertEqual(second["page"], 2)
        self.assertEqual(self.data("?page=0")["page"], 1)


class RankTests(DistributorListCase):
    """The Rank field on each row: the imported starting rank, read-only here (it is changed on the contact; the PATCH route is gone)."""

    def test_list_carries_the_ladder_and_each_rank(self):
        DistributorInvite.objects.filter(pk=self.invite("anna").pk).update(rank="gold_ed")
        self.invite("ben")
        body = self.data()
        self.assertEqual([r["code"] for r in body["ranks"]], [
            "director", "senior_director", "executive_director", "gold_ed", "platinum_ed", "diamond_ed", "affiliate"])
        self.assertEqual(body["ranks"][-1], {"code": "affiliate", "label": "Affiliate"})
        rows = {r["username"]: r for r in body["distributors"]}
        self.assertEqual((rows["anna"]["rank"], rows["anna"]["rank_label"]), ("gold_ed", "Gold ED"))
        self.assertEqual((rows["ben"]["rank"], rows["ben"]["rank_label"]), (None, None))

    def test_claimed_row_reads_rank_from_the_invite(self):
        inv = self.invite("claimed", claimed=True)
        DistributorInvite.objects.filter(pk=inv.pk).update(rank="diamond_ed")
        self.assertEqual(self.data()["distributors"][0]["rank"], "diamond_ed")

    def test_the_rank_route_is_gone(self):
        inv = self.invite("anna")
        response = self.patch(f"/v1/sites/{self.site_id}/members/distributors/{inv.public_id}/rank/", {"rank": "director"})
        self.assertIn(response.status_code, (404, 405))
        inv.refresh_from_db()
        self.assertIsNone(inv.rank)
