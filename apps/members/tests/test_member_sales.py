"""ClickUp z8uq9mq7zv (R-B1, R-B2): owner-only actions stay owner-only for a signed-in distributor, and a
member's own closed sales are read-only, own-only and limited to one allow-list of member fields."""
from django.test import override_settings

from apps.members import contacts, sessions
from apps.members.api_member_sales import ADDRESS_FIELDS, MEMBER_FIELDS
from apps.members.tests import test_owner_orders as oo
from apps.members.tests.test_owner_orders import HOST, OwnerOrdersCase, SECRET
from apps.members.tests.test_owner_routes import new_member
from apps.pack import constants as PC
from apps.pack.models import PackOrder, PackOrderEvent
from apps.pack.tests.owner_base import ADD_ADDRESS, registered_order as make_order

SALES = "/storefront/v1/member/sales/"
FORBIDDEN = {"birth_date", "delivery_address", "submissions",
             "proofs", "events", "actions", "url", "notes", "actor_label", "recorded_by", "file_key"}
NEUTRAL = {"error": {"code": "not_found", "message": "Not found."}}


def keys(value):
    """Every dict key in a nested answer."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from keys(v)


class DistributorIsNotOwnerTests(OwnerOrdersCase):
    """R-B1: a signed-in non-owner member (a distributor who closed a sale) gets the owner routes' neutral
    404 for every owner route (list, detail, proof, approve, reject, ship, correct, deliver, registration
    start and registered, contact), and nothing changes."""

    routes = oo.GateTests.routes
    assert_closed = oo.GateTests.assert_closed

    def test_distributor_cannot_use_any_owner_route(self):
        routes = self.routes()
        PackOrder.objects.update(referred_by=self.buyer)
        fields = ("pk", "payment_status", "state_version", "shipment_recorded_at", "delivery_confirmed_at")
        before = list(PackOrder.objects.order_by("pk").values_list(*fields))
        self.assertTrue(before)
        for tail, body in routes:
            with self.subTest(route=tail):
                self.assert_closed(self.o(tail, token=self.buyer_token, **body), tail)
        self.assertEqual(before, list(PackOrder.objects.order_by("pk").values_list(*fields)))


@override_settings(PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET)
class MemberSalesTests(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        self.tok = self.buyer_token  # Bea, a distributor

    def s(self, tail="", token=None, host=HOST, **fields):
        body = {"host": host, "token": self.tok if token is None else token, **fields}
        return self.client.post(SALES + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def sale(self, site=None, by=None, **kw):
        order, _ = make_order(site or self.site, **kw)
        PackOrder.objects.filter(pk=order.pk).update(referred_by=by or self.buyer)
        order.refresh_from_db()
        return order

    def test_own_list_counts_filter_and_order(self):
        review = self.sale()
        rejected = self.sale(status=PC.REJECTED)
        ready = self.sale(status=PC.VERIFIED)
        shipped = self.sale(status=PC.VERIFIED, shipped=True)
        delivered = self.sale(status=PC.VERIFIED, delivered=True)
        self.sale(by=self.owner)  # someone else's
        PackOrder.objects.filter(pk=self.sale().pk).update(payment_method=PC.XENDIT, payment_status=PC.AWAITING_XENDIT,
                                                           xendit_external_id="ext-draft")
        data = self.s().json()
        self.assertEqual([r["id"] for r in data["rows"]],
                         [o.public_id for o in (delivered, shipped, ready, rejected, review)])
        self.assertEqual(data["counts"], {"review": 1, "rejected": 1, "verified": 3, "ready": 1, "shipped": 1,
                                          "delivered": 1, "needs_attention": 0, "rejected_rts": 1})
        self.assertEqual((data["shipping_enabled"], data["page"], data["has_more"]), (True, 1, False))
        self.assertEqual({r["id"]: r["status"] for r in data["rows"]},
                         {review.public_id: "review", rejected.public_id: "rejected", ready.public_id: "ready",
                          shipped.public_id: "shipped", delivered.public_id: "delivered"})
        for key, order in (("review", review), ("rejected", rejected), ("ready", ready), ("shipped", shipped),
                           ("delivered", delivered)):
            self.assertEqual([r["id"] for r in self.s(status=key).json()["rows"]], [order.public_id], key)
        self.assertEqual(len(self.s(status="verified").json()["rows"]), 3)
        self.assertEqual(self.s(status="nope").status_code, 400)
        row = next(r for r in data["rows"] if r["id"] == review.public_id)
        self.assertEqual(set(row), {"id", "number", "placed_at", "member_name", "package", "total", "status", "needs_attention", "state_version", "missing_address", "contents"})
        self.assertEqual((row["number"], row["package"], row["total"]), (review.order_number, "regular", review.price_centavos))

    def test_six_cards_needs_attention_and_returned(self):
        """Needs attention = verified order whose registration is pending (may overlap shipped) or that is
        unshipped with no delivery address; Ready = verified, unshipped, registered, address given; Rejected / RTS =
        rejected payments + returned orders. Counts equal the rows."""
        from django.utils import timezone

        from apps.pack.models import SanteRegistration
        ready = self.sale(status=PC.VERIFIED)
        pending = self.sale(status=PC.VERIFIED)
        no_address = self.sale(status=PC.VERIFIED, address=False)
        shipped = self.sale(status=PC.VERIFIED, shipped=True)
        shipped_no_address = self.sale(status=PC.VERIFIED, shipped=True, address=False)
        done = self.sale(status=PC.VERIFIED, delivered=True)
        returned = self.sale(status=PC.VERIFIED, shipped=True)
        PackOrder.objects.filter(pk=returned.pk).update(returned_at=timezone.now())
        rejected = self.sale(status=PC.REJECTED)
        review = self.sale()
        for order, status in ((pending, "ready_to_register"), (shipped, "in_registration"), (done, "registered"),
                              (returned, "ready_to_register"), (rejected, "ready_to_register"),
                              (review, "waiting_for_accept")):
            SanteRegistration.objects.update_or_create(
                site=self.site, member=order.member, defaults={"pack_order": order, "status": status})
        data = self.s().json()
        self.assertEqual(data["counts"], {"review": 1, "rejected": 1, "verified": 7, "ready": 1, "shipped": 2,
                                          "delivered": 1, "needs_attention": 3, "rejected_rts": 2})
        want = {"needs_attention": {pending, shipped, no_address}, "rejected_rts": {rejected, returned},
                "ready": {ready}, "shipped": {shipped, shipped_no_address}, "delivered": {done}, "review": {review}}
        for key, orders in want.items():
            rows = self.s(status=key).json()["rows"]
            self.assertEqual({r["id"] for r in rows}, {o.public_id for o in orders}, key)
            self.assertEqual(len(rows), data["counts"][key], key)
        by_id = {r["id"]: r for r in data["rows"]}
        self.assertEqual(by_id[returned.public_id]["status"], "returned")
        self.assertTrue(by_id[shipped.public_id]["needs_attention"])
        self.assertFalse(by_id[returned.public_id]["needs_attention"])
        self.assertFalse(by_id[done.public_id]["needs_attention"])

    def test_search_and_paging(self):
        orders = [self.sale() for _ in range(12)]
        first = self.s().json()
        self.assertEqual((len(first["rows"]), first["has_more"]), (10, True))
        second = self.s(page=2).json()
        self.assertEqual((len(second["rows"]), second["has_more"], second["page"]), (2, False, 2))
        self.assertEqual(len(self.s(q=orders[3].order_number).json()["rows"]), 1)
        self.assertEqual(len(self.s(q=orders[3].member.full_name).json()["rows"]), 1)
        self.assertEqual(self.s(q="zzz").json()["rows"], [])
        self.assertEqual(self.s(q="zzz").json()["counts"]["review"], 12)

    def test_isolation(self):
        mine = self.sale()
        other_member = self.sale(by=self.owner)
        ben_site, ben_order, _, ben_token, _ = self.ben()
        theirs = self.sale(site=ben_site, by=Member_of(ben_site))
        self.assertEqual([r["id"] for r in self.s().json()["rows"]], [mine.public_id])
        self.assertEqual(self.s(other_member.public_id + "/").status_code, 404)
        self.assertEqual(self.s(other_member.public_id + "/").json(), NEUTRAL)
        self.assertEqual(self.s(theirs.public_id + "/").json(), NEUTRAL)
        self.assertEqual(self.s("pps_missing/").json(), NEUTRAL)
        # Ben's host with Bea's token, and the reverse, are not signed in
        self.assertEqual(self.s(host="bens-store.negosyotest.com").status_code, 401)
        self.assertEqual(self.s(token="nope").status_code, 401)
        self.assertEqual(self.s(mine.public_id + "/", token="nope").status_code, 401)
        # the owner sees only what the owner referred, through this member route too
        self.assertEqual([r["id"] for r in self.s(token=self.token).json()["rows"]], [other_member.public_id])

    def test_detail_allow_list(self):
        order = self.sale(status=PC.VERIFIED, shipped=True)
        order.member.delivery_address = {"line": "12 Secret St", "barangay": "Brgy X", "city": "Quezon City",
                                         "province": "Metro Manila", "zip": "1100", "landmark": "gate"}
        order.delivery_address = {"line": "12 Secret St", "barangay": "Brgy X", "city": "Quezon City", "province": "Metro Manila",
                                  "zip": "1100", "landmark": "gate", "receiver_name": "Rey Receiver", "receiver_mobile": "09171234567"}
        order.save()
        order.member.birth_date = "1990-01-02"
        order.member.referral_username = "maria90"
        order.member.save()
        data = self.s(order.public_id + "/").json()
        self.assertEqual(set(data["member"]), set(MEMBER_FIELDS))
        self.assertEqual(data["member"], {"name": order.member.full_name, "username": "maria90",
                                          "mobile": order.member.mobile, "email": order.member.email,
                                          "has_signed_in": False, "mobile_state": order.member.mobile_state,
                                          "email_state": order.member.email_state, "city": "Quezon City", "province": "Metro Manila"})
        self.assertEqual(set(data["address"]), set(ADDRESS_FIELDS))
        self.assertEqual(data["address"], {"line": "12 Secret St", "barangay": "Brgy X", "city": "Quezon City",
                                           "province": "Metro Manila", "zip": "1100", "landmark": "gate",
                                           "receiver_name": "Rey Receiver", "receiver_mobile": "09171234567"})
        self.assertEqual(data["member"]["mobile"], order.member.mobile)  # unmasked
        self.assertNotIn("*", data["member"]["mobile"])
        self.assertEqual(set(data) - {"member", "address"}, {"id", "number", "placed_at", "member_name", "package", "total", "status", "needs_attention", "state_version", "missing_address", "contact_update_allowed", "contents"})
        self.assertFalse(FORBIDDEN & set(keys(data)))
        text = str(data)
        for secret in ("1990", "LBC123456", "REF123"):
            self.assertNotIn(secret, text)

    def test_switch_off_and_no_store(self):
        with override_settings(PACK_ENABLED=False):
            self.assertEqual(self.s().status_code, 404)
        self.assertEqual(self.s()["Cache-Control"], "no-store")

    # --- ORDERS-ADD-SHIPPING-WHO: the referring member adds shipping details ---
    def add(self, order, token=None, host=None, **over):
        kw = {"state_version": order.state_version, **ADD_ADDRESS, **over}
        extra = {} if host is None else {"host": host}
        return self.s(f"{order.public_id}/address/", token=token, **extra, **kw)

    def test_referrer_adds_and_the_row_follows(self):
        order = self.sale(status=PC.VERIFIED, address=False)
        detail = self.s(f"{order.public_id}/").json()
        self.assertEqual((detail["missing_address"], detail["state_version"]), (True, order.state_version))
        self.assertTrue(detail["needs_attention"])
        res = self.add(order)
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual((body["missing_address"], body["status"], body["needs_attention"]), (False, "ready", False))
        self.assertEqual(body["address"]["receiver_name"], "Maria Santos")
        self.assertEqual(body["state_version"], order.state_version + 1)
        order.refresh_from_db()
        event = PackOrderEvent.objects.get(order=order, kind=PC.EVENT_ADDRESS_ADDED)
        self.assertEqual((event.actor_type, event.actor_ref, event.actor_label),
                         ("member", self.buyer.pk, contacts.mask("mobile", self.buyer.mobile)))
        self.assertFalse(order.member.delivery_address)

    def test_rows_expose_state_version_and_missing_address(self):
        missing = self.sale(status=PC.VERIFIED, address=False)
        given = self.sale(status=PC.VERIFIED)
        rows = {r["id"]: r for r in self.s().json()["rows"]}
        self.assertEqual((rows[missing.public_id]["missing_address"], rows[missing.public_id]["state_version"]),
                         (True, missing.state_version))
        self.assertFalse(rows[given.public_id]["missing_address"])

    def test_another_members_order_other_site_and_unknown_are_the_plain_404(self):
        other = self.sale(by=self.owner, status=PC.VERIFIED, address=False)
        res = self.add(other)
        self.assertEqual((res.status_code, res.json()), (404, {"error": {"code": "not_found", "message": "Not found."}}))
        ben_site, ben_order, *_ = self.ben()
        PackOrder.objects.filter(pk=ben_order.pk).update(referred_by=self.buyer, delivery_address={})
        ben_order.refresh_from_db()
        self.assertEqual(self.add(ben_order).status_code, 404)
        self.assertEqual(self.s("pko_missing/address/", state_version=1, **ADD_ADDRESS).status_code, 404)
        other.refresh_from_db()
        self.assertFalse(other.delivery_address)

    def test_refusals(self):
        order = self.sale(status=PC.VERIFIED, address=False)
        res = self.add(order, state_version=order.state_version + 2)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "stale"))
        res = self.add(order, receiver_name="", line="")
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (422, "invalid_address"))
        self.assertTrue({"receiver_name", "line"} <= set(res.json()["error"]["fields"]))
        given = self.sale(status=PC.VERIFIED)
        self.assertEqual(self.add(given).json()["error"]["code"], "address_on_file")
        shipped = self.sale(status=PC.VERIFIED, shipped=True, address=False)
        res = self.add(shipped)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "wrong_status"))
        rejected = self.sale(status=PC.REJECTED, address=False)
        self.assertEqual(self.add(rejected).json()["error"]["code"], "wrong_status")

    def test_unknown_body_key_is_refused(self):
        order = self.sale(status=PC.VERIFIED, address=False)
        res = self.add(order, courier="lbc")
        self.assertEqual(res.status_code, 400)


def Member_of(site):
    from apps.members.models import Member
    return Member.objects.get(site=site, full_name="Ben Owner")
