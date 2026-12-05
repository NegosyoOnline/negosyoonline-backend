"""S1 (ClickUp z8uq9mptz0): the store owner's Orders routes of the Santé Dashboard,
/storefront/v1/member/owner/pack|shop|members/... They must give the dash's answers, behind the S0 owner gate,
as the site's Account with the audit label "<owner name> (Santé Dashboard)"."""
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from apps.members import recovery, retention as member_retention, sessions
from apps.members.models import Member, MemberContactAudit, MemberRecoveryCheck
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import GOOD, new_member
from apps.pack import constants as PC, notices as pack_notices, recovery_item
from apps.pack.models import PackOrder, PackProofDecision, PackOrderEvent, SanteRegistration
from apps.pack.tests.owner_base import ADD_ADDRESS, OwnerTestCase, make_order as pack_order
from apps.shop import constants as SC, notices as shop_notices
from apps.shop.models import ShopOrder
from apps.shop.tests.owner_base import make_order as shop_order
from apps.sites.models import Site
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
BEN_HOST = "bens-store.negosyotest.com"
BASE = "/storefront/v1/member/owner/"
LABEL = "Olive Owner (Santé Dashboard)"


@override_settings(
    BILLING_ENABLED=True, MEMBERS_ENABLED=True, SHOP_ENABLED=True, STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET,
    SMS_GATEWAY_ENABLED=False,
)
class OwnerOrdersCase(OwnerTestCase):
    def setUp(self):
        super().setUp()
        recovery_item.register()
        self.addCleanup(recovery._extra_items.clear)
        self.addCleanup(recovery._references.clear)
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]
        self.dash = self.client  # Ana, signed in on the dash

    def o(self, tail, token=None, host=HOST, **fields):
        body = {"host": host, "token": self.token if token is None else token, **fields}
        return self.client.post(BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def dash_get(self, tail):
        return self.get(f"/v1/sites/{self.site_id}/{tail}")

    def dash_post(self, tail, data):
        return self.post(f"/v1/sites/{self.site_id}/{tail}", data)

    def ben(self):
        """Ben's site with its own linked owner and one order each of pack and shop."""
        ben_client, site, order, sub = self.other_site()
        owner = new_member(site, name="Ben Owner", email="benowner@buyer.test")
        link(site, owner)
        token = sessions.create_session(site, owner)[1]
        return site, order, sub, token, shop_order(site)[0]


class GateTests(OwnerOrdersCase):
    def routes(self):
        pack, proof = pack_order(self.site)
        shop, sproof = shop_order(self.site)
        pid, sid, mid = pack.public_id, shop.public_id, pack.member.public_id
        sv = {"state_version": 1}
        return [
            ("pack/orders/", {}), (f"pack/orders/{pid}/", {}), (f"pack/orders/{pid}/proofs/{proof.public_id}/", {}),
            (f"pack/orders/{pid}/approve/", sv), (f"pack/orders/{pid}/reject/", {**sv, "reason_code": "proof_unreadable"}),
            (f"pack/orders/{pid}/shipment/", {**sv, "courier": "lbc", "tracking_number": "T1"}),
            (f"pack/orders/{pid}/shipment/correct/", {**sv, "courier": "lbc", "tracking_number": "T1"}),
            (f"pack/orders/{pid}/delivery/", sv), (f"pack/orders/{pid}/return/", sv),
            (f"pack/orders/{pid}/address/", {**sv, **ADD_ADDRESS}),
            ("pack/registrations/", {}), (f"pack/registrations/{mid}/start/", sv),
            (f"pack/registrations/{mid}/registered/", {**sv, "sante_member_id": "SA-1234567"}),
            ("members/by-order/", {"ids": pid}), (f"members/{mid}/recovery/", {}),
            (f"members/{mid}/recovery/check/", {"answers": GOOD}),
            (f"members/{mid}/recovery/save/", {"check_id": "1", "new_email": "x@y.test"}),
            ("shop/orders/", {}), (f"shop/orders/{sid}/", {}), (f"shop/orders/{sid}/proofs/{sproof.public_id}/", {}),
            (f"shop/orders/{sid}/confirm-receipt/", sv), (f"shop/orders/{sid}/cancel/", {**sv, "note": "x"}),
            (f"shop/orders/{sid}/ship/", {**sv, "courier": "LBC"}), (f"shop/orders/{sid}/deliver/", sv),
        ]

    def assert_closed(self, response, label):
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), label)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        routes = self.routes()
        ben_site, *_ = self.ben()
        ben_member = Member.objects.get(site=ben_site, full_name="Ben Owner")
        ben_token = sessions.create_session(ben_site, ben_member)[1]
        cases = {
            "signed out": {"token": ""}, "garbage token": {"token": "nope"},
            "non-owner member": {"token": self.buyer_token},
            "another site's owner": {"token": ben_token},
            "unknown host": {"host": "nowhere.negosyotest.com"},
        }
        for label, kwargs in cases.items():
            for tail, fields in routes:
                with self.subTest(case=label, route=tail):
                    self.assert_closed(self.o(tail, **kwargs, **fields), f"{label} {tail}")
        link(self.site, None)  # unlinked: the owner's own session no longer opens it
        for tail, fields in routes:
            with self.subTest(case="unlinked", route=tail):
                self.assert_closed(self.o(tail, **fields), f"unlinked {tail}")
        link(self.site, self.owner)
        member_retention.blank_members([self.site], only_member=self.owner, ignore_switch=True)
        for tail, fields in routes:
            with self.subTest(case="erased", route=tail):
                self.assert_closed(self.o(tail, **fields), f"erased {tail}")
        self.assertEqual(PackOrder.objects.filter(site=self.site).exclude(payment_status=PC.PENDING_REVIEW).count(), 0)

    def test_a_missing_required_field_is_the_dash_400_for_the_owner_only(self):
        order, _ = pack_order(self.site)
        mine = self.o(f"pack/orders/{order.public_id}/approve/")
        self.assertEqual((mine.status_code, mine.json()["error"]["code"], list(mine.json()["error"]["fields"])),
                         (400, "invalid_request", ["state_version"]))
        self.assert_closed(self.o(f"pack/orders/{order.public_id}/approve/", token="nope"), "stranger")

    def test_the_server_credential_is_required(self):
        response = self.client.post(BASE + "pack/orders/", {"host": HOST, "token": self.token},
                                    content_type="application/json", secure=True)
        self.assertEqual(response.status_code, 401)

    def test_unknown_body_keys_are_refused_on_every_route(self):
        for tail, fields in self.routes():
            with self.subTest(route=tail):
                response = self.o(tail, surprise="x", **fields)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"), tail)
        self.assertEqual(self.o("pack/orders/", state="x").status_code, 400)

    def test_a_switch_that_is_off_answers_404_and_billing_only_403(self):
        with override_settings(PACK_ENABLED=False):
            self.assertEqual(self.o("pack/orders/").status_code, 404)
            self.assertEqual(self.o("shop/orders/").status_code, 200)
        with override_settings(SHOP_ENABLED=False):
            self.assertEqual(self.o("shop/orders/").status_code, 404)
        with override_settings(MEMBERS_ENABLED=False):
            self.assertEqual(self.o("members/by-order/", ids="x").status_code, 404)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            response = self.o("pack/orders/")
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"))
            self.assertEqual(self.o("pack/orders/", token="nope").status_code, 404)  # the gate comes first


