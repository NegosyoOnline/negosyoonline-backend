"""members_import_distributors: dry run, apply, idempotent re-run, rejected lines, file kept out of Git."""
import tempfile
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.billing.tests.base import make_subscription
from apps.members.models import DistributorInvite
from apps.operators.models import OperatorAuditEntry
from apps.storefront.tests.base import SurfaceTestCase

CSV = """username,mobile,name,email
Alpha,09170000001,Alma One,Alma@Example.test
beta,+639170000002,,
gamma,0917 000 0003,Gina Three,not-an-email
ALPHA,09170000009,Dup,
delta,12345,Bad Mobile,
epsilon,09170000001,Same Mobile,
"""


class ImportCase(SurfaceTestCase):
    def setUp(self):
        super().setUp()
        self.site = make_subscription().site
        self.other = make_subscription(email="ben@example.test", name="bens-store").site
        get_user_model().objects.create_user("opie", "o@example.test", "pw", is_staff=True)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def file(self, text=CSV, name="list.csv"):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_import(self, *extra, site=None, path=None):
        out = StringIO()
        call_command("members_import_distributors", "--site", site or self.site.public_id,
                     "--file", path or self.file(), *extra, stdout=out)
        return out.getvalue()


class ImportTests(ImportCase):
    def test_dry_run_reports_counts_and_writes_nothing(self):
        out = self.run_import()
        self.assertIn("Dry run", out)
        self.assertIn('"new": 3', out)
        self.assertIn('"duplicate_in_file": 1', out)
        self.assertIn('"invalid_mobile": 1', out)
        self.assertIn('"mobile_used_by_another_invite": 1', out)
        self.assertIn('"invalid_email": 1', out)
        self.assertEqual(DistributorInvite.objects.count(), 0)
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_distributors_imported").count(), 0)

    def test_the_report_has_line_numbers_and_never_a_name_or_a_mobile(self):
        out = self.run_import()
        self.assertIn("duplicate_in_file lines: 5", out)
        self.assertIn("invalid_mobile lines: 6", out)
        self.assertIn("mobile_used_by_another_invite lines: 7", out)
        self.assertIn("invalid_email lines: 4", out)
        for secret in ("Alma", "Alpha", "09170000001", "+63917", "Example.test", "Gina"):
            self.assertNotIn(secret, out)

    def test_apply_needs_an_active_staff_operator(self):
        with self.assertRaises(CommandError):
            self.run_import("--apply")
        with self.assertRaises(CommandError):
            self.run_import("--apply", "--operator", "nobody")
        self.assertEqual(DistributorInvite.objects.count(), 0)

    def test_apply_writes_rows_normalised_and_one_audit_entry(self):
        self.run_import("--apply", "--operator", "opie")
        rows = {r.username: r for r in DistributorInvite.objects.filter(site=self.site)}
        self.assertEqual(set(rows), {"Alpha", "beta", "gamma"})
        self.assertEqual((rows["Alpha"].mobile, rows["Alpha"].full_name, rows["Alpha"].email),
                         ("+639170000001", "Alma One", "alma@example.test"))
        self.assertEqual(rows["gamma"].mobile, "+639170000003")
        self.assertEqual(rows["gamma"].email, "")  # invalid email: imported without it
        self.assertEqual(rows["beta"].full_name, "")
        entries = OperatorAuditEntry.objects.filter(action="members_distributors_imported")
        self.assertEqual(entries.count(), 1)
        detail = entries.get().detail
        self.assertEqual(detail["operator"], "opie")
        self.assertEqual(detail["counts"]["new"], 3)
        self.assertNotIn("09170000001", str(detail))

    def test_a_rerun_is_idempotent(self):
        self.run_import("--apply", "--operator", "opie")
        out = self.run_import("--apply", "--operator", "opie")
        self.assertIn('"unchanged": 3', out)
        self.assertIn('"new": 0', out)
        self.assertIn('"updated": 0', out)
        self.assertEqual(DistributorInvite.objects.count(), 3)

    def test_a_changed_row_is_updated_and_a_claimed_row_is_never_touched(self):
        self.run_import("--apply", "--operator", "opie")
        DistributorInvite.objects.filter(username="beta").update(claimed_at="2026-12-01T00:00:00Z")
        text = "alpha,09170000011,New Name,\nbeta,09170000012,Other,\n"
        out = self.run_import("--apply", "--operator", "opie", path=self.file(text, "second.csv"))
        self.assertIn('"updated": 1', out)
        self.assertIn('"already_claimed": 1', out)
        self.assertEqual(DistributorInvite.objects.get(username="Alpha").mobile, "+639170000011")
        beta = DistributorInvite.objects.get(username="beta")
        self.assertEqual((beta.mobile, beta.full_name), ("+639170000002", ""))

    def test_a_row_is_per_site(self):
        self.run_import("--apply", "--operator", "opie")
        self.run_import("--apply", "--operator", "opie", site=self.other.public_id)
        self.assertEqual(DistributorInvite.objects.filter(site=self.site).count(), 3)
        self.assertEqual(DistributorInvite.objects.filter(site=self.other).count(), 3)

    def test_unknown_site_is_refused(self):
        with self.assertRaises(CommandError):
            self.run_import(site="site_nope")

    def test_a_file_inside_the_repository_is_refused(self):
        inside = Path(settings.BASE_DIR) / "apps" / "members" / "tests" / "_distributors_test.csv"
        inside.write_text(CSV, encoding="utf-8")
        self.addCleanup(inside.unlink)
        with self.assertRaises(CommandError) as raised:
            self.run_import(path=str(inside))
        self.assertIn("inside the repository", str(raised.exception))
        self.assertEqual(DistributorInvite.objects.count(), 0)

    def test_header_is_optional(self):
        out = self.run_import(path=self.file("only,09170000021\n", "nohead.csv"))
        self.assertIn('"new": 1', out)

    def test_a_missing_file_is_refused(self):
        with self.assertRaises(CommandError):
            self.run_import(path=str(self.dir / "nope.csv"))


