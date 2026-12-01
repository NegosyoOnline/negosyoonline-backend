"""Fill a store's linked Contacts groups from its Santé members (AUTO-GROUPS, z8uq9mn888).

    manage.py members_fill_auto_groups --site SITE           (dry run: counts only, nothing written)
    manage.py members_fill_auto_groups --site SITE --apply

Does the same check-and-fix the owner's "link a group" and the nightly reconcile do, for one store, in batches of
500 contacts. Prints counts only (add, remove, move, create), never a name or a number. --apply needs
SANTE_AUTO_GROUPS_ENABLED to be on. Production: only at Coach Ed's gate.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.inbox import auto_groups
from apps.sites.models import Site


class Command(BaseCommand):
    help = "Fill the linked auto-fill Contacts groups of one Santé store from its members (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the site's public id")
        parser.add_argument("--apply", action="store_true", help="write the changes (default: count only)")

    def handle(self, *args, **options):
        site = Site.objects.select_related("account").filter(public_id=options["site"], deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such site.")
        if options["apply"] and not auto_groups.enabled():
            raise CommandError("SANTE_AUTO_GROUPS_ENABLED is off; nothing was written.")
        linked = auto_groups.linked_groups(site)
        if not linked:
            self.stdout.write("No group of this site is linked to a status. Nothing to do.")
            return
        counts = auto_groups.reconcile(site, auto_groups.desired_for_site(site), apply=options["apply"])
        verb = "applied" if options["apply"] else "dry run (would)"
        self.stdout.write(
            f"{verb}: linked_groups={len(linked)} add={counts['add']} remove={counts['remove']} "
            f"move={counts['move']} create_contacts={counts['create']}"
        )
