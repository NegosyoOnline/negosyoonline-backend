"""Load the invited TWC distributors of one Santé site (ClickUp z8uq9mn1qg, BE-1).

    manage.py members_import_distributors --site SITE --file /path/outside/the/repo/list.csv           (dry run)
    manage.py members_import_distributors --site SITE --file ... --apply --operator STAFF_USERNAME

CSV columns, in this order: username, mobile, name (optional), email (optional), rank (optional). A first line whose first cell
is "username" is a header and is skipped. The file must live outside the repository work tree; it is never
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
from apps.common.errors import ApiError
from apps.common.phones import normalise_ph_mobile
from apps.members import contacts
from apps.members.models import DISTRIBUTOR_RANKS, DistributorInvite
from apps.operators import audit
from apps.sites import templates
from apps.sites.models import Site

USERNAME_MAX, NAME_MAX = 80, 120
CATEGORIES = ("new", "updated", "unchanged", "already_claimed", "invalid_mobile", "invalid_row",
              "duplicate_in_file", "mobile_used_by_another_invite", "invalid_email", "unknown_rank")
QUIET = ("new", "updated", "unchanged")  # counted, but no line numbers listed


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


def _rank_key(text):
    return " ".join(text.lower().replace("_", " ").split())


RANK_LOOKUP = {}
for _code, _label in DISTRIBUTOR_RANKS:
    RANK_LOOKUP[_rank_key(_code)] = _code
    RANK_LOOKUP[_rank_key(_label)] = _code


def _rows(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for number, cells in enumerate(csv.reader(handle), start=1):
            if not any(c.strip() for c in cells):
                continue
            if number == 1 and cells and cells[0].strip().lower() == "username":
                continue
            yield number, [c.strip() for c in cells] + [""] * 5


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
        counts = dict.fromkeys(CATEGORIES, 0)
        lines = {name: [] for name in CATEGORIES}
        with transaction.atomic():
            found = Site.objects.select_for_update().filter(public_id=site, deleted_at__isnull=True).first()
            if found is None or found.template != templates.SANTE:
                raise CommandError("No such Santé site. Nothing was written.")
            self._load(found, rows, counts, lines)
            if apply:
                audit.record(
                    operator_user, "members_distributors_imported", target_type="site", target_id=found.public_id,
                    detail={"counts": counts, "operator": operator_user.get_username(), "rows": len(rows)},
                )
            else:
                transaction.set_rollback(True)
        self.stdout.write(f"{'Applied' if apply else 'Dry run (nothing written)'}: site {found.public_id}, {len(rows)} rows")
        self.stdout.write(json.dumps(counts, indent=2, sort_keys=True))
        for name in CATEGORIES:
            if lines[name] and name not in QUIET:
                self.stdout.write(f"{name} lines: {', '.join(map(str, lines[name]))}")

    def _load(self, site, rows, counts, lines):
        def note(category, number):
            counts[category] += 1
            lines[category].append(number)

        seen = set()
        for number, cells in rows:
            username, mobile_raw, name, email_raw, rank_raw = cells[0], cells[1], cells[2], cells[3], cells[4]
            if not 1 <= len(username) <= USERNAME_MAX or len(name) > NAME_MAX:
                note("invalid_row", number)
                continue
            try:
                mobile = normalise_ph_mobile(mobile_raw)
            except ValueError:
                mobile = ""
            if not mobile or not mobile.isascii():
                note("invalid_mobile", number)
                continue
            rank = RANK_LOOKUP.get(_rank_key(rank_raw)) if rank_raw else None
            if rank_raw and rank is None:
                note("unknown_rank", number)
                continue
            if username.lower() in seen:
                note("duplicate_in_file", number)
                continue
            seen.add(username.lower())
            email = ""
            if email_raw:
                try:
                    email = contacts.clean_email(email_raw)
                except ApiError:
                    note("invalid_email", number)  # the row still goes in, without the email
            invite = DistributorInvite.objects.select_for_update().filter(site=site, username__iexact=username).first()
            if invite is not None and invite.claimed_at is not None:
                note("already_claimed", number)
                continue
            clash = DistributorInvite.objects.filter(site=site, mobile=mobile)
            if invite is not None:
                clash = clash.exclude(pk=invite.pk)
            if clash.exists():
                note("mobile_used_by_another_invite", number)
                continue
            if invite is None:
                DistributorInvite.objects.create(site=site, username=username, mobile=mobile, full_name=name, email=email, rank=rank)
                note("new", number)
                continue
            want = {"mobile": mobile, "full_name": name or invite.full_name, "email": email or invite.email,
                    "rank": rank or invite.rank}
            changed = [f for f, v in want.items() if getattr(invite, f) != v]
            if not changed:
                note("unchanged", number)
                continue
            for f in changed:
                setattr(invite, f, want[f])
            invite.save(update_fields=changed + ["updated_at"])
            note("updated", number)
