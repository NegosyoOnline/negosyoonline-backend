"""Link past direct prospects of a Santé site to its store owner (ClickUp z8uq9mptyy, plan section 12).

    manage.py sante_owner_backfill --site HOST                 # dry run: counts and ids, writes nothing
    manage.py sante_owner_backfill --site HOST --apply         # one transaction; prints the run id
    manage.py sante_owner_backfill --site HOST --revert RUN_ID

`--site` is the site's host (its web address) or its public id. Needs the owner link of that site. Only rows with
no referrer change; every changed row is logged; output holds counts, ids and the run id only, never a name,
email or mobile. See docs/runbooks/sante-owner-backfill.md.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.members import owner_backfill
from apps.sites.api_public import site_for_host
from apps.sites.models import Site

LABELS = {"visit": "visits", "order": "orders", "member": "members"}


def _find_site(value):
    site = site_for_host((value or "").strip().lower(), include_held=True)
    if site is None:
        site = Site.objects.filter(public_id=(value or "").strip(), deleted_at__isnull=True).first()
    if site is None:
        raise CommandError("No such site.")
    return site


class Command(BaseCommand):
    help = "Link past direct prospects of a site to its store owner (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the site's host or public id")
        parser.add_argument("--apply", action="store_true", help="write the changes (one transaction)")
        parser.add_argument("--revert", metavar="RUN_ID", help="undo the rows a past --apply run changed")
        parser.add_argument("--max-ids", type=int, default=200, help="ids printed per kind (0 = all)")

    def _print(self, title, rows, max_ids):
        self.stdout.write(title)
        for kind, label in LABELS.items():
            ids = rows[kind]
            shown = ids if max_ids <= 0 else ids[:max_ids]
            more = f" (+{len(ids) - len(shown)} more)" if len(shown) < len(ids) else ""
            self.stdout.write(f"  {label}: {len(ids)}" + (f" ids {', '.join(map(str, shown))}{more}" if ids else ""))

    def handle(self, *args, **options):
        if options["apply"] and options["revert"]:
            raise CommandError("Use --apply or --revert, not both.")
        site = _find_site(options["site"])
        max_ids = options["max_ids"]
        try:
            if options["revert"]:
                rows = owner_backfill.revert(site.pk, options["revert"])
                self._print(f"Reverted run {options['revert']} on site {site.public_id}:", rows, max_ids)
            elif options["apply"]:
                run_id, rows = owner_backfill.apply(site.pk)
                self._print(f"Applied on site {site.public_id}, run id {run_id}:", rows, max_ids)
            else:
                rows = owner_backfill.plan(site)
                self._print(f"DRY RUN on site {site.public_id} (nothing written); --apply would change:", rows, max_ids)
        except owner_backfill.BackfillRefused as error:
            raise CommandError(str(error)) from None
