"""Show or set a sale campaign's component and gift stock of one site (12.12 by default).

    manage.py shop_sale_stock --site SITE_PUBLIC_ID                                   (prints the units)
    manage.py shop_sale_stock --site SITE --set SPHN01005=40 --set SPHN01001=120      (dry run: prints the change)
    manage.py shop_sale_stock --site SITE --set SPHN01005=40 --apply                  (writes it)
    manage.py shop_sale_stock --site SITE --campaign xmas_gift_2026 --set GIFT-MIXER=50 --apply

Units are component units (canisters, boxes, gifts), never bundles. Dry run unless --apply. Only the chosen
campaign's own codes can be set. Production use only at Coach Ed's go."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.shop import campaigns, sale_stock
from apps.shop.models import ShopCampaignStock
from apps.sites.models import Site


class Command(BaseCommand):
    help = "Show or set a sale campaign's component and gift stock of one site. Dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the site's public id")
        parser.add_argument("--campaign", default=campaigns.SALE_1212.key, choices=sorted(campaigns.BY_KEY))
        parser.add_argument("--set", action="append", default=[], metavar="CODE=N")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, site, set, apply, campaign=campaigns.SALE_1212.key, **options):
        cp = campaigns.BY_KEY[campaign]
        codes = cp.stock_codes
        row = Site.objects.filter(public_id=site).first()
        if row is None:
            raise CommandError("No such site.")
        wanted = {}
        for item in set:
            code, _, raw = item.partition("=")
            code = code.strip()
            if code not in codes:
                raise CommandError(f"Unknown component {code!r}; use {', '.join(codes)}.")
            if not raw.strip().isdigit():
                raise CommandError(f"{code}: units must be a whole number, 0 or more.")
            wanted[code] = int(raw)
        with transaction.atomic():
            rows = sale_stock.lock_rows(row, campaign=cp)
            current = {code: (rows[code].units_left if code in rows else None) for code in codes}
            for code in codes:
                shown = "not set" if current[code] is None else current[code]
                change = f" -> {wanted[code]}" if code in wanted else ""
                self.stdout.write(f"{code}: {shown}{change}")
            if not wanted:
                return
            if not apply:
                self.stdout.write("Dry run: nothing written. Add --apply to write.")
                return
            for code, units in wanted.items():
                ShopCampaignStock.objects.update_or_create(
                    site=row, campaign=cp.key, component_code=code, defaults={"units_left": units}
                )
            self.stdout.write("Written.")
