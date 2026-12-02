"""Background jobs of the store Contacts auto-groups (AUTO-GROUPS, z8uq9mn888). Bodies live in apps/inbox/auto_groups.py."""
from celery import shared_task

from apps.inbox import auto_groups


@shared_task(name="inbox.sync_member_groups", ignore_result=True)
def sync_member_groups(member_id, old_contact_id=None):
    """Put one member's contact in the right linked group. Takes ids only, never a name or a number."""
    auto_groups.sync_member(member_id, old_contact_id)


@shared_task(name="inbox.fill_site_groups", ignore_result=True)
def fill_site_groups(site_id):
    """The fill after an owner links a group: every linked group of the store against its members."""
    from apps.sites.models import Site

    site = Site.objects.select_related("account").filter(pk=site_id).first()
    counts = auto_groups.reconcile_site(site) if site is not None else None
    if counts is not None:
        auto_groups.log.info("auto_groups fill site=%s %s", site.public_id, " ".join(f"{k}={v}" for k, v in counts.items()))


@shared_task(name="inbox.reconcile_auto_groups", ignore_result=True)
def reconcile_auto_groups():
    """Nightly: heal a missed trigger. Does nothing while SANTE_AUTO_GROUPS_ENABLED is off."""
    auto_groups.reconcile_all()
