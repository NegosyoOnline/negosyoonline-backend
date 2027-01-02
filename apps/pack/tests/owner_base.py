"""Helpers for the Subscriber's order review tests: orders and proofs made directly, a signed-in
Subscriber (Ana) with a Santé site, and the walker the Billing-only inventory uses."""
from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.common import private_files
from apps.members.models import Member
from apps.pack import constants as C
from apps.pack.models import PackOrder, PackProofSubmission, SanteRegistration
from apps.payments.tests.base import PNG, make_payment_account, stored_files, use_local_private_store
from apps.sites.models import Site
from apps.sites.tests.api_base import SitesApiTestCase

__all__ = ["OwnerTestCase", "make_order", "pack_call", "PNG", "stored_files"]

_counter = [0]


def FULL_ADDRESS(name):
    return {"receiver_name": name, "line": "12 Rizal St", "barangay": "Poblacion", "city": "Naga", "province": "Cebu",
            "landmark": "Barangay hall"}


# A valid address for the add-shipping-details routes (the buyer's onboarding address, as keys).
ADD_ADDRESS = {
    "receiver_name": "Maria Santos", "receiver_mobile": "09171234567", "line": "12 Rizal St",
    "province": "Camarines Sur", "city": "Naga City", "barangay": "Triangulo", "landmark": "Barangay hall",
}


_contact_n = [0]


def make_order(site, *, status=C.PENDING_REVIEW, content=PNG, content_type="image/png", lock=False,
               shipped=False, delivered=False, address=True, form=False):
    """A member, their order and its first proof submission (a real file in the private store).
    `shipped` / `delivered` (verified orders only) fill the shipment fields as a Subscriber would.
    `address` False leaves the order without delivery details (the buyer has not given one). `form` True gives the
    member a `registered` Santé registration (otherwise no row: the registration is not done)."""
    _counter[0] += 1
    n = _counter[0]
    member = Member.objects.create(
        site=site, full_name=f"Maria Santos {n}", mobile=f"+6391712{n:05d}"[:13], email=f"m{n}@buyer.test",
        mobile_state="verified", email_state="verified",
    )
    order = PackOrder.objects.create(
        site=site, member=member, order_number=f"SMP9{n:04d}", price_centavos=C.PRICE_CENTAVOS,
        buyer_name=member.full_name, payment_status=status, rejection_lock_active=lock,
        idempotency_key=f"key-{n}", benefits_active_at=timezone.now(),
        delivery_address=FULL_ADDRESS(member.full_name) if address else {},
    )
    if form:
        SanteRegistration.objects.create(site=site, member=member, pack_order=order, status="registered")
    if shipped or delivered:
        today = timezone.localdate()
        order.courier, order.tracking_number, order.shipped_on = "lbc", "LBC123456", today
        order.shipment_recorded_at = timezone.now()
        if delivered:
            order.delivered_on, order.delivery_confirmed_at = today, timezone.now()
        order.save()
    account = make_payment_account(site)
    key = private_files.save(C.PROOF_FOLDER.format(site.pk), content, content_type)
    sub = PackProofSubmission.objects.create(
        site=site, order=order, seq=1, account_public_id=account.public_id, account_kind=account.kind,
        account_provider_name=account.provider_name, account_name=account.account_name,
        account_number_last4=account.account_number[-4:], reference_number="REF123",
        amount_sent_centavos=C.PRICE_CENTAVOS, sender_bank="BDO", sender_name="Maria Santos",
        sender_account_number="001122", transferred_at=timezone.now() - timedelta(hours=1),
        file_key=key, content_type=content_type, size=len(content),
    )
    return order, sub


def registered_order(site, **kw):
    """make_order with the member registered (the Ready to ship precondition) unless `form` says otherwise."""
    return make_order(site, **{"form": True, **kw})


def pack_call(case, method, path, client=None):
    """Call a pack order route for a test that walks every route under a site (Billing's
    inventory). The site in the path gets one order with one proof (made once per site), and
    {order_id} and {proof_id} are filled in. Each call starts with a new order for the writes, so a
    repeated approve is never a conflict."""
    cache.clear()
    site = Site.objects.filter(public_id=path.split("/sites/")[1].split("/")[0]).first()
    order = proof = None
    if "{member_id}" in path:  # the registration routes: a ready (start) or in-progress (registered) member
        from apps.pack.models import SanteRegistration
        starting = path.endswith("/start/")
        order, _ = make_order(site, status=C.VERIFIED)
        reg = SanteRegistration.objects.create(
            site=site, member=order.member, pack_order=order,
            status="ready_to_register" if starting else "in_registration",
        )
        path = path.replace("{member_id}", order.member.public_id)
        body = {"state_version": reg.state_version}
        if path.endswith("/registered/"):
            body["sante_member_id"] = "SA-1234567"
            body["without_card"] = True  # no card is held here; ignored while ACTIVATION_CARDS_ENABLED is off
        return case.send("post", path, body, client=client)
    if site is not None:
        if "{order_id}" in path:
            verified = path.endswith(("/shipment/", "/shipment/correct/", "/delivery/", "/return/", "/address/", "/onboarding-link/"))
            order, proof = make_order(
                site, status=C.VERIFIED if verified else C.PENDING_REVIEW, address=not path.endswith(("/address/", "/onboarding-link/")),
                shipped=path.endswith(("/shipment/correct/", "/delivery/", "/return/")),
                form=path.endswith("/shipment/"),  # booking needs the member registered
            )
            if path.endswith("/onboarding-link/"):  # a paid order whose buyer has not finished onboarding
                Member.objects.filter(pk=order.member_id).update(mobile_state="pending", email_state="pending", source="onboarding")
        path = path.replace("{order_id}", order.public_id if order else "pko_missing")
        path = path.replace("{proof_id}", proof.public_id if proof else "pps_missing")
    if method == "GET":
        return case.get(path, client=client)
    body = {"state_version": order.state_version if order else 1}
    if path.endswith("/contact/"):
        _contact_n[0] += 1
        return case.send("post", path, {"new_email": f"new-contact-{_contact_n[0]}@buyer.test"}, client=client)
    if path.endswith("/reject/"):
        body["reason_code"] = "proof_unreadable"
    if path.endswith(("/shipment/", "/shipment/correct/")):
        body.update(courier="lbc", tracking_number="LBC123456")
    if path.endswith("/address/"):
        body.update(ADD_ADDRESS)
    return case.send("post", path, body, client=client)


@override_settings(PACK_ENABLED=True, PAYMENT_METHODS_ENABLED=True, PACK_SHIPPING_ENABLED=True)
class OwnerTestCase(SitesApiTestCase):
    """Signed in as Ana, who has one Santé site: self.site and its public id self.site_id."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.directory = use_local_private_store(self)
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        mail.outbox.clear()  # Ana's sign-in mail

    def url(self, tail="", site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/pack/orders/{tail}"

    def other_site(self):
        """Ben's site, with an order."""
        ben = self.other_client()
        site_id = self.create_site(client=ben, subdomain="bens-store")["id"]
        site = Site.objects.get(public_id=site_id)
        return ben, site, *make_order(site)
