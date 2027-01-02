"""Who needs an activation card (ClickUp z8uq9n2uth; rulings CARD-NOT-FOR-2-BOX-AFTER-256 and
PACK-COUNT-PAID-UNREGISTERED-YES). G is ACTIVATION_CARDS_PACK_LIVE_AT. Made-up cards only."""
from datetime import datetime, timedelta

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.activation_cards import services
from apps.activation_cards.checks import check_activation_cards
from apps.activation_cards.models import ActivationCard
from apps.activation_cards.tests.base import CardCase, load_cards, make_registration, pin_of
from apps.pack import constants as C, offer
from apps.pack.models import PackOrder, PackOrderEvent, SanteRegistration

G = "2027-01-02T20:00:00+08:00"
LIVE = datetime.fromisoformat(G)
SECOND = timedelta(seconds=1)
HOUR = timedelta(hours=1)


def bank(reg, placed, **extra):
    PackOrder.objects.filter(pk=reg.pack_order_id).update(created_at=placed, **extra)


def xendit(reg, paid_at=None, verified_at=None, placed=LIVE - 24 * HOUR, **extra):
    PackOrder.objects.filter(pk=reg.pack_order_id).update(
        payment_method=C.XENDIT, xendit_external_id=f"test-{reg.pk}", created_at=placed, paid_at=paid_at,
        verified_at=verified_at, **extra)


def mismatch(reg, moment):
    event = reg.pack_order.add_event(C.EVENT_XENDIT_MISMATCH, new={"amount": "1000", "currency": "PHP"})
    PackOrderEvent._base_manager.filter(pk=event.pk).update(created_at=moment)


def needs(reg):
    return services.needs_card(SanteRegistration.objects.get(pk=reg.pk))


