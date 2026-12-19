"""Link a store owner's Member to their own unclaimed Legacy distributor invite (one-off, audited).

    manage.py members_link_owner_invite --site SITE --username INVITE_USERNAME            (dry run: writes nothing)
    manage.py members_link_owner_invite --site SITE --username INVITE_USERNAME --apply
    manage.py members_link_owner_invite --site SITE --username INVITE_USERNAME --apply --as-claim
    manage.py members_link_owner_invite --site SITE --username INVITE_USERNAME --reverse [--apply]

Why: the Partnership rank is the rank of the invite a Member claimed (services.distributor_rank). An owner whose
invite was never claimed through the claim flow shows no rank. The target is always `site.owner_member` and the
invite is matched by this site and its username (case-insensitive), never by a name search.

--apply sets exactly what apps/members/claim.finish sets on the invite (claimed_member, claimed_at) and refreshes the
auto-groups. It never touches the rank or any other invite field. The member-side steps of the claim (Type from the
invite, username confirmation) are only printed unless --as-claim is given; they are reported separately.
--reverse undoes exactly one earlier --apply, from its audit row. Dry run unless --apply. Output holds ids and codes
only. Production: only at Coach Ed's explicit go.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.members import referral, services, sns
from apps.members.models import DistributorInvite, Member
from apps.operators import audit
from apps.operators.models import OperatorAuditEntry
from apps.sites.models import Site

LINKED, UNLINKED = "members_distributor_owner_linked", "members_distributor_owner_unlinked"


class Refused(Exception):
    pass


class Command(BaseCommand):
    help = "Link a store owner's Member to their own unclaimed Legacy invite (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the site's public id")
        parser.add_argument("--username", required=True, help="the invite's username (case-insensitive)")
        parser.add_argument("--apply", action="store_true", help="write the change (default: dry run)")
        parser.add_argument("--as-claim", action="store_true", dest="as_claim",
                            help="also do the claim's member-side steps (Type from the invite, username confirmation)")
        parser.add_argument("--reverse", action="store_true", help="undo an earlier --apply of this command")

    def handle(self, *args, **options):
        site = Site.objects.filter(public_id=options["site"], deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such site.")
        apply = options["apply"]
        self.stdout.write("APPLY" if apply else "DRY RUN: nothing is written. Add --apply to write.")
        try:
            if options["reverse"]:
                member = self._reverse(site, options["username"], apply)
            else:
                member = self._link(site, options["username"], apply, options["as_claim"])
        except Refused as refusal:
            raise CommandError(f"Refused, nothing was written: {refusal}") from None
        if apply and member is not None:
            services._auto_groups(member)
            self.stdout.write("auto-groups refresh queued")

    def say(self, text):
        self.stdout.write(text)

    # -- link -----------------------------------------------------------------------------------------------

    def _invite_and_owner(self, site, username, *, lock):
        owner = site.owner_member
        if owner is None:
            raise Refused("the site has no owner member.")
        if owner.site_id != site.pk:
            raise Refused("the owner member does not belong to this site.")
        invites = DistributorInvite.objects.filter(site=site, username__iexact=(username or "").strip())
        member_rows = Member.objects.filter(pk=owner.pk, site=site)
        if lock:
            invites, member_rows = invites.select_for_update(), member_rows.select_for_update()
        invite, member = invites.first(), member_rows.first()
        if member is None:
            raise Refused("the owner member does not belong to this site.")
        if invite is None:
            raise Refused("no invite of this site has that username.")
        return invite, member

    def _link(self, site, username, apply, as_claim):
        with transaction.atomic():
            invite, member = self._invite_and_owner(site, username, lock=True)
            self.say(f"site={site.public_id} invite={invite.public_id} member={member.public_id}")
            if invite.claimed_member_id == member.pk and invite.claimed_at is not None:
                self.say("already linked: nothing to do.")
                return None
            if invite.claimed_at is not None or invite.claimed_member_id is not None:
                raise Refused("the invite is already claimed by someone else.")
            other = DistributorInvite.objects.filter(site=site, claimed_member=member).exclude(pk=invite.pk).first()
            if other is not None:
                raise Refused(f"the member already claimed another invite of this site ({other.public_id}).")
            if member.mobile != invite.mobile:
                self.say("WARNING: the member's mobile differs from the invite's mobile.")
            if member.referral_username.lower() != invite.username.lower():
                self.say("WARNING: the member's username differs from the invite's username.")
            now = timezone.now()
            self.say(f"invite.claimed_member: None -> {member.public_id}")
            self.say(f"invite.claimed_at: None -> {now.isoformat()}")
            self.say(f"invite.rank unchanged: {invite.rank}")
            member_changes, previous = self._member_side(site, invite, member)
            note = "claim flow also does this; " + (
                "included by --as-claim" if as_claim else "NOT done without --as-claim")
            for field, (old, new) in member_changes.items():
                self.say(f"member.{field}: {_shown(field, old)} -> {_shown(field, new)}  ({note})")
            if not apply:
                self.say("dry run: nothing written.")
                return None
            invite.claimed_at, invite.claimed_member = now, member
            invite.save(update_fields=["claimed_at", "claimed_member", "updated_at"])
            sns.attach_claimed(invite, member)  # SNS rows of the legacy invite move to the member (z8uq9mv645)
            new_values = {}
            if as_claim and member_changes:
                for field, (_, new) in member_changes.items():
                    setattr(member, field, new)
                member.save(update_fields=[*member_changes, "updated_at"])
                new_values = {field: ("<set>" if field == "referral_username" else _text(new))
                              for field, (_, new) in member_changes.items()}
            audit.record(
                None, "members_distributor_owner_linked", target_type="site", target_id=site.public_id,
                detail={"invite": invite.public_id, "member": member.public_id, "as_claim": as_claim,
                        "previous": {f: _text(old) for f, (old, _) in member_changes.items()} if as_claim else {},
                        "new": new_values},
            )
            self.say(f"linked: invite={invite.public_id} member={member.public_id} as_claim={as_claim}")
            return member

    def _member_side(self, site, invite, member):
        """What the claim flow would also do on the member: Type from the invite, and the username step (the
        handle stays or is taken from the invite when blank, then confirmed). {field: (old, new)}, and the old values."""
        changes = {}
        if member.membership_type != invite.membership_type:
            changes["membership_type"] = (member.membership_type, invite.membership_type)
        handle = member.referral_username
        if not handle:
            try:
                handle = referral.check_free(site, invite.username, member=member, invite=invite)
            except Exception:  # taken or invalid: leave the handle blank, the member picks one on the confirm step
                handle = ""
            if handle:
                changes["referral_username"] = ("", handle)
        if member.username_confirmed_at is None and handle:
            changes["username_confirmed_at"] = (None, timezone.now())
        return changes, {f: old for f, (old, _) in changes.items()}

    # -- reverse --------------------------------------------------------------------------------------------

    def _reverse(self, site, username, apply):
        with transaction.atomic():
            invite, member = self._invite_and_owner(site, username, lock=True)
            self.say(f"site={site.public_id} invite={invite.public_id} member={member.public_id}")
            if invite.claimed_member_id is None:
                self.say("not linked: nothing to reverse.")
                return None
            if invite.claimed_member_id != member.pk:
                raise Refused("the invite is claimed by someone other than the owner member.")
            rows = OperatorAuditEntry.objects.filter(
                target_type="site", target_id=site.public_id, action__in=(LINKED, UNLINKED)).order_by("-pk")
            last = next((r for r in rows if r.detail.get("invite") == invite.public_id), None)
            if last is None or last.action != LINKED:
                raise Refused("no earlier --apply of this command is on record for this invite, so it was not "
                              "made by this command and is not reversed here.")
            detail = last.detail
            if detail.get("member") != member.public_id:
                raise Refused("the audit record names a different member.")
            self.say(f"invite.claimed_member: {member.public_id} -> None")
            self.say("invite.claimed_at -> None")
            as_claim = bool(detail.get("as_claim"))
            restore = {}
            if as_claim:
                for field, old in detail.get("previous", {}).items():
                    restore[field] = _value(field, old)
                    self.say(f"member.{field}: restored to its previous value")
            if not apply:
                self.say("dry run: nothing written.")
                return None
            invite.claimed_at = invite.claimed_member = None
            invite.save(update_fields=["claimed_at", "claimed_member", "updated_at"])
            if restore:
                for field, value in restore.items():
                    setattr(member, field, value)
                member.save(update_fields=[*restore, "updated_at"])
            audit.record(None, "members_distributor_owner_unlinked", target_type="site", target_id=site.public_id,
                         detail={"invite": invite.public_id, "member": member.public_id, "as_claim": as_claim,
                                 "restored": sorted(restore)})
            self.say(f"unlinked: invite={invite.public_id} member={member.public_id} as_claim={as_claim}")
            return member


def _text(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _value(field, stored):
    if field == "username_confirmed_at":
        from django.utils.dateparse import parse_datetime

        return parse_datetime(stored) if stored else None
    return stored


def _shown(field, value):
    # The username is a handle but never printed; the other values are codes or a timestamp.
    return "<set>" if field == "referral_username" and value else repr(_text(value))
