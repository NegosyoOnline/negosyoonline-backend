"""The Upgrade Sale (ClickUp z8uq9mnkt1): packages A and B, the sale window, and the order's own price
and package wherever money is shown. The sale clock is patched (apps.pack.constants.sale_clock); no sleeps."""
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.core import mail
from django.db import IntegrityError, transaction

from apps.meta_ads import events
from apps.pack import api_owner, constants as C, dashboard
from apps.pack.models import PackOrder
from apps.pack.tests.base import EMAIL, HOST, SECRET, VISITOR, PackTestCase
from apps.pack.tests.xendit_base import XenditPackCase

MANILA = ZoneInfo("Asia/Manila")
LAST_SECOND = datetime(2026, 12, 31, 23, 59, 59, tzinfo=MANILA)
FIRST_AFTER = datetime(2027, 1, 1, 0, 0, 0, tzinfo=MANILA)
INSIDE = datetime(2026, 12, 5, 12, 0, tzinfo=MANILA)
AMOUNT = {"regular": "1488.00", "sale_a": "1388.00", "sale_b": "1688.00"}
PRICE = {"regular": 148800, "sale_a": 138800, "sale_b": 168800}
ITEM_A = "Package A · 3 Boxes Santé Barley 10's"
ITEM_B = "Package B · 1 Canister with Stevia"


def at(moment):
    return mock.patch("apps.pack.constants.sale_clock", return_value=moment)


class InsideTheSale:
    """Pins the sale clock inside the offer, so these tests do not depend on today's date."""

    def setUp(self):
        super().setUp()
        patcher = at(INSIDE)
        patcher.start()
        self.addCleanup(patcher.stop)


class ConstantsTests(PackTestCase):
    def test_the_table_and_the_window(self):
        self.assertEqual(C.PRICE_CENTAVOS, 148800)
        self.assertEqual({k: v[0] for k, v in C.PACKAGES.items()}, PRICE)
        self.assertEqual((C.PACKAGES["sale_a"][2], C.PACKAGES["sale_b"][2]), (222000, 280000))
        self.assertEqual(C.SALE_ENDS.isoformat(), "2027-01-01T00:00:00+08:00")
        self.assertTrue(C.sale_open(LAST_SECOND))
        self.assertFalse(C.sale_open(FIRST_AFTER))
        self.assertTrue(C.sale_open(datetime(2026, 12, 11, 0, 0, 0, tzinfo=MANILA)))

    def test_the_sale_runs_to_the_end_of_december_31_manila_time(self):
        self.assertTrue(C.sale_open(datetime(2026, 12, 31, 23, 59, 59, tzinfo=MANILA)))
        self.assertFalse(C.sale_open(datetime(2027, 1, 1, 0, 0, 0, tzinfo=MANILA)))
        self.assertTrue(C.sale_open(datetime(2026, 12, 31, 15, 59, 59, tzinfo=ZoneInfo("UTC"))))
        self.assertFalse(C.sale_open(datetime(2026, 12, 31, 16, 0, 0, tzinfo=ZoneInfo("UTC"))))

    def test_the_rejection_text_carries_the_orders_own_amount(self):
        self.placed()
        order = PackOrder.objects.get()
        self.assertEqual(C.reason_label("amount_mismatch", order), "Amount does not match ₱1,488.")
        PackOrder.objects.filter(pk=order.pk).update(package="sale_a", price_centavos=138800)
        order.refresh_from_db()
        self.assertEqual(C.reason_label("amount_mismatch", order), "Amount does not match ₱1,388.")
        self.assertEqual(C.reason_label("wrong_account", order), C.REASON_LABELS["wrong_account"])


class ConstraintTests(PackTestCase):
    def setUp(self):
        super().setUp()
        self.placed()
        self.order = PackOrder.objects.get()

    def update(self, **fields):
        with transaction.atomic():
            PackOrder.objects.filter(pk=self.order.pk).update(**fields)

    def test_each_valid_pair_is_accepted(self):
        for package, price in PRICE.items():
            self.update(package=package, price_centavos=price)
            self.order.refresh_from_db()
            self.assertEqual((self.order.package, self.order.price_centavos), (package, price))

    def test_each_wrong_pair_is_refused(self):
        for package in PRICE:
            for price in (set(PRICE.values()) - {PRICE[package]}) | {100}:
                with self.assertRaises(IntegrityError, msg=(package, price)):
                    self.update(package=package, price_centavos=price)
        with self.assertRaises(IntegrityError):
            self.update(package="sale_c", price_centavos=138800)

    def test_an_existing_row_reads_regular(self):
        self.assertEqual((self.order.package, self.order.sante_member_id), ("regular", ""))


