"""Helpers for the activation card tests. Every card here is made up (TEST-...)."""
from cryptography.fernet import Fernet
from django.core.cache import cache
from django.test import override_settings

from apps.activation_cards import loading
from apps.activation_cards.models import ActivationCard
from apps.members.tests.test_owner_orders import OwnerOrdersCase
from apps.pack import constants as C
from apps.pack.models import SanteRegistration
from apps.pack.tests.owner_base import make_order

KEY = Fernet.generate_key().decode()
ACTOR = ("subscriber", 1, "staff@example.test")
# G far in the future: every test order is paid before it, so needs a card, unless a test says otherwise.
SWITCHES = {"ACTIVATION_CARDS_ENABLED": True, "PAYMENT_CREDENTIALS_KEY": KEY,
            "ACTIVATION_CARDS_PACK_LIVE_AT": "2099-01-01T00:00:00+08:00"}


def pin_of(n):
    """A PIN no other value in an answer could contain by chance."""
    return f"TESTPIN-{n:04d}"


def csv_text(*rows, header="ID,PIN,Package,Status"):
    return "\n".join([header, *(",".join(row) for row in rows)]) + "\n"


def load_cards(site, count, start=1, package="TEST-PACK"):
    text = csv_text(*[(f"TEST-{n:04d}", pin_of(n), package, "Unused") for n in range(start, start + count)])
    return loading.load(site, text, confirm=True, packages=None, actor=ACTOR)


def make_registration(site, status="ready_to_register"):
    order, _ = make_order(site, status=C.VERIFIED)
    return SanteRegistration.objects.create(site=site, member=order.member, pack_order=order, status=status)


@override_settings(**SWITCHES)
class CardCase(OwnerOrdersCase):
    """Ana's Santé site with a linked store owner: self.dash_* is the dash, self.o the Santé Dashboard."""

    def url(self, tail):
        return f"/v1/sites/{self.site_id}/pack/{tail}"

    def act(self, reg, tail, data=None):
        cache.clear()
        return self.send("post", self.url(f"registrations/{reg.member.public_id}/{tail}"), data)

    def start(self, reg):
        reg.refresh_from_db()
        return self.act(reg, "start/", {"state_version": reg.state_version})

    def registered(self, reg, **extra):
        """Mark registered as the screen sends it: with the card it shows, when one is held."""
        reg.refresh_from_db()
        held = ActivationCard.objects.filter(registration=reg, status="held").first()
        if held:
            extra.setdefault("card_id", held.public_id)
        return self.act(reg, "registered/", {"state_version": reg.state_version, **extra})

    def block(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["activation_card"]

    def card(self, n, site=None):
        return ActivationCard.objects.get(site=site or self.site, id_number=f"TEST-{n:04d}")

    def summary(self):
        cache.clear()
        response = self.get(self.url("activation-cards/"))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()
