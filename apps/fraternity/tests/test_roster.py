"""The roster, one line at a time and from a CSV file."""
from apps.fraternity import roster
from apps.fraternity.models import FraternityAudit, FraternityRosterEntry

from .helpers import RouteTestCase

HEADER = "first_name,last_name,batch,email,mobile\n"


def file(*lines, header=HEADER):
    return (header + "".join(f"{line}\n" for line in lines)).encode()


class RosterTests(RouteTestCase):
    def test_save_list_and_remove(self):
        admin = self.admin()
        entry = self.ok(self.as_(admin, "admin/roster/save/", first_name="Dan", last_name="Reyes", batch=3,
                                 email="Dan@Example.test", mobile="09175550010"))["entry"]
        self.assertEqual((entry["email"], entry["mobile"], entry["linked"]),
                         ("dan@example.test", "+639175550010", False))
        self.assert_error(self.as_(admin, "admin/roster/save/", first_name="Other", last_name="One", batch=3,
                                   email="dan@example.test"), 409, "roster_duplicate")
        for body in ({"first_name": "A"}, {"first_name": "A", "last_name": "B", "batch": 36},
                     {"first_name": "A", "last_name": "B", "batch": 1, "email": "nope"}):
            self.assert_error(self.as_(admin, "admin/roster/save/", **body), 400, "invalid_request")
        changed = self.ok(self.as_(admin, "admin/roster/save/", id=entry["id"], batch=4, email=""))["entry"]
        self.assertEqual((changed["batch"], changed["email"], changed["first_name"]), (4, "", "Dan"))
        self.assertEqual(self.ok(self.as_(admin, "admin/roster/", q="reyes", batch=4, linked=False))["total"], 1)
        self.assertEqual(self.ok(self.as_(admin, "admin/roster/", linked=True))["total"], 0)
        self.assertEqual(self.ok(self.as_(admin, "admin/roster/remove/", id=entry["id"])), {"ok": True})
        self.assertFalse(FraternityRosterEntry.objects.exists())

    def test_a_linked_line_is_not_removed(self):
        admin, member = self.admin(), self.person()
        entry = FraternityRosterEntry.objects.create(
            site=self.site, first_name="A", last_name="B", batch=1, profile=member)
        self.assert_error(self.as_(admin, "admin/roster/remove/", id=entry.public_id), 409, "roster_linked")


class ImportTests(RouteTestCase):
    def preview(self, admin, content, **kwargs):
        return self.form(admin, "admin/roster/import/preview/", content, **kwargs)

    def confirm(self, admin, content, preview, **changes):
        fields = {"digest": preview["digest"], "expected_new": str(preview["new"]), "confirm": "true", **changes}
        return self.form(admin, "admin/roster/import/confirm/", content, **fields)

    def test_preview_counts_new_duplicate_and_refused_and_confirm_adds_the_new(self):
        admin = self.admin()
        FraternityRosterEntry.objects.create(
            site=self.site, first_name="Old", last_name="Timer", batch=2, email="old@example.test")
        FraternityRosterEntry.objects.create(
            site=self.other_site, first_name="Ana", last_name="Cruz", batch=1, email="ana@example.test")
        content = file(
            "Ana,Cruz,1,ana@example.test,09175550020",
            "Ana,Again,1,ANA@example.test,",
            "Old,Timer,2,,",
            "Old,Timer,2,different@example.test,",
            "Ben,Lee,36,,",
            "Cal,Uy,5,not-an-email,",
            "Too,Few,5",
            "",
            "Eve,Tan,5,,09175550020",
        )
        preview = self.ok(self.preview(admin, content))
        self.assertEqual((preview["new"], preview["duplicate"], preview["refused"]), (2, 3, 3))
        self.assertEqual([line["result"] for line in preview["lines"]],
                         ["new", "duplicate", "duplicate", "new", "refused", "refused", "refused", "duplicate"])
        self.assertEqual(preview["lines"][0], {"line": 2, "result": "new", "reason": "", "name": "Ana Cruz",
                                               "batch": 1})
        self.assertTrue(all(line["reason"] for line in preview["lines"] if line["result"] != "new"))
        self.assertEqual(FraternityRosterEntry.objects.filter(site=self.site).count(), 1)
        self.assertEqual(self.ok(self.confirm(admin, content, preview)), {"added": 2})
        self.assertEqual(FraternityRosterEntry.objects.filter(site=self.site).count(), 3)
        self.assertEqual(FraternityAudit.objects.get(action="roster_imported").detail,
                         {"added": 2, "duplicate": 3, "refused": 3})
        self.assert_error(self.confirm(admin, content, preview), 409, "import_changed")

    def test_a_changed_file_count_or_roster_is_409_and_confirm_is_required(self):
        admin = self.admin()
        content = file("Ana,Cruz,1,ana@example.test,")
        preview = self.ok(self.preview(admin, content))
        self.assert_error(self.confirm(admin, file("Ana,Cruz,2,ana@example.test,"), preview), 409, "import_changed")
        self.assert_error(self.confirm(admin, content, preview, expected_new="2"), 409, "import_changed")
        self.assert_error(self.confirm(admin, content, preview, confirm="false"), 400, "invalid_request")
        self.assert_error(self.confirm(admin, content, preview, extra="1"), 400, "invalid_request")
        FraternityRosterEntry.objects.create(
            site=self.site, first_name="Ana", last_name="Cruz", batch=1, email="ana@example.test")
        self.assert_error(self.confirm(admin, content, preview), 409, "import_changed")

    def test_bad_files_and_limits(self):
        admin = self.admin()
        for content in (b"", b"\xff\xfe\x00", file("a,b,1,,", header="name,batch\n"), b"first_name,\x00", file('a,"b')):
            self.assert_error(self.preview(admin, content), 400, "invalid_file")
        self.assert_error(self.form(admin, "admin/roster/import/preview/"), 400, "invalid_file")
        self.assert_error(self.preview(admin, b"x" * (roster.MAX_BYTES + 1)), 400, "file_too_large")
        many = file(*(f"P{n},Q,1,," for n in range(roster.MAX_LINES + 1)))
        self.assert_error(self.preview(admin, many), 400, "too_many_lines")

    def test_the_first_200_lines_are_shown_with_full_counts(self):
        admin = self.admin()
        preview = self.ok(self.preview(admin, file(*(f"P{n},Q,1,," for n in range(250)))))
        self.assertEqual((preview["new"], len(preview["lines"])), (250, 200))

    def test_a_cell_quoted_by_our_export_is_read_back_and_header_order_does_not_matter(self):
        admin = self.admin()
        content = file("'+639175550030,1,,Q,P", header="mobile,batch,email,last_name,first_name\n")
        preview = self.ok(self.preview(admin, content))
        self.ok(self.confirm(admin, content, preview))
        self.assertEqual(FraternityRosterEntry.objects.get().mobile, "+639175550030")
