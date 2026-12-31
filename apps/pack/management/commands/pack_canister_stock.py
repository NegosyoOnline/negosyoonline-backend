"""Show or set one site's count of January canister packs (apps/pack/offer.py, ClickUp z8uq9mywgt).

    manage.py pack_canister_stock --site SITE_PUBLIC_ID                 (prints)
    manage.py pack_canister_stock --site SITE --set 100                 (dry run: prints the change)
    manage.py pack_canister_stock --site SITE --set 100 --apply         (writes it)

It always prints the count now and the paid orders that are not registered yet (returned ones left out),
split into orders with a canister (canister + shaker, or Upgrade Sale Package B) and the rest, and the
unpaid online orders that still hold a canister (each returns to the count if it expires). It only prints
them: whoever runs it chooses N. N replaces the count; 0 puts both funnels back on the 2-box pack.
Production use only at Coach Ed's go."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.pack import constants as C, offer, order_state
from apps.pack.models import PackOrder
from apps.sites.models import Site


class Command(BaseCommand):
    help = "Show or set a site's count of January canister packs. Dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the site's public id")
        parser.add_argument("--set", type=int, default=None, metavar="N")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, site, set, apply, **options):
        if set is not None and set < 0:
            raise CommandError("N must be 0 or more. Nothing was written.")
        if apply and set is None:
            raise CommandError("--apply needs --set N. Nothing was written.")
        with transaction.atomic():
            found = Site.objects.select_for_update().filter(public_id=site).first()  # serializes with placement
            if found is None:
                raise CommandError("No such site. Nothing was written.")
            self._report(found, set)
            if set is None:
                return
            if not apply:
                self.stdout.write("Dry run: nothing written. Add --apply to write.")
                return
            offer.set_packs(found, set)
            self.stdout.write("Written.")

    def _report(self, site, wanted):
        change = "" if wanted is None else f" -> {wanted}"
        self.stdout.write(f"Canister packs left: {offer.packs_left(site)}{change}")
        waiting = PackOrder.objects.filter(
            order_state.pending_exists(), site=site, payment_status=C.VERIFIED, returned_at__isnull=True)
        shaker = waiting.filter(contents=C.CONTENTS_CANISTER).count()
        package_b = waiting.filter(package=C.SALE_B).count()
        other = waiting.exclude(Q(contents=C.CONTENTS_CANISTER) | Q(package=C.SALE_B)).count()
        self.stdout.write(
            f"Paid orders not registered yet, with a canister: {shaker + package_b} "
            f"(canister + shaker {shaker}, Package B {package_b})")
        self.stdout.write(f"Paid orders not registered yet, other: {other}")
        unpaid = PackOrder.objects.filter(
            site=site, contents=C.CONTENTS_CANISTER, payment_status__in=(C.AWAITING_XENDIT, C.PENDING_REVIEW, C.REJECTED))
        self.stdout.write(f"Orders not yet verified that hold a canister: {sum(offer.holds(o) for o in unpaid)}")
