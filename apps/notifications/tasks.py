"""Notification background work: a store's bulk email (apps/notifications/email_bulk.py). Arguments are table ids."""
from celery import shared_task


@shared_task(name="notifications.email_bulk_drain", ignore_result=True)
def email_bulk_drain(batch_pk):
    """Send one bulk email batch's waiting emails. Does nothing while EMAIL_MARKETING_ENABLED is off."""
    from apps.notifications import email_bulk
    email_bulk.drain(batch_pk)


@shared_task(name="notifications.email_bulk_tick", ignore_result=True)
def email_bulk_tick():
    """Start the scheduled bulk emails whose time has come and drain every active batch (also picks up a lost nudge)."""
    from apps.notifications import email_bulk
    email_bulk.drain_active()
