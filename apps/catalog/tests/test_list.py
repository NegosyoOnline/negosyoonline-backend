"""The one catalog route that stays mounted (ROPD BE-1): GET /sites/{site_id}/catalog/products/, the
dash product picker's read. Restated from the old test_api / IsolationTests / SwitchedOffTests."""
from django.test import override_settings
from django.utils import timezone

from apps.catalog.api import router
from apps.catalog.tests.base import (
    MISSING_SITE, CatalogApiTestCase, catalog_rows, make_product, products_url, retemplate,
)
from apps.sites.models import Site
from apps.sites.tests.test_isolation import routes_under_a_site


class ListTests(CatalogApiTestCase):
    def test_only_the_list_route_is_mounted(self):
        self.assertEqual(routes_under_a_site(router), [("GET", "/sites/{site_id}/catalog/products/")])

    def test_a_list_before_anything_is_written_is_empty(self):
        self.assertEqual(self.listed(self.ben_site, self.ben), {"can_edit": False, "products": []})
        self.assertEqual(catalog_rows(), ([], [], []))  # a read never creates the catalog

    def test_the_list_shows_products_and_can_edit_is_for_the_owner_site_only(self):
        self.designate()
        make_product(name="Barley One")
        body = self.listed()
        self.assertTrue(body["can_edit"])
        self.assertEqual([p["name"] for p in body["products"]], ["Barley One"])
        self.assertFalse(self.listed(self.ben_site, self.ben)["can_edit"])

    def test_a_signed_out_request_is_refused(self):
        self.client.cookies.clear()
        self.error(self.get(self.products), 401, "unauthenticated")


class IsolationTests(CatalogApiTestCase):
    def assert_same_404(self, site_id, client=None):
        reference = self.get(products_url(MISSING_SITE)).json()
        response = self.get(products_url(site_id), client=client)
        self.assertEqual((response.status_code, response.json()), (404, reference))

    def test_another_accounts_site(self):
        self.assert_same_404(self.ben_site.public_id)

    def test_a_missing_site(self):
        self.assert_same_404(MISSING_SITE)

    def test_a_removed_site(self):
        Site.objects.filter(pk=self.ben_site.pk).update(deleted_at=timezone.now())
        self.assert_same_404(self.ben_site.public_id, client=self.ben)

    def test_a_non_sante_site(self):
        retemplate(self.ben_site)
        self.assert_same_404(self.ben_site.public_id, client=self.ben)

    def test_a_row_number_is_not_a_site_id(self):
        self.assert_same_404(str(self.ben_site.pk), client=self.ben)


class SwitchedOffTests(CatalogApiTestCase):
    def test_off_the_list_answers_404_and_runs_no_query(self):
        self.designate()
        make_product()
        for switches in (
            {"SANTE_CATALOG_ENABLED": False}, {"SANTE_SETTINGS_ENABLED": False},
            {"SANTE_CATALOG_ENABLED": False, "SANTE_SETTINGS_ENABLED": False},
        ):
            for signed_in in (True, False):
                if not signed_in:
                    self.client.cookies.clear()
                with self.subTest(off=sorted(switches), signed_in=signed_in):
                    with override_settings(**switches), self.assertNumQueries(0):
                        self.error(self.get(self.products), 404, "not_found")