class PackReadTests(OwnerOrdersCase):
    def test_list_detail_and_proof_are_the_dash_answers(self):
        first, sub = pack_order(self.site)
        pack_order(self.site, status=PC.REJECTED)
        pack_order(self.site, status=PC.VERIFIED, shipped=True)
        for f in ("all", "to_review", "rejected", "ready_to_ship", "shipped", "delivered", "needs_attention",
                  "rejected_rts", "nonsense"):
            with self.subTest(filter=f):
                mine = self.o("pack/orders/", filter=f)
                self.assertEqual((mine.status_code, mine.json()), (200, self.dash_get(f"pack/orders/?filter={f}").json()))
                self.assertEqual(mine["Cache-Control"], "no-store")
        self.assertEqual(self.o("pack/orders/").json(), self.dash_get("pack/orders/").json())  # the default is all
        self.assertEqual(self.o(f"pack/orders/{first.public_id}/").json(), self.dash_get(f"pack/orders/{first.public_id}/").json())
        mine = self.o(f"pack/orders/{first.public_id}/proofs/{sub.public_id}/")
        theirs = self.dash_get(f"pack/orders/{first.public_id}/proofs/{sub.public_id}/")
        self.assertEqual((mine.status_code, mine.content, mine["Content-Type"]), (200, theirs.content, theirs["Content-Type"]))
        self.assertEqual(mine["X-Content-Type-Options"], "nosniff")
        self.assertIn("inline", mine["Content-Disposition"])
        self.assertEqual(mine["Cache-Control"], "no-store")
        self.assertEqual(self.o(f"pack/orders/{first.public_id}/proofs/pps_missing/").status_code, 404)

    def test_only_paid_xendit_orders_are_listed_or_opened(self):
        bank, _ = pack_order(self.site)
        paid, _ = pack_order(self.site, status=PC.VERIFIED)
        PackOrder.objects.filter(pk=paid.pk).update(payment_method=PC.XENDIT, xendit_external_id=f'ext-{paid.pk}')
        unpaid = []
        for status in PC.XENDIT_UNPAID:
            order, sub = pack_order(self.site, status=status)
            PackOrder.objects.filter(pk=order.pk).update(payment_method=PC.XENDIT, xendit_external_id=f'ext-{order.pk}')
            unpaid.append((order, sub))
        ids = [r["id"] for r in self.o("pack/orders/").json()["orders"]]
        self.assertEqual(sorted(ids), sorted([bank.public_id, paid.public_id]))
        for order, sub in unpaid:
            with self.subTest(status=order.payment_status):
                self.assertEqual(self.o(f"pack/orders/{order.public_id}/").status_code, 404)
                self.assertEqual(self.o(f"pack/orders/{order.public_id}/proofs/{sub.public_id}/").status_code, 404)
                self.assertEqual(self.o(f"pack/orders/{order.public_id}/approve/", state_version=order.state_version).status_code, 404)
                order.refresh_from_db()
                self.assertEqual(order.payment_status in PC.XENDIT_UNPAID, True)
        ask = ",".join(o.public_id for o, _ in unpaid) + f",{bank.public_id}"
        self.assertEqual(list(self.o("members/by-order/", ids=ask).json()["members"]), [bank.public_id])

    def test_two_sites_never_see_each_other(self):
        mine, _ = pack_order(self.site)
        ben_site, ben_order, ben_sub, ben_token, ben_shop = self.ben()
        self.assertEqual([r["id"] for r in self.o("pack/orders/").json()["orders"]], [mine.public_id])
        theirs = self.o("pack/orders/", host=BEN_HOST, token=ben_token).json()["orders"]
        self.assertEqual([r["id"] for r in theirs], [ben_order.public_id])
        self.assertEqual(self.o(f"pack/orders/{ben_order.public_id}/").status_code, 404)
        self.assertEqual(self.o(f"pack/orders/{ben_order.public_id}/proofs/{ben_sub.public_id}/").status_code, 404)
        self.assertEqual(self.o(f"pack/orders/{ben_order.public_id}/approve/", state_version=1).status_code, 404)
        self.assertEqual(self.o(f"shop/orders/{ben_shop.public_id}/").status_code, 404)
        self.assertEqual(self.o(f"members/{ben_order.member.public_id}/recovery/").status_code, 404)
        self.assertEqual(self.o("members/by-order/", ids=ben_order.public_id).json(), {"members": {}})
        ben_order.refresh_from_db()
        self.assertEqual(ben_order.payment_status, PC.PENDING_REVIEW)


