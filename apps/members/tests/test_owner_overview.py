"""Overview figures (ClickUp z8uq9muqqw): the service on fake data, and its two routes (the Command Center
POST /storefront/v1/member/owner/overview/ and the dash GET /v1/sites/{site_id}/overview/)."""
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import Client, override_settings

from apps.members import overview, sessions
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_orders import BASE, HOST, OwnerOrdersCase
from apps.members.tests.test_owner_routes import new_member
from apps.pack import constants as PC
from apps.pack.models import PackOrder, SanteRegistration
from apps.pack.tests.owner_base import make_order as pack_make
from apps.shop import constants as SC
from apps.shop.models import ShopOrder, ShopOrderLine
from apps.shop.tests.owner_base import make_order as shop_make
from apps.storefront.tests.base import SECRET

TZ = ZoneInfo("Asia/Manila")
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)  # a Wednesday; the week is Sun 13 to Sat 19 December

KEYS = {
    "verified_sales": {"amount", "change_pct"}, "orders_placed": {"month", "today"},
    "fulfillment_backlog": {"count"}, "member_earnings_owed": {"amount"},
    "needs_action": {"payments_to_review", "ready_to_fulfill", "withdrawals_to_pay", "member_registrations"},
    "monitoring": {"weekly", "week_total", "for_booking", "for_pickup", "shipping", "delivered"},
    "money_to_watch": {"payment_proofs", "cod_remittance", "pending_member_earnings"},
    "top_products": {"items"}, "traffic": None,
}


def at(y, m, d, h=12):
    return datetime(y, m, d, h, 0, tzinfo=TZ)


def pack(site, when, status=PC.VERIFIED, **kw):
    order, _ = pack_make(site, status=status, form=kw.pop("form", True), **kw)
    PackOrder.objects.filter(pk=order.pk).update(created_at=when)
    order.refresh_from_db()
    return order


def shop(site, when, status=SC.VERIFIED, total=10000, **kw):
    order, _ = shop_make(site, status=status, total=total, **kw)
    ShopOrder.objects.filter(pk=order.pk).update(created_at=when)
    order.refresh_from_db()
    return order


def line(order, product_id, name, qty, charged):
    n = order.lines.count() + 2
    ShopOrderLine.objects.create(
        order=order, position=n, product_id=product_id, code=product_id, name=name, revision=1,
        srp_centavos=charged, earnings_rate="0.3500", quantity=qty, line_srp_total_centavos=charged,
        line_earnings_centavos=0, line_members_total_centavos=charged, line_charged_centavos=charged)