class PlaceTransferTests(InsideTheSale, PackTestCase):
    def go(self, **fields):
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.place(token, **fields)
        return token, response

    def test_a_stores_its_price_and_the_proof_amount(self):
        _, response = self.go(package="sale_a", amount_sent=AMOUNT["sale_a"])
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual((order.package, order.price_centavos), ("sale_a", 138800))
        self.assertEqual(order.submissions.get().amount_sent_centavos, 138800)

    def test_b_stores_its_price(self):
        _, response = self.go(package="sale_b", amount_sent=AMOUNT["sale_b"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PackOrder.objects.get().price_centavos, 168800)

    def test_no_package_is_regular(self):
        _, response = self.go()
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual((order.package, order.price_centavos), ("regular", 148800))

    def test_an_unknown_package_is_422_and_stores_nothing(self):
        _, response = self.go(package="sale_c")
        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("invalid_package", str(response.json()))
        self.assertEqual(PackOrder.objects.count(), 0)
        self.assertEqual(self.proof_files(), [])

    def test_the_last_second_is_accepted(self):
        with at(LAST_SECOND):
            _, response = self.go(package="sale_a", amount_sent=AMOUNT["sale_a"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PackOrder.objects.get().package, "sale_a")

    def test_the_first_second_after_is_409_with_no_order_file_or_token_use(self):
        token = self.start()
        with at(FIRST_AFTER):
            response = self.place(token, package="sale_a", amount_sent=AMOUNT["sale_a"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("sale_ended", str(response.json()))
        self.assertIn("The Upgrade Sale ended on December 31. The Membership Pack is ₱1,488.", str(response.json()))
        self.assertEqual(PackOrder.objects.count(), 0)
        self.assertEqual(self.proof_files(), [])
        self.assertIsNone(self.token_row(token).order_ref)
        self.assertTrue(self.token_row(token).pending_contact)
        with at(FIRST_AFTER), self.captureOnCommitCallbacks(execute=True):  # the same checkout still buys the regular pack
            again = self.place(token, submit_key="key-2")
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(PackOrder.objects.get().package, "regular")

    def test_the_check_under_the_lock_catches_a_window_that_closes_during_placement(self):
        token = self.start()
        with mock.patch("apps.pack.constants.sale_clock", side_effect=[INSIDE, FIRST_AFTER]):
            response = self.place(token, package="sale_b", amount_sent=AMOUNT["sale_b"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(PackOrder.objects.count(), 0)
        self.assertEqual(self.proof_files(), [])
        self.assertIsNone(self.token_row(token).order_ref)

    def test_a_replay_after_the_window_returns_the_order_placed_inside_it(self):
        with at(INSIDE):
            token, _ = self.go(package="sale_a", amount_sent=AMOUNT["sale_a"])
        with at(FIRST_AFTER):
            again = self.place(token, package="sale_a", amount_sent=AMOUNT["sale_a"])
        self.assertEqual(again.status_code, 200, again.content)
        self.assertTrue(again.json()["replay"])
        self.assertEqual(PackOrder.objects.count(), 1)

    def test_the_sante_member_id_is_optional_validated_and_kept(self):
        _, response = self.go(sante_member_id=" AB-1234 ")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PackOrder.objects.get().sante_member_id, "AB-1234")

    def test_a_bad_sante_member_id_is_422(self):
        _, response = self.go(sante_member_id="bad id!")
        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("sante_member_id", str(response.json()))
        self.assertEqual(PackOrder.objects.count(), 0)
        self.assertEqual(self.proof_files(), [])

    def test_the_email_card_owner_rows_and_meta_show_the_orders_own_price(self):
        with at(INSIDE):
            self.go(package="sale_a", amount_sent=AMOUNT["sale_a"], sante_member_id="X9")
        order = PackOrder.objects.get()
        received = [m for m in mail.outbox if m.to == [EMAIL] and "received your payment proof" in m.subject]
        self.assertEqual(len(received), 1)
        self.assertIn("(₱1,388.00)", received[0].body)
        self.assertNotIn("1,488", received[0].body)
        card = dashboard.card(order.member, order, first=True)
        self.assertEqual((card["total_centavos"], card["total_text"]), (138800, "1,388.00"))
        self.assertEqual(card["item_lines"], [{"qty": 1, "name": ITEM_A}])
        row = api_owner.row(order)
        self.assertEqual(
            (row["package"], row["package_label"], row["item"], row["sante_member_id"], row["price_centavos"]),
            ("sale_a", "Upgrade Sale, Package A", ITEM_A, "X9", 138800),
        )
        detail = api_owner.detail(order)
        self.assertEqual((detail["package"], detail["sante_member_id"]), ("sale_a", "X9"))
        self.assertEqual(events.pack_data(order)["value"], 1388.0)
        self.assertEqual(events.pack_data()["value"], 1488.0)

    def test_a_regular_order_still_shows_the_regular_item_and_price(self):
        self.placed()
        order = PackOrder.objects.get()
        card = dashboard.card(order.member, order, first=True)
        self.assertEqual(card["item_lines"][0]["name"], dashboard.ITEM_NAME)
        self.assertEqual(events.pack_data(order)["value"], 1488.0)


class FunnelStateTests(InsideTheSale, PackTestCase):
    """The onboarding state carries the order's own package, item and price."""

    def ask(self, path, token):
        return self.client.post(
            "/storefront/v1/" + path, {"host": HOST, "visitor_ip": VISITOR, "token": token},
            content_type="application/json", secure=True, HTTP_X_REAL_IP="198.51.100.200",
            HTTP_AUTHORIZATION=f"Bearer {SECRET}",
        )

    def test_a_sale_order_shows_its_own_package_item_and_price(self):
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            self.place(token, package="sale_a", amount_sent=AMOUNT["sale_a"])
        state = self.ask("onboarding/state/", token).json()
        self.assertEqual(
            (state["package"], state["item"], state["price_centavos"]), ("sale_a", ITEM_A, 138800),
        )

    def test_a_regular_order_shows_the_regular_package(self):
        token, _ = self.placed()
        state = self.ask("onboarding/state/", token).json()
        self.assertEqual(
            (state["package"], state["item"], state["price_centavos"]),
            ("regular", C.PACKAGES["regular"][1], 148800),
        )


class XenditSaleTests(InsideTheSale, XenditPackCase):
    def place_package(self, package):
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.place_xendit(token, package=package)
        self.assertEqual(response.status_code, 200, response.content)
        return PackOrder.objects.get(order_number=response.json()["order_number"])

    def test_the_invoice_amount_equals_the_package_price(self):
        for package, pesos in (("sale_a", 1388.0), ("sale_b", 1688.0)):
            PackOrder.objects.all().update(payment_status="xendit_expired")
            order = self.place_package(package)
            self.assertEqual((order.package, order.price_centavos), (package, PRICE[package]))
            self.assertEqual(self.invoice_of(order)["amount"], pesos)

    def test_a_sale_order_paid_after_the_window_is_honored(self):
        order = self.place_package("sale_a")
        self.pay_in_fake(order)
        with at(FIRST_AFTER), self.captureOnCommitCallbacks(execute=True):
            response = self.webhook(order, status="PAID")
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertEqual(order.price_centavos, 138800)

    def test_a_paid_amount_that_is_not_the_package_price_is_still_caught(self):
        order = self.place_package("sale_a")
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order, status="PAID", paid_amount=1488.0)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.XENDIT_MISMATCH)

    def test_after_the_window_a_xendit_sale_order_is_refused(self):
        token = self.start()
        with at(FIRST_AFTER):
            response = self.place_xendit(token, package="sale_b")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(PackOrder.objects.count(), 0)


class PackReadTests(XenditPackCase):
    def test_inside_the_window_all_three_are_listed(self):
        with at(INSIDE):
            body = self.get_pack()
        self.assertEqual(body["price_centavos"], 148800)
        self.assertEqual(
            body["packages"],
            [
                {"code": "regular", "item": C.PACKAGES["regular"][1], "price_centavos": 148800, "retail_centavos": None},
                {"code": "sale_a", "item": ITEM_A, "price_centavos": 138800, "retail_centavos": 222000},
                {"code": "sale_b", "item": ITEM_B, "price_centavos": 168800, "retail_centavos": 280000},
            ],
        )
        self.assertEqual(body["sale"], {"open": True, "ends_at": "2027-01-01T00:00:00+08:00"})

    def test_the_last_second_lists_the_sale_and_the_first_after_lists_only_regular(self):
        with at(LAST_SECOND):
            body = self.get_pack()
        self.assertTrue(body["sale"]["open"])
        self.assertEqual(len(body["packages"]), 3)
        with at(FIRST_AFTER):
            body = self.get_pack()
        self.assertFalse(body["sale"]["open"])
        self.assertEqual([p["code"] for p in body["packages"]], ["regular"])
        self.assertEqual(body["price_centavos"], 148800)
