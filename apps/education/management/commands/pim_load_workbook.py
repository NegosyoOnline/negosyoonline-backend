"""Load the reviewed Product Information workbook (JSON) into the Santé Product Information Center.

    manage.py pim_load_workbook apps/education/data/pim_workbook_2026-12-06.json            # dry run
    manage.py pim_load_workbook FILE --apply [--manifest PATH] [--operator USER] [--allow-rejected]
    manage.py pim_load_workbook --reverse MANIFEST.json

The default is a dry run: the whole load runs through the editor's own rules and is rolled back, so the
counts and every rejected row (tab, row, reason) are exactly what --apply would do. --apply writes in one
transaction (any error rolls everything back), refuses while any row is rejected unless --allow-rejected,
publishes what it loads (approved then published, reviewed_at/published_at set, every *_by column null),
writes a manifest of the created ids and the before-state of every updated row, and records one
OperatorAuditEntry (file sha256, counts, ids). --reverse puts the updated rows back and deletes the
created ones. Text only; no media, no private files. Output never holds a secret.

See docs/runbooks/pim-workbook-load.md.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.common.errors import ApiError
from apps.education import pim_workbook
from apps.operators import audit

TARGET = "pim_workbook"


def _error_text(error):
    return pim_workbook.describe(error)


class Command(BaseCommand):
    help = "Load the Product Information workbook JSON into the Santé PIC (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("file", nargs="?", help="the workbook JSON (scripts/pim_workbook_to_json.py)")
        parser.add_argument("--apply", action="store_true", help="write; without it, a dry run")
        parser.add_argument("--allow-rejected", action="store_true",
                            help="with --apply: load the accepted rows although some rows are rejected")
        parser.add_argument("--manifest", default="",
                            help="where --apply writes the manifest (default: a file here; '-' prints it to stdout)")
        parser.add_argument("--operator", default="", help="username of an active staff user, for the audit entry")
        parser.add_argument("--reverse", default="", metavar="MANIFEST",
                            help="undo a load from its manifest ('-' reads stdin)")

    def handle(self, *args, **options):
        try:
            if options["reverse"]:
                return self.reverse(options)
            if not options["file"]:
                raise CommandError("Give the workbook JSON file, or --reverse MANIFEST.")
            return self.load(options)
        except ApiError as refusal:
            raise CommandError(_error_text(refusal)) from None

    def operator(self, options):
        if not options["operator"]:
            return None
        user = get_user_model().objects.filter(username=options["operator"], is_active=True, is_staff=True).first()
        if user is None:
            raise CommandError("--operator must name an active staff user.")
        return user

    def load(self, options):
        sha, document = pim_workbook.read_document(options["file"])
        self.stdout.write(f"Workbook file sha256: {sha}")
        apply = options["apply"]
        operator = self.operator(options) if apply else None
        manifest_path = None
        to_stdout = options["manifest"] == "-"
        if apply and not to_stdout:
            manifest_path = Path(options["manifest"] or f"pim_load_manifest_{sha[:12]}_"
                                 f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}.json")
            if manifest_path.exists():
                raise CommandError(f"{manifest_path} already exists; give another --manifest path.")
        load = pim_workbook.run(document, apply=apply, allow_rejected=options["allow_rejected"])
        applied = apply and (not load.rejected or options["allow_rejected"])
        self.stdout.write(load.report(dry_run=not applied))
        if apply and not applied:
            raise CommandError(f"Nothing was written: {len(load.rejected)} row(s) are rejected. Fix the file, or "
                               "run again with --allow-rejected to load the accepted rows.")
        if applied and not (load.created or load.updated):
            self.stdout.write("\nNothing to write: every row is already loaded as the file says "
                              "(no manifest, no audit entry).")
        elif applied:
            manifest = pim_workbook.manifest_of(load, sha)
            text = json.dumps(manifest, ensure_ascii=False, indent=1) + "\n"
            if not to_stdout:
                manifest_path.write_text(text, encoding="utf-8")
            counts = {kind: dict(load.counts[kind]) for kind in pim_workbook.KIND_ORDER}
            audit.record(operator, "pim_workbook_loaded", target_type=TARGET, target_id=sha[:32], detail={
                "file_sha256": sha, "counts": counts, "rejected": len(load.rejected),
                "created": [{"model": label, "id": pk} for label, pk in load.created],
                "updated": [{"model": label, "id": pk} for (label, pk) in load.updated]})
            if to_stdout:
                self.stdout.write("\n===== BEGIN MANIFEST =====\n" + text + "===== END MANIFEST =====\n"
                                  "Save everything between the two lines to a file now: --reverse needs it.")
            else:
                self.stdout.write(f"\nManifest written: {manifest_path}  (keep it: --reverse needs it)")

    def reverse(self, options):
        try:
            raw = (sys.stdin.read() if options["reverse"] == "-"
                   else Path(options["reverse"]).read_text(encoding="utf-8"))
            manifest = json.loads(raw)
        except (OSError, ValueError):
            raise CommandError("The manifest could not be read.") from None
        restored, deleted, missing = pim_workbook.reverse(manifest)
        audit.record(None, "pim_workbook_reversed", target_type=TARGET, target_id=str(manifest["file_sha256"])[:32],
                     detail={"file_sha256": manifest["file_sha256"], "restored": restored, "deleted": deleted,
                             "missing": missing})
        self.stdout.write(f"Reversed: {restored} row(s) restored, {deleted} created row(s) deleted, "
                          f"{missing} not found.")
