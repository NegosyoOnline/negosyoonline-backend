"""Fill the packed size and shipping quantity of 13 Santé products in the shared catalog.

    manage.py catalog_shipping_sizes_sante                                  # dry run: writes nothing
    manage.py catalog_shipping_sizes_sante --apply --operator NAME [--overwrite]

The data is TWCinc's SHEET in /Users/edgeronilla/Dev/twcinc/app/shops/management/commands/
encode_sante_dimensions.py (length, width, height in cm; shipping quantity 1 each; the sheet
row SN0203 is SPHN03003). The five SPHO products are not in it and are left null on purpose.

The volume slot is DERIVED here (apps/catalog/services.py slot_from_sizes, length x width x
height / 317.4, rounded up to 0.1), never written from the data. weight_kg is never touched.
A product whose sizes or quantity are already set to other values is a CONFLICT and skipped
unless `--overwrite`. A code not in the catalog is reported and skipped. One transaction: all or
none; each product set gets a revision (source seed, naming the operator, with the hash of this
data). Run it again and nothing changes. Prints per product: before and after length, width,
height, slot, quantity.

See docs/runbooks/catalog-seed.md.
"""
import hashlib
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.catalog import services

# code: (length, width, height) in cm. Shipping quantity is 1 for each.
SHEET = {
    "SPHB01001": ("18.6", "5.1", "6.2"), "SPHB01002": ("18.7", "5.1", "6.2"),
    "SPHB03001": ("6.2", "4.6", "11.7"), "SPHK06001": ("12.5", "13.0", "2.8"),
    "SPHN01001": ("7.2", "5.5", "9.4"), "SPHN01003": ("13.9", "9.5", "7.2"),
    "SPHN01005": ("9.4", "9.4", "12.2"), "SPHN01006": ("9.4", "9.4", "12.2"),
    "SPHN02001": ("13.9", "9.5", "3.7"), "SPHN03003": ("12.5", "8.4", "4.9"),
    "SPHP01001": ("10.8", "8.1", "6.0"), "SPHP03001": ("19.3", "3.2", "4.3"),
    "SPHPO1002": ("12.3", "8.4", "4.7"),
}
SHIPPING_QTY = 1
TARGETS = {code: (tuple(Decimal(v) for v in sizes), SHIPPING_QTY) for code, sizes in SHEET.items()}
SHEET_SHA256 = hashlib.sha256(json.dumps(SHEET, sort_keys=True).encode()).hexdigest()

LABEL = {
    "set": "set", "same": "no change", "conflict": "CONFLICT (skipped; sizes already set, use --overwrite)",
    "missing": "MISSING (no such product, skipped)", "no weight": "SKIPPED (no weight_kg set)",
    "too big": "SKIPPED (sizes too large)",
}


def _show(values):
    if values is None:
        return "-"
    length, width, height, slot, qty = values
    return f"L={length} W={width} H={height} slot={slot} qty={qty}"


class Command(BaseCommand):
    help = "Set packed sizes and shipping quantity on 13 Santé products (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="write; without it, a dry run")
        parser.add_argument("--operator", default="", help="username of an active staff user")
        parser.add_argument("--overwrite", action="store_true", help="also replace sizes already set")

    def handle(self, *args, **options):
        apply, overwrite = options["apply"], options["overwrite"]
        if not services.enabled():
            raise CommandError("The catalog is switched off (SANTE_CATALOG_ENABLED and SANTE_SETTINGS_ENABLED).")
        if apply:
            if not options["operator"]:
                raise CommandError("--apply needs --operator.")
            operator = get_user_model().objects.filter(
                username=options["operator"], is_staff=True, is_active=True
            ).first()
            if operator is None:
                raise CommandError("--operator is not an active staff user.")
            plan = services.set_sizes_as_operator(
                TARGETS, operator=operator, source_sha256=SHEET_SHA256, overwrite=overwrite
            )
        else:
            plan = services.size_plan(TARGETS, overwrite=overwrite)
        for code, outcome, before, after in plan:
            verb = "would set" if outcome == "set" and not apply else LABEL[outcome]
            self.stdout.write(f"{code}: {verb}")
            self.stdout.write(f"    before: {_show(before)}")
            if after is not None:
                self.stdout.write(f"    after:  {_show(after)}")
        done = sum(1 for row in plan if row[1] == "set")
        self.stdout.write(f"{'Set' if apply else 'Dry run, would set'} {done}, skipped {len(plan) - done}.")
        if not apply:
            self.stdout.write("Nothing was written. To write: --apply --operator NAME.")
