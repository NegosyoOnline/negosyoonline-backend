"""Platform-side: set a store's Email Marketing sender and inbound domain (the domain of the sender, unless given). z8uq9mrxeg.

    manage.py email_store_settings --site <public_id> --from-address support@inbox.example.test [--from-name Name] [--inbound-domain inbox.example.test]

The owner cannot change the inbound domain; this is how the platform sets it (local kit and, when approved,
operations). It does not check the from address against the store's domains: the owner routes do."""
from django.core.management.base import BaseCommand, CommandError

from apps.inquiries.models import StoreEmailSettings
from apps.sites.models import Site


class Command(BaseCommand):
    help = "Set a store's Email Marketing inbound domain (platform side)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True)
        parser.add_argument("--inbound-domain", default=None)
        parser.add_argument("--from-address", default=None)
        parser.add_argument("--from-name", default=None)

    def handle(self, *args, **opts):
        site = Site.objects.filter(public_id=opts["site"]).first()
        if site is None:
            raise CommandError("No such site.")
        row, _ = StoreEmailSettings.objects.get_or_create(site=site)
        if opts["inbound_domain"] is not None:
            row.inbound_domain = opts["inbound_domain"].strip().lower()
        if opts["from_address"] is not None:
            row.from_address = opts["from_address"].strip().lower()
            if opts["inbound_domain"] is None:
                row.inbound_domain = row.from_address.rpartition("@")[2]
        if opts["from_name"] is not None:
            row.from_name = opts["from_name"].strip()
        row.save()
        self.stdout.write("saved")
