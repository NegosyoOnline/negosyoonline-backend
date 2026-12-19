"""Overview figures (ClickUp z8uq9muqqw): the service on fake data, and its two routes (the Command Center
POST /storefront/v1/member/owner/overview/ and the dash GET /v1/sites/{site_id}/overview/)."""
import io
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings

from apps.members import overview, sessions
from apps.members import sns, sns_products
from apps.members.models import Member, SnsList, SnsListMember, SnsProductTotal
from apps.pack import jnt_import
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
    "daily_sales": {"days", "start", "total"}, "top_products": {"items", "source"}, "funnels": None,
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
        self.assertEqual(k["top_products"], {"items": [], "source": "orders"})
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


def xlsx(rows):
    from openpyxl import Workbook
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def member(site, n, username="", mobile=None, name=None):
    return Member.objects.create(
        site=site, full_name=name or f"Sns Member {n}", mobile=mobile or f"+6392000{n:05d}",
        email=f"sns{n}@buyer.test", referral_username=username, mobile_state="verified", email_state="verified")


@override_settings(PACK_ENABLED=True, SHOP_ENABLED=True)
class SnsTests(OwnerOrdersCase):
    def up(self, data, name="sns.csv", token=None, host=HOST):
        body = {"host": host, "token": self.token if token is None else token, "file": SimpleUploadedFile(name, data)}
        return self.client.post(BASE + "overview/sns/", body, secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def listed(self, **kw):
        return self.o("overview/sns/list/", **kw)

    def setUp(self):
        super().setUp()
        self.a = member(self.site, 1, "Ana_Reyes", "+639171110001", "Ana Reyes")
        self.b = member(self.site, 2, "bongbong", "+639171110002", "Bong")
        self.ben_client, self.site2, *_ = self.other_site()
        owner = new_member(self.site2, name="Ben Owner", email="benowner@buyer.test")
        link(self.site2, owner)
        self.ben_token = sessions.create_session(self.site2, owner)[1]
        self.foreign = member(self.site2, 3, "carla", "+639171110003", "Carla Elsewhere")

    def test_csv_matches_username_case_insensitively_and_mobile_variants(self):
        csv_data = b"Name,USERNAME,mobile,CV\nx,ana_reyes,,15\ny,,09171110002,15\nz,nobody,,15\nw,carla,,15\n,,,\nq,,0917,20\n"
        r = self.up(csv_data)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual((body["matched"], body["matched_legacy"], body["not_found"], body["unmatched_rows"]),
                         (2, 0, 3, [4, 5, 7]))
        self.assertEqual((body["month"], body["month_label"]), (f"{last_month():%Y-%m}", f"{last_month():%B %Y}"))
        self.assertNotIn("nobody", r.content.decode())
        self.assertNotIn("Carla", r.content.decode())          # another store's member never matches
        sns_list = SnsList.objects.get(site=self.site)
        self.assertEqual((sns_list.rows, sns_list.unmatched, sns_list.month), (5, 3, last_month()))

    HEADERS = ["No", "Username", "Order ID", "Name", "Receiver Name", "Country", "Sales Details", "Amount", "CV",
               "Payment", "Order Status", "Payment Status", "Fulfillment Stage", "Date", "Level"]

    def report(self, orders):
        rows = [self.HEADERS]
        total = 0
        for i, (username, cv) in enumerate(orders, start=1):
            rows.append([i, username, f"ORD-{i}", "Name", "Receiver", "PH", "Item", 1000, cv, "GCash", "Paid", "Paid",
                         "Shipped", "2026-11-05", "Silver"])
            total += cv if isinstance(cv, int) else 0
        rows.append([None, None, None, None, None, None, "Total", 9999, total, None, None, None, None, None, None])
        return xlsx(rows)

    def test_order_report_sums_cv_per_person_and_keeps_15_plus(self):
        orders = [("Ana_Reyes", 10), ("bongbong", 5), ("ANA_REYES", 5),      # Ana 15 across two orders; Bong 5 + 9 = 14
                  ("bongbong", 9), ("stranger", 10), ("Stranger", 5),          # stranger 15, unknown
                  ("lowcv", 14), ("carla", 30), ("bongbong", None)]            # lowcv under 15 is not "not found"
        r = self.up(self.report(orders), name="orders.xlsx")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual((body["matched"], body["not_found"]), (1, 2))
        self.assertEqual(body["unmatched_rows"], [6, 9])    # stranger's first row, foreign carla
        self.assertEqual([m.member for m in SnsListMember.objects.all()], [self.a])
        sns_list = SnsList.objects.get(site=self.site)
        self.assertEqual((sns_list.rows, sns_list.unmatched), (3, 2))

    def test_order_report_as_csv_blank_cv_and_header_case(self):
        data = b"No,username,Order ID,cv\n1,ana_reyes,A,\n2,ana_reyes,B,7.0\n3,ana_reyes,C,8\n,,,99\n"
        body = self.up(data).json()
        self.assertEqual((body["matched"], body["not_found"], body["unmatched_rows"]), (1, 0, []))

    def test_order_report_mobile_grouping_and_under_15(self):
        data = b"Mobile,CV\n09171110001,8\n+639171110001,7\n09171110002,14\n"
        body = self.up(data).json()
        self.assertEqual((body["matched"], body["not_found"]), (1, 0))

    def test_missing_cv_column_and_bad_cv_are_422(self):
        r = self.up(b"Username,Amount\nana_reyes,15\n")
        self.assertEqual((r.status_code, r.json()["error"]["message"]), (422, "The first row needs a CV column."))
        r = self.up(self.report([("ana_reyes", 10), ("bongbong", "ten")]), name="o.xlsx")
        self.assertEqual(r.status_code, 422)
        self.assertIn("Row 3", r.json()["error"]["message"])
        self.assertEqual(SnsList.objects.count(), 0)

    def test_mobile_formats_xlsx_and_replace(self):
        data = xlsx([["Mobile", "CV"], ["9171110001", 15], ["+639171110002", 15], ["639171110002", 0]])
        r = self.up(data, name="List.XLSX")
        self.assertEqual((r.status_code, r.json()["matched"], r.json()["not_found"]), (200, 2, 0))
        self.assertEqual(SnsListMember.objects.count(), 2)
        r = self.up(b"Username,CV\nbongbong,15\n")                     # replaces the month's list
        self.assertEqual(r.json()["matched"], 1)
        self.assertEqual(SnsList.objects.filter(site=self.site).count(), 1)
        self.assertEqual(SnsListMember.objects.get().member, self.b)

    def test_list_and_summary_and_dash_list(self):
        self.assertEqual(self.listed().json()["items"], [])
        self.assertIsNone(self.listed().json()["uploaded_at"])
        self.assertIsNone(overview.overview_kpis(self.site)["sns_last_month"]["count"])
        self.up(b"Username,CV\nana_reyes,15\nbongbong,16\n")
        got = self.listed().json()
        self.assertEqual(got["items"], [{"name": "Ana Reyes", "username": "Ana_Reyes", "legacy": False},
                                        {"name": "Bong", "username": "bongbong", "legacy": False}])
        self.assertEqual(set(got), {"month", "month_label", "uploaded_at", "items"})
        self.assertEqual(self.dash_get("overview/sns/").json(), got)
        k = overview.overview_kpis(self.site)["sns_last_month"]
        self.assertEqual((k["count"], k["month"]), (2, f"{last_month():%Y-%m}"))
        self.assertEqual(k["uploaded_at"], got["uploaded_at"])
        self.assertIsNone(overview.overview_kpis(self.site2)["sns_last_month"]["count"])  # per site

    def test_old_month_list_is_not_this_months(self):
        SnsList.objects.create(site=self.site, month=date(2020, 1, 1))
        self.assertIsNone(overview.overview_kpis(self.site)["sns_last_month"]["count"])

    def test_bad_files_are_422_with_no_values_echoed(self):
        cases = [(b"", "a.csv"), (b"Foo,Bar\n1,2\n", "a.csv"), (b"Username,CV\nx,15\n", "a.txt"), (b"Username,CV\nx,15\n", "a"),
                 (b"PK" + b"x" * 20, "a.xlsx"), (b"Username,CV\nx,15\n", "a.xlsx"), (b"PK\x03\x04" + b"x" * 20, "a.csv"),
                 (b"Username,CV\n\xff\xfe,1\n", "a.csv"), (b"\xd0\xcf\x11\xe0" + b"x" * 20, "a.xlsx"),
                 (b"Username,CV\n" + b"u,15\n" * 5001, "a.csv"),
                 (b"Username\nana_reyes\n", "a.csv"), (b"Username,CV\nana_reyes,abc\n", "a.csv")]
        for data, name in cases:
            r = self.up(data, name=name)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_file"), (name, data[:12]))
        self.assertEqual(SnsList.objects.count(), 0)
        self.assertEqual(self.up(b"Username,CV\n" + b"u,15\n" * 5000).status_code, 200)   # the cap itself is allowed
        r = self.client.post(BASE + "overview/sns/", {"host": HOST, "token": self.token}, secure=True,
                             HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_file"))
        big = b"Username,CV\n" + b"x" * (jnt_import.FILE_MAX_BYTES + 1)
        self.assertEqual(self.up(big).status_code, 422)

    def test_every_sns_route_is_404_to_everyone_but_the_owner(self):
        ben_token = self.ben_token
        data = b"Username,CV\nana_reyes,15\n"
        for token, host in ((self.buyer_token, HOST), ("nope", HOST), ("", HOST), (self.token, "bens-store.negosyotest.com"),
                            (ben_token, HOST), (self.token, "unknown.negosyotest.com")):
            self.assertEqual(self.up(data, token=token, host=host).status_code, 404, (token, host))
            self.assertEqual(self.listed(token=token, host=host).status_code, 404, (token, host))
        self.assertEqual(SnsList.objects.count(), 0)
        staff = get_user_model().objects.create_user(username="hq3", password="x-long-test-passphrase", is_staff=True, is_superuser=True)
        client = Client()
        client.force_login(staff)
        for tail, kw in (("overview/sns/", {}), ("overview/sns/list/", {"content_type": "application/json"})):
            r = client.post(BASE + tail, {"host": HOST, "token": "hq-token"}, secure=True,
                            HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200", **kw)
            self.assertEqual(r.status_code, 404)
        r = client.get(f"/v1/sites/{self.site_id}/overview/sns/", secure=True)
        self.assertIn(r.status_code, (401, 404))
        self.assertNotIn("items", r.content.decode())

    def test_dash_sns_foreign_missing_anonymous_and_billing(self):
        ben, site = self.ben_client, self.site2
        self.up(b"Username,CV\nana_reyes,15\n")
        self.assertEqual(self.get(f"/v1/sites/{site.public_id}/overview/sns/").status_code, 404)
        self.assertEqual(self.get(f"/v1/sites/{self.site_id}/overview/sns/", client=ben).status_code, 404)
        self.assertEqual(self.get("/v1/sites/nosuch/overview/sns/").status_code, 404)
        r = Client().get(f"/v1/sites/{self.site_id}/overview/sns/", secure=True)
        self.assertIn(r.status_code, (401, 404))
        self.assertNotIn("Ana", r.content.decode())
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.sites.api.billing.position", return_value=position):
            self.assertEqual(self.dash_get("overview/sns/").json()["error"]["code"], "billing_only")

    def test_switch_off_and_billing_only_on_the_member_routes(self):
        with override_settings(PACK_ENABLED=False, SHOP_ENABLED=False):
            self.assertEqual(self.up(b"Username,CV\nx,15\n").status_code, 404)
            self.assertEqual(self.listed().status_code, 404)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            self.assertEqual(self.up(b"Username,CV\nx,15\n").json()["error"]["code"], "billing_only")
            self.assertEqual(self.listed().json()["error"]["code"], "billing_only")


def last_month():
    return overview.sns.last_month_first()


DAISY = "Daily-C Plus (500mg/10mg x 100 capsules)"
BARLEY = "Santé Barley Canister (200g) with Stevia"
COFFEE = "Boost Coffee (15gms x 10 sachets)"
REPORT = ["Username", "Order ID", "Sales Details", "Amount", "CV", "Order Status", "Payment Status", "Date"]


def sales_row(n, details, amount=1000, cv=10, status="Paid", pay="Paid", when="2026-11-05", order_id=None):
    return [f"user{n}", order_id or f"ORD-{n}", details, amount, cv, status, pay, when]


def products_file(rows):
    return xlsx([REPORT] + rows)


class SnsProductTests(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        _client, self.site2, *_ = self.other_site()

    def up(self, rows, site=None, now=NOW):
        return sns.upload(site or self.site, "o.xlsx", products_file(rows), now=now)

    def totals(self, site=None, month=None):
        qs = SnsProductTotal.objects.filter(site=site or self.site)
        if month:
            qs = qs.filter(month=month)
        return {t.name: (t.units, t.orders) for t in qs}

    def top(self, now=NOW):
        return overview.overview_kpis(self.site, now=now)["top_products"]

    def test_parse_items(self):
        p = sns_products.parse_items
        self.assertEqual(p(f"{DAISY} 4+2"), [f"{DAISY} 4+2"])
        self.assertEqual(p(f"{BARLEY} 3+1, {COFFEE} 4+1"), [f"{BARLEY} 3+1", f"{COFFEE} 4+1"])
        self.assertEqual(p("Soap, Lavender (100g) 2+1, Tea 1+0"), ["Soap, Lavender (100g) 2+1", "Tea 1+0"])
        for bad in ("", "Total", "Tea 4", "Tea 3+", "Tea 3+1 extra"):
            self.assertIsNone(p(bad), bad)

    def test_each_sku_is_its_own_row_and_never_merged(self):
        self.up([sales_row(1, f"{BARLEY} 3+1"), sales_row(2, f"{BARLEY} 3+2, {COFFEE} 4+1"),
                 sales_row(3, f"{BARLEY} 3+1")])
        self.assertEqual(self.totals(), {f"{BARLEY} 3+1": (2, 2), f"{BARLEY} 3+2": (1, 1), f"{COFFEE} 4+1": (1, 1)})

    def test_same_sku_twice_in_a_cell_is_two_packages_one_order(self):
        self.up([sales_row(1, f"{COFFEE} 4+1, {COFFEE} 4+1")])
        self.assertEqual(self.totals(), {f"{COFFEE} 4+1": (2, 1)})

    def test_accent_fold_whitespace_and_first_seen_display(self):
        self.up([sales_row(1, "Santé  Barley 3+1"), sales_row(2, "SANTE barley 3 + 1")])
        self.assertEqual(self.totals(), {"Santé Barley 3+1": (2, 2)})

    def test_unreadable_cells_are_counted_not_stored(self):
        out = self.up([sales_row(1, f"{COFFEE} 4+1"), sales_row(2, "mystery cell"), sales_row(3, "")])
        self.assertEqual(out["products"], {"months": ["2026-11"], "month_labels": ["November 2026"], "items": 1, "unreadable": 2})
        self.assertNotIn("mystery", str(out))
        self.assertEqual(self.totals(), {f"{COFFEE} 4+1": (1, 1)})

    def test_status_skip_and_duplicate_order_id(self):
        self.up([sales_row(1, "A 1+0", status="Cancelled"), sales_row(2, "A 1+0", pay="Refunded"),
                 sales_row(3, "A 1+0", pay="Unpaid"), sales_row(4, "A 1+0", status="VOID"),
                 sales_row(5, "A 1+0", pay="Failed"), sales_row(6, "A 1+0", order_id="DUP"),
                 sales_row(7, "A 1+0", order_id="DUP"), sales_row(8, "B 2+1")])
        self.assertEqual(self.totals(), {"A 1+0": (1, 1), "B 2+1": (1, 1)})

    def test_reupload_replaces_never_doubles(self):
        rows = [sales_row(1, "A 1+0"), sales_row(2, "A 1+0")]
        self.up(rows)
        self.up(rows)
        self.assertEqual(self.totals(), {"A 1+0": (2, 2)})
        self.up([sales_row(3, "B 1+0")])
        self.assertEqual(self.totals(), {"B 1+0": (1, 1)})

    def test_month_grouping_blank_date_fallback_and_other_months_kept(self):
        out = self.up([
            sales_row(1, "A 1+0", when="2026-10-30"), sales_row(2, "A 1+0", when="12/25/2026 10:00"),
            sales_row(3, "A 1+0", when=""), sales_row(4, "A 1+0", when="03/04/2026"),      # ambiguous: blank
            sales_row(5, "A 1+0", when="2026-12-01 08:30:00"), sales_row(6, "A 1+0", when="25/11/2026"),
            sales_row(7, "A 1+0", when=datetime(2026, 12, 9, 9, 0)), sales_row(8, "A 1+0", when="junk")])
        self.assertEqual(out["products"]["months"], ["2026-10", "2026-11", "2026-12"])
        self.assertEqual(out["products"]["month_labels"], ["October 2026", "November 2026", "December 2026"])
        self.assertEqual(self.totals(month=date(2026, 10, 1)), {"A 1+0": (1, 1)})
        self.assertEqual(self.totals(month=date(2026, 11, 1)), {"A 1+0": (4, 4)})    # 25/11, blank, ambiguous, junk
        self.assertEqual(self.totals(month=date(2026, 12, 1)), {"A 1+0": (3, 3)})
        self.up([sales_row(9, "Z 1+0", when="2026-12-02")])                          # only December is replaced
        self.assertEqual(self.totals(month=date(2026, 12, 1)), {"Z 1+0": (1, 1)})
        self.assertEqual(self.totals(month=date(2026, 11, 1)), {"A 1+0": (4, 4)})

    def test_site_isolation(self):
        self.up([sales_row(1, "A 1+0")])
        self.assertEqual(self.totals(self.site2), {})
        self.up([sales_row(2, "B 1+0")], site=self.site2)
        self.assertEqual(self.totals(), {"A 1+0": (1, 1)})
        self.assertEqual(self.top()["items"], [{"name": "A 1+0", "units": 1, "orders": 1}])
        self.assertEqual(overview.overview_kpis(self.site2, now=NOW)["top_products"]["items"][0]["name"], "B 1+0")

    def test_model_holds_aggregates_only(self):
        fields = {f.name for f in SnsProductTotal._meta.get_fields()}
        self.assertEqual(fields, {"id", "site", "month", "name", "units", "orders", "amount_centavos", "cv",
                                  "uploaded_at"})

    def test_peso_estimate_splits_and_sums(self):
        rows = [sales_row(1, "A 1+0, B 1+0, C 1+0", amount=1000, cv=10), sales_row(2, "A 1+0", amount=500, cv=5)]
        self.up(rows)
        self.assertEqual({t.amount_centavos for t in SnsProductTotal.objects.all()}, {0})   # default: none
        with mock.patch.object(sns_products, "PESO_RULE", "estimate"):
            self.up(rows)
            got = {t.name: (t.amount_centavos, t.cv) for t in SnsProductTotal.objects.filter(site=self.site)}
            self.assertEqual(sum(a for a, _ in got.values()), 150000)
            self.assertEqual(sum(c for _, c in got.values()), 15)
            self.assertEqual(got["A 1+0"][0], 33334 + 50000)
            item = self.top()["items"][0]
            self.assertEqual((item["name"], item["estimate"], item["sales"]), ("A 1+0", True, 833))
        self.assertNotIn("sales", self.top()["items"][0])

    def test_split_rounds_to_the_total(self):
        self.assertEqual(sns_products.split(1000, [1, 1, 1]), [334, 333, 333])
        self.assertEqual(sum(sns_products.split(1001, [1] * 7)), 1001)
        self.assertEqual(sns_products.split(0, [1, 1]), [0, 0])

    def test_overview_prefers_this_month_then_last_then_orders(self):
        self.assertEqual(self.top(), {"items": [], "source": "orders"})
        self.up([sales_row(1, "A 1+0", when="2026-11-05"), sales_row(2, "A 1+0", when="2026-11-06")])
        top = self.top()
        self.assertEqual((top["source"], top["month"], top["month_label"]), ("sns", "2026-11", "November 2026"))
        self.assertEqual(top["items"], [{"name": "A 1+0", "units": 2, "orders": 2}])
        self.assertTrue(top["uploaded_at"])
        self.up([sales_row(3, "B 1+0", when="2026-12-05"), sales_row(4, "B 1+0", when="2026-12-05"),
                 sales_row(5, "A 1+0", when="2026-11-05")])
        top = self.top()
        self.assertEqual((top["month"], top["items"]), ("2026-12", [{"name": "B 1+0", "units": 2, "orders": 2}]))
        self.assertEqual(self.top(now=datetime(2027, 1, 10, tzinfo=TZ))["month"], "2026-12")
        self.assertEqual(self.top(now=datetime(2027, 2, 10, tzinfo=TZ)), {"items": [], "source": "orders"})

    def test_top_is_sorted_and_capped(self):
        rows = [sales_row(i, f"S{i} 1+0, S{i} 1+0" if i < 3 else f"S{i} 1+0") for i in range(1, 8)]
        rows.append(sales_row(9, "S3 1+0"))
        self.up(rows)
        names = [i["name"] for i in self.top()["items"]]
        self.assertEqual(names, ["S3 1+0", "S1 1+0", "S2 1+0", "S4 1+0", "S5 1+0"])

    def test_upload_answer_has_a_products_block_over_http(self):
        body = {"host": HOST, "token": self.token,
                "file": SimpleUploadedFile("o.xlsx", products_file([sales_row(1, f"{COFFEE} 4+1, bad")]))}
        r = self.client.post(BASE + "overview/sns/", body, secure=True,
                             HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.201")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["products"], {"months": [], "month_labels": [], "items": 0, "unreadable": 1})

    def test_file_without_sales_details_changes_no_totals(self):
        self.up([sales_row(1, "A 1+0")])
        out = sns.upload(self.site, "o.csv", b"Username,CV\nx,1\n", now=NOW)
        self.assertEqual(out["products"], {"months": [], "month_labels": [], "items": 0, "unreadable": 0})
        self.assertEqual(self.totals(), {"A 1+0": (1, 1)})
