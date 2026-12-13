"""Backfill the prospect Contacts (PROSPECT-CONTACT-OWNER-AND-DELETE, z8uq9mtbwh): every existing PackVisit with a saved mobile, and
every PackOrder with a buyer mobile and no member, becomes one Contact in the right list (the referrer's own, else the store's),
by the same rules as the visitor flow (apps/inbox/prospect_contacts). A dry run is the default and writes nothing; `--apply`
writes. Idempotent: a number already in the list is left alone. Prints counts per site, never a number or a name."""
from collections import Counter

from django.core.management.base import BaseCommand

from apps.inbox import prospect_contacts
from apps.pack.models import PackOrder, PackVisit
from apps.sites.models import Site


class Command(BaseCommand):
    help = "Create the prospect Contacts of existing funnel visits and orders (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the contacts (the default only counts them).")

    def handle(self, *args, **options):
        apply = options["apply"]
        self.stdout.write("APPLY" if apply else "DRY RUN (nothing is written; pass --apply to write)")
        total = Counter()
        for site in Site.objects.order_by("pk"):
            counts, seen = Counter(), set()

            def take(referrer, name, mobile):
                if not mobile:
                    return
                found = prospect_contacts.exists(site, referrer, mobile)
                if found is None:
                    counts["skipped-invalid"] += 1
                    return
                key = prospect_contacts.list_key(site, referrer, mobile)
                if found or key in seen:
                    counts["exists"] += 1
                    return
                seen.add(key)
                if apply:
                    result = prospect_contacts.upsert(site, referrer, name, mobile)
                    counts["created" if result == "created" else "exists"] += 1
                else:
                    counts["would-create"] += 1

            visits = PackVisit.objects.filter(site=site).exclude(contact_mobile="").select_related("referrer").order_by("pk")
            referrer_of_order = {}
            for visit in visits.iterator(chunk_size=500):
                if visit.order_id:
                    referrer_of_order[visit.order_id] = visit.referrer
                take(visit.referrer, visit.contact_name, visit.contact_mobile)
            linked = PackVisit.objects.filter(site=site, order__isnull=False).select_related("referrer")
            for visit in linked.iterator(chunk_size=500):
                referrer_of_order.setdefault(visit.order_id, visit.referrer)
            orders = PackOrder.objects.filter(site=site, member__isnull=True).exclude(buyer_mobile="").order_by("pk")
            for order in orders.iterator(chunk_size=500):
                take(referrer_of_order.get(order.pk), order.buyer_name, order.buyer_mobile)
            if counts:
                self.stdout.write(f"{site.public_id}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
            total.update(counts)
        self.stdout.write("total: " + (", ".join(f"{k} {v}" for k, v in sorted(total.items())) or "nothing to do"))
