"""S5 (ClickUp z8uq9mpu7g): the store owner's Prospect List routes of the Santé Dashboard,
/storefront/v1/member/owner/pack/journey/... They must give the dash's answers (apps/pack/api_journey.py),
behind the S0 owner gate, the dash switch and the Billing-only rule."""
from unittest import mock

from django.test import override_settings

from apps.members import retention as member_retention, sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import BASE, BEN_HOST, HOST, OwnerOrdersCase
from apps.members.tests.test_owner_link import link
from apps.pack import constants as PC
from apps.pack.tests.owner_base import make_order as pack_order

def same(body):
    """The journey stamps `generated_at` and `since` (relative to now) on every call; the rest must match."""
    return {k: v for k, v in body.items() if k not in ("generated_at", "since")}


ROUTES = [("pack/journey/", {}), ("pack/journey/prospects/", {})]


class OwnerProspectsCase(OwnerOrdersCase):
    def dash_prospects(self, query=""):
        return self.dash_get("pack/journey/prospects/" + query)


class GateTests(OwnerProspectsCase):
    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        ben_site, *_ = self.ben()
        ben_member = Member.objects.get(site=ben_site, full_name="Ben Owner")
        ben_token = sessions.create_session(ben_site, ben_member)[1]
        cases = {
            "signed out": {"token": ""}, "garbage token": {"token": "nope"},
            "non-owner member": {"token": self.buyer_token}, "another site's owner": {"token": ben_token},
            "unknown host": {"host": "nowhere.negosyotest.com"},
        }
        for label, kwargs in cases.items():
            for tail, fields in ROUTES:
                with self.subTest(case=label, route=tail):
                    r = self.o(tail, **kwargs, **fields)
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
                    self.assertEqual(r["Cache-Control"], "no-store")
        link(self.site, None)
        for tail, fields in ROUTES:
            self.assertEqual(self.o(tail, **fields).status_code, 404)
        link(self.site, self.owner)
        member_retention.blank_members([self.site], only_member=self.owner, ignore_switch=True)
        for tail, fields in ROUTES:
            self.assertEqual(self.o(tail, **fields).status_code, 404)

    def test_the_server_credential_is_required_and_unknown_keys_are_400(self):
        r = self.client.post(BASE + "pack/journey/", {"host": HOST, "token": self.token},
                             content_type="application/json", secure=True)
        self.assertEqual(r.status_code, 401)
        for tail, fields in ROUTES:
            r = self.o(tail, surprise="x", **fields)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "invalid_request"))

    def test_switch_off_is_404_and_billing_only_403_after_the_gate(self):
        with override_settings(PACK_ENABLED=False):
            for tail, fields in ROUTES:
                self.assertEqual(self.o(tail, **fields).status_code, 404)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            for tail, fields in ROUTES:
                r = self.o(tail, **fields)
                self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "billing_only"))
                self.assertEqual(self.o(tail, token="nope", **fields).status_code, 404)  # the gate comes first


