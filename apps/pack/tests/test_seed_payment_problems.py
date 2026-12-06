"""The local-only seed command for the payment-problems panel (ClickUp z8uq9mbbkk)."""
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from apps.pack import constants as C
from apps.pack.models import PackOrder
from apps.pack.tests.owner_base import OwnerTestCase


def seed(site):
    out = StringIO()
    call_command("pack_seed_payment_problems", site=site.public_id, stdout=out)
    return out.getvalue()


class SeedPaymentProblemsTests(OwnerTestCase):
    def purl(self, tail=""):
        return f"/v1/sites/{self.site_id}/pack/payment-problems/{tail}"

    @override_settings(DEBUG=True, APP_ENVIRONMENT="")
    def test_makes_one_of_each_case_and_each_can_be_resolved(self):
        out = seed(self.site)
        self.assertIn("amount mismatch", out)
        cards = self.get(self.purl()).json()["cards"]
        self.assertEqual(sorted(c["case"] for c in cards), ["amount_mismatch", "contact_conflict", "late_payment"])
        by_case = {c["case"]: c for c in cards}
        reason = "Looked in my Xendit dashboard."
        res = self.post(self.purl(f"{by_case['amount_mismatch']['id']}/accept/"),
                        {"state_version": by_case["amount_mismatch"]["state_version"], "reason": reason})
        self.assertEqual(res.status_code, 200, res.content)
        card = by_case["contact_conflict"]
        res = self.post(self.purl(f"{card['id']}/accept/"), {"state_version": card["state_version"], "reason": reason})
        self.assertEqual(res.status_code, 409)  # the contact conflict is not an accept case
        res = self.post(self.purl(f"{card['id']}/contact/"), {
            "state_version": card["state_version"], "reason": reason,
            "new_mobile": "09171239999", "new_email": "fixed@buyer.test"})
        self.assertEqual(res.status_code, 200, res.content)
        late = by_case["late_payment"]
        res = self.post(self.purl(f"{late['id']}/close/"), {
            "state_version": late["state_version"], "reason": reason, "outcome": "refunded",
            "xendit_reference": "refund-1", "event_id": late["event_id"]})
        self.assertEqual((res.status_code, res.json()["count"]), (200, 0))

    @override_settings(DEBUG=True, APP_ENVIRONMENT="")
    def test_running_twice_makes_more_orders_with_distinct_numbers(self):
        seed(self.site)
        seed(self.site)
        numbers = list(PackOrder.objects.filter(site=self.site).values_list("order_number", flat=True))
        self.assertEqual(len(numbers), len(set(numbers)))
        self.assertEqual(len(numbers), 6)

    def test_refuses_without_debug(self):
        with override_settings(DEBUG=False, APP_ENVIRONMENT=""):
            with self.assertRaises(CommandError):
                seed(self.site)
        self.assertEqual(PackOrder.objects.filter(site=self.site).count(), 0)

    def test_refuses_on_staging_and_production_even_with_debug(self):
        for environment in ("staging", "production"):
            with override_settings(DEBUG=True, APP_ENVIRONMENT=environment):
                with self.assertRaises(CommandError):
                    seed(self.site)
        self.assertEqual(PackOrder.objects.filter(site=self.site).count(), 0)

    @override_settings(DEBUG=True, APP_ENVIRONMENT="")
    def test_unknown_site(self):
        with self.assertRaises(CommandError):
            call_command("pack_seed_payment_problems", site="site_nope")
