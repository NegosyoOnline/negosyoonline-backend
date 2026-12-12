"""Local kit: deliver one fake inbound email to the Email Marketing inbox (z8uq9mrxeg).

    manage.py email_fake_inbound --to anything@<the store's inbound domain> --from a@b.test --subject Hi --text "Hello"

Only with EMAIL_MARKETING_TRANSPORT=fake; it never touches a provider. Prints the outcome only, never the
address or the body."""
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.inquiries import email_inbound


class Command(BaseCommand):
    help = "Deliver one fake inbound email (local kit, fake transport only)."

    def add_arguments(self, parser):
        parser.add_argument("--to", required=True)
        parser.add_argument("--from", dest="sender", required=True)
        parser.add_argument("--subject", default="")
        parser.add_argument("--text", required=True)
        parser.add_argument("--name", default="")
        parser.add_argument("--in-reply-to", default="")
        parser.add_argument("--references", default="")
        parser.add_argument("--received-at", dest="received_at", default="", help="ISO 8601 received time (the provider's created_at)")
        parser.add_argument("--attachment", action="append", default=[], help="a filename (kept as a name only)")

    def handle(self, *args, **opts):
        if settings.EMAIL_MARKETING_TRANSPORT != "fake":
            raise CommandError("email_fake_inbound works only with EMAIL_MARKETING_TRANSPORT=fake.")
        outcome = email_inbound.receive(
            to=[opts["to"]], sender=opts["sender"], sender_name=opts["name"], subject=opts["subject"],
            text=opts["text"], in_reply_to=opts["in_reply_to"], references=opts["references"], message_id=f"fake-{uuid.uuid4().hex}", attachments=opts["attachment"],
            received_at=opts["received_at"] or None,
        )
        self.stdout.write(outcome)