RANKED = """username,mobile,name,email,rank
a1,09170000011,,,Gold ED
a2,09170000012,,,  senior   DIRECTOR
a3,09170000013,,,platinum_ed
a4,09170000014,,,Diamond ED
a5,09170000015,,,
a6,09170000016,,,Captain
a7,09170000017
"""


class RankImportTests(ImportCase):
    def ranks(self):
        return {r.username: r.rank for r in DistributorInvite.objects.filter(site=self.site)}

    def test_labels_codes_and_blank_are_read_and_an_unknown_label_refuses_its_line(self):
        out = self.run_import("--apply", "--operator", "opie", path=self.file(RANKED))
        self.assertEqual(self.ranks(), {"a1": "gold_ed", "a2": "senior_director", "a3": "platinum_ed",
                                        "a4": "diamond_ed", "a5": None, "a7": None})
        self.assertIn('"unknown_rank": 1', out)
        self.assertIn("unknown_rank lines: 7", out)
        self.assertNotIn("Captain", out)
        # The report carries the site's random public ID, which may contain "a6"; the line
        # number (7) is what identifies the refused row, never its username.
        self.assertNotRegex(out.replace(self.site.public_id, ""), r"\ba6\b")

    def test_a_file_without_the_rank_column_still_loads(self):
        self.run_import("--apply", "--operator", "opie")
        self.assertEqual(set(self.ranks().values()), {None})

    def test_blank_keeps_and_a_different_rank_wins_on_re_import(self):
        self.run_import("--apply", "--operator", "opie", path=self.file("a1,09170000011,,,Director\n"))
        out = self.run_import("--apply", "--operator", "opie", path=self.file("a1,09170000011,,,\n"))
        self.assertIn('"unchanged": 1', out)
        self.assertEqual(self.ranks(), {"a1": "director"})
        out = self.run_import("--apply", "--operator", "opie", path=self.file("a1,09170000011,,,Executive Director\n"))
        self.assertIn('"updated": 1', out)
        self.assertEqual(self.ranks(), {"a1": "executive_director"})
        out = self.run_import("--apply", "--operator", "opie", path=self.file("a1,09170000011,,,Gold ED\n"))
        self.assertEqual(self.ranks(), {"a1": "gold_ed"})

    def test_an_unknown_rank_on_an_existing_row_leaves_it_untouched(self):
        self.run_import("--apply", "--operator", "opie", path=self.file("a1,09170000011,,,Director\n"))
        self.run_import("--apply", "--operator", "opie", path=self.file("a1,09170000011,,,Nope\n"))
        self.assertEqual(self.ranks(), {"a1": "director"})
