"""The fixes of security review 2 (ClickUp z8uq9n2uth). Made-up cards only."""
from unittest import mock

from cryptography.fernet import Fernet
from django.core.cache import cache
from django.test import override_settings

from apps.activation_cards import services
from apps.activation_cards.models import ActivationCard
from apps.activation_cards.tests.base import CardCase, load_cards, make_registration, pin_of
from apps.lifecycle import dry_run
from apps.pack.models import SanteRegistration

HELD_MESSAGE = "A card is held for this buyer. Mark this buyer as registered in the Santé Dashboard."
UNREADABLE = "The card PINs cannot be read right now. Tell support."


def other_key():
    return override_settings(PAYMENT_CREDENTIALS_KEY=Fernet.generate_key().decode())


class ShownCardTests(CardCase):
    """Mark registered names the card on the screen."""

    def in_registration(self):
        load_cards(self.site, 3)
        reg = make_registration(self.site)
        self.start(reg)
        return reg

    def refused(self, response, reg, message=services.STALE_MESSAGE):
        self.assertEqual(self.error(response, 409, "stale")["message"], message)
        reg.refresh_from_db()
        self.assertEqual(reg.status, "in_registration")
        self.assertFalse(ActivationCard.objects.filter(status="used").exists())

    def test_the_card_another_screen_replaced_is_never_used(self):
        reg = self.in_registration()
        shown = self.card(1).public_id
        self.act(reg, "card/not-working/", {"card_id": shown, "confirm": True})
        self.refused(self.registered(reg, card_id=shown), reg)
        self.assertEqual((self.card(1).status, self.card(2).status), ("not_working", "held"))

    def test_a_missing_or_unknown_card_id_is_refused(self):
        reg = self.in_registration()
        for missing in (None, ""):
            self.refused(self.registered(reg, card_id=missing), reg, HELD_MESSAGE)
        self.refused(self.registered(reg, card_id=None, without_card=True), reg, HELD_MESSAGE)
        reg.refresh_from_db()
        self.refused(self.act(reg, "registered/", {"state_version": reg.state_version}), reg, HELD_MESSAGE)
        self.refused(self.registered(reg, card_id=self.card(2).public_id), reg)

    def test_a_card_id_with_no_card_held_is_refused(self):
        reg = self.in_registration()
        shown = self.card(1).public_id
        self.act(reg, "card/put-back/", {"card_id": shown, "confirm": True})
        self.refused(self.registered(reg, card_id=shown, without_card=True), reg)
        self.assertEqual(self.registered(reg, without_card=True).status_code, 200)

    def test_the_sante_dashboard_sends_it_too(self):
        reg = self.in_registration()
        reg.refresh_from_db()
        tail = f"pack/registrations/{reg.member.public_id}/registered/"
        self.refused(self.o(tail, state_version=reg.state_version), reg, HELD_MESSAGE)
        done = self.o(tail, state_version=reg.state_version, card_id=self.card(1).public_id)
        self.assertEqual(self.block(done)["state"], "used")

    def test_switch_off_ignores_it(self):
        reg = make_registration(self.site, "in_registration")
        with override_settings(ACTIVATION_CARDS_ENABLED=False):
            self.assertEqual(self.registered(reg, card_id="acd_anything").status_code, 200)

    def test_the_missing_tick_says_why_in_the_main_message(self):
        reg = make_registration(self.site, "in_registration")
        body = self.error(self.registered(reg), 422, "invalid_success")
        self.assertEqual(body["message"], body["fields"]["without_card"][0])
        self.assertIn("without a card from the list", body["message"])


