"""Set up a fraternity client (dry run unless --apply).

    manage.py fraternity_provision --owner EMAIL --name "NAME" --subdomain WORD \\
        --admin-first NAME --admin-last NAME --admin-batch N --admin-email EMAIL --admin-mobile NUMBER [--apply]

The owner account must exist, be verified and have no site yet (one account, one site). Billing
exemption stays the separate billing command. Output holds ids only.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.common.errors import ApiError
from apps.fraternity import provision
from apps.fraternity.models import FIRST_BATCH, LAST_BATCH


class Command(BaseCommand):
    help = "Set up a fraternity site and its first admin (dry run unless --apply)."

    def add_arguments(self, parser):
        for name in ("owner", "name", "subdomain", "admin-first", "admin-last", "admin-email", "admin-mobile"):
            parser.add_argument(f"--{name}", required=True)
        parser.add_argument("--admin-batch", required=True, type=int)
        parser.add_argument("--apply", action="store_true", help="write the change (default: dry run)")

    def handle(self, *args, **options):
        first, last = options["admin_first"].strip(), options["admin_last"].strip()
        batch, apply = options["admin_batch"], options["apply"]
        if not (1 <= len(first) <= 60 and 1 <= len(last) <= 59):
            raise CommandError("Give the admin's first and last name.")
        if not FIRST_BATCH <= batch <= LAST_BATCH:
            raise CommandError(f"The batch is {FIRST_BATCH} to {LAST_BATCH}.")
        self.stdout.write("APPLY" if apply else "DRY RUN: nothing is written. Add --apply to write.")
        try:
            site, profile = provision.provision(
                owner_email=options["owner"], display_name=options["name"], subdomain=options["subdomain"],
                admin={"first_name": first, "last_name": last, "batch": batch, "email": options["admin_email"],
                       "mobile": options["admin_mobile"]},
                apply=apply,
            )
        except ApiError as refused:
            fields = "; ".join(f"{k}: {' '.join(v)}" for k, v in (refused.fields or {}).items())
            raise CommandError(f"Refused, nothing was written: {refused.message} {fields}".strip()) from None
        if apply:
            self.stdout.write(f"Created site {site.public_id} and admin {profile.public_id}.")
        else:
            self.stdout.write("Everything checked. Nothing was written.")
            self.stdout.write("Read the admin's email back before --apply: it is how the admin signs in the first time.")
