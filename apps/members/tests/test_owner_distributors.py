"""The Subscriber's read-only distributors list: gates, counts, filter, search, paging, masking, isolation."""
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.operators.models import OperatorAuditEntry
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
                                    "diamond_username", "diamond_name"})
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
    """OWN-1b (z8uq9mn6nz): the Rank field on each row and PATCH .../distributors/{invite_id}/rank/."""

    def rank_url(self, invite, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/distributors/{invite.public_id}/rank/"

    def events(self):
        return OperatorAuditEntry.objects.filter(action="members_distributor_rank_changed").count()

    def test_list_carries_the_ladder_and_each_rank(self):
        DistributorInvite.objects.filter(pk=self.invite("anna").pk).update(rank="gold_ed")
        self.invite("ben")
        body = self.data()
        self.assertEqual([r["code"] for r in body["ranks"]], [
            "director", "senior_director", "executive_director", "gold_ed", "platinum_ed", "diamond_ed"])
        rows = {r["username"]: r for r in body["distributors"]}
        self.assertEqual((rows["anna"]["rank"], rows["anna"]["rank_label"]), ("gold_ed", "Gold ED"))
        self.assertEqual((rows["ben"]["rank"], rows["ben"]["rank_label"]), (None, None))

    def test_claimed_row_reads_rank_from_the_invite(self):
        inv = self.invite("claimed", claimed=True)
        DistributorInvite.objects.filter(pk=inv.pk).update(rank="diamond_ed")
        self.assertEqual(self.data()["distributors"][0]["rank"], "diamond_ed")

    def test_set_returns_the_updated_row_and_audits_once(self):
        inv = self.invite("anna", name="Anna")
        response = self.patch(self.rank_url(inv), {"rank": "platinum_ed"})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()
        self.assertEqual((row["invite_id"], row["rank"], row["rank_label"]), (inv.public_id, "platinum_ed", "Platinum ED"))
        self.assertEqual(row["username"], "anna")
        inv.refresh_from_db()
        self.assertEqual(inv.rank, "platinum_ed")
        self.assertEqual(self.events(), 1)
        self.assertEqual(self.data()["distributors"][0]["rank"], "platinum_ed")

    def test_same_rank_again_writes_no_event(self):
        inv = self.invite("anna")
        self.patch(self.rank_url(inv), {"rank": "director"})
        self.assertEqual(self.patch(self.rank_url(inv), {"rank": "director"}).status_code, 200)
        self.assertEqual(self.events(), 1)

    def test_clear_to_null(self):
        inv = self.invite("anna")
        self.patch(self.rank_url(inv), {"rank": "director"})
        response = self.patch(self.rank_url(inv), {"rank": None})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["rank"], response.json()["rank_label"]), (None, None))
        inv.refresh_from_db()
        self.assertIsNone(inv.rank)
        self.assertEqual(self.events(), 2)

    def test_bad_code_is_400_and_changes_nothing(self):
        inv = self.invite("anna")
        body = self.error(self.patch(self.rank_url(inv), {"rank": "king"}), 400, "invalid_request")
        self.assertIn("rank", body["fields"])
        inv.refresh_from_db()
        self.assertIsNone(inv.rank)
        self.assertEqual(self.events(), 0)

    def test_another_sites_invite_and_an_unknown_id_are_404(self):
        theirs = self.invite("theirs", site=self.ben_site)
        self.error(self.patch(self.rank_url(theirs), {"rank": "director"}), 404, "not_found")
        gone = DistributorInvite(public_id="dsi_00000000000000000000")
        self.error(self.patch(self.rank_url(gone), {"rank": "director"}), 404, "not_found")
        theirs.refresh_from_db()
        self.assertIsNone(theirs.rank)
        self.assertEqual(self.events(), 0)

    def test_non_owner_is_refused(self):
        inv = self.invite("anna")
        self.client.cookies.clear()
        self.assertEqual(self.patch(self.rank_url(inv), {"rank": "director"}).status_code, 401)
        self.error(self.patch(self.rank_url(inv), {"rank": "director"}, client=self.ben), 404, "not_found")
        self.error(self.patch(self.rank_url(inv, self.ben_site_id), {"rank": "director"}, client=self.ben), 404, "not_found")
        inv.refresh_from_db()
        self.assertIsNone(inv.rank)

    def test_switch_off_is_404(self):
        inv = self.invite("anna")
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.patch(self.rank_url(inv), {"rank": "director"}), 404, "not_found")