class ParityTests(OwnerProspectsCase):
    def seed(self):
        order, _ = pack_order(self.site)
        pack_order(self.site, status=PC.VERIFIED)
        return order

    def test_journey_is_the_dash_answer_for_every_period(self):
        self.seed()
        for period in ("7d", "30d", "all"):
            with self.subTest(period=period):
                mine = self.o("pack/journey/", period=period)
                self.assertEqual((mine.status_code, same(mine.json())), (200, same(self.dash_get(f"pack/journey/?period={period}").json())))
                self.assertEqual(mine["Cache-Control"], "no-store")
        self.assertEqual(same(self.o("pack/journey/").json()), same(self.dash_get("pack/journey/").json()))  # default 30d
        bad = self.o("pack/journey/", period="year")
        self.assertEqual((bad.status_code, bad.json()["error"]["code"]), (422, "invalid_period"))
        self.assertEqual(self.dash_get("pack/journey/?period=year").status_code, 422)

    def test_prospect_list_is_the_dash_answer_with_full_contacts(self):
        order = self.seed()
        queries = [("", {}), ("?stage=purchased", {"stage": "purchased"}), ("?stage=checked_out", {"stage": "checked_out"}),
                   (f"?q={order.order_number}", {"q": order.order_number}), ("?page=1", {"page": 1}), ("?page=2", {"page": "2"}),
                   ("?q=zzzz-none", {"q": "zzzz-none"})]
        for query, fields in queries:
            with self.subTest(query=query):
                mine = self.o("pack/journey/prospects/", **fields)
                theirs = self.dash_prospects(query)
                self.assertEqual((mine.status_code, mine.json()), (theirs.status_code, theirs.json()))
                self.assertEqual(mine["Cache-Control"], "no-store")
        rows = self.o("pack/journey/prospects/").json()["results"]
        self.assertTrue(rows)
        self.assertTrue(any(r.get("mobile") or r.get("email") for r in rows))  # D2: full contacts
        self.assertEqual(self.o("pack/journey/prospects/", q="x" * 500).json(), self.dash_prospects("?q=" + "x" * 500).json())

    def test_funnel_is_the_dash_answer_and_default_is_unchanged(self):
        from apps.pack.models import PackOrder  # noqa: PLC0415
        self.seed()
        sale_order, _ = pack_order(self.site)
        PackOrder.objects.filter(pk=sale_order.pk).update(package=PC.SALE_A, price_centavos=PC.price_of(PC.SALE_A))
        base = self.o("pack/journey/prospects/").json()
        self.assertEqual(self.o("pack/journey/prospects/", funnel="").json(), base)
        self.assertEqual(base, self.dash_prospects().json())
        for funnel in ("pack_page", "upgrade_sale"):
            with self.subTest(funnel=funnel):
                mine = self.o("pack/journey/prospects/", funnel=funnel)
                theirs = self.dash_prospects(f"?funnel={funnel}")
                self.assertEqual((mine.status_code, mine.json()), (theirs.status_code, theirs.json()))
                self.assertEqual(mine["Cache-Control"], "no-store")
                self.assertEqual(mine.json()["total"], mine.json()["stage_counts"]["all"])
        sale = self.o("pack/journey/prospects/", funnel="upgrade_sale").json()
        page = self.o("pack/journey/prospects/", funnel="pack_page").json()
        self.assertEqual(sale["total"] + page["total"], base["total"])
        self.assertEqual((sale["total"], page["total"]), (1, 2))
        self.assertTrue(all(r["source"] == "upgrade_sale" for r in sale["results"]))
        self.assertTrue(all(r["source"] != "upgrade_sale" for r in page["results"]))
        both = self.o("pack/journey/prospects/", funnel="pack_page", stage="purchased", q="", page=1).json()
        self.assertEqual(both["stage_counts"], page["stage_counts"])

    def test_bad_funnel_is_the_dash_422(self):
        r = self.o("pack/journey/prospects/", funnel="nope")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_funnel"))
        self.assertEqual(self.dash_prospects("?funnel=nope").status_code, 422)

    def test_bad_stage_and_page_are_the_dash_422s(self):
        cases = [({"stage": "nope"}, "invalid_stage"), ({"page": "0"}, "invalid_page"), ({"page": "abc"}, "invalid_page"),
                 ({"page": -1}, "invalid_page")]
        for fields, code in cases:
            with self.subTest(fields=fields):
                r = self.o("pack/journey/prospects/", **fields)
                self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, code))
        self.assertEqual(self.dash_prospects("?stage=nope").status_code, 422)
        self.assertEqual(self.dash_prospects("?page=0").status_code, 422)

    def test_the_owner_call_writes_nothing(self):
        from apps.pack.models import PackOrder, PackOrderEvent  # noqa: PLC0415
        self.seed()
        before = (PackOrder.objects.count(), PackOrderEvent.objects.count())
        for tail, fields in ROUTES:
            self.o(tail, **fields)
        self.assertEqual((PackOrder.objects.count(), PackOrderEvent.objects.count()), before)

    def test_two_sites_never_see_each_other(self):
        mine = self.seed()
        ben_site, ben_order, _sub, ben_token, _shop = self.ben()
        ids = [r["order_number"] for r in self.o("pack/journey/prospects/").json()["results"] if r.get("order_number")]
        self.assertIn(mine.order_number, ids)
        self.assertNotIn(ben_order.order_number, ids)
        theirs = self.o("pack/journey/prospects/", host=BEN_HOST, token=ben_token).json()["results"]
        self.assertEqual([r["order_number"] for r in theirs if r.get("order_number")], [ben_order.order_number])
