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
from apps.pack.models import PackOrder, PackVisit, SanteRegistration
from apps.pack.tests.owner_base import make_order as pack_make
from apps.shop import constants as SC
from apps.shop.models import ShopOrder, ShopOrderLine
from apps.shop.tests.owner_base import make_order as shop_make
from apps.storefront.tests.base import SECRET

TZ = ZoneInfo("Asia/Manila")
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)  # a Wednesday; the week is Sun 13 to Sat 19 December

KEYS = {
    "gross_sales": {"amount", "change_pct"}, "new_members": {"count"}, "total_orders": {"count"},
    "sns_last_month": {"month", "month_label", "count", "uploaded_at"},
    "needs_action": {"payments_to_review", "member_registrations", "ready_to_book", "unread_messages"},
    "pipeline": {"awaiting_approval", "for_booking", "shipping", "delivered_month", "rejected_rts_month",
                 "month_label", "return_rate_pct"},
    "daily_sales": {"days", "start", "total"}, "top_products": {"items"}, "funnels": None,
}
REMOVED = ("verified_sales", "orders_placed", "fulfillment_backlog", "member_earnings_owed", "monitoring",
           "money_to_watch", "traffic")


def visit(site, when, ref, funnel=PC.FUNNEL_PAGE, checkout=False, order=None):
    return PackVisit.objects.create(
        site=site, visitor_ref=ref, landed_at=when, funnel=funnel, order=order,
        checkout_started_at=when if checkout else None)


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

    def test_shape_is_pinned_and_empty_store_is_zeroes(self):
        k = self.kpis()
        self.assertEqual(set(k), set(KEYS))
        for key, sub in KEYS.items():
            if sub is not None:
                self.assertEqual(set(k[key]), sub, key)
        for gone in REMOVED:
            self.assertNotIn(gone, k)
        self.assertEqual(k["gross_sales"], {"amount": 0, "change_pct": None})
        self.assertEqual(k["new_members"], {"count": 0})
        self.assertEqual(k["total_orders"], {"count": 0})
        self.assertEqual(k["sns_last_month"], {"month": "2026-11", "month_label": "November 2026",
                                               "count": None, "uploaded_at": None})
        self.assertEqual(k["needs_action"], {"payments_to_review": 0, "member_registrations": 0,
                                             "ready_to_book": 0, "unread_messages": 0})
        self.assertEqual(k["pipeline"], {"awaiting_approval": 0, "for_booking": 0, "shipping": 0,
                                         "delivered_month": 0, "rejected_rts_month": 0,
                                         "month_label": "December", "return_rate_pct": None})
        self.assertEqual(k["top_products"], {"items": []})
        self.assertEqual([f["key"] for f in k["funnels"]], ["pack_page"])
        self.assertEqual(k["funnels"][0], {"key": "pack_page", "name": "Preferred Pack", "landing": 0,
                                           "checkout": 0, "purchased": 0, "landing_to_purchased_pct": None,
                                           "checkout_to_purchased_pct": None})

    def test_sns_month_wraps_the_year(self):
        k = overview.overview_kpis(self.site, now=at(2027, 1, 5))
        self.assertEqual((k["sns_last_month"]["month"], k["sns_last_month"]["month_label"]),
                         ("2026-12", "December 2026"))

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
        sales = self.kpis()["gross_sales"]
        self.assertEqual(sales["amount"], 1609)  # 148800 + 12050 = 160850 centavos -> 1,608.50 -> half-up 1,609
        last = 148800 + 100000
        self.assertEqual(sales["change_pct"], round((160850 - last) * 100 / last, 1))

    def test_midnight_of_the_manila_month_uses_manila_time(self):
        pack(self.site, datetime(2026, 11, 30, 16, 30, tzinfo=ZoneInfo("UTC")))  # = Dec 1 00:30 Manila
        self.assertEqual(self.kpis()["total_orders"]["count"], 1)
        pack(self.site, datetime(2026, 12, 31, 16, 30, tzinfo=ZoneInfo("UTC")))  # = Jan 1 00:30 Manila: next month
        self.assertEqual(self.kpis()["total_orders"]["count"], 1)

    def test_total_orders_new_members_and_other_site_excluded(self):
        pack(self.site, at(2026, 12, 16), status=PC.REJECTED)    # placed, but not a new member
        pack(self.site, at(2026, 12, 2))                         # verified: a new member
        pack(self.site, at(2026, 11, 30, 23))                    # last month
        shop(self.site, at(2026, 12, 13, 0))
        shop(self.site, at(2026, 12, 12, 23))
        shop(self.site, at(2027, 1, 1, 0))                       # next month
        _, site2, *_ = self.other_site()
        shop(site2, at(2026, 12, 16))
        pack(site2, at(2026, 12, 16))
        k = self.kpis()
        self.assertEqual(k["total_orders"], {"count": 4})
        self.assertEqual(k["new_members"], {"count": 1})

    def test_daily_sales_thirty_days_including_today_and_zero_days(self):
        pack(self.site, at(2026, 12, 16, 9))                     # today, 1,488
        shop(self.site, at(2026, 12, 16, 11), total=50025)       # today, 500.25
        shop(self.site, at(2026, 11, 17, 0), total=74400)        # day 1 of 30 (744)
        shop(self.site, at(2026, 11, 16, 23), total=99900)       # day 31: outside
        shop(self.site, at(2026, 12, 10), status=SC.PENDING_REVIEW, total=99900)  # unverified
        pack(self.site, datetime(2026, 12, 9, 16, 30, tzinfo=ZoneInfo("UTC")))    # = Dec 10 00:30 Manila
        d = self.kpis()["daily_sales"]
        self.assertEqual(len(d["days"]), 30)
        self.assertEqual((d["start"], d["days"][0]["date"], d["days"][-1]["date"]),
                         ("2026-11-17", "2026-11-17", "2026-12-16"))
        by = {x["date"]: x for x in d["days"]}
        self.assertEqual(by["2026-12-16"]["amount"], 1488 + 500)  # 148800 + 50025 = 198825 -> 1,988.25 -> 1,988
        self.assertEqual(by["2026-12-16"]["pct"], 100)
        self.assertEqual(by["2026-11-17"]["amount"], 744)
        self.assertEqual(by["2026-11-17"]["pct"], 744 * 100 // 1988)
        self.assertEqual(by["2026-12-10"]["amount"], 1488)       # Manila day, not UTC day
        self.assertEqual(by["2026-12-09"]["amount"], 0)
        self.assertEqual(by["2026-12-09"]["pct"], 0)
        self.assertEqual(d["total"], sum(x["amount"] for x in d["days"]))

    def test_daily_sales_empty_has_zero_pct(self):
        d = self.kpis()["daily_sales"]
        self.assertEqual((len(d["days"]), d["total"]), (30, 0))
        self.assertTrue(all(x["amount"] == 0 and x["pct"] == 0 for x in d["days"]))

    def test_unpaid_xendit_never_counts(self):
        o = pack(self.site, at(2026, 12, 16), status=PC.AWAITING_XENDIT)
        PackOrder.objects.filter(pk=o.pk).update(payment_method=PC.XENDIT, xendit_external_id="np-1-x")
        s = shop(self.site, at(2026, 12, 16), status=SC.AWAITING_XENDIT, method=SC.XENDIT)
        k = self.kpis()
        self.assertEqual(k["total_orders"], {"count": 0})
        self.assertEqual(k["new_members"], {"count": 0})
        self.assertEqual(k["needs_action"]["payments_to_review"], 0)
        self.assertEqual(k["pipeline"]["awaiting_approval"], 0)
        self.assertEqual(k["daily_sales"]["total"], 0)
        # a PAID xendit order counts
        ShopOrder.objects.filter(pk=s.pk).update(payment_status=SC.VERIFIED)
        k = self.kpis()
        self.assertEqual(k["total_orders"]["count"], 1)
        self.assertEqual(k["daily_sales"]["total"], 100)

    def test_pipeline_and_needs_action(self):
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
        self.assertEqual(k["needs_action"]["ready_to_book"], 2)
        self.assertEqual(k["needs_action"]["payments_to_review"], 2)
        self.assertEqual(k["pipeline"]["for_booking"], 2)
        self.assertEqual(k["pipeline"]["awaiting_approval"], 2)
        self.assertEqual(k["pipeline"]["shipping"], 2)
        self.assertEqual(k["pipeline"]["delivered_month"], 2)

    def kpis_real_today(self):
        # delivered_on is set to the real today by the fixtures, so ask in the real month
        return overview.overview_kpis(self.site)

    def test_delivered_counts_only_the_delivery_month(self):
        a = pack(self.site, at(2026, 12, 3), delivered=True)
        b = shop(self.site, at(2026, 12, 3), shipped=True, delivered=True)
        c = pack(self.site, at(2026, 11, 3), delivered=True)
        d = shop(self.site, at(2026, 11, 3), shipped=True, delivered=True)
        PackOrder.objects.filter(pk__in=[a.pk, c.pk]).update(delivered_on=date(2026, 12, 1))
        ShopOrder.objects.filter(pk=b.pk).update(delivered_on=date(2026, 12, 31))
        PackOrder.objects.filter(pk=c.pk).update(delivered_on=date(2026, 11, 30))
        ShopOrder.objects.filter(pk=d.pk).update(delivered_on=date(2027, 1, 1))
        self.assertEqual(self.kpis()["pipeline"]["delivered_month"], 2)  # a (Dec 1) and b (Dec 31)

    def test_returned_orders_leave_shipping(self):
        o = pack(self.site, at(2026, 12, 3), shipped=True)
        s = shop(self.site, at(2026, 12, 3), shipped=True)
        self.assertEqual(self.kpis()["pipeline"]["shipping"], 2)
        PackOrder.objects.filter(pk=o.pk).update(returned_at=at(2026, 12, 8))
        ShopOrder.objects.filter(pk=s.pk).update(returned_at=at(2026, 12, 8))
        p = self.kpis()["pipeline"]
        self.assertEqual((p["shipping"], p["rejected_rts_month"]), (0, 2))

    def test_rejected_rts_and_return_rate(self):
        self.assertIsNone(self.kpis()["pipeline"]["return_rate_pct"])
        pack(self.site, at(2026, 12, 2), status=PC.REJECTED)                    # rejected this month
        pack(self.site, at(2026, 11, 20), status=PC.REJECTED)                   # rejected last month: not counted
        o = pack(self.site, at(2026, 11, 20), shipped=True)                     # placed in Nov, returned in Dec
        PackOrder.objects.filter(pk=o.pk).update(returned_at=at(2026, 12, 1, 0))
        o2 = pack(self.site, at(2026, 12, 4), shipped=True)                     # returned last month's end: not counted
        PackOrder.objects.filter(pk=o2.pk).update(returned_at=at(2026, 11, 30, 23))
        s = shop(self.site, at(2026, 12, 5), shipped=True)
        ShopOrder.objects.filter(pk=s.pk).update(returned_at=at(2026, 12, 9))
        shop(self.site, at(2026, 12, 6))
        p = self.kpis()["pipeline"]
        # placed in December: rejected, o2, s, plain shop = 4; rejected/RTS this month: 1 + 1 + 1 = 3
        self.assertEqual(p["rejected_rts_month"], 3)
        self.assertEqual(p["return_rate_pct"], 75.0)
        self.assertEqual(p["month_label"], "December")

    def test_unread_messages_comes_from_the_inbox(self):
        with mock.patch("apps.members.overview.inbox.unread_out", return_value={"count": 7}) as m:
            self.assertEqual(self.kpis()["needs_action"]["unread_messages"], 7)
        m.assert_called_once_with(self.site, None)

    def test_funnels_cohort_counts_and_upgrade_sale_only_when_visited(self):
        paid = pack(self.site, at(2026, 12, 5))
        unpaid = pack(self.site, at(2026, 12, 5), status=PC.AWAITING_XENDIT)
        PackOrder.objects.filter(pk=unpaid.pk).update(payment_method=PC.XENDIT, xendit_external_id="np-9-x")
        visit(self.site, at(2026, 12, 2), "v1")
        visit(self.site, at(2026, 12, 3), "v2", checkout=True)
        visit(self.site, at(2026, 12, 4), "v3", checkout=True, order=paid)
        visit(self.site, at(2026, 12, 4), "v4", checkout=True, order=unpaid)     # not owner-visible: not purchased
        visit(self.site, at(2026, 11, 30), "v5", checkout=True, order=paid)      # last month: out
        _, site2, *_ = self.other_site()
        visit(site2, at(2026, 12, 4), "v6", checkout=True)                      # another store
        fs = self.kpis()["funnels"]
        self.assertEqual([f["key"] for f in fs], ["pack_page"])
        self.assertEqual(fs[0], {"key": "pack_page", "name": "Preferred Pack", "landing": 4, "checkout": 3,
                                 "purchased": 1, "landing_to_purchased_pct": 25.0,
                                 "checkout_to_purchased_pct": 33.3})
        visit(self.site, at(2026, 12, 6), "s1", funnel=PC.FUNNEL_SALE)
        fs = self.kpis()["funnels"]
        self.assertEqual([f["key"] for f in fs], ["pack_page", "upgrade_sale"])
        self.assertEqual(fs[1], {"key": "upgrade_sale", "name": "Upgrade Sale", "landing": 1, "checkout": 0,
                                 "purchased": 0, "landing_to_purchased_pct": 0.0,
                                 "checkout_to_purchased_pct": None})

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
