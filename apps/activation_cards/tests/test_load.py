"""Loading the card list (ClickUp z8uq9n2uth). Made-up cards only."""
from unittest import mock

from cryptography.fernet import Fernet
from django.core.cache import cache
from django.test import override_settings

from apps.activation_cards import loading
from apps.activation_cards.api_schemas import LoadIn
from apps.activation_cards.models import ActivationCard, ActivationCardEvent
from apps.activation_cards.tests.base import CardCase, csv_text, load_cards, pin_of
from apps.payments import crypto


def row(n, status="Unused", package="TEST-PACK", pin=None):
    return (f"TEST-{n:04d}", pin_of(n) if pin is None else pin, package, status)


class LoadTests(CardCase):
    def load(self, text, confirm=False, **extra):
        cache.clear()
        return self.post(self.url("activation-cards/load/"), {"csv": text, "confirm": confirm, **extra})

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("TESTPIN", response.content.decode())
        return response.json()

    def refused(self, text, *rows):
        for confirm in (False, True):
            body = self.error(self.load(text, confirm), 422, "invalid_file")
            message = " ".join(body["fields"]["csv"])
            for number in rows:
                self.assertIn(str(number), message)
            for secret in ("TESTPIN", "TEST-0", "Buyer Name"):
                self.assertNotIn(secret, str(body))
        self.assertFalse(ActivationCard.objects.exists())

    def test_a_preview_writes_nothing_and_confirm_loads(self):
        text = csv_text(row(1), row(2, "Used"), row(3, "free"))
        preview = self.ok(self.load(text))
        self.assertEqual(preview, {"added": 3, "already_loaded": 0, "free": 2, "used": 1,
                                   "packages": ["TEST-PACK"], "loaded": False})
        self.assertFalse(ActivationCard.objects.exists())
        self.assertEqual(self.ok(self.load(text, True)), {**preview, "loaded": True})
        cards = list(ActivationCard.objects.filter(site=self.site).order_by("list_order"))
        self.assertEqual([(c.id_number, c.status) for c in cards],
                         [("TEST-0001", "free"), ("TEST-0002", "used"), ("TEST-0003", "free")])
        self.assertEqual((cards[1].pin_encrypted, cards[1].registration_id, cards[1].used_at), ("", None, None))
        self.assertEqual(ActivationCardEvent.objects.filter(change="loaded").count(), 3)
        self.assertIn("no-store", self.load(text)["Cache-Control"])

    def test_headers_are_matched_loosely_and_other_columns_ignored(self):
        text = "\ufeff id ,Buyer,P i n,PACKAGE,status,Sponsor\n007,Buyer Name,0042,TEST-PACK,UNUSED,Sponsor Name\n,,,,,\n"
        response = self.load(text, True)
        self.assertEqual(self.ok(response)["free"], 1)
        self.assertNotIn("Buyer", response.content.decode())
        card = ActivationCard.objects.get()
        self.assertEqual((card.id_number, crypto.decrypt(card.pin_encrypted)), ("007", "0042"))  # zeros kept

    def test_a_bad_file_is_refused_whole_with_row_numbers_only(self):
        self.refused(csv_text(("TEST-0001", "TESTPIN-1", "P"), header="ID,PIN,Package"))  # no Status
        self.refused(csv_text(row(1), ("", "TESTPIN-2", "P", "Unused")), 3)
        self.refused(csv_text(row(1), row(2), row(1)), 4)
        self.refused(csv_text(row(1), row(2, pin="")), 3)
        self.refused(csv_text(row(1), row(2, "TESTPIN-odd")), 3)
        self.refused(csv_text(row(1), row(2, "")), 3)
        self.refused(csv_text(row(1), ("TEST-" + "9" * 80, "TESTPIN-2", "P", "Unused")), 3)
        self.refused(csv_text(row(1), ('"TEST-0002"x', "TESTPIN-2", "P", "Unused")))
        self.refused(csv_text(row(1), ("TEST-0002", "TESTPIN\x00", "P", "Unused")), 3)
        self.refused(csv_text(("TEST-0001", "TESTPIN-1", "P", "Unused", "X"), header="ID,PIN,Package,Status,id"))
        self.refused("")
        self.refused("ID,PIN,Package,Status\n")

    def test_a_number_excel_turned_into_scientific_notation_refuses_the_file(self):
        for value in ("1.23E+11", "1.23e11", "1E+05", "1e-5", "1.23E-4", '"1,23E11"', '"1,23E+11"'):
            with self.subTest(value=value):
                self.refused(csv_text(row(1), (value, "TESTPIN-2", "P", "Unused")), 3)
                self.refused(csv_text(row(1), ("TEST-0002", value, "P", "Unused")), 3)
                self.refused(csv_text(row(1), row(2), (value, "", "P", "Used")), 4)
        body = self.error(self.load(csv_text(("1.23E+11", "TESTPIN-1", "P", "Unused"))), 422, "invalid_file")
        self.assertIn("scientific", str(body))
        self.assertNotIn("1.23", str(body))

    def test_an_id_or_pin_that_only_holds_the_letter_e_is_kept(self):
        values = ("12E45", "4E7", "9e11", "TEST-E12", "E12", "12E", "1.23E+1A", "TEST-1E+05")
        text = csv_text(*[(value, "TESTPIN-1", "P", "Unused") for value in values],
                        *[(f"TEST-{n:04d}", value, "P", "Unused") for n, value in enumerate(values, 1)])
        self.assertEqual(self.ok(self.load(text, True))["added"], 2 * len(values))
        self.assertEqual(crypto.decrypt(ActivationCard.objects.get(id_number="TEST-0001").pin_encrypted), "12E45")

    def test_a_character_that_could_not_be_read_refuses_the_file(self):
        self.refused(csv_text(row(1), ("TEST-\ufffd2", "TESTPIN-2", "P", "Unused")), 3)
        self.refused(csv_text(row(1), ("TEST-0002", "TESTPIN\ufffd", "P", "Unused")), 3)
        self.refused(csv_text(row(1), row(2), ("TEST-0003\ufffd", "", "P", "Used")), 4)

    def test_nothing_is_loaded_beside_pins_the_present_key_cannot_read(self):
        self.ok(self.load(csv_text(row(1)), True))
        with override_settings(PAYMENT_CREDENTIALS_KEY=Fernet.generate_key().decode()):
            for confirm in (False, True):
                body = self.error(self.load(csv_text(row(2)), confirm), 409, "card_unreadable")
                self.assertEqual(body["message"], "The card PINs cannot be read right now. Tell support.")
        self.assertEqual(ActivationCard.objects.count(), 1)
        load_cards(self.other_site()[1], 1)  # another store's unreadable cards do not matter
        ActivationCard.objects.exclude(site=self.site).update(pin_encrypted="not-a-token")
        self.assertEqual(self.ok(self.load(csv_text(row(2)), True))["added"], 1)

    def test_the_row_and_size_limits(self):
        many = [row(n) for n in range(1, loading.MAX_ROWS + 2)]
        self.refused(csv_text(*many))
        self.error(self.load("x" * (loading.MAX_CHARS + 1)), 422, "invalid_file")
        self.assertEqual(self.ok(self.load(csv_text(*many[:-1])))["added"], loading.MAX_ROWS)
        cache.clear()
        response = self.o("pack/activation-cards/load/", csv=csv_text(*many[:-1]), confirm=True)
        self.assertEqual(self.ok(response)["added"], loading.MAX_ROWS)

    def test_a_card_already_loaded_is_skipped_and_never_changed(self):
        self.ok(self.load(csv_text(row(1)), True))
        before = ActivationCard.objects.values().get()
        counts = self.ok(self.load(csv_text(row(1, "Used"), row(2)), True))
        self.assertEqual((counts["added"], counts["already_loaded"], counts["free"], counts["used"]), (1, 1, 1, 0))
        self.assertEqual(ActivationCard.objects.filter(id_number="TEST-0001").values().get(), before)
        self.assertGreater(ActivationCard.objects.get(id_number="TEST-0002").list_order, before["list_order"])

    def test_more_than_one_package_must_be_chosen(self):
        text = csv_text(row(1, package="TEST-A"), row(2, package="TEST-B"), row(3, package="TEST-A"))
        preview = self.ok(self.load(text))
        self.assertEqual((preview["packages"], preview["added"]), (["TEST-A", "TEST-B"], 3))
        body = self.error(self.load(text, True), 422, "invalid_file")
        self.assertIn("packages", body["fields"])
        self.error(self.load(text, True, packages=["NOPE"]), 422, "invalid_file")
        self.assertFalse(ActivationCard.objects.exists())
        self.assertEqual(self.ok(self.load(text, packages=["TEST-B"]))["added"], 1)
        counts = self.ok(self.load(text, True, packages=["TEST-A"]))
        self.assertEqual((counts["added"], counts["packages"]), (2, ["TEST-A", "TEST-B"]))
        self.assertEqual(sorted(ActivationCard.objects.values_list("id_number", flat=True)),
                         ["TEST-0001", "TEST-0003"])

    def test_two_stores_may_load_the_same_id(self):
        load_cards(self.other_site()[1], 1)
        self.assertEqual(self.ok(self.load(csv_text(row(1)), True))["added"], 1)

    def test_without_the_encryption_key_nothing_is_loaded(self):
        with override_settings(PAYMENT_CREDENTIALS_KEY=""):
            self.error(self.load(csv_text(row(1)), True), 503, "not_set_up")
        self.assertFalse(ActivationCard.objects.exists())

    def test_the_request_is_marked_sensitive_and_never_shows_in_an_error(self):
        payload = LoadIn(csv=csv_text(row(1)))
        self.assertNotIn("TESTPIN", f"{payload!r} {payload}")
        with mock.patch.object(loading, "load", side_effect=RuntimeError("boom")), \
                self.assertLogs("apps.common.errors", "ERROR") as logs:
            response = self.load(csv_text(row(1)), True)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("TESTPIN", "\n".join(logs.output) + response.content.decode())
        self.assertEqual(response.wsgi_request.sensitive_post_parameters, "__ALL__")
