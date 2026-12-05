"""pim_load_workbook: the four Santé categories, and the manifest through stdout and stdin."""
import json
from io import StringIO
from unittest import mock

from django.core.management import call_command

from apps.education import models as m
from apps.education import pim_workbook
from apps.education.tests.test_pim_workbook import LoadBase, small


class CategoryTests(LoadBase):
    def test_a_database_with_no_categories_loads_clean_and_creates_the_four(self):
        m.ProductCategory.objects.all().delete()
        out = self.apply(small(), "cat.json")
        self.assertIn("rejected rows: 0", out)
        self.assertRegex(out, r"categories\s+4\s+0\s+0")
        rows = m.ProductCategory.objects.order_by("order")
        self.assertEqual([(c.code, c.name, c.slug, c.order, c.status) for c in rows], [
            ("barley", "Santé Barley", "sante-barley", 1, "published"),
            ("drinks", "Santé Special Drinks", "sante-special-drinks", 2, "published"),
            ("essentials", "Santé Essentials", "sante-essentials", 3, "published"),
            ("beauty", "Santé Beauty", "sante-beauty", 4, "published")])
        self.assertEqual(m.ProductFamily.objects.get().category.code, "drinks")
        self.assertEqual(rows[0].published_by, None)
        call_command("pim_load_workbook", "--reverse", str(self.directory / "cat.json"), stdout=StringIO())
        self.assertEqual(m.ProductCategory.objects.count(), 0)

    def test_an_existing_category_is_left_exactly_as_it_is(self):
        existing = m.ProductCategory.objects.get(code="drinks")
        stamp, name = existing.updated_at, existing.name
        out = self.apply(small(), "c.json")
        self.assertRegex(out, r"categories\s+2\s+0\s+2")
        existing.refresh_from_db()
        self.assertEqual((existing.name, existing.updated_at), (name, stamp))
        self.assertEqual(set(m.ProductCategory.objects.values_list("code", flat=True)),
                         {"barley", "drinks", "essentials", "beauty"})


class ManifestStreamTests(LoadBase):
    def test_manifest_to_stdout_and_reverse_from_stdin(self):
        out = self.command(small(), "--apply", "--manifest", "-")
        self.assertIn("===== BEGIN MANIFEST =====", out)
        block = out.split("===== BEGIN MANIFEST =====\n")[1].split("===== END MANIFEST =====")[0]
        self.assertEqual(json.loads(block)["format"], pim_workbook.MANIFEST_FORMAT)
        self.assertFalse(list(self.directory.glob("*manifest*")))
        self.assertEqual(m.ProductFamily.objects.count(), 1)
        reversed_ = StringIO()
        with mock.patch("sys.stdin", StringIO(block)):
            call_command("pim_load_workbook", "--reverse", "-", stdout=reversed_)
        self.assertIn("Reversed", reversed_.getvalue())
        self.assertEqual(m.ProductFamily.objects.count(), 0)