@override_settings(ACTIVATION_CARDS_PACK_LIVE_AT=G)
class RuleTests(CardCase):
    def reg(self, status="ready_to_register"):
        return make_registration(self.site, status)

    def test_a_canister_order_always_needs_one(self):
        reg = self.reg()
        bank(reg, LIVE + 30 * 24 * HOUR, contents=C.CONTENTS_CANISTER)
        self.assertTrue(needs(reg))

    def test_a_canister_paid_after_the_count_ran_out_still_needs_one(self):
        offer.set_packs(self.site, 0)
        reg = self.reg()
        xendit(reg, paid_at=LIVE + HOUR, verified_at=LIVE + HOUR, contents=C.CONTENTS_CANISTER)
        self.assertTrue(needs(reg))

    def test_two_boxes_paid_while_canisters_are_left_need_none(self):
        offer.set_packs(self.site, 5)
        reg = self.reg()
        bank(reg, LIVE + HOUR)
        self.assertFalse(needs(reg))

    def test_a_bank_transfer_counts_by_when_the_order_was_placed(self):
        reg = self.reg()
        for placed, expected in ((LIVE - SECOND, True), (LIVE, False), (LIVE + SECOND, False)):
            with self.subTest(placed=placed):
                bank(reg, placed)
                self.assertIs(needs(reg), expected)

    def test_xendit_counts_by_when_it_was_paid(self):
        reg = self.reg()
        for paid, expected in ((LIVE - SECOND, True), (LIVE, False), (LIVE + SECOND, False)):
            with self.subTest(paid=paid):
                xendit(reg, paid_at=paid, verified_at=LIVE + HOUR)  # placed a day before G
                self.assertIs(needs(reg), expected)
            with self.subTest(verified_only=paid):
                xendit(reg, verified_at=paid)
                self.assertIs(needs(reg), expected)

    def test_the_same_moment_in_another_zone(self):
        before, at = self.reg(), self.reg()
        bank(before, LIVE - SECOND)
        bank(at, LIVE)
        for value in ("2027-01-02T12:00:00+00:00", "2027-01-02T12:00:00Z", "2027-01-02T04:00:00-08:00"):
            with self.subTest(value=value), override_settings(ACTIVATION_CARDS_PACK_LIVE_AT=value):
                self.assertTrue(needs(before))
                self.assertFalse(needs(at))

    def test_a_transfer_placed_before_and_approved_after_needs_one(self):
        reg = self.reg()
        bank(reg, LIVE - HOUR, verified_at=LIVE + HOUR)
        self.assertTrue(needs(reg))

    def test_a_refused_transfer_never_gets_a_card(self):
        load_cards(self.site, 1)
        reg = self.reg("waiting_for_accept")
        bank(reg, LIVE - HOUR, payment_status=C.REJECTED, verified_at=None)
        self.error(self.start(reg), 409, "wrong_status")
        self.error(self.act(reg, "card/"), 409, "wrong_status")
        self.assertEqual(ActivationCard.objects.get().status, "free")

    def test_money_held_before_g_counts_as_paid_before(self):
        before, after = self.reg(), self.reg()
        for reg in (before, after):
            xendit(reg, paid_at=LIVE + HOUR, verified_at=LIVE + HOUR)  # accepted after G
        mismatch(before, LIVE - SECOND)
        mismatch(after, LIVE)
        self.assertTrue(needs(before))
        self.assertFalse(needs(after))

    def test_an_ordinary_event_before_g_is_not_money_held(self):
        reg = self.reg()
        xendit(reg, paid_at=LIVE + HOUR, verified_at=LIVE + HOUR)  # placed before G, paid after
        event = reg.pack_order.add_event(C.EVENT_PLACED)
        PackOrderEvent._base_manager.filter(pk=event.pk).update(created_at=LIVE - HOUR)
        self.assertFalse(needs(reg))

    def test_without_a_usable_g_everyone_needs_one_and_the_check_fails(self):
        reg = self.reg()
        bank(reg, LIVE + HOUR)
        for value in ("", "  ", "soon", "2027-01-02", "2027-01-02T20:00:00", "2027-13-02T20:00:00+08:00"):
            with self.subTest(value=value), override_settings(ACTIVATION_CARDS_PACK_LIVE_AT=value, PACK_ENABLED=True):
                self.assertTrue(needs(reg))
                self.assertEqual([e.id for e in check_activation_cards(None)], ["activation_cards.E003"])
            with self.subTest(off=value), override_settings(
                    ACTIVATION_CARDS_PACK_LIVE_AT=value, ACTIVATION_CARDS_ENABLED=False):
                self.assertEqual(check_activation_cards(None), [])
        with override_settings(PACK_ENABLED=True):
            self.assertEqual(check_activation_cards(None), [])

    def test_a_returned_order_needs_none(self):
        shipped = {"courier": "lbc", "tracking_number": "LBC1", "shipped_on": LIVE.date(),
                   "shipment_recorded_at": LIVE, "returned_at": LIVE}
        boxes, canister = self.reg(), self.reg()
        bank(boxes, LIVE - HOUR, **shipped)
        bank(canister, LIVE - HOUR, contents=C.CONTENTS_CANISTER, **shipped)
        mismatch(boxes, LIVE - HOUR)
        self.assertFalse(needs(boxes))
        self.assertFalse(needs(canister))
        with override_settings(ACTIVATION_CARDS_PACK_LIVE_AT=""):
            self.assertFalse(needs(boxes))

    def test_a_returned_order_gets_no_card_but_keeps_the_one_it_holds(self):
        load_cards(self.site, 2)
        held, none = self.reg(), self.reg("in_registration")
        bank(held, LIVE - HOUR)
        self.start(held)
        PackOrder.objects.filter(pk__in=[held.pack_order_id, none.pack_order_id]).update(
            courier="lbc", tracking_number="LBC1", shipped_on=LIVE.date(), shipment_recorded_at=LIVE,
            returned_at=LIVE)
        self.error(self.act(none, "card/"), 409, "card_not_needed")
        detail = self.dash_get(f"pack/orders/{held.pack_order.public_id}/").json()["registration"]["activation_card"]
        self.assertEqual((detail["state"], detail["pin"], detail["needed"]), ("held", pin_of(1), False))
        self.assertTrue(self.summary()["held"][0]["needs_decision"])

    def test_switch_off_and_no_g_changes_nothing(self):
        reg = self.reg()
        with override_settings(ACTIVATION_CARDS_ENABLED=False, ACTIVATION_CARDS_PACK_LIVE_AT=""):
            started = self.start(reg)
            self.assertEqual(started.status_code, 200, started.content)
            self.assertNotIn("activation_card", started.json())
            self.assertEqual(self.registered(reg).status_code, 200)


