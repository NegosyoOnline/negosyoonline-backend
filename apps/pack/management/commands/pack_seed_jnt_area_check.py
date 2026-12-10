"""LOCAL ONLY: make Ready-to-ship orders in a local dev database, one with an address J&T recognises and three whose
province, city or barangay J&T will not recognise, so the J&T area notice on the owner's Orders page can be looked at
(ClickUp z8uq9mrxxn).

    manage.py pack_seed_jnt_area_check --site SITE_PUBLIC_ID

Buyer names start with "Test J&T". Refuses unless DEBUG is on and APP_ENVIRONMENT is empty or "local"; it never
calls anything outside the local database."""
import secrets

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.members.models import Member
from apps.pack import constants as C
from apps.pack.management.commands.pack_seed_payment_problems import _next_number, local_only
from apps.pack.models import PackOrder
from apps.sites.models import Site

# (label, province, city, barangay): the first is the exact row J&T once rejected, now matched.
CASES = (
    ("matched", "RIZAL", "ANTIPOLO CITY", "DELA PAZ (POB.)"),
    ("province", "Narnia", "Cair Paravel", "Lantern Waste"),
    ("city", "RIZAL", "Atlantis", "DELA PAZ (POB.)"),
    ("barangay", "RIZAL", "ANTIPOLO CITY", "Nowhere Barangay"),
)


class Command(BaseCommand):
    help = "LOCAL ONLY: seed Ready-to-ship orders with matched and unmatched J&T addresses."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the Santé site's public id (site_...)")

    def handle(self, *args, site, **options):
        local_only()
        site = Site.objects.filter(public_id=site, deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such site.")
        now = timezone.now()
        for label, province, city, barangay in CASES:
            number = _next_number(site)
            stamp = f"{secrets.randbelow(10**8):08d}"
            member = Member.objects.create(
                site=site, full_name=f"Test J&T {label}", mobile=f"+6395{stamp}", email=f"jnt-{stamp}@buyer.test",
                mobile_state="verified", email_state="verified",
            )
            order = PackOrder.objects.create(
                site=site, member=member, order_number=number, price_centavos=C.PRICE_CENTAVOS, buyer_name=f"Test J&T {label}",
                idempotency_key=f"seed-jnt-{label}-{number}-{secrets.token_hex(3)}", payment_status=C.VERIFIED,
                paid_at=now, verified_at=now, benefits_active_at=now,
                delivery_address={
                    "receiver_name": f"Test J&T {label}", "receiver_mobile": "09170000000", "line": "1 Test St",
                    "landmark": "Gate", "province": province, "city": city, "barangay": barangay,
                },
            )
            self.stdout.write(f"{label}: {order.order_number} ({order.public_id})")
