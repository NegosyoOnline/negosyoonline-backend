"""LEGACY-INVITE-GROUPS (z8uq9mry2j): flag store contact groups that drop members, and sweep them once.

    manage.py inbox_legacy_invite_groups --site SITE_PUBLIC_ID                  dry run: counts for the flagged groups
    manage.py inbox_legacy_invite_groups --site S --group GRP_ID [--group ...]  dry run: also counts for those groups
    manage.py inbox_legacy_invite_groups --site S --group GRP_ID --apply        flag the groups and run the one-time sweep
    manage.py inbox_legacy_invite_groups --site S --apply                       sweep the already flagged groups
    manage.py inbox_legacy_invite_groups --site S --undo [--group G ...] [--since ISO]          dry run: per group, what would be put back
    manage.py inbox_legacy_invite_groups --site S --undo --apply [--group G ...] [--since ISO]  put them back and unflag those groups

A dry run changes nothing. A contact leaves a flagged group when its mobile matches a Member of the same site; the contact and
its other groups stay. Every removal is logged for undo. Prints group ids, names and counts, never a number.
Undo also clears the flag of each group it covers, so the contacts stay back.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.inbox import legacy_invite_groups as lig
from apps.inbox.models import ContactGroup
from apps.sites.models import Site


class Command(BaseCommand):
    help = "Flag store contact groups that drop members who already have an account, and sweep them (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the store's public id")
        parser.add_argument("--group", action="append", default=[], help="a group public id to flag (repeatable)")
        parser.add_argument("--apply", action="store_true", help="write the changes; without it nothing changes")
        parser.add_argument("--undo", action="store_true", help="put back the logged removals")
        parser.add_argument("--since", help="with --undo: only removals at or after this ISO time")

    def handle(self, *args, **options):
        site = Site.objects.filter(public_id=options["site"], deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such site.")
        apply = options["apply"]
        picked = self.picked_groups(site, options["group"])
        if options["undo"]:
            return self.undo(site, options["since"], apply, picked)
        if options["since"]:
            raise CommandError("--since goes with --undo.")
        flagged = list(lig.flagged_groups(site).order_by("pk"))
        targets = flagged + [g for g in picked if g.pk not in {f.pk for f in flagged}]
        if not targets:
            raise CommandError("No flagged groups. Pass --group to choose some.")
        self.stdout.write(f"{'APPLY' if apply else 'DRY RUN'} site={site.public_id}")
        for group, before, remove, after in lig.counts(site, targets):
            state = "flagged" if group.drop_members else "to flag"
            self.stdout.write(f"{group.public_id} {group.name!r} ({state}): before {before}, to remove {remove}, after {after}")
        if not apply:
            self.stdout.write("Nothing changed. Add --apply to flag and sweep.")
            return
        with transaction.atomic():
            for group in picked:
                if not group.drop_members:
                    group.drop_members = True
                    group.save(update_fields=["drop_members", "updated_at"])
        removed = lig.drop_for_site(site, "sweep", groups=targets)
        self.stdout.write(f"Removed {removed} contact link(s). After:")
        for group, before, _, _ in lig.counts(site, targets):
            self.stdout.write(f"{group.public_id} {group.name!r}: now {before}")

    def picked_groups(self, site, public_ids):
        picked = []
        for public_id in dict.fromkeys(public_ids):
            group = ContactGroup.objects.filter(public_id=public_id).first()
            if group is None:
                raise CommandError(f"No such group: {public_id}")
            if group.owner_kind != "site" or group.site_id != site.pk:
                raise CommandError(f"{public_id} is not a group of this site's own store contacts.")
            picked.append(group)
        return picked

    def undo(self, site, since_text, apply, picked):
        since = None
        if since_text:
            since = parse_datetime(since_text)
            if since is None:
                raise CommandError("--since must be an ISO date and time, like 2026-12-11T00:00:00+08:00.")
            if timezone.is_naive(since):
                since = timezone.make_aware(since)
        self.stdout.write(f"{'APPLY' if apply else 'DRY RUN'} undo site={site.public_id}")
        result = lig.undo(site, since, apply=apply, groups=picked)
        total = 0
        for group, count, flagged in result:
            total += count
            self.stdout.write(
                f"{group.public_id} {group.name!r}: to restore {count}, {'will be unflagged' if flagged else 'not flagged'}")
        if apply:
            self.stdout.write(f"Put back {total} removal(s) and unflagged the groups listed as flagged.")
        else:
            self.stdout.write(f"Nothing changed. {total} removal(s) would be put back. Add --apply to do it.")
