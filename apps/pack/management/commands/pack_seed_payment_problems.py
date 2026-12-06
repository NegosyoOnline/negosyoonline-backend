"""LOCAL ONLY: make one order of each Xendit payment-problem case in a local dev database, so the owner's
Payment problems panel (ClickUp z8uq9mbbkk) can be looked at.

    manage.py pack_seed_payment_problems --site SITE_PUBLIC_ID

Creates, for the site: M1 a wrong-amount order (xendit_mismatch, Xendit reported PHP 1,000), M2 a contact
conflict (the buyer's mobile and email belong to another local member) and L a late payment (a verified
order with an xendit_paid_superseded event). Buyer names start with "Test Problem". Refuses unless
DEBUG is on and APP_ENVIRONMENT is empty or "local"; it never calls Xendit and writes nothing else."""
import secrets

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.members.models import Member
from apps.pack import constants as C
from apps.pack.models import PackOrder
from apps.sites.models import Site


def local_only():
    environment = (getattr(settings, "APP_ENVIRONMENT", "") or "").strip().lower() or "local"
    if not settings.DEBUG or environment != "local":
        raise CommandError("pack_seed_payment_problems runs only locally (DEBUG on, APP_ENVIRONMENT empty or local).")


def _next_number(site):
    n = PackOrder.objects.filter(site=site, order_number__startswith="SMPT").count()
    while PackOrder.objects.filter(site=site, order_number=f"SMPT{n:04d}").exists():
        n += 1
    return f"SMPT{n:04d}"


def _order(site, label, tag, **fields):
    number = _next_number(site)
    return PackOrder.objects.create(
        site=site, order_number=number, price_centavos=C.PRICE_CENTAVOS, buyer_name=f"Test Problem {label}",
        payment_method=C.XENDIT, idempotency_key=f"seed-problem-{tag}-{number}",
        xendit_external_id=f"np-{site.pk}-seed{number}", **fields,
    )


class Command(BaseCommand):
    help = "LOCAL ONLY: seed one wrong-amount, one contact-conflict and one late-payment order."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the Santé site's public id (site_...)")

    def handle(self, *args, site, **options):
        local_only()
        site = Site.objects.filter(public_id=site, deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such site.")
        now = timezone.now()
        stamp = f"{secrets.randbelow(10**8):08d}"
        m1 = _order(site, "Amount", "m1", payment_status=C.XENDIT_MISMATCH,
                    buyer_mobile=f"+6395{stamp[:8]}", buyer_email=f"amount-{stamp}@buyer.test")
        m1.add_event(C.EVENT_XENDIT_MISMATCH, new={"amount": "1000", "currency": "PHP"})
        holder = Member.objects.create(
            site=site, full_name="Test Problem Holder", mobile=f"+6394{stamp[:8]}", email=f"holder-{stamp}@buyer.test",
            mobile_state="verified", email_state="verified",
        )
        m2 = _order(site, "Contact", "m2", payment_status=C.XENDIT_MISMATCH,
                    buyer_mobile=holder.mobile, buyer_email=holder.email)
        m2.add_event(C.EVENT_XENDIT_MISMATCH, new={"reason": "contact_in_use", "field": "mobile"})
        member = Member.objects.create(
            site=site, full_name="Test Problem Late", mobile=f"+6393{stamp[:8]}", email=f"late-{stamp}@buyer.test",
            mobile_state="verified", email_state="verified",
        )
        late = _order(site, "Late", "l", member=member, payment_status=C.VERIFIED, paid_at=now, verified_at=now,
                      benefits_active_at=now)
        late.add_event(C.EVENT_XENDIT_SUPERSEDED, new={"invoice_id": "seed-late-invoice", "second_invoice": True})
        for label, order in (("amount mismatch", m1), ("contact conflict", m2), ("late payment", late)):
            self.stdout.write(f"{label}: {order.order_number} ({order.public_id})")
