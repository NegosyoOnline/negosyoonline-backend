"""The Subscriber's member recovery routes: the gates, search, the check, the save, the limits."""
from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from apps.members import holds, recovery, sessions
from apps.members.models import Member, MemberContactAudit, MemberRecoveryCheck, MemberSecurityHold
from apps.pack import recovery_item
from apps.pack.tests.owner_base import make_order
from apps.sites.models import Site
from apps.sites.tests.api_base import SitesApiTestCase
from apps.payments.tests.base import use_local_private_store

GOOD = {"full_name": "matched", "delivery_address": "matched"}
BAD = {"full_name": "not_matched", "delivery_address": "matched"}
ADDRESS = {"line": "12 Rizal St", "barangay": "San Roque", "city": "Quezon City", "province": "Metro Manila"}
_n = [0]


def new_member(site, name="Maria Santos", **fields):
    _n[0] += 1
    values = {"mobile": f"+6391700{_n[0]:05d}", "email": f"maria{_n[0]}@buyer.test", "mobile_state": "verified",
              "email_state": "verified", "delivery_address": ADDRESS}
    values.update(fields)
    return Member.objects.create(site=site, full_name=name, **values)


@override_settings(MEMBERS_ENABLED=True, PACK_ENABLED=True, PAYMENT_METHODS_ENABLED=True, SMS_GATEWAY_ENABLED=False)
class OwnerRoutesCase(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        use_local_private_store(self)
        recovery_item.register()
        self.addCleanup(recovery._extra_items.clear)
        self.addCleanup(recovery._references.clear)
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        self.member = new_member(self.site)
        mail.outbox.clear()

    def url(self, tail="", site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/{tail}"

    def rec(self, member=None, tail="", site_id=None):
        return self.url(f"{(member or self.member).public_id}/recovery/{tail}", site_id)

    def check(self, member=None, answers=GOOD):
        return self.send("post", self.rec(member, "check/"), {"answers": answers})

    def passed(self, member=None, answers=GOOD):
        response = self.check(member, answers)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["check_id"]


class GateTests(OwnerRoutesCase):
    @override_settings(MEMBERS_ENABLED=False)
    def test_every_route_is_404_while_the_switch_is_off(self):
        self.error(self.get(self.url("?q=ma")), 404, "not_found")

    def test_signed_out_is_401(self):
        self.client.cookies.clear()
        self.assertEqual(self.get(self.url("?q=ma")).status_code, 401)

    def test_another_accounts_site_is_404(self):
        ben = self.other_client()
        self.error(self.get(self.url("?q=ma"), client=ben), 404, "not_found")

    def test_another_sites_member_is_404_before_anything_is_read(self):
        ben = self.other_client()
        theirs = Site.objects.get(public_id=self.create_site(client=ben, subdomain="bens-store")["id"])
        stranger = new_member(theirs, name="Ben Buyer")
        self.error(self.send("post", self.url(f"{stranger.public_id}/username/"), {"username": "zed"}),
                   404, "not_found")

    def test_answers_are_never_cached(self):
        self.assertEqual(self.get(self.url("?q=ma"))["Cache-Control"], "no-store")


class SearchTests(OwnerRoutesCase):
    def test_by_name_mobile_and_email_with_masked_contacts_only(self):
        for q in ("santos", self.member.mobile.replace("+63", "0"), self.member.email.upper()):
            with self.subTest(q=q):
                body = self.get(self.url(f"?q={q.replace('+', '%2B')}")).json()
                self.assertEqual([m["id"] for m in body["members"]], [self.member.public_id])
        text = self.get(self.url("?q=santos")).content.decode()
        self.assertNotIn(self.member.email, text)
        self.assertNotIn(self.member.mobile, text)

    def test_a_full_name_matches_in_any_order_partial_words_and_case(self):
        kit = new_member(self.site, name="Kit1 Affiliate")
        new_member(self.site, name="Kit0 Affiliate")
        for q in ("Kit1 Affiliate", "Affiliate Kit1", "kit1 AFFILIATE", "affil kit1", "  Kit1   Affiliate "):
            with self.subTest(q=q):
                body = self.get(self.url("?q=" + q.replace(" ", "%20"))).json()
                self.assertEqual([m["id"] for m in body["members"]], [kit.public_id])
        self.assertEqual(len(self.get(self.url("?q=kit")).json()["members"]), 2)  # one word is unchanged
        self.assertEqual(len(self.get(self.url("?q=Affiliate")).json()["members"]), 2)
        self.assertEqual(self.get(self.url("?q=Kit1%20Santos")).json(), {"members": []})  # every word must match
        digits = self.member.mobile.replace("+63", "0")  # the mobile still matches exactly
        self.assertEqual([m["id"] for m in self.get(self.url("?q=" + digits)).json()["members"]],
                         [self.member.public_id])

    def test_whole_name_words_win_over_partial_matches(self):
        kits = {n: new_member(self.site, name=f"{n} Affiliate") for n in ("Kit1", "Kit10", "Kit100", "Kit1000")}

        def found(q):
            return {m["id"] for m in self.get(self.url("?q=" + q.replace(" ", "%20"))).json()["members"]}

        for q in ("kit1 affiliate", "affiliate kit1", "KIT1 Affiliate", "kit1"):
            with self.subTest(q=q):
                self.assertEqual(found(q), {kits["Kit1"].public_id})
        everyone = {m.public_id for m in kits.values()}
        self.assertEqual(found("kit"), everyone)
        self.assertEqual(found("kit1 aff"), everyone)  # no whole-word match: partial fallback
        self.assertEqual(found("kit1."), set())

    def test_one_character_finds_nothing_and_another_sites_members_never_appear(self):
        self.assertEqual(self.get(self.url("?q=s")).json(), {"members": []})
        ben = self.other_client()
        theirs = Site.objects.get(public_id=self.create_site(client=ben, subdomain="bens-store")["id"])
        new_member(theirs, name="Zed Santos")
        self.assertEqual(len(self.get(self.url("?q=santos")).json()["members"]), 1)

    def test_capped_at_20_rows(self):
        for _ in range(25):
            new_member(self.site, name="Santos Extra")
        self.assertEqual(len(self.get(self.url("?q=santos")).json()["members"]), 20)

    def test_the_search_limit_answers_429(self):
        with override_settings():
            from apps.members import api_owner
            old = api_owner.SEARCH_LIMIT
            api_owner.SEARCH_LIMIT = ("members-search-acct", 2, 600)
            self.addCleanup(setattr, api_owner, "SEARCH_LIMIT", old)
            self.get(self.url("?q=ma")), self.get(self.url("?q=ma"))
            self.error(self.get(self.url("?q=ma")), 429, "rate_limited")
