"""The catalog_shipping_sizes_sante command (data: TWCinc encode_sante_dimensions.py SHEET)."""
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from apps.catalog.management.commands.catalog_shipping_sizes_sante import SHEET
from apps.catalog.models import CatalogProduct, CatalogProductRevision
from apps.catalog.tests.base import catalog_rows, make_product, switched_on

SLOTS = {
    "SPHB01001": "1.9", "SPHB01002": "1.9", "SPHB03001": "1.1", "SPHK06001": "1.5", "SPHN01001": "1.2",
    "SPHN01003": "3.0", "SPHN01005": "3.4", "SPHN01006": "3.4", "SPHN02001": "1.6", "SPHN03003": "1.7",
    "SPHP01001": "1.7", "SPHP03001": "0.9", "SPHPO1002": "1.6",
}


def run(*args):
    out = StringIO()
    call_command("catalog_shipping_sizes_sante", *args, stdout=out)
    return out.getvalue()


@switched_on
class ShippingSizesTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user("sizes-op", password="pw", is_staff=True)
        for code in SHEET:
            CatalogProduct.objects.filter(pk=make_product(code).pk).update(weight_kg=Decimal("0.15"))

    def apply(self, *args):
        return run("--apply", "--operator", "sizes-op", *args)

    def test_dry_run_writes_nothing(self):
        before = catalog_rows()
        text = run()
        self.assertEqual(catalog_rows(), before)
        self.assertIn("SPHB01001: would set", text)
        self.assertIn("Dry run, would set 13", text)

    def test_apply_sets_sizes_qty_and_derived_slots_and_keeps_weight(self):
        self.apply()
        for code, slot in SLOTS.items():
            p = CatalogProduct.objects.get(code=code)
            self.assertEqual((p.length_cm, p.width_cm, p.height_cm), tuple(Decimal(v) for v in SHEET[code]))
            self.assertEqual((p.volume_slot, p.shipping_qty, p.weight_kg, p.revision), (Decimal(slot), 1, Decimal("0.15"), 2))
            self.assertEqual(CatalogProductRevision.objects.get(product=p, revision=2).changed_by_operator_username, "sizes-op")

    def test_missing_sku_is_skipped(self):
        CatalogProduct.objects.filter(code="SPHP03001").update(code="SPHP03999")
        text = self.apply()
        self.assertIn("SPHP03001: MISSING", text)
        self.assertEqual(CatalogProduct.objects.filter(length_cm__isnull=False).count(), 12)

    def test_conflict_is_skipped_unless_overwrite(self):
        CatalogProduct.objects.filter(code="SPHB01001").update(
            length_cm=Decimal("1"), width_cm=Decimal("1"), height_cm=Decimal("1"), volume_slot=Decimal("0.1"), shipping_qty=2)
        self.assertIn("SPHB01001: CONFLICT", self.apply())
        self.assertEqual(CatalogProduct.objects.get(code="SPHB01001").length_cm, Decimal("1.0"))
        self.apply("--overwrite")
        p = CatalogProduct.objects.get(code="SPHB01001")
        self.assertEqual((p.length_cm, p.volume_slot, p.shipping_qty), (Decimal("18.6"), Decimal("1.9"), 1))

    def test_second_run_changes_nothing(self):
        self.apply()
        before = catalog_rows()
        text = self.apply()
        self.assertEqual(catalog_rows(), before)
        self.assertIn("Set 0, skipped 13", text)