class ServiceTests(OwnerOrdersCase):
    def kpis(self, site=None):
        return overview.overview_kpis(site or self.site, now=NOW)

    def test_shape_is_pinned_and_gaps_are_null(self):
        k = self.kpis()
        self.assertEqual(set(k), set(KEYS))
        for key, sub in KEYS.items():
            if sub is None:
                self.assertIsNone(k[key])
            else:
                self.assertEqual(set(k[key]), sub, key)
        self.assertIsNone(k["member_earnings_owed"]["amount"])
        self.assertIsNone(k["needs_action"]["withdrawals_to_pay"])
        self.assertIsNone(k["monitoring"]["for_pickup"])
        self.assertEqual(k["money_to_watch"]["cod_remittance"], {"orders": None, "amount": None})
        self.assertEqual(k["money_to_watch"]["pending_member_earnings"], {"amount": None})
        self.assertEqual(len(k["monitoring"]["weekly"]), 7)
        self.assertEqual(k["top_products"], {"items": []})
        self.assertEqual(k["verified_sales"], {"amount": 0, "change_pct": None})

    def test_payload_names_the_store_like_the_dash_list(self):
        p = overview.payload(self.site, now=NOW)
        self.assertEqual(set(p), {"store", "kpis"})
        self.assertEqual(p["store"], {"name": self.site.display_name})
        listed = self.get("/v1/sites/").json()
        rows = listed if isinstance(listed, list) else listed.get("sites", listed.get("items", []))
        self.assertIn(self.site.display_name, [r["display_name"] for r in rows])

    def test_sales_rounding_month_boundary_and_change(self):
        pack(self.site, at(2026, 12, 1, 0))                      # first instant of December Manila: 1,488.00
        pack(self.site, at(2026, 11, 30, 23))                    # November
        shop(self.site, at(2026, 12, 10), total=12050)           # 120.50
        shop(self.site, at(2026, 11, 20), total=100000)          # last month 1,000
        shop(self.site, at(2026, 12, 11), status=SC.PENDING_REVIEW, total=99900)  # not verified
        shop(self.site, at(2026, 12, 12), status=SC.CANCELLED, total=99900)       # cancelled
        sales = self.kpis()["verified_sales"]
        self.assertEqual(sales["amount"], 1609)  # 148800 + 12050 = 160850 centavos -> 1,608.50 -> half-up 1,609
        last = 148800 + 100000
        self.assertEqual(sales["change_pct"], round((160850 - last) * 100 / last, 1))

    def test_midnight_of_the_manila_month_uses_manila_time(self):
        pack(self.site, datetime(2026, 11, 30, 16, 30, tzinfo=ZoneInfo("UTC")))  # = Dec 1 00:30 Manila
        self.assertEqual(self.kpis()["orders_placed"]["month"], 1)

    def test_orders_placed_week_today_and_other_site_excluded(self):
        pack(self.site, at(2026, 12, 16), status=PC.REJECTED)    # counted as the Orders page does
        shop(self.site, at(2026, 12, 13, 0))                     # Sunday
        shop(self.site, at(2026, 12, 19, 23))                    # Saturday
        shop(self.site, at(2026, 12, 20, 1))                     # next Sunday: outside the week
        shop(self.site, at(2026, 12, 12, 23))                    # previous Saturday
        _, site2, *_ = self.other_site()
        shop(site2, at(2026, 12, 16))
        k = self.kpis()
        self.assertEqual(k["orders_placed"], {"month": 5, "today": 1})
        self.assertEqual(k["monitoring"]["weekly"], [1, 0, 0, 1, 0, 0, 1])
        self.assertEqual(k["monitoring"]["week_total"], 3)

    def test_unpaid_xendit_never_counts(self):
        o = pack(self.site, at(2026, 12, 16), status=PC.AWAITING_XENDIT)
        PackOrder.objects.filter(pk=o.pk).update(payment_method=PC.XENDIT, xendit_external_id="np-1-x")
        s = shop(self.site, at(2026, 12, 16), status=SC.AWAITING_XENDIT, method=SC.XENDIT)
        k = self.kpis()
        self.assertEqual(k["orders_placed"], {"month": 0, "today": 0})
        self.assertEqual(k["needs_action"]["payments_to_review"], 0)
        self.assertEqual(sum(k["monitoring"]["weekly"]), 0)
        # a PAID xendit order counts
        ShopOrder.objects.filter(pk=s.pk).update(payment_status=SC.VERIFIED)
        self.assertEqual(self.kpis()["orders_placed"]["month"], 1)

    def test_needs_action_backlog_monitoring_and_money_to_watch(self):
        pack(self.site, at(2026, 12, 14), status=PC.PENDING_REVIEW)            # 1,488.00 to review
        shop(self.site, at(2026, 12, 14), status=SC.PENDING_REVIEW, total=50025)
        pack(self.site, at(2026, 12, 14))                                       # verified, registered: ready to ship
        pack(self.site, at(2026, 12, 14), form=False)                           # verified, not registered: not ready
        shop(self.site, at(2026, 12, 14))                                       # verified, not shipped: backlog
        pack(self.site, at(2026, 12, 14), shipped=True)                         # shipping
        shop(self.site, at(2026, 12, 14), shipped=True)                         # shipping
        pack(self.site, at(2026, 11, 2), delivered=True)                        # delivered today (month of delivery)
        shop(self.site, at(2026, 12, 3), shipped=True, delivered=True)
        k = self.kpis_real_today()
        self.assertEqual(k["fulfillment_backlog"]["count"], 2)
        self.assertEqual(k["needs_action"]["ready_to_fulfill"], 2)
        self.assertEqual(k["monitoring"]["for_booking"], 2)
        self.assertEqual(k["needs_action"]["payments_to_review"], 2)
        self.assertEqual(k["money_to_watch"]["payment_proofs"], {"orders": 2, "amount": (148800 + 50025 + 50) // 100})
        self.assertEqual(k["monitoring"]["shipping"], 2)
        self.assertEqual(k["monitoring"]["delivered"], 2)

    def kpis_real_today(self):
        # delivered_on is set to the real today by the fixtures, so ask in the real month
        return overview.overview_kpis(self.site)

    def test_registrations_to_register(self):
        for status in ("ready_to_register", "in_registration", "registered", "awaiting_buyer_details"):
            o = pack(self.site, at(2026, 12, 16), form=False)
            SanteRegistration.objects.create(site=self.site, member=o.member, pack_order=o, status=status)
        self.assertEqual(self.kpis()["needs_action"]["member_registrations"], 2)

    def test_top_products_ordering_cap_and_verified_only(self):
        o = shop(self.site, at(2026, 12, 5))
        for i, (name, qty, charged) in enumerate([("Zed", 3, 3000), ("Alpha", 3, 3000), ("Big", 3, 9000),
                                                   ("Two", 2, 5000), ("One", 1, 1000), ("Six", 1, 900)]):
            line(o, f"p{i}", name, qty, charged)
        bad = shop(self.site, at(2026, 12, 5), status=SC.PENDING_REVIEW)
        line(bad, "pbad", "Unverified", 50, 1)
        old = shop(self.site, at(2026, 11, 5))
        line(old, "pold", "LastMonth", 50, 1)
        pack(self.site, at(2026, 12, 6)); pack(self.site, at(2026, 12, 7))      # 2 regular packages, 2,976.00
        items = self.kpis()["top_products"]["items"]
        self.assertEqual(len(items), 5)
        names = [i["name"] for i in items]
        # units desc, sales desc, name: Big(3,90) Alpha(3,30) Zed(3,30) then Santé pack(2, 2976) and Two(2,50)
        self.assertEqual(names[:3], ["Big", "Alpha", "Zed"])
        self.assertTrue(names[3].startswith("Santé Membership Package"))
        self.assertEqual(items[3], {"name": names[3], "units": 2, "sales": 2976})
        self.assertEqual(names[4], "Two")
        self.assertNotIn("Unverified", names)
        self.assertNotIn("LastMonth", names)


@override_settings(PACK_ENABLED=True, SHOP_ENABLED=True)
class RouteTests(OwnerOrdersCase):
    def overview_post(self, token=None, host=HOST, **extra):
        return self.o("overview/", token=token, host=host, **extra)

    def test_owner_gets_the_figures(self):
        pack(self.site, at(2026, 12, 16))
        r = self.overview_post()
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(set(body), {"store", "kpis"})
        self.assertEqual(body["store"], {"name": self.site.display_name})
        self.assertEqual(set(body["kpis"]), set(KEYS))
        self.assertEqual(r["Cache-Control"], "no-store")

    def test_non_owner_no_session_other_host_and_bad_body_are_404(self):
        self.assertEqual(self.overview_post(token=self.buyer_token).status_code, 404)
        self.assertEqual(self.overview_post(token="nope").status_code, 404)
        self.assertEqual(self.overview_post(token="").status_code, 404)
        site, order, sub, ben_token, _ = self.ben()
        self.assertEqual(self.overview_post(host="bens-store.negosyotest.com").status_code, 404)  # Ana's token on Ben's host
        self.assertEqual(self.overview_post(token=ben_token).status_code, 404)  # Ben's token on Ana's host
        self.assertEqual(self.overview_post(host="unknown.negosyotest.com").status_code, 404)

    def test_extra_fields_are_refused_after_the_gate(self):
        self.assertEqual(self.overview_post(surprise="x").status_code, 400)

    def test_switch_off_and_billing_only(self):
        with override_settings(PACK_ENABLED=False, SHOP_ENABLED=False):
            self.assertEqual(self.overview_post().status_code, 404)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            r = self.overview_post()
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "billing_only"))
            self.assertEqual(self.overview_post(token="nope").status_code, 404)  # the gate comes first

    def test_staff_is_denied_on_the_member_route(self):
        staff = get_user_model().objects.create_user(username="hq", password="x-long-test-passphrase", is_staff=True, is_superuser=True)
        client = Client()
        client.force_login(staff)
        for token in ("", "hq-token"):
            r = client.post(BASE + "overview/", {"host": HOST, "token": token}, content_type="application/json",
                            secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
            self.assertEqual(r.status_code, 404)

    # --- the dash route ---
    def test_dash_owner_200(self):
        r = self.dash_get("overview/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(set(r.json()), {"store", "kpis"})
        self.assertEqual(r.json()["store"]["name"], self.site.display_name)
        self.assertEqual(set(r.json()["kpis"]), set(KEYS))

    def test_dash_foreign_and_missing_site_404(self):
        ben, site, *_ = self.other_site()
        self.assertEqual(self.get(f"/v1/sites/{site.public_id}/overview/").status_code, 404)  # Ana asks for Ben's
        self.assertEqual(self.get(f"/v1/sites/{self.site_id}/overview/", client=ben).status_code, 404)  # Ben asks for Ana's
        self.assertEqual(self.get("/v1/sites/nosuch/overview/").status_code, 404)

    def test_dash_anonymous_refused(self):
        r = Client().get(f"/v1/sites/{self.site_id}/overview/", secure=True)
        self.assertIn(r.status_code, (401, 404))
        self.assertNotIn("kpis", r.content.decode())

    def test_dash_billing_only_403_and_switch_off(self):
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.sites.api.billing.position", return_value=position):
            r = self.dash_get("overview/")
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "billing_only"))
        with override_settings(PACK_ENABLED=False, SHOP_ENABLED=False):
            self.assertEqual(self.dash_get("overview/").status_code, 404)

    def test_dash_staff_denied(self):
        staff = get_user_model().objects.create_user(username="hq2", password="x-long-test-passphrase", is_staff=True, is_superuser=True)
        client = Client()
        client.force_login(staff)
        r = client.get(f"/v1/sites/{self.site_id}/overview/", secure=True)
        self.assertIn(r.status_code, (401, 404))
        self.assertNotIn("kpis", r.content.decode())