class UnreadablePinTests(CardCase):
    def test_start_holds_none_and_get_a_card_says_why(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site)
        with other_key():
            block = self.block(self.start(reg))
            self.assertEqual((block["state"], block["pin_unreadable"]), ("none", False))
            self.assertEqual(self.error(self.act(reg, "card/"), 409, "card_unreadable")["message"], UNREADABLE)
        self.assertEqual(self.card(1).status, "free")

    def test_a_card_with_an_erased_pin_is_not_held(self):
        load_cards(self.site, 1)
        ActivationCard.objects.update(pin_encrypted="")
        self.assertEqual(self.block(self.start(make_registration(self.site)))["state"], "none")

    def test_no_free_card_is_not_an_unreadable_one(self):
        reg = make_registration(self.site, "in_registration")
        self.assertEqual(self.block(self.act(reg, "card/"))["state"], "none")

    def test_a_held_card_that_cannot_be_read_is_flagged_and_never_used(self):
        load_cards(self.site, 2)
        reg = make_registration(self.site)
        self.start(reg)
        url = f"pack/orders/{reg.pack_order.public_id}/"
        with other_key():
            block = self.dash_get(url).json()["registration"]["activation_card"]
            self.assertEqual((block["state"], block["pin"], block["pin_unreadable"]), ("held", None, True))
            row = self.dash_get("pack/registrations/").json()["registrations"][0]["activation_card"]
            self.assertEqual((row["pin_unreadable"], "pin" in row), (False, False))
            refused = self.registered(reg)
            self.error(refused, 409, "card_unreadable")
            self.assertEqual(refused.json()["error"]["message"],
                             "The PIN of this card cannot be read. If this card was already typed at Santé, "
                             "press This card does not work. If not, press Put this card back.")
            self.assertEqual(self.card(1).status, "held")
            changed = self.act(reg, "card/not-working/", {"card_id": self.card(1).public_id, "confirm": True})
            self.assertEqual(self.block(changed)["state"], "none")
        self.assertEqual((self.card(1).status, self.card(2).status), ("not_working", "free"))

    def test_putting_it_back_lets_the_registration_finish(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site)
        self.start(reg)
        with other_key():
            self.act(reg, "card/put-back/", {"card_id": self.card(1).public_id, "confirm": True})
            self.assertEqual(self.registered(reg, without_card=True).status_code, 200)

    def test_a_readable_card_says_so(self):
        load_cards(self.site, 1)
        block = self.block(self.start(make_registration(self.site)))
        self.assertEqual((block["pin"], block["pin_unreadable"]), (pin_of(1), False))


class StoreBoundaryTests(CardCase):
    def test_another_stores_cards_are_in_no_count_or_list(self):
        other = self.other_site()[1]
        load_cards(other, 3, start=100)
        theirs = make_registration(other)
        services.on_start(theirs, actor=("subscriber", 2, "ben@example.test"))
        ActivationCard.objects.filter(site=other, id_number="TEST-0101").update(status="not_working")
        load_cards(self.site, 1)
        self.assertEqual(services.free_count(self.site), 1)
        self.assertEqual(services.free_count(other), 1)
        summary = self.summary()
        self.assertEqual(summary["counts"], {"free": 1, "held": 0, "used": 0, "not_working": 0})
        self.assertEqual((summary["held"], summary["not_working"]), ([], []))
        self.assertNotIn(theirs.member.full_name, str(summary))
        self.assertEqual(self.block(self.start(make_registration(self.site)))["free_left"], 0)

    def test_get_a_card_is_under_the_write_limit(self):
        load_cards(self.site, 2)
        first, second = (make_registration(self.site, "in_registration") for _ in range(2))
        cache.clear()
        with mock.patch("apps.pack.api_owner.WRITE_LIMIT", ("pack-write-acct", 1, 600)):
            self.assertEqual(self.post(self.url(f"registrations/{first.member.public_id}/card/"), {}).status_code, 200)
            self.assertEqual(self.post(self.url(f"registrations/{second.member.public_id}/card/"), {}).status_code, 429)

    def test_not_working_put_back_and_restore_are_under_the_write_limit(self):
        load_cards(self.site, 4)
        regs = [make_registration(self.site) for _ in range(3)]
        for reg in regs:
            self.start(reg)
            SanteRegistration.objects.filter(pk=reg.pk).update(status="in_registration")

        def held(n):
            card = self.card(n)
            return (self.url(f"registrations/{card.registration.member.public_id}/card/"),
                    {"card_id": card.public_id, "confirm": True})

        def twice(first, second):
            cache.clear()
            with mock.patch("apps.pack.api_owner.WRITE_LIMIT", ("pack-write-acct", 1, 600)):
                self.assertEqual(self.post(*first).status_code, 200)
                self.assertEqual(self.post(*second).status_code, 429)

        (url1, body1), (url2, body2) = held(1), held(2)
        with self.subTest("not-working"):
            twice((url1 + "not-working/", body1), (url2 + "not-working/", body2))
        url3, body3 = held(3)
        with self.subTest("put-back"):
            twice((url2 + "put-back/", body2), (url3 + "put-back/", body3))
        url3, body3 = held(3)
        self.assertEqual(self.post(url3 + "not-working/", body3).status_code, 200)
        restores = [(self.url(f"activation-cards/{self.card(n).public_id}/restore/"), {"confirm": True})
                    for n in (1, 3)]
        with self.subTest("restore"):
            twice(*restores)


class EraseCountTests(CardCase):
    def test_the_hq_erase_counts_include_the_cards(self):
        self.assertNotIn("activation_cards", dry_run.planned_counts(self.site)[0])
        load_cards(self.site, 2)
        self.assertEqual(dry_run.planned_counts(self.site)[0]["activation_cards"], 2)

    def test_the_hq_erase_counts_only_this_stores_cards(self):
        load_cards(self.other_site()[1], 3, start=100)
        self.assertNotIn("activation_cards", dry_run.planned_counts(self.site)[0])
        load_cards(self.site, 2)
        self.assertEqual(dry_run.planned_counts(self.site)[0]["activation_cards"], 2)
