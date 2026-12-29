"""Sponsor and Source on the owner's open membership order (ClickUp z8uq9n1fh5, PACK-ORDER-SHOW-SPONSOR)."""
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.members.models import DistributorInvite, Member
from apps.pack import constants as C
from apps.pack.api_owner import detail
from apps.pack.models import PackOrder, PackVisit, SanteRegistration
from apps.pack.tests.owner_base import OwnerTestCase, make_order

_n = [0]
NOT_RECORDED = {"kind": "not_recorded", "label": "Source not recorded", "funnel": ""}


class OrderSponsorTests(OwnerTestCase):
    def person(self, username="", name="Spon Sor", *, site=None, invite=False, email=None):
        _n[0] += 1
        site = site or self.site
        member = Member.objects.create(
            site=site, full_name=name, mobile=f"+6395600{_n[0]:05d}",
            email=f"p{_n[0]}@b.test" if email is None else email,
            referral_username="" if invite else username, mobile_state="verified", email_state="verified")
        if invite:
            DistributorInvite.objects.create(site=site, username=username, mobile=member.mobile, full_name=name,
                                             claimed_member=member)
        return member

    def order(self, *, ref=None, member_sponsor=None, visit=False, visit_referrer=None, switch=False):
        order, _ = make_order(self.site, status=C.VERIFIED)
        if member_sponsor is not None:
            order.member.referred_by = member_sponsor
            order.member.save(update_fields=["referred_by"])
        if ref is not None:
            order.referred_by = ref
            order.save(update_fields=["referred_by"])
        if visit:
            self.visit(order, visit_referrer)
        if switch:
            order.add_event(C.EVENT_AFFILIATE_UPGRADED, actor_type="member")
        return order

    def visit(self, order, referrer=None):
        _n[0] += 1
        PackVisit.objects.create(site=self.site, visitor_ref=f"v{_n[0]:030d}", order=order, referrer=referrer)

    def legacy(self, order, sponsor_username):
        DistributorInvite.objects.create(site=self.site, username="buyerrow", mobile=order.member.mobile,
                                         full_name="Buyer Row", sponsor_username=sponsor_username)

    def body(self, order):
        response = self.get(self.url(f"{order.public_id}/"))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def contact(self, member, username, name=None):
        return {"username": username, "name": name or member.full_name, "mobile": member.mobile,
                "email": member.email or None}

    def test_funnel_link(self):
        ref = self.person("Distro", "Dis Tro", invite=True)
        body = self.body(self.order(ref=ref, visit=True, visit_referrer=ref))
        self.assertEqual(body["sponsor"], self.contact(ref, "Distro"))
        self.assertEqual(body["source"], {"kind": "funnel_link", "funnel": "Membership Pack page",
                                          "label": "Funnel (link of Distro - Dis Tro), Membership Pack page"})

    def test_store_link(self):
        other = self.person("OwnSponsor")
        body = self.body(self.order(visit=True, member_sponsor=other))
        self.assertIsNone(body["sponsor"])
        self.assertEqual(body["source"]["label"], "Funnel (store link), Membership Pack page")

    def test_store_owner_fallback(self):
        owner = self.person("Boss", "The Boss")
        self.site.owner_member = owner
        self.site.save(update_fields=["owner_member"])
        body = self.body(self.order(member_sponsor=owner))
        self.assertEqual(body["sponsor"], self.contact(owner, "Boss"))
        self.assertEqual(body["source"]["label"], "Store owner (no referral link)")

    def test_logged_in_affiliate(self):
        sponsor = self.person("MemberSp", email="")
        body = self.body(self.order(member_sponsor=sponsor, switch=True))
        self.assertEqual(body["sponsor"], self.contact(sponsor, "MemberSp"))
        self.assertIsNone(body["sponsor"]["email"])
        self.assertEqual(body["source"]["label"], "Logged-in member")

    def test_not_recorded(self):
        body = self.body(self.order())
        self.assertIsNone(body["sponsor"])
        self.assertEqual(body["source"], NOT_RECORDED)

    def test_legacy_list_with_one_matching_member(self):
        for invite in (True, False):  # a claimed legacy row, or a member's own referral username
            with self.subTest(invite=invite):
                name = f"Legacy{int(invite)}"
                sponsor = self.person(name, invite=invite)
                order = self.order()
                DistributorInvite.objects.filter(username="buyerrow").delete()
                self.legacy(order, name.upper())
                body = self.body(order)
                self.assertEqual(body["source"]["label"], "Legacy subscriber list")
                expected = self.contact(sponsor, name.upper())
                expected["name"] = sponsor.full_name if invite else None  # the card names from the list only
                self.assertEqual(body["sponsor"], expected)

    def test_legacy_list_username_with_no_or_two_members_has_no_contact(self):
        order = self.order()
        self.legacy(order, "twin")
        empty = {"username": "twin", "name": None, "mobile": None, "email": None}
        self.assertEqual(self.body(order)["sponsor"], empty)
        DistributorInvite.objects.create(site=self.site, username="Twin", mobile="+639170001111", full_name="T",
                                         claimed_member=self.person())
        self.person("TWIN")
        self.assertEqual(self.body(order)["sponsor"], {**empty, "name": "T"})

    def test_another_sites_member_is_never_shown(self):
        _, other, *_ = self.other_site()
        foreign = self.person("Elsewhere", "Else Where", site=other)
        for order in (self.order(member_sponsor=foreign),
                      self.order(ref=foreign, visit=True, visit_referrer=foreign)):
            body = self.body(order)
            self.assertIsNone(body["sponsor"])
            self.assertNotIn("Else", str(body))
        order = self.order()
        self.legacy(order, "Elsewhere")
        self.assertEqual(self.body(order)["sponsor"],
                         {"username": "Elsewhere", "name": None, "mobile": None, "email": None})

    def test_unpaid_order_with_no_member(self):
        ref = self.person("Early", "Ear Ly")
        order = PackOrder.objects.create(
            site=self.site, member=None, order_number="SMP80001", price_centavos=C.PRICE_CENTAVOS,
            buyer_name="No Member", buyer_mobile="+639170002222", payment_method=C.XENDIT,
            xendit_external_id="x-80001", payment_status=C.XENDIT_UNPAID[0], idempotency_key="k-80001")
        answer = detail(order)
        self.assertEqual((answer["sponsor"], answer["source"]), (None, NOT_RECORDED))
        order.referred_by = ref
        order.save(update_fields=["referred_by"])
        self.visit(order, ref)
        answer = detail(order)
        self.assertEqual(answer["sponsor"], self.contact(ref, "Early"))
        self.assertEqual(answer["source"]["kind"], "funnel_link")

    def test_paid_order_without_registration_matches_the_card_once_there_is_one(self):
        ref = self.person("Distro", "Dis Tro", invite=True)
        order = self.order(ref=ref, visit=True, visit_referrer=ref)
        before = self.body(order)
        self.assertIsNone(before["registration"])
        SanteRegistration.objects.create(site=self.site, member=order.member, pack_order=order,
                                         status="ready_to_register")
        after = self.body(order)
        card = after["registration"]
        self.assertEqual(after["source"], card["source"])
        self.assertEqual(before["source"], card["source"])
        self.assertEqual((after["sponsor"]["username"], after["sponsor"]["name"]),
                         (card["sponsor_username"], card["sponsor_name"]))
        self.assertNotIn("sponsor", card)

    def test_a_write_answer_carries_them_too(self):
        ref = self.person("Distro")
        order, _ = make_order(self.site)
        order.member.referred_by = ref
        order.member.save(update_fields=["referred_by"])
        response = self.post(self.url(f"{order.public_id}/approve/"), {"state_version": order.state_version})
        self.assertEqual(response.json()["sponsor"]["mobile"], ref.mobile)

    def test_the_list_row_is_unchanged_and_its_queries_do_not_grow(self):
        ref = self.person("Distro")
        self.order(member_sponsor=ref)

        def listed():
            with CaptureQueriesContext(connection) as ctx:
                rows = self.get(self.url()).json()["orders"]
            return rows, len(ctx)
        rows, base = listed()
        self.assertFalse({"sponsor", "source"} & set(rows[0]))
        for _ in range(3):
            self.order(member_sponsor=ref)
        self.assertEqual(listed()[1], base)
