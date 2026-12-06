"""The Product Information editor for the Santé catalog owner, inside the dashboard
(/v1/sites/{site_id}/pim/, ROPD BE-2, PIC-EDITOR-INSIDE-DASH)."""
import json
import shutil
import tempfile
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.base import ORIGIN
from apps.catalog.models import Catalog
from apps.catalog.tests.base import MEDIA, designate, make_product, switched_on
from apps.common import private_files
from apps.education import editorial
from apps.education import models as m
from apps.education.tests.test_staff_pim import PDF, PNG, local_private_store
from apps.sites.models import Site
from apps.sites.tests.api_base import SitesApiTestCase


@switched_on
@override_settings(MEMBERS_ENABLED=True, **MEDIA)
class OwnerPimCase(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        Catalog.objects.get_or_create(template_key="sante")
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        designate(self.site)
        self.ben = self.other_client()
        self.ben_site_id = self.create_site(client=self.ben, subdomain="bens-store", display_name="Ben's")["id"]
        self.base = f"/v1/sites/{self.site_id}/pim/"

    def api(self, method, tail, data=None, client=None, site_id=None, **extra):
        path = self.base if site_id is None else f"/v1/sites/{site_id}/pim/"
        extra.setdefault("HTTP_ORIGIN", ORIGIN)
        if extra["HTTP_ORIGIN"] is None:
            del extra["HTTP_ORIGIN"]
        body = "" if data is None else json.dumps(data)
        return (client or self.client).generic(method.upper(), path + tail, body, content_type="application/json",
                                               secure=True, **extra)

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def category(self, slug="barley"):
        return self.ok(self.api("POST", "categories/", {"code": slug, "slug": slug, "name": "Barley"}), 201)

    def move(self, kind, row, status):
        return self.ok(self.api("POST", f"{kind}/{row['id']}/status/", {"status": status}))

    def publish(self, kind, row):
        for status in ("pending_review", "approved", "published"):
            row = self.move(kind, row, status)
        return row

    def events(self):
        return list(AccountAuditEvent.objects.filter(event__startswith="pic.").order_by("pk"))


class GateTests(OwnerPimCase):
    def test_a_non_catalog_santa_site_is_404_on_every_path(self):
        for method, tail in (("get", "me/"), ("get", "categories/"), ("post", "categories/"),
                             ("patch", "categories/1/"), ("post", "categories/1/status/"),
                             ("get", "media/"), ("post", "media/"), ("post", "bulk-assign/"),
                             ("post", "marketing-resources/1/file/")):
            with self.subTest(method=method, tail=tail):
                self.error(self.api(method, tail, {}, client=self.ben, site_id=self.ben_site_id), 404, "not_found")
        self.assertEqual(self.events(), [])

    def test_a_site_of_another_account_is_404(self):
        self.error(self.api("get", "me/", site_id=self.ben_site_id), 404, "not_found")

    def test_signed_out_is_401_and_the_switch_off_is_404(self):
        self.client.cookies.clear()
        self.assertEqual(self.api("get", "me/").status_code, 401)
        self.assertEqual(self.api("post", "categories/", {}).status_code, 401)
        self.sign_in()
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.api("get", "me/"), 404, "not_found")

    def test_a_write_needs_an_allowed_origin_and_a_read_does_not(self):
        self.error(self.api("post", "categories/", {"code": "x", "slug": "x", "name": "X"}, HTTP_ORIGIN=None), 403,
                   "origin_required")
        self.assertEqual(self.api("get", "me/", HTTP_ORIGIN=None).status_code, 200)
        response = self.api("post", "categories/", {}, HTTP_ORIGIN="https://evil.example")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(m.ProductCategory.objects.exists())

    def test_the_owner_who_stops_being_the_catalog_owner_is_refused(self):
        self.category()
        from apps.sante import services
        from apps.catalog.tests.base import operator
        services.set_catalog_owner(None, operator=operator())
        self.error(self.api("get", "categories/"), 404, "not_found")

    def test_me_and_no_store(self):
        response = self.api("get", "me/")
        me = self.ok(response)
        self.assertEqual((me["is_staff"], me["role"], me["email"]), (False, "store_owner", self.account.email))
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(self.api("get", "categories/")["Cache-Control"], "no-store")

    def test_unknown_paths_and_methods(self):
        self.error(self.api("get", "nothing/"), 404, "not_found")


