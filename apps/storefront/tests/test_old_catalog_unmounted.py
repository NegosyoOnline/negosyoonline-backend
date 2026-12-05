"""ROPD BE-1: the old Santé product catalog, shop and product-article APIs are unmounted, so their
paths answer 404 (the models, tables and service code stay)."""
from django.test import SimpleTestCase

OWNER = [
    ("get", "/v1/sites/site_x/catalog/products/"),
    ("post", "/v1/sites/site_x/catalog/products/"),
    ("post", "/v1/sites/site_x/catalog/products/order/"),
    ("patch", "/v1/sites/site_x/catalog/products/prod_x/"),
    ("get", "/v1/sites/site_x/catalog/products/prod_x/revisions/"),
    ("post", "/v1/sites/site_x/catalog/products/prod_x/image/"),
    ("get", "/v1/sites/site_x/catalog/categories/cat/faq/"),
    ("post", "/v1/sites/site_x/catalog/shipping-preview/"),
    ("get", "/v1/sites/site_x/shop/orders/"),
    ("get", "/v1/sites/site_x/shop/orders/so_x/"),
    ("post", "/v1/sites/site_x/shop/orders/so_x/ship/"),
    ("get", "/v1/sites/site_x/shop/reviews/"),
    ("post", "/v1/sites/site_x/shop/reviews/rv_x/hide/"),
    ("get", "/v1/sites/site_x/product-articles/"),
    ("post", "/v1/sites/site_x/product-articles/"),
    ("patch", "/v1/sites/site_x/product-articles/part_x/"),
    ("delete", "/v1/sites/site_x/product-articles/part_x/"),
    ("post", "/v1/sites/site_x/product-articles/part_x/images/"),
]
STOREFRONT = [
    ("get", "/storefront/v1/catalog/products/"),
    ("post", "/storefront/v1/shop/quote/"),
    ("get", "/storefront/v1/shop/payment-accounts/"),
    ("post", "/storefront/v1/shop/orders/"),
    ("post", "/storefront/v1/shop/orders/so_x/view/"),
    ("post", "/storefront/v1/member/shop-orders/"),
    ("get", "/storefront/v1/shop/products/prod_x/reviews/"),
    ("post", "/storefront/v1/member/product-articles/"),
    ("post", "/storefront/v1/member/product-articles/part_x/"),
]


class OldCatalogUnmountedTests(SimpleTestCase):
    def test_every_removed_path_answers_404(self):
        for method, path in OWNER + STOREFRONT:
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(path, secure=True)
                self.assertEqual(response.status_code, 404, response.content)
