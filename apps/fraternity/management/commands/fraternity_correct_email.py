"""Correct a fraternity member's email (dry run unless --apply).

    manage.py fraternity_correct_email --site SITE_ID --current-email OLD --new-email NEW \\
        --repeat-new-email NEW --actor USERNAME --reason "TEXT" [--apply]

The member's password and sessions end; they set a new password with Forgot password at the new
email. The reason goes into the operator audit, so it must hold no personal value. The output holds
the member's id and masked emails only. See docs/runbooks/fraternity-email.md.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.fraternity import correct_email


class Command(BaseCommand):
    help = "Correct a fraternity member's email (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the site's public id (site_...)")
        for name in ("current-email", "new-email", "repeat-new-email"):
            parser.add_argument(f"--{name}", required=True)
        parser.add_argument(
            "--actor", required=True, help="the staff user running this command, for the audit record")
        parser.add_argument("--reason", required=True, help="why; no personal value")
        parser.add_argument("--apply", action="store_true", help="write the change (default: dry run)")

    def handle(self, *args, **options):
        apply, reason = options["apply"], options["reason"].strip()
        operator = get_user_model().objects.filter(
            username=options["actor"], is_active=True, is_staff=True).first()
        if operator is None:
            raise CommandError("--actor must be an active staff user.")
        if not reason:
            raise CommandError("--reason must say why, with no personal value.")
        if "@" in reason:  # it is kept in the operator audit; this covers both emails too
            raise CommandError("--reason must hold no email address.")
        self.stdout.write(
            "APPLY" if apply else "DRY RUN: nothing is written or sent. Add --apply to write.")
        try:
            done = correct_email.correct(
                site_id=options["site"], current=options["current_email"], new=options["new_email"],
                repeat=options["repeat_new_email"], operator=operator, reason=reason, apply=apply)
        except correct_email.Refused as refused:
            raise CommandError(f"Refused, nothing was written: {refused}") from None
        self.stdout.write(f"Member {done.member_id}: email {done.old_masked} -> {done.new_masked}.")
        if done.claim_waiting:
            self.stdout.write("Warning: a waiting claim uses the new email. An admin should reject that claim.")
        if not done.tell_old:
            self.stdout.write("The old address was never confirmed, so it is not told.")
        elif done.notice_failed:
            self.stdout.write("The change stands, but the notice to the old address could not be sent.")
        else:
            self.stdout.write("The old address was told." if apply else "The old address would be told.")
        if apply:
            self.stdout.write("The member now uses Forgot password with the new email to set a password.")
        else:
            self.stdout.write("Everything checked. Nothing was written.")
