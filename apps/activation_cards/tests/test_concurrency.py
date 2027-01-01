"""Two staff at once. These need real row locks and two connections, so they run on PostgreSQL only."""
import threading
from unittest import skipUnless

from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings

from apps.activation_cards import loading, services
from apps.activation_cards.models import ActivationCard
from apps.activation_cards.tests.base import ACTOR, SWITCHES, csv_text, load_cards, make_registration, pin_of
from apps.billing.tests.base import make_live_subscription
from apps.common.errors import ApiError
from apps.members.tests.test_concurrency import run_together
from apps.pack import registration
from apps.payments.tests.base import use_local_private_store


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
@override_settings(PACK_ENABLED=True, MEMBERS_ENABLED=True, BILLING_ENABLED=True, **SWITCHES)
class CardConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        use_local_private_store(self)
        self.site = make_live_subscription().site

    def start(self, reg):
        return lambda: registration.start(ACTOR, self.site, reg.member.public_id, state_version=reg.state_version)

    def test_two_starts_at_once_take_two_different_cards(self):
        load_cards(self.site, 2)
        for _ in range(5):
            first, second = make_registration(self.site), make_registration(self.site)
            results = run_together(self.start(first), self.start(second))
            self.assertEqual([isinstance(r, Exception) for r in results], [False, False], results)
            held = ActivationCard.objects.filter(status="held")
            self.assertEqual(sorted(held.values_list("id_number", flat=True)), ["TEST-0001", "TEST-0002"])
            ActivationCard.objects.update(status="free", registration=None)

    def test_the_second_waits_for_the_first_and_takes_the_next_card(self):
        load_cards(self.site, 2)
        first, second = make_registration(self.site), make_registration(self.site)
        taken, release, done = threading.Event(), threading.Event(), threading.Event()

        def one():
            try:
                with transaction.atomic():
                    self.start(first)()
                    taken.set()
                    release.wait(timeout=10)
            finally:
                connection.close()

        def two():
            try:
                self.start(second)()
                done.set()
            finally:
                connection.close()

        a, b = threading.Thread(target=one), threading.Thread(target=two)
        a.start()
        self.assertTrue(taken.wait(timeout=10))
        b.start()
        self.assertFalse(done.wait(timeout=1))  # waiting on the row lock of card 1
        release.set()
        a.join(timeout=10)
        b.join(timeout=10)
        self.assertTrue(done.is_set())
        self.assertEqual(ActivationCard.objects.get(registration=second).id_number, "TEST-0002")

    def test_one_free_card_for_two_starts_goes_to_one(self):
        load_cards(self.site, 1)
        first, second = make_registration(self.site), make_registration(self.site)
        results = run_together(self.start(first), self.start(second))
        self.assertEqual([isinstance(r, Exception) for r in results], [False, False], results)
        self.assertEqual(ActivationCard.objects.filter(status="held").count(), 1)

    def test_two_get_a_card_for_one_registration_hold_one(self):
        load_cards(self.site, 3)
        reg = make_registration(self.site, "in_registration")

        def call():
            return services.get_card(ACTOR, self.site, reg.member.public_id)

        results = run_together(call, call)
        self.assertEqual([r.code for r in results if isinstance(r, ApiError)], ["card_held"], results)
        self.assertEqual(ActivationCard.objects.filter(status="held").count(), 1)

    def test_two_loads_of_one_file_at_once_load_it_once(self):
        text = csv_text(*[(f"TEST-{n:04d}", pin_of(n), "P", "Unused") for n in range(1, 51)])

        def call():
            return loading.load(self.site, text, confirm=True, packages=None, actor=ACTOR)

        results = run_together(call, call)
        self.assertEqual(sorted(r["added"] for r in results), [0, 50], results)
        self.assertEqual(ActivationCard.objects.count(), 50)
