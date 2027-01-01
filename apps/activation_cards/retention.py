"""Erasing PINs. The ID number and the history stay; the site's day-90 purge deletes the rows
(apps/pack/purge.py)."""
from datetime import timedelta

from apps.activation_cards.models import USED, ActivationCard
from apps.common import retention

PIN_RETENTION = timedelta(days=90)  # after use, like the registration's details


@retention.behind_setting("DOB_ERASE_ENABLED")  # the switch of the registration details' erase
def used_pins(now, dry_run):
    due = ActivationCard.objects.filter(status=USED, used_at__lte=now - PIN_RETENTION).exclude(pin_encrypted="")
    return due.count() if dry_run else due.update(pin_encrypted="")


def disposed_pins(account, dry_run):
    """Account disposal: every PIN of the account's sites, whatever the switches say. Answers the
    count for the disposal record, or nothing when there was no PIN."""
    rows = ActivationCard.objects.filter(site__account=account).exclude(pin_encrypted="")
    count = rows.count() if dry_run else rows.update(pin_encrypted="")
    return {"activation_card_pins": count} if count else {}


def site_cards(sites):
    """The cards the HQ site erasure removes (through the Pack purge), for its counts."""
    count = ActivationCard.objects.filter(site__in=sites).count()
    return {"activation_cards": count} if count else {}


retention.register("activation_card_pins", used_pins)
