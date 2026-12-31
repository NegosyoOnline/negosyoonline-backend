"""The January canister offer (ClickUp z8uq9mywgt, APPROVED DESIGN 2026-12-31): one canister and a free
shaker at P1,488 while the site's stocked count lasts, then the 2-box pack again. The offer clock is patched
(apps.pack.constants.sale_clock); no sleeps, no network."""
import threading
import time
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock, skipUnless
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.members import api_member_sales, overview
from apps.members.models import Member
from apps.members.tests.test_concurrency import run_together
from apps.pack import api_owner, constants as C, dashboard, jnt_export, offer, panels, placement, prospects, resolution, review, xendit
from apps.pack.models import PackOrder, PackOrderEvent, PackVisit
from apps.pack.tests.base import PackTestCase
from apps.pack.tests.owner_base import make_order
from apps.pack.tests import test_concurrency
from apps.pack.tests.xendit_base import XenditPackCase
from apps.shop.models import ShopCampaignStock
from apps.sites.tests.base import make_account, make_site

MANILA = ZoneInfo("Asia/Manila")
LAST_SECOND = datetime(2026, 12, 31, 23, 59, 59, tzinfo=MANILA)
FIRST_SECOND = datetime(2027, 1, 1, 0, 0, 0, tzinfo=MANILA)
CANISTER = "canister_shaker"
CANISTER_ITEM = "Santé Membership Package · 1 Canister with Stevia (200g) + FREE Shaker"
BOXES_ITEM = "Santé Membership Package · 2 Boxes With Stevia, 20 Sachets"
SECOND = {"mobile": "09170000002", "email": "juan@buyer.test"}


def at(moment):
    return mock.patch("apps.pack.constants.sale_clock", return_value=moment)


class OfferMixin:
    def stock(self, units, site=None):
        offer.set_packs(site or self.site, units)

    def left(self):
        return offer.packs_left(self.site)

    def kinds(self, order):
        return list(order.events.filter(kind__startswith="pack_canister").order_by("pk").values_list("kind", flat=True))


