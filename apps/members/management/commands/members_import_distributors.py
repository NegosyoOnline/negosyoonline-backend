"""Load the invited TWC distributors of one Santé site (ClickUp z8uq9mn1qg, BE-1).

    manage.py members_import_distributors --site SITE --file /path/outside/the/repo/list.csv           (dry run)
    manage.py members_import_distributors --site SITE --file ... --apply --operator STAFF_USERNAME

CSV columns, in this order: username, mobile, name (optional), email (optional), rank (optional). A first line whose first cell
is "username" is a header and is skipped; a header that names first_name selects the owner's upload layout (username, mobile,
first_name, last_name, type, rank, sponsor_username, diamond_username), read by apps/members/distributor_import.py. The file must live outside the repository work tree; it is never
committed. Mobiles are normalised to +639XXXXXXXXX. A row is upserted by (site, lower(username)); a claimed row is
never touched. A re-run of the same file gives "unchanged" for every row. The dry run (the default) does the whole
run inside a transaction and rolls it back. It prints counts and rejected LINE NUMBERS only, never a name, a
username, a mobile or an email. An invalid email is reported and the row is imported without it. --apply writes one
audit entry with the counts and the operator. Production: only on Coach Ed's explicit OK after the dry-run counts.
"""
import csv
import json
import subprocess
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.management.commands import _shared
from apps.members import distributor_import
from apps.operators import audit
from apps.sites import templates
from apps.sites.models import Site


def _inside_repository(path):
    """True when the file sits inside this project's directory or any git work tree."""
    path = path.resolve()
    roots = [Path(settings.BASE_DIR).resolve()]
    try:
        top = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=10)
        if top.returncode == 0 and top.stdout.strip():
            roots.append(Path(top.stdout.strip()).resolve())
    except (OSError, subprocess.SubprocessError):
        pass
    return any(path == root or root in path.parents for root in roots)


def _rows(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        yield from distributor_import.parse(csv.reader(handle))


class Command(BaseCommand):
    help = "Load invited TWC distributors of a Santé site from a CSV kept outside Git (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the Santé site's public id")
        parser.add_argument("--file", required=True, help="CSV: username, mobile, name, email (outside the repository)")
        parser.add_argument("--apply", action="store_true", help="write; without it, a dry run")
        parser.add_argument("--operator", default="", help="the staff username, required with --apply")

    def handle(self, *args, site, file, apply, operator="", **options):
        operator_user = None
        if apply:
            if not operator:
                raise CommandError("--apply needs --operator STAFF_USERNAME. Nothing was written.")
            try:
                operator_user = _shared.staff_user(operator)
            except CommandError:
                raise CommandError("--operator must be an active staff user. Nothing was written.") from None
        path = Path(file)
        if not path.is_file():
            raise CommandError("The file could not be read. Nothing was written.")
        if _inside_repository(path):
            raise CommandError("The file is inside the repository. Keep the list outside Git. Nothing was written.")
        try:
            rows = list(_rows(path))
        except (OSError, UnicodeDecodeError, csv.Error):
            raise CommandError("The file could not be read as a CSV. Nothing was written.") from None
        counts, lines = distributor_import.new_tallies()
        with transaction.atomic():
            found = Site.objects.select_for_update().filter(public_id=site, deleted_at__isnull=True).first()
            if found is None or found.template != templates.SANTE:
                raise CommandError("No such Santé site. Nothing was written.")
            distributor_import.load(found, rows, counts, lines)
            if apply:
                audit.record(
                    operator_user, "members_distributors_imported", target_type="site", target_id=found.public_id,
                    detail={"counts": counts, "operator": operator_user.get_username(), "rows": len(rows)},
                )
            else:
                transaction.set_rollback(True)
        self.stdout.write(f"{'Applied' if apply else 'Dry run (nothing written)'}: site {found.public_id}, {len(rows)} rows")
        self.stdout.write(json.dumps(counts, indent=2, sort_keys=True))
        for name in distributor_import.CATEGORIES:
            if lines[name] and name not in distributor_import.QUIET:
                self.stdout.write(f"{name} lines: {', '.join(map(str, lines[name]))}")