@override_settings(ACTIVATION_CARDS_PACK_LIVE_AT=G)
class NotNeededTests(CardCase):
    NOT_NEEDED = {"state": "none", "card_id": None, "id_number": None, "needed": False,
                  "pin_unreadable": False}

    def boxes(self, status="ready_to_register"):
        reg = make_registration(self.site, status)
        bank(reg, LIVE + HOUR)
        return reg

    def canister(self):
        reg = make_registration(self.site)
        bank(reg, LIVE + HOUR, contents=C.CONTENTS_CANISTER)
        return reg

    def test_start_holds_nothing_and_every_row_says_so(self):
        load_cards(self.site, 2)
        reg = self.boxes()
        self.assertEqual(self.block(self.start(reg)), {**self.NOT_NEEDED, "free_left": 2})
        detail = self.dash_get(f"pack/orders/{reg.pack_order.public_id}/").json()["registration"]
        self.assertEqual(detail["activation_card"], {**self.NOT_NEEDED, "free_left": 2})
        cache.clear()
        listed = self.o("pack/registrations/").json()["registrations"][0]["activation_card"]
        self.assertEqual(listed, {**self.NOT_NEEDED, "free_left": 2})
        self.assertFalse(ActivationCard.objects.exclude(status="free").exists())

    def test_get_a_card_is_refused(self):
        load_cards(self.site, 1)
        reg = self.boxes("in_registration")
        self.error(self.act(reg, "card/"), 409, "card_not_needed")
        self.error(self.o(f"pack/registrations/{reg.member.public_id}/card/"), 409, "card_not_needed")
        self.assertEqual(ActivationCard.objects.get().status, "free")

    def test_mark_registered_works_with_or_without_the_tick(self):
        for extra in ({}, {"without_card": True}, {"without_card": False}):
            with self.subTest(extra=extra):
                reg = self.boxes()
                self.start(reg)
                done = self.registered(reg, **extra)
                self.assertEqual(self.block(done)["state"], "none")
                self.assertEqual(done.json()["status"], "registered")

    def test_a_held_or_used_card_wins_over_the_rule(self):
        load_cards(self.site, 3)
        reg = self.canister()
        self.start(reg)
        bank(reg, LIVE + HOUR, contents="")  # held already; the rule now says no
        detail = self.dash_get(f"pack/orders/{reg.pack_order.public_id}/").json()["registration"]["activation_card"]
        self.assertEqual((detail["state"], detail["pin"], detail["needed"]), ("held", pin_of(1), False))
        self.error(self.act(reg, "card/"), 409, "card_held")
        body = self.error(self.registered(reg, without_card=True), 422, "invalid_success")
        self.assertIn("without_card", body["fields"])
        block = self.block(self.registered(reg))
        self.assertEqual((block["state"], block["id_number"]), ("used", "TEST-0001"))

    def set_aside(self, reg):
        """Both routes' "does not work" on the held card: set aside, no replacement and no PIN."""
        shown = {"card_id": self.card(1).public_id, "confirm": True}
        for send in (lambda: self.act(reg, "card/not-working/", shown),
                     lambda: self.o(f"pack/registrations/{reg.member.public_id}/card/not-working/", **shown)):
            ActivationCard.objects.filter(pk=self.card(1).pk).update(status="held", registration=reg)
            cache.clear()
            response = send()
            self.assertEqual(self.block(response), {**self.NOT_NEEDED, "free_left": 1})
            self.assertNotIn("TESTPIN", response.content.decode())
            self.assertEqual((self.card(1).status, self.card(2).status), ("not_working", "free"))

    def test_no_replacement_when_the_rule_no_longer_calls_for_a_card(self):
        load_cards(self.site, 2)
        reg = self.canister()
        self.start(reg)
        bank(reg, LIVE + HOUR, contents="")
        self.set_aside(reg)

    def test_no_replacement_for_a_returned_order(self):
        load_cards(self.site, 2)
        reg = self.canister()
        self.start(reg)
        PackOrder.objects.filter(pk=reg.pack_order_id).update(
            courier="lbc", tracking_number="LBC1", shipped_on=LIVE.date(), shipment_recorded_at=LIVE,
            returned_at=LIVE)
        self.set_aside(reg)

    def test_the_list_costs_the_same_queries_for_any_number_of_rows(self):
        def count():
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                response = self.dash_get("pack/registrations/?filter=all")
            self.assertEqual(response.status_code, 200, response.content)
            mine = [q for q in queries if "pack_packorderevent" in q["sql"] or "activation_cards_" in q["sql"]]
            return len(mine), response.json()["registrations"]

        self.boxes()
        one, _ = count()
        for _ in range(3):
            self.boxes()
        mismatch(self.boxes(), LIVE - HOUR)
        many, rows = count()
        self.assertEqual(many, one)
        self.assertEqual(sorted(r["activation_card"]["needed"] for r in rows), [False, False, False, False, True])
