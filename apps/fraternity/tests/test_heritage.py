"""Heritage items and their private files."""
import io
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image

from apps.common import private_files
from apps.fraternity import heritage
from apps.fraternity.models import SUSPENDED, FraternityAudit, FraternityHeritageItem, FraternityProfile

from .base import BASE, HOST, NOT_FOUND, OTHER_HOST, SECRET, FraternityTestCase

PDF_BYTES = b"%PDF-1.4\n% sample\n%%EOF\n"


def picture(fmt="PNG", size=(40, 30), exif=False):
    out = io.BytesIO()
    image = Image.new("RGB", size, (10, 90, 40))
    extra = {}
    if exif:
        data = Image.Exif()
        data[0x010F] = "SampleCameraMaker"
        extra["exif"] = data.tobytes()
    image.save(out, fmt, **extra)
    return out.getvalue()


def upload(content, content_type="image/png", name="sample.png"):
    return SimpleUploadedFile(name, content, content_type=content_type)


class HeritageTestCase(FraternityTestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        settings_ = override_settings(
            DEBUG=True, PRIVATE_FILES_DIR=self.directory, PRIVATE_BLOB_READ_WRITE_TOKEN="")
        settings_.enable()
        self.addCleanup(settings_.disable)

    def form(self, token, host=HOST, **fields):
        data = {"host": host, "visitor_ip": "203.0.113.50", "token": token, **fields}
        return self.client.post(
            BASE + "admin/heritage/save/", data, secure=True,
            HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def save(self, profile, host=HOST, **fields):
        return self.form(self.token(profile), host=host, **fields)

    def made(self, admin, **fields):
        return self.ok(self.save(admin, **{"kind": "photo", "title": "Sample", **fields}))["item"]

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def publish(self, admin, item):
        return self.ok(self.as_(admin, "admin/heritage/state/", id=item["id"], state="published"))

    def row(self, item):
        return FraternityHeritageItem.objects.get(public_id=item["id"])

    def files(self):
        return [path for path in Path(self.directory).rglob("*") if path.is_file()]


class HeritageFileTests(HeritageTestCase):
    def test_a_photo_is_stored_private_reencoded_and_served_with_safe_headers(self):
        admin, member = self.admin(), self.person()
        item = self.made(admin, file=upload(picture("PNG", (3000, 1000))))
        self.assertEqual((item["state"], item["has_file"], item["content_type"]), ("draft", True, "image/jpeg"))
        self.assertEqual(
            set(item),
            {"id", "kind", "title", "body", "position", "state", "has_file", "content_type", "size"})
        self.assertTrue(self.row(item).file_key.startswith(f"fraternity/heritage/site-{self.site.pk}/"))
        self.publish(admin, item)
        response = self.as_(member, "heritage/file/", id=item["id"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertFalse(response.has_header("Content-Disposition"))
        self.assertEqual(Image.open(io.BytesIO(response.content)).size, (2000, 667))
        self.assertEqual(len(response.content), item["size"])

    def test_hidden_picture_data_is_removed(self):
        item = self.made(self.admin(), file=upload(picture("JPEG", exif=True), "image/jpeg", "a.jpg"))
        content = private_files.read(self.row(item).file_key)
        self.assertNotIn(b"SampleCameraMaker", content)
        self.assertFalse(Image.open(io.BytesIO(content)).getexif())

    def test_a_document_downloads_as_an_attachment(self):
        admin, member = self.admin(), self.person()
        item = self.made(admin, kind="document", title="Our By Laws",
                         file=upload(PDF_BYTES, "application/pdf", "x.pdf"))
        self.publish(admin, item)
        response = self.as_(member, "heritage/file/", id=item["id"])
        self.assertEqual(response.content, PDF_BYTES)
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="our-by-laws.pdf"')
        self.assertIn("no-store", response["Cache-Control"])
        scan = self.made(admin, kind="document", title="Scan", file=upload(picture()))
        self.publish(admin, scan)
        response = self.as_(member, "heritage/file/", id=scan["id"])
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="scan.jpg"')

    def test_refused_files_store_nothing(self):
        admin = self.admin()
        big = upload(b"%PDF-1.4" + b"0" * (heritage.MAX_BYTES + 1), "application/pdf", "big.pdf")
        cases = [
            ("photo", upload(b"<html></html>"), "invalid_file_type"),
            ("photo", upload(PDF_BYTES, "application/pdf", "a.pdf"), "invalid_file_type"),
            ("photo", upload(PDF_BYTES, "image/png", "a.png"), "invalid_file_type"),
            ("document", upload(b"MZ....", "application/pdf", "a.pdf"), "invalid_file_type"),
            ("document", big, "file_too_large"),
            ("photo", upload(b"\x89PNG\r\n\x1a\n" + b"broken"), "invalid_file"),
            ("text", upload(picture()), "invalid_file"),
        ]
        for kind, file, code in cases:
            self.assert_error(self.save(admin, kind=kind, title="x", file=file), 400, code)
        with mock.patch.object(heritage, "MAX_PIXELS", 100):
            self.assert_error(
                self.save(admin, kind="photo", title="x", file=upload(picture())), 400, "file_too_large")
        self.assertEqual(self.files(), [])
        self.assertFalse(FraternityHeritageItem.objects.exists())

    def test_form_values_are_checked(self):
        admin = self.admin()
        for fields in ({"title": "x"}, {"kind": "video", "title": "x"}, {"kind": "photo", "title": "x"},
                       {"kind": "document", "title": "x"}, {"kind": "text", "title": " "},
                       {"kind": "text", "title": "x", "state": "published"}):
            self.assert_error(self.save(admin, **fields), 400, "invalid_request")
        item = self.made(admin, kind="text", body="Words")
        self.assertEqual((item["body"], self.row(item).body), ("Words", "Words"))
        self.assert_error(self.save(admin, id=item["id"], kind="photo", title="x"), 400, "invalid_request")
        same = self.ok(self.save(admin, id=item["id"], kind="text", title="New", body="Other words"))["item"]
        self.assertEqual((same["title"], same["body"], same["has_file"]), ("New", "Other words", False))

    def test_replacing_a_file_removes_the_old_one_after_commit(self):
        admin = self.admin()
        item = self.made(admin, file=upload(picture()))
        old = self.row(item).file_key
        self.ok(self.save(admin, id=item["id"], title="Renamed"))
        self.assertEqual(self.row(item).file_key, old)
        with self.captureOnCommitCallbacks(execute=True):
            self.ok(self.save(admin, id=item["id"], title="Renamed", file=upload(picture(size=(20, 20)))))
        self.assertNotEqual(self.row(item).file_key, old)
        self.assertEqual(len(self.files()), 1)

    def test_a_failed_save_removes_the_new_file(self):
        admin = self.admin()
        with mock.patch("apps.fraternity.audit.note", side_effect=RuntimeError("boom")):
            response = self.save(admin, kind="photo", title="x", file=upload(picture()))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.files(), [])
        self.assertFalse(FraternityHeritageItem.objects.exists())

    def test_no_store_answers_503(self):
        with override_settings(DEBUG=False):
            self.assert_error(
                self.save(self.admin(), kind="photo", title="x", file=upload(picture())), 503,
                "store_unavailable")

    def test_the_key_is_in_no_answer_and_no_audit_row(self):
        admin, member = self.admin(), self.person()
        item = self.made(admin, file=upload(picture()))
        self.publish(admin, item)
        key = self.row(item).file_key.rsplit("/", 1)[1].split(".")[0]
        answers = [
            self.as_(admin, "admin/heritage/"), self.as_(member, "heritage/"),
            self.save(admin, id=item["id"], title="Sample"),
            self.as_(admin, "admin/heritage/move/", id=item["id"], direction="up"),
        ]
        for response in answers:
            self.assertNotIn(key, response.content.decode())
        self.assertNotIn(key, str(list(FraternityAudit.objects.values())))

    def test_erasing_a_site_can_remove_its_files_only(self):
        self.made(self.admin(), file=upload(picture()))
        self.ok(self.save(
            self.admin(self.other_site), host=OTHER_HOST, kind="photo", title="x", file=upload(picture())))
        self.assertEqual(heritage.delete_site_files(self.site), 1)
        self.assertEqual(len(self.files()), 1)


class HeritageListTests(HeritageTestCase):
    def test_members_see_published_items_by_position_and_moving_works(self):
        admin, member = self.admin(), self.person()
        first, second, third = (self.made(admin, kind="text", title=t) for t in ("A", "B", "C"))
        self.assertEqual([first["position"], second["position"], third["position"]], [1, 2, 3])
        for item in (first, third):
            self.publish(admin, item)

        def titles(who, path):
            return [item["title"] for item in self.ok(self.as_(who, path))["items"]]

        self.assertEqual(titles(member, "heritage/"), ["A", "C"])
        moved = self.ok(self.as_(admin, "admin/heritage/move/", id=third["id"], direction="up"))
        self.assertEqual(moved["item"]["position"], 2)
        self.assertEqual(titles(admin, "admin/heritage/"), ["A", "C", "B"])
        for item, direction in ((first, "up"), (second, "down")):
            self.ok(self.as_(admin, "admin/heritage/move/", id=item["id"], direction=direction))
        self.assertEqual(titles(admin, "admin/heritage/"), ["A", "C", "B"])
        self.ok(self.as_(admin, "admin/heritage/state/", id=first["id"], state="archived"))
        self.assertEqual(titles(member, "heritage/"), ["C"])

    def test_drafts_and_archived_files_are_not_served(self):
        admin, member = self.admin(), self.person()
        item = self.made(admin, file=upload(picture()))
        for state in ("draft", "archived"):
            self.ok(self.as_(admin, "admin/heritage/state/", id=item["id"], state=state))
            response = self.as_(member, "heritage/file/", id=item["id"])
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        text = self.made(admin, kind="text")
        self.publish(admin, text)
        self.assertEqual(self.as_(member, "heritage/file/", id=text["id"]).status_code, 404)

    def test_another_sites_item_is_404_and_members_get_404_on_admin_routes(self):
        admin, member = self.admin(), self.person()
        theirs = FraternityHeritageItem.objects.create(
            site=self.other_site, kind="text", title="Theirs", state="published", position=1)
        calls = [(member, "heritage/file/", {}), (admin, "admin/heritage/state/", {"state": "draft"}),
                 (admin, "admin/heritage/move/", {"direction": "up"})]
        for who, path, extra in calls:
            response = self.as_(who, path, id=theirs.public_id, **extra)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        self.assertEqual(self.save(admin, id=theirs.public_id, title="x").status_code, 404)
        self.assertEqual(self.ok(self.as_(member, "heritage/"))["items"], [])
        self.assertEqual(self.ok(self.as_(admin, "admin/heritage/"))["items"], [])
        theirs.refresh_from_db()
        self.assertEqual((theirs.title, theirs.state), ("Theirs", "published"))
        for path, extra in (("admin/heritage/", {}), ("admin/heritage/state/", {"id": "x", "state": "draft"}),
                            ("admin/heritage/move/", {"id": "x", "direction": "up"})):
            self.assertEqual(self.as_(member, path, **extra).status_code, 404, path)
        response = self.save(member, kind="text", title="x")
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual(FraternityHeritageItem.objects.count(), 1)

    def test_a_suspended_person_is_signed_out(self):
        admin = self.admin()
        token = self.token(admin)
        FraternityProfile.objects.filter(pk=admin.pk).update(status=SUSPENDED)
        for path, extra in (("heritage/", {}), ("heritage/file/", {"id": "x"}), ("admin/heritage/", {}),
                            ("admin/heritage/state/", {"id": "x", "state": "draft"}),
                            ("admin/heritage/move/", {"id": "x", "direction": "up"})):
            self.assert_error(self.post(path, token=token, **extra), 401, "signed_out")
        self.assert_error(self.form(token, kind="text", title="x"), 401, "signed_out")