class OfferPlaceTests(OfferMixin, XenditPackCase):
    def buy(self, contents=CANISTER, funnel=None, submit_key="key-1", token=None, **buyer):
        token = token or self.start(**buyer)
        fields = {"submit_key": submit_key}
        if contents is not None:
            fields["contents"] = contents
        if funnel is not None:
            fields["funnel"] = funnel
        with self.captureOnCommitCallbacks(execute=True):
            return token, self.place(token, **fields)

    def assert_changed(self, token, response):
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "offer_changed")
        self.assertIsNone(self.token_row(token).order_ref)
        self.assertTrue(self.token_row(token).pending_contact)

    def test_the_offer_starts_at_midnight_and_needs_a_count(self):
        boxes = {"code": "regular", "item": BOXES_ITEM, "price_centavos": 148800, "retail_centavos": None}
        for moment, units, contents in (
            (LAST_SECOND, 5, "boxes"), (FIRST_SECOND, None, "boxes"), (FIRST_SECOND, 0, "boxes"),
            (FIRST_SECOND, 1, CANISTER),
        ):
            ShopCampaignStock.objects.all().delete()
            if units is not None:
                self.stock(units)
            with at(moment):
                body = self.get_pack()
            self.assertEqual(body["contents"], contents, (moment, units))
            regular = body["packages"][0]
            if contents == CANISTER:
                self.assertEqual(body["packages"], [
                    {"code": "regular", "item": CANISTER_ITEM, "price_centavos": 148800, "retail_centavos": 280000}])
            else:
                self.assertEqual(regular, boxes)
            self.assertEqual(body["sale"]["open"], moment == LAST_SECOND)
            self.assertNotIn("units", str(body))

    def test_one_left_is_sold_once_and_then_the_boxes_again(self):
        self.stock(1)
        with at(FIRST_SECOND):
            _, first = self.buy()
            self.assertEqual(first.status_code, 200, first.content)
            order = PackOrder.objects.get()
            self.assertEqual((order.contents, order.package, order.price_centavos), (CANISTER, "regular", 148800))
            self.assertEqual(self.left(), 0)
            self.assertEqual(self.get_pack()["contents"], "boxes")
            token, second = self.buy(**SECOND)  # the second buyer for the last one
            self.assert_changed(token, second)
            self.assertEqual(PackOrder.objects.count(), 1)
            self.assertEqual(len(self.proof_files()), 1)
            _, again = self.buy(contents="boxes", token=token)  # reviewed, then buys what is shown
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(PackOrder.objects.latest("pk").contents, "")
        self.assertEqual(self.left(), 0)

    def test_shown_boxes_while_the_canister_is_on_offer_is_refused(self):
        self.stock(1)
        with at(FIRST_SECOND):
            token, response = self.buy(contents="boxes")
        self.assert_changed(token, response)
        self.assertEqual((PackOrder.objects.count(), self.left(), self.proof_files()), (0, 1, []))

    def test_shown_canister_before_january_is_refused(self):
        self.stock(1)
        with at(LAST_SECOND):
            token, response = self.buy()
        self.assert_changed(token, response)
        self.assertEqual(self.left(), 1)

    def test_an_old_page_that_says_nothing_gets_boxes_and_takes_nothing(self):
        self.stock(1)
        with at(FIRST_SECOND):
            _, response = self.buy(contents=None)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual((order.contents, order.funnel, self.left()), ("", "", 1))

    def test_a_replay_takes_nothing_more_even_after_the_last_one_is_gone(self):
        self.stock(2)
        with at(FIRST_SECOND):
            token, _ = self.buy()
            self.stock(0)
            _, again = self.buy(token=token)
        self.assertTrue(again.json()["replay"], again.content)
        self.assertEqual((self.left(), PackOrder.objects.count()), (0, 1))

    def test_a_refused_placement_takes_nothing(self):
        self.stock(1)
        token = self.start()
        with at(FIRST_SECOND):
            used = self.place(token, contents=CANISTER, account_id="nope")
        self.assertNotEqual(used.status_code, 200)
        with at(FIRST_SECOND), mock.patch("apps.pack.records.write_enrollment", side_effect=RuntimeError("boom")):
            failed = self.place(token, contents=CANISTER)  # a failure after the take rolls it back
        self.assertEqual(failed.status_code, 500)
        self.assertEqual((self.left(), PackOrder.objects.count()), (1, 0))

    def test_both_funnels_share_the_count_and_are_stored(self):
        self.stock(2)
        with at(FIRST_SECOND):
            self.buy(funnel="upgrade_sale")
            self.buy(funnel="pack_page", **SECOND)
        self.assertEqual(sorted(PackOrder.objects.values_list("funnel", "contents")),
                         [("pack_page", CANISTER), ("upgrade_sale", CANISTER)])
        self.assertEqual(self.left(), 0)

    def test_an_unknown_funnel_is_stored_blank(self):
        _, response = self.buy(contents=None, funnel="christmas")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PackOrder.objects.get().funnel, "")

    def test_the_reports_read_the_orders_funnel_first(self):
        self.buy(contents=None, funnel="upgrade_sale")
        order = PackOrder.objects.get()
        PackVisit.objects.create(site=self.site, visitor_ref="v" * 20, order=order, funnel="pack_page")
        self.assertEqual(prospects.order_rows(self.site)[0]["source"], "upgrade_sale")
        PackOrder.objects.update(funnel="pack_page", package="sale_a", price_centavos=138800)
        self.assertEqual(prospects.order_rows(self.site)[0]["source"], "pack_page")
        PackOrder.objects.update(funnel="")
        self.assertEqual(prospects.order_rows(self.site)[0]["source"], "upgrade_sale")

    def test_the_order_answers_its_own_contents_after_the_offer_is_over(self):
        self.stock(1)
        with at(FIRST_SECOND):
            token, _ = self.buy()
        state = self.onboarding("onboarding/state/", token).json()
        self.assertEqual((state["item"], state["contents"]), (CANISTER_ITEM, CANISTER))

    def owner_source(self, order):
        order.refresh_from_db()
        return api_owner.order_source(order, order.member, self.site.owner_member)

    def test_an_order_with_a_funnel_and_no_visit_shows_it(self):
        self.buy(contents=None, funnel="upgrade_sale")
        order = PackOrder.objects.get()
        self.assertFalse(order.visits.exists())
        source = self.owner_source(order)
        self.assertEqual((source["kind"], source["funnel"], source["label"]),
                         ("funnel", "Upgrade Sale", "Funnel, Upgrade Sale"))
        order.add_event(C.EVENT_AFFILIATE_UPGRADED, actor_type="member")
        source = self.owner_source(order)
        self.assertEqual((source["kind"], source["funnel"], source["label"]),
                         ("logged_in", "Upgrade Sale", "Logged-in member, Upgrade Sale"))
        PackOrder.objects.update(funnel="")  # neither a visit nor a funnel: as before
        order.events.filter(kind=C.EVENT_AFFILIATE_UPGRADED)._raw_delete(order._state.db)
        source = self.owner_source(order)
        self.assertEqual((source["kind"], source["funnel"], source["label"]),
                         ("not_recorded", "", "Source not recorded"))

    def test_a_funnel_without_a_visit_keeps_the_store_owner_fallback(self):
        self.buy(contents=None, funnel="pack_page")
        order = PackOrder.objects.get()
        owner = order.member
        order.member.referred_by = owner
        source = api_owner.order_source(order, order.member, owner)
        self.assertEqual((source["kind"], source["funnel"], source["sponsor"]),
                         ("store_owner", "Membership Pack page", owner))

    def test_the_owner_source_follows_the_designed_funnel_order(self):
        self.buy(contents=None)
        order = PackOrder.objects.get()
        PackVisit.objects.create(site=self.site, visitor_ref="v" * 20, order=order, funnel="pack_page")
        self.assertEqual(self.owner_source(order)["funnel"], "Membership Pack page")
        PackOrder.objects.update(package="sale_a", price_centavos=138800)
        self.assertEqual(self.owner_source(order)["funnel"], "Upgrade Sale")
        PackOrder.objects.update(funnel="pack_page")
        self.assertEqual(self.owner_source(order)["funnel"], "Membership Pack page")

    def test_every_reader_names_the_orders_own_contents(self):
        with at(LAST_SECOND):
            self.buy(contents=None)
        self.stock(1)
        with at(FIRST_SECOND):
            self.buy(**SECOND)
        boxes, canister = PackOrder.objects.order_by("pk")
        for order, item, word in ((boxes, BOXES_ITEM, "boxes"), (canister, CANISTER_ITEM, CANISTER)):
            row = api_owner.row(order)
            self.assertEqual((row["item"], row["contents"]), (item, word))
            panel = panels.pack_panel(order.member)
            self.assertEqual((panel["item"], panel["contents"]), (item, word))
            (card,) = dashboard.my_orders(order.member)["cards"]
            self.assertEqual((card["item_lines"], card["contents"]), ([{"qty": 1, "name": item}], word))
            self.assertEqual(api_member_sales._row(order)["contents"], word)
        PackOrder.objects.update(payment_status=C.VERIFIED, verified_at=timezone.now())
        top = overview.overview_kpis(self.site)["top_products"]["items"]
        self.assertEqual(sorted((i["name"], i["units"]) for i in top), [(CANISTER_ITEM, 1), (BOXES_ITEM, 1)])

    # -- giving back --------------------------------------------------------------------------------

    def xendit_buy(self, units=1):
        self.stock(units)
        token = self.start()
        with at(FIRST_SECOND), self.captureOnCommitCallbacks(execute=True):
            response = self.place_xendit(token, contents=CANISTER)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get(order_number=response.json()["order_number"])
        self.assertEqual((order.contents, self.left()), (CANISTER, units - 1))
        return order

    def send(self, order, status):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.webhook(order, status)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()

    def test_an_expired_invoice_gives_it_back_once(self):
        order = self.xendit_buy()
        self.send(order, "EXPIRED")
        self.send(order, "EXPIRED")
        self.assertEqual((order.payment_status, self.left()), (C.XENDIT_EXPIRED, 1))
        self.assertFalse(offer.give_back(order))
        self.assertEqual(self.kinds(order), [offer.EVENT_RETURNED])

    def test_the_overdue_run_gives_it_back_once(self):
        order = self.xendit_buy()
        later = timezone.now() + timedelta(days=3)
        for _ in range(2):
            xendit.expire_overdue(self.site, order.xendit_external_id, later)
        self.assertEqual(self.left(), 1)

    def test_an_order_with_no_invoice_gives_it_back_once(self):
        order = self.xendit_buy()
        PackOrder.objects.filter(pk=order.pk).update(xendit_invoice_id="", xendit_invoice_url="")
        for _ in range(2):
            xendit.handle_invoiceless(self.site, order.xendit_external_id, None)
        self.assertEqual(self.left(), 1)

    def test_a_late_payment_takes_one_again_and_keeps_its_contents(self):
        order = self.xendit_buy(units=2)
        self.send(order, "EXPIRED")
        self.assertEqual(self.left(), 2)
        self.send(order, "PAID")
        self.assertEqual((order.payment_status, order.contents, self.left()), (C.VERIFIED, CANISTER, 1))
        self.send(order, "PAID")
        self.assertEqual(self.left(), 1)
        self.assertEqual(self.kinds(order), [offer.EVENT_RETURNED, offer.EVENT_RETAKEN])

    def test_a_late_payment_with_none_left_stays_at_zero_and_never_gives_back_what_it_did_not_take(self):
        order = self.xendit_buy()
        self.send(order, "EXPIRED")
        self.stock(0)
        with self.assertLogs("apps.pack.offer", "WARNING"):
            self.send(order, "PAID")
        self.assertEqual((order.payment_status, order.contents, self.left()), (C.VERIFIED, CANISTER, 0))
        self.assertFalse(offer.give_back(order))
        self.assertEqual(self.left(), 0)

    def test_a_late_wrong_amount_takes_one_again_and_closing_it_gives_it_back_once(self):
        order = self.xendit_buy()
        self.send(order, "EXPIRED")
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order, "PAID", amount=1000, paid_amount=1000)
        order.refresh_from_db()
        self.assertEqual((order.payment_status, self.left()), (C.XENDIT_MISMATCH, 0))
        resolution.close(
            self.site.account, self.site, order.public_id, state_version=order.state_version, outcome="refunded",
            xendit_reference="refund-1", reason="Refunded in Xendit.")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, self.left()), (C.XENDIT_CLOSED, 1))
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order, "PAID")  # money after the close changes nothing on the order
        self.assertEqual(self.left(), 1)

    def held_late_payment(self, **webhook):
        """An expired order paid after the last one was gone, held for the Subscriber; then one is stocked."""
        order = self.xendit_buy()
        self.send(order, "EXPIRED")
        self.stock(0)
        if not webhook:  # someone else took the buyer's mobile meanwhile
            Member.objects.create(
                site=self.site, full_name="Other", mobile=order.buyer_mobile, email="other@buyer.test",
                mobile_state="verified", email_state="verified")
        with self.assertLogs("apps.pack.offer", "WARNING"), self.captureOnCommitCallbacks(execute=True):
            self.webhook(order, "PAID", **webhook)
        order.refresh_from_db()
        self.assertEqual((order.payment_status, offer.holds(order)), (C.XENDIT_MISMATCH, False))
        self.stock(1)
        return order

    def assert_taken_again(self, order):
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.contents, self.left()), (C.VERIFIED, CANISTER, 0))
        self.assertEqual(self.kinds(order), [offer.EVENT_RETURNED, offer.EVENT_RETAKEN])

    def test_the_owners_accept_takes_one_again(self):
        order = self.held_late_payment(amount=1000, paid_amount=1000)
        with self.captureOnCommitCallbacks(execute=True):
            resolution.accept(self.site.account, self.site, order.public_id, state_version=order.state_version,
                              reason="Kept the payment.")
        self.assert_taken_again(order)

    def test_a_contact_fix_takes_one_again(self):
        order = self.held_late_payment()
        with self.captureOnCommitCallbacks(execute=True):
            resolution.fix_contact(self.site.account, self.site, order.public_id, state_version=order.state_version,
                                   reason="New number from the buyer.", new_mobile="09170000009")
        self.assert_taken_again(order)

    def test_a_rejected_proof_keeps_it(self):
        self.stock(1)
        with at(FIRST_SECOND):
            self.buy()
        order = PackOrder.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            review.reject(self.site.account, self.site, order.pk, state_version=order.state_version,
                          reason_code="payment_not_found")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, self.left(), offer.holds(order)), (C.REJECTED, 0, True))

    @override_settings(APP_ENVIRONMENT="staging")
    def test_deleting_a_test_order_gives_it_back_and_a_dry_run_does_not(self):
        self.stock(1)
        with at(FIRST_SECOND):
            self.buy()
        order = PackOrder.objects.get()
        args = ["pack_delete_test_order", "--site", self.site.public_id, "--order", order.order_number]
        call_command(*args, stdout=StringIO())
        self.assertEqual(self.left(), 0)
        out = StringIO()
        call_command(*args, "--apply", stdout=out)
        self.assertIn('"pack_canisters_returned": 1', out.getvalue())
        self.assertEqual((self.left(), PackOrder.objects.count()), (1, 0))

    @override_settings(APP_ENVIRONMENT="staging")
    def test_deleting_an_expired_test_order_does_not_give_it_back_twice(self):
        order = self.xendit_buy()
        self.send(order, "EXPIRED")
        call_command("pack_delete_test_order", "--site", self.site.public_id, "--order", order.order_number,
                     "--apply", stdout=StringIO())
        self.assertEqual(self.left(), 1)