class WorkflowTests(OwnerPimCase):
    def test_full_workflow_with_null_by_columns_and_audit(self):
        cat = self.category()
        self.assertEqual((cat["created_by"], cat["status"]), (None, "draft"))
        saved = self.ok(self.api("patch", f"categories/{cat['id']}/", {"name": "Barley 2"}))
        self.assertEqual((saved["status"], saved["name"]), ("draft", "Barley 2"))
        pending = self.move("categories", saved, "pending_review")
        self.assertEqual(pending["status"], "pending_review")
        approved = self.move("categories", pending, "approved")
        self.assertIsNone(approved["reviewed_by"])
        self.assertIsNotNone(approved["reviewed_at"])
        live = self.move("categories", approved, "published")
        self.assertEqual(live["status"], "published")
        # editing a published row sends it back to draft; the snapshot is kept
        edited = self.ok(self.api("patch", f"categories/{cat['id']}/", {"name": "Barley 3"}))
        self.assertEqual(edited["status"], "draft")
        self.assertIsNotNone(m.ProductCategory.objects.get().published_data)
        self.publish("categories", edited)
        archived = self.move("categories", edited, "archived")
        self.assertEqual(archived["status"], "archived")
        restored = self.move("categories", archived, "draft")
        self.assertEqual(restored["status"], "draft")
        row = m.ProductCategory.objects.get()
        for field in ("created_by", "updated_by", "reviewed_by", "published_by"):
            self.assertIsNone(getattr(row, f"{field}_id"), field)
        names = [e.event for e in self.events()]
        self.assertIn("pic.create", names)
        self.assertIn("pic.save", names)
        self.assertEqual(names.count("pic.status"), 8)
        last = self.events()[-1]
        self.assertEqual(last.detail, {"site_id": self.site_id, "kind": "categories", "row_id": cat["id"],
                                       "status": "draft"})
        self.assertEqual(last.account, self.account)
        self.assertNotIn("Barley", json.dumps([e.detail for e in self.events()]))

    def test_reads_are_not_audited_and_a_refused_write_is_not_either(self):
        cat = self.category()
        before = len(self.events())
        self.ok(self.api("get", "categories/"))
        self.ok(self.api("get", f"categories/{cat['id']}/"))
        self.api("post", f"categories/{cat['id']}/status/", {"status": "published"})  # invalid transition
        self.assertEqual(len(self.events()), before)

    def test_variants_new_variant_duplicate_preview_and_bulk_assign(self):
        cat = self.category()
        fam = self.ok(self.api("post", "families/", {"category": cat["id"], "slug": "stevia", "name": "Stevia"}), 201)
        make_product(code="B-200", name="Product B-200")
        var = self.ok(self.api("post", f"families/{fam['id']}/new-variant/", {"slug": "can", "sku": "B-200"}), 201)
        make_product(code="B-300", name="Product B-300")
        dup = self.ok(self.api("post", f"variants/{var['id']}/duplicate/", {"slug": "can2", "sku": "B-300"}), 201)
        self.assertNotEqual(dup["id"], var["id"])
        self.assertEqual(self.api("get", f"variants/{var['id']}/preview/").status_code, 200)
        topic = self.ok(self.api("post", "topics/", {"slug": "gut", "name": "Gut"}), 201)
        got = self.ok(self.api("post", "bulk-assign/", {"target": "families", "ids": [fam["id"]],
                                                        "field": "topic_ids", "values": [topic["id"]], "add": True}))
        self.assertEqual(got["changed"], 1)
        self.assertFalse(m.ProductTopic.objects.exclude(created_by=None).exists())
        events = {e.event: e.detail for e in self.events()}
        self.assertEqual(events["pic.new-variant"]["kind"], "variants")
        self.assertEqual(events["pic.duplicate"]["kind"], "variants")
        self.assertEqual(events["pic.bulk-assign"]["kind"], "families")
        self.assertIsNone(events["pic.bulk-assign"]["row_id"])

    def test_the_publish_gate_for_both_actors(self):
        self.category()
        row = m.ProductCategory.objects.get()
        owner = editorial.OwnerActor(self.account, self.site)
        with self.assertRaises(Exception):  # draft cannot publish
            editorial.publish(row, owner)
        # approved without reviewed_at is refused for either actor
        m.ProductCategory.objects.filter(pk=row.pk).update(status="approved", reviewed_at=None)
        row.refresh_from_db()
        with self.assertRaises(Exception):
            editorial.publish(row, owner)
        # reviewed_at is the gate: an approval by either actor sets it, reviewed_by may be null
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        staff = get_user_model().objects.create_user("st2", "s2@example.test", "pw", is_staff=True)
        m.ProductCategory.objects.filter(pk=row.pk).update(reviewed_at=timezone.now(), reviewed_by=None)
        row.refresh_from_db()
        self.assertEqual(editorial.publish(row, staff).published_by, staff)
        editorial.archive(row, owner)
        editorial.restore(row, owner)
        editorial.submit(row, owner)
        editorial.approve(row, staff)
        self.assertEqual(editorial.publish(row, owner).status, "published")

    def test_marketing_file_and_media_upload_and_stream(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        local_private_store(self, directory)
        res = self.ok(self.api("post", "marketing-resources/", {"title": "Guide"}), 201)
        got = self.client.post(f"{self.base}marketing-resources/{res['id']}/file/",
                               {"file": SimpleUploadedFile("a.pdf", PDF, "application/pdf"), "kind": "file"},
                               secure=True, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(got.status_code, 200, got.content)
        self.assertEqual(m.MarketingResource.objects.get().updated_by_id, None)
        with mock.patch("apps.catalog.media.save", return_value="pic/media/" + "a" * 32 + ".png"):
            up = self.client.post(f"{self.base}media/", {"file": SimpleUploadedFile("a.png", PNG, "image/png")},
                                  secure=True, HTTP_ORIGIN=ORIGIN)
        media = self.ok(up, 201)
        self.assertIsNone(m.PicMedia.objects.get().created_by_id)
        doc = self.client.post(f"{self.base}media/", {"file": SimpleUploadedFile("g.pdf", PDF, "application/pdf"),
                                                      "restricted": "true", "name": "Guide"},
                               secure=True, HTTP_ORIGIN=ORIGIN)
        doc = self.ok(doc, 201)
        streamed = self.api("get", f"media/{doc['id']}/file/")
        self.assertEqual((streamed.status_code, streamed.content), (200, PDF))
        self.assertEqual(private_files.read(m.PicMedia.objects.get(pk=doc["id"]).key), PDF)
        names = [e.event for e in self.events()]
        self.assertEqual((names.count("pic.upload"), names.count("pic.media")), (1, 2))
        self.assertEqual(media["kind"], "image")
        # an upload from another origin is refused
        bad = self.client.post(f"{self.base}media/", {"file": SimpleUploadedFile("a.png", PNG, "image/png")},
                               secure=True, HTTP_ORIGIN="https://evil.example")
        self.assertEqual(bad.status_code, 403)


class AuditAtomicTests(OwnerPimCase):
    def test_a_failed_audit_rolls_the_write_back(self):
        with mock.patch("apps.education.api_owner_pim.AccountAuditEvent.objects.create", side_effect=RuntimeError("x")):
            response = self.api("post", "categories/", {"code": "x", "slug": "x", "name": "X"})
        self.assertEqual(response.status_code, 500)
        self.assertFalse(m.ProductCategory.objects.exists())
        self.assertEqual(self.events(), [])


class HqStillWorksTests(OwnerPimCase):
    def test_hq_actor_still_records_the_user_and_a_non_staff_user_is_refused(self):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create_user("plain", "p@example.test", "pw", is_staff=False)
        with self.assertRaises(Exception):
            editorial.require_staff(user)
        staff = get_user_model().objects.create_user("st", "s@example.test", "pw", is_staff=True)
        editorial.require_staff(staff)
        self.assertIs(editorial.by(staff), staff)
        self.assertIsNone(editorial.by(editorial.OwnerActor(self.account, self.site)))
        # an owner actor of a site that is not the catalog owner is refused
        ben_site = Site.objects.get(public_id=self.ben_site_id)
        with self.assertRaises(Exception):
            editorial.require_staff(editorial.OwnerActor(self.account, ben_site))


class VariantNameTests(OwnerPimCase):
    def variant(self):
        cat = self.category()
        fam = self.ok(self.api("post", "families/", {"category": cat["id"], "slug": "stevia", "name": "Stevia"}), 201)
        make_product(code="B-200", name="Product B-200")
        return self.ok(self.api("post", f"families/{fam['id']}/new-variant/", {"slug": "can", "sku": "B-200"}), 201)

    def test_owner_rename_writes_catalog_revision_and_audit_without_names(self):
        from apps.catalog.models import CatalogProduct, CatalogProductRevision
        var = self.variant()
        product = CatalogProduct.objects.get(public_id=var["product"]["id"])
        before = product.revision
        got = self.ok(self.api("patch", f"variants/{var['id']}/", {"name": "  Owner Name "}))
        self.assertEqual(got["product"]["name"], "Owner Name")
        product.refresh_from_db()
        self.assertEqual((product.name, product.revision), ("Owner Name", before + 1))
        rev = CatalogProductRevision.objects.get(product=product, revision=before + 1)
        self.assertEqual((rev.name, rev.source, rev.changed_by_account_id, rev.changed_by_site_id),
                         ("Owner Name", "owner", self.account.pk, self.site.pk))
        event = self.events()[-1]
        self.assertEqual(event.event, "pic.save")
        self.assertNotIn("Owner Name", json.dumps(event.detail))

    def test_validation_message_on_the_name_field(self):
        var = self.variant()
        for bad in ("", "  ", "x" * 121):
            response = self.api("patch", f"variants/{var['id']}/", {"name": bad})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"]["field"], "name")
            self.assertEqual(response.json()["error"]["message"], "Use 1 to 120 characters.")

    def test_gates_still_404(self):
        var = self.variant()
        body = {"name": "Nope"}
        self.error(self.api("patch", f"variants/{var['id']}/", body, client=self.ben, site_id=self.ben_site_id),
                   404, "not_found")
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.api("patch", f"variants/{var['id']}/", body), 404, "not_found")
        from apps.catalog.models import CatalogProduct
        self.assertEqual(CatalogProduct.objects.get(public_id=var["product"]["id"]).name, "Product B-200")

    def test_past_order_lines_keep_their_name(self):
        from apps.payments.tests.base import use_local_private_store
        from apps.shop.models import ShopOrderLine
        from apps.shop.tests.owner_base import make_order
        use_local_private_store(self)
        var = self.variant()
        order, _ = make_order(self.site)
        self.ok(self.api("patch", f"variants/{var['id']}/", {"name": "After"}))
        self.assertEqual(ShopOrderLine.objects.get(order=order).name, "Fixture A")