class PackWriteTests(OwnerOrdersCase):
    def actor_ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_approve_reject_and_stale(self):
        a, _ = pack_order(self.site)
        b, _ = pack_order(self.site)
        self.assertEqual(self.o(f"pack/orders/{a.public_id}/approve/", state_version=99).status_code, 409)
        done = self.actor_ok(self.o(f"pack/orders/{a.public_id}/approve/", state_version=a.state_version))
        self.assertEqual(done["payment_status"], PC.VERIFIED)
        decision = PackProofDecision.objects.get(order=a)
        self.assertEqual((decision.actor_type, decision.actor_label, str(decision.actor_ref)), ("subscriber", LABEL, str(self.site.account.pk)))
        again = self.o(f"pack/orders/{a.public_id}/approve/", state_version=a.state_version + 1)
        self.assertEqual(again.status_code, 409)
        res = self.actor_ok(self.o(f"pack/orders/{b.public_id}/reject/", state_version=b.state_version, reason_code="proof_unreadable"))
        self.assertEqual(res["payment_status"], PC.REJECTED)
        self.assertEqual(PackProofDecision.objects.get(order=b).actor_label, LABEL)
        bad = self.o(f"pack/orders/{b.public_id}/reject/", state_version=res["state_version"], reason_code="proof_unreadable")
        self.assertEqual(bad.status_code, 409)  # already decided: the dash answers the same way

    def test_a_write_equals_the_dash_write(self):
        a, _ = pack_order(self.site)
        b, _ = pack_order(self.site)
        mine = self.o(f"pack/orders/{a.public_id}/reject/", state_version=a.state_version, reason_code="other")
        theirs = self.dash_post(f"pack/orders/{b.public_id}/reject/", {"state_version": b.state_version, "reason_code": "other"})
        self.assertEqual((mine.status_code, theirs.status_code), (422, 422))
        self.assertEqual(mine.json(), theirs.json())
        mine = self.o(f"pack/orders/{a.public_id}/reject/", state_version=a.state_version, reason_code="amount_mismatch")
        theirs = self.dash_post(f"pack/orders/{b.public_id}/reject/", {"state_version": b.state_version, "reason_code": "amount_mismatch"})
        self.assertEqual((mine.status_code, theirs.status_code), (200, 200))
        strip = lambda d: {k: v for k, v in d.items() if k not in ("id", "order_number", "buyer_name", "created_at", "submissions", "events", "mobile_masked", "contact_mobile", "delivery_address")}
        self.assertEqual(strip(mine.json()), strip(theirs.json()))
        self.assertEqual(PackProofDecision.objects.get(order=b).actor_label, "ana@example.test")

    def test_shipment_correction_and_delivery(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        ship = {"courier": "lbc", "tracking_number": "LBC123456"}
        res = self.actor_ok(self.o(f"pack/orders/{order.public_id}/shipment/", state_version=order.state_version, **ship))
        self.assertEqual((res["shipment"]["recorded_by"], res["shipment"]["courier"]), (LABEL, "lbc"))
        res = self.actor_ok(self.o(f"pack/orders/{order.public_id}/shipment/correct/", state_version=res["state_version"],
                                   courier="lbc", tracking_number="LBC999999"))
        self.assertEqual(res["shipment"]["tracking_number"], "LBC999999")
        res = self.actor_ok(self.o(f"pack/orders/{order.public_id}/delivery/", state_version=res["state_version"]))
        self.assertEqual(res["shipment"]["delivery_confirmed_by"], LABEL)
        labels = set(PackOrderEvent.objects.filter(order=order, kind__in=[
            PC.EVENT_SHIPMENT_RECORDED, PC.EVENT_SHIPMENT_CORRECTED, PC.EVENT_DELIVERED]).values_list("actor_label", flat=True))
        self.assertEqual(labels, {LABEL})
        with override_settings(PACK_SHIPPING_ENABLED=False):
            self.assertEqual(self.o(f"pack/orders/{order.public_id}/delivery/", state_version=1).status_code, 404)

    def test_registrations(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        reg = SanteRegistration.objects.create(site=self.site, member=order.member, pack_order=order, status="ready_to_register")
        listed = self.o("pack/registrations/")
        self.assertEqual(listed.json(), self.dash_get("pack/registrations/").json())
        self.assertEqual(len(listed.json()["registrations"]), 1)
        started = self.actor_ok(self.o(f"pack/registrations/{order.member.public_id}/start/", state_version=reg.state_version))
        self.assertEqual(started["status"], "in_registration")
        done = self.actor_ok(self.o(f"pack/registrations/{order.member.public_id}/registered/",
                                    state_version=started["state_version"], sante_member_id="SA-1234567"))
        self.assertEqual((done["status"], done["sante_member_id"]), ("registered", "SA-1234567"))
        from apps.pack.models import SanteRegistrationEvent
        labels = set(SanteRegistrationEvent.objects.filter(registration=reg).exclude(actor_type="system")
                     .values_list("actor_label", flat=True))
        self.assertEqual(labels, {LABEL})
        self.assertEqual(self.o("pack/registrations/", filter="registered").json(), self.dash_get("pack/registrations/?filter=registered").json())

    def test_recovery_detail_check_and_save(self):
        order, _ = pack_order(self.site)
        member = order.member
        by = self.o("members/by-order/", ids=order.public_id)
        self.assertEqual(by.json(), self.dash_get(f"members/by-order/?ids={order.public_id}").json())
        self.assertEqual(self.o(f"members/{member.public_id}/recovery/").json(),
                         self.dash_get(f"members/{member.public_id}/recovery/").json())
        good = {k: "matched" for k in recovery.applicable_for(member)}
        check = self.o(f"members/{member.public_id}/recovery/check/", answers=good)
        self.assertEqual(check.status_code, 200, check.content)
        self.assertTrue(check.json()["passed"])
        saved = self.o(f"members/{member.public_id}/recovery/save/", check_id=check.json()["check_id"], new_email="new@buyer.test")
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(set(saved.json()), {"saved_message", "hold_ends_at", "hold_ends_display", "email_masked", "mobile_masked"})
        audit = MemberContactAudit.objects.get(member=member, kind="subscriber_recovery")
        self.assertEqual((audit.actor_label, str(audit.actor_ref)), (LABEL, str(self.site.account.pk)))
        self.assertNotIn("buyer.test", str(MemberRecoveryCheck.objects.get(member=member).actor_email_masked).replace("a***@example.test", ""))
        self.assertEqual(self.o(f"members/{member.public_id}/recovery/save/", check_id="abc", new_email="n@b.test").status_code, 409)


class ShopTests(OwnerOrdersCase):
    def test_reads_equal_the_dash(self):
        order, proof = shop_order(self.site)
        shop_order(self.site, status=SC.VERIFIED)
        for f in ("all", "to_review", "to_ship", "shipped", "cancelled"):
            with self.subTest(filter=f):
                self.assertEqual(self.o("shop/orders/", filter=f).json(), self.dash_get(f"shop/orders/?filter={f}").json())
        self.assertEqual(self.o(f"shop/orders/{order.public_id}/").json(), self.dash_get(f"shop/orders/{order.public_id}/").json())
        mine = self.o(f"shop/orders/{order.public_id}/proofs/{proof.public_id}/")
        theirs = self.dash_get(f"shop/orders/{order.public_id}/proofs/{proof.public_id}/")
        self.assertEqual((mine.status_code, mine.content, mine["Content-Type"]), (200, theirs.content, theirs["Content-Type"]))
        self.assertEqual(mine["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.o(f"shop/orders/{order.public_id}/proofs/nope/").status_code, 404)

    def test_the_walk_confirm_ship_deliver_and_cancel(self):
        order, _ = shop_order(self.site)
        res = self.o(f"shop/orders/{order.public_id}/confirm-receipt/", state_version=99)
        self.assertEqual(res.status_code, 409)
        res = self.o(f"shop/orders/{order.public_id}/confirm-receipt/", state_version=order.state_version)
        self.assertEqual(res.status_code, 200, res.content)
        res = self.o(f"shop/orders/{order.public_id}/ship/", state_version=res.json()["state_version"], courier="J&T", tracking_no="T1")
        self.assertEqual(res.status_code, 200, res.content)
        res = self.o(f"shop/orders/{order.public_id}/deliver/", state_version=res.json()["state_version"])
        self.assertEqual((res.status_code, res.json()["status"]), (200, "delivered"))
        self.assertEqual({e["actor_label"] for e in res.json()["events"] if e["actor_type"] == "subscriber"}, {LABEL})
        other, _ = shop_order(self.site)
        bad = self.o(f"shop/orders/{other.public_id}/cancel/", state_version=other.state_version, note="")
        self.assertEqual((bad.status_code, bad.json()["error"]["code"]), (422, "note_required"))
        res = self.o(f"shop/orders/{other.public_id}/cancel/", state_version=other.state_version, note="Out of stock")
        self.assertEqual((res.status_code, res.json()["status"]), (200, "cancelled"))
        self.assertEqual(ShopOrder.objects.get(pk=other.pk).events.get(kind="cancelled").actor_label, LABEL)


class StoreHostTests(OwnerOrdersCase):
    def test_store_host_is_the_active_custom_host_else_the_managed_host(self):
        from apps.sites.models import SiteCustomHost
        body = self.dash_get("").json() if False else self.get("/v1/sites/").json()["items"][0]
        self.assertEqual((body["host"], body["store_host"]), (HOST, HOST))
        ben_client, ben_site, *_ = self.other_site()
        SiteCustomHost.objects.create(host="store.ben-shop.test", site=ben_site, state=SiteCustomHost.State.ACTIVE)
        self.assertEqual(self.get("/v1/sites/").json()["items"][0]["store_host"], HOST)  # Ben's never leaks
        SiteCustomHost.objects.create(host="shop.ana.test", site=self.site, state=SiteCustomHost.State.PENDING) \
            if hasattr(SiteCustomHost.State, "PENDING") else None
        self.assertEqual(self.get("/v1/sites/").json()["items"][0]["store_host"], HOST)  # not active yet
        SiteCustomHost.objects.filter(site=self.site).delete()
        SiteCustomHost.objects.create(host="shop.ana.test", site=self.site, state=SiteCustomHost.State.ACTIVE)
        mine = self.get("/v1/sites/").json()["items"][0]
        self.assertEqual((mine["host"], mine["store_host"]), (HOST, "shop.ana.test"))


class OwnerEmailWordingTests(OwnerOrdersCase):
    def test_the_owner_emails_say_santé_dashboard(self):
        for text in (pack_notices.REVIEW[1], shop_notices.NEW_ORDER[1], shop_notices.REVIEW[1]):
            flat = text.replace('" "', "")
            self.assertIn("Santé Dashboard", flat)
            self.assertIn("under Orders", flat)
            self.assertNotIn("NegosyoOnline Dashboard", flat)