class OfferReaderTests(OfferMixin, PackTestCase):
    def test_old_orders_read_exactly_as_before(self):
        self.assertEqual(C.item_of("regular"), BOXES_ITEM)
        self.assertEqual(C.item_of("regular", ""), BOXES_ITEM)
        self.assertEqual(C.item_of("sale_a", ""), "Package A · 3 Boxes Santé Barley 10's")
        self.assertEqual(C.item_of("sale_b", ""), "Package B · 1 Canister with Stevia")

    def test_the_jnt_remarks_follow_the_orders_contents(self):
        plain = make_order(self.site, status=C.VERIFIED, form=True)[0]
        canister = make_order(self.site, status=C.VERIFIED, form=True)[0]
        PackOrder.objects.filter(pk=canister.pk).update(contents=CANISTER)
        remarks = sorted(str(cell) for row in jnt_export.pack_rows(self.site) for cell in row if "SMP9" in str(cell))
        self.assertEqual(remarks, sorted([
            f"{plain.order_number} - Sante Membership Package Regular",
            f"{canister.order_number} - Sante Membership Package 1 Canister + 1 Shaker",
        ]))

    def test_the_command_prints_and_sets_only_with_apply(self):
        paid = make_order(self.site, status=C.VERIFIED)[0]
        PackOrder.objects.filter(pk=paid.pk).update(contents=CANISTER)
        b = make_order(self.site, status=C.VERIFIED)[0]
        PackOrder.objects.filter(pk=b.pk).update(package="sale_b", price_centavos=168800)
        make_order(self.site, status=C.VERIFIED)
        make_order(self.site, status=C.VERIFIED, form=True)  # registered: not counted
        waiting = make_order(self.site)[0]
        PackOrder.objects.filter(pk=waiting.pk).update(contents=CANISTER)

        def run(*flags):
            out = StringIO()
            call_command("pack_canister_stock", "--site", self.site.public_id, *flags, stdout=out)
            return out.getvalue()

        out = run("--set", "40")
        self.assertIn("Canister packs left: 0 -> 40", out)
        self.assertIn("with a canister: 2 (canister + shaker 1, Package B 1)", out)
        self.assertIn("not registered yet, other: 1", out)
        self.assertIn("hold a canister: 1", out)
        self.assertIn("Dry run", out)
        self.assertEqual(self.left(), 0)
        run("--set", "40", "--apply")
        self.assertEqual(self.left(), 40)
        self.assertEqual(offer.packs_left(self.other_site), 0)
        self.assertIn("Canister packs left: 40", run())
        for flags in (("--set", "-1"), ("--apply",)):
            with self.assertRaises(CommandError):
                run(*flags)


    def stock_command(self, *flags):
        out = StringIO()
        call_command("pack_canister_stock", "--site", self.site.public_id, *flags, stdout=out)
        return out.getvalue()

    def test_the_command_counts_paid_orders_under_review(self):
        for package, contents in (("regular", CANISTER), ("sale_b", ""), ("regular", "")):
            order = make_order(self.site, status=C.XENDIT_MISMATCH)[0]
            PackOrder.objects.filter(pk=order.pk).update(
                package=package, contents=contents, price_centavos=C.price_of(package))
        out = self.stock_command()
        self.assertIn("with a canister: 2 (canister + shaker 1, Package B 1)", out)
        self.assertIn("not registered yet, other: 1", out)
        self.assertIn("holding no canister: 0", out)

    def test_the_command_names_paid_canister_orders_that_hold_none(self):
        numbers = []
        for status, form in ((C.VERIFIED, False), (C.XENDIT_MISMATCH, False), (C.VERIFIED, True), (C.XENDIT_EXPIRED, False)):
            order = make_order(self.site, status=status, form=form)[0]
            PackOrder.objects.filter(pk=order.pk).update(contents=CANISTER)
            order.add_event(offer.EVENT_RETURNED)
            numbers.append(order.order_number)
        returned = make_order(self.site, status=C.VERIFIED, shipped=True)[0]
        PackOrder.objects.filter(pk=returned.pk).update(contents=CANISTER, returned_at=timezone.now())
        returned.add_event(offer.EVENT_RETURNED)
        holding = make_order(self.site, status=C.VERIFIED)[0]
        PackOrder.objects.filter(pk=holding.pk).update(contents=CANISTER)
        out = self.stock_command()
        self.assertIn(f"holding no canister: 3 ({', '.join(numbers[:3])})", out)

    def test_expect_refuses_a_changed_count_and_writes_nothing(self):
        with self.assertRaises(CommandError):
            self.stock_command("--set", "40", "--apply", "--expect", "5")
        self.assertFalse(ShopCampaignStock.objects.exists())
        self.stock_command("--set", "40", "--apply", "--expect", "0")
        self.assertEqual(self.left(), 40)
        for flags in (("--set", "10"), ("--set", "10", "--apply"), ()):
            with self.assertRaises(CommandError):
                self.stock_command(*flags, "--expect", "41")
        self.assertEqual(self.left(), 40)
        self.stock_command("--set", "10", "--apply", "--expect", "40")
        self.assertEqual(self.left(), 10)


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(
    PACK_ENABLED=True, MEMBERS_ENABLED=True, SANTE_AGREEMENT_ENABLED=True, PAYMENT_METHODS_ENABLED=True,
    BILLING_ENABLED=True,
)
class OfferConcurrencyTests(TransactionTestCase):
    setUp = test_concurrency.PackConcurrencyTests.setUp
    token, data = test_concurrency.PackConcurrencyTests.token, test_concurrency.PackConcurrencyTests.data

    def test_two_buyers_for_the_last_one_at_once(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.pack.tests.base import PNG
        from apps.sites.models import Site

        offer.set_packs(self.site, 1)
        buyers = [self.token("09171234567", "maria@buyer.test"), self.token("09170000002", "juan@buyer.test")]

        def buy(token, raw):
            return placement.place_pack_order(
                Site.objects.get(pk=self.site.pk), token, raw, submit_key="k", data=self.data(),
                upload=SimpleUploadedFile("p.png", PNG, content_type="image/png"), contents=CANISTER)

        with at(FIRST_SECOND):
            results = run_together(*[lambda b=b: buy(*b) for b in buyers])
        self.assertEqual(sum(isinstance(r, placement.Placed) for r in results), 1, results)
        self.assertEqual([getattr(r, "code", "") for r in results if not isinstance(r, placement.Placed)],
                         ["offer_changed"])
        self.assertEqual((PackOrder.objects.count(), offer.packs_left(self.site)), (1, 0))
        cache.clear()

    def test_expect_is_compared_under_the_row_lock(self):
        offer.set_packs(self.site, 5)
        taken, errors = threading.Event(), []

        def sell():  # takes one and keeps its transaction open while the command starts
            with transaction.atomic():
                offer.take(self.site)
                taken.set()
                time.sleep(1)
            connection.close()

        seller = threading.Thread(target=sell)
        seller.start()
        self.assertTrue(taken.wait(10))
        try:
            call_command("pack_canister_stock", "--site", self.site.public_id, "--set", "40", "--apply",
                         "--expect", "5", stdout=StringIO())
        except CommandError as exc:
            errors.append(str(exc))
        seller.join()
        self.assertEqual(len(errors), 1)
        self.assertEqual(offer.packs_left(self.site), 4)


class OfferMigrationTests(TransactionTestCase):
    """pack 0017 -> 0018 and back. The old shape still inserts on the new schema (database defaults), so
    running code and a rolled-back release keep working."""

    def migrate(self, target):
        MigrationExecutor(connection).migrate([("pack", target)])

    def old_model(self):
        state = MigrationExecutor(connection).loader.project_state([("pack", "0017_payment_resolution")])
        return state.apps.get_model("pack", "PackOrder")

    def test_forwards_and_backwards(self):
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        site = make_site(make_account())
        row = dict(price_centavos=148800, buyer_name="Maria", payment_method="xendit",
                   payment_status="xendit_expired")

        def insert(n):
            self.old_model().objects.create(
                site_id=site.pk, order_number=f"SMP0000{n}", idempotency_key=f"k{n}", public_id=f"pko_mig{n}",
                xendit_external_id=f"np-mig-{n}", **row)

        self.migrate("0017_payment_resolution")
        insert(1)
        self.migrate("0018_packorder_contents_packorder_funnel")
        insert(2)  # the old code, on the new columns
        self.assertEqual(sorted(PackOrder.objects.values_list("order_number", "contents", "funnel")),
                         [("SMP00001", "", ""), ("SMP00002", "", "")])
        self.migrate("0017_payment_resolution")
        self.assertEqual(self.old_model().objects.count(), 2)
        self.migrate("0018_packorder_contents_packorder_funnel")
