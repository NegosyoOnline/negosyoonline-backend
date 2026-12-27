"""Notification background work: a store's bulk email (apps/notifications/email_bulk.py) and the buyer's "delivered"
notice of an order. Arguments are table ids."""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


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


@shared_task(name="notifications.order_delivered_notice", ignore_result=True)
def order_delivered_notice(kind, order_pk):
    """The buyer's "delivered" email for one order ("pack" or "shop"), queued on commit by the delivery services so a
    status-file Apply does not wait for each email. Sent once: no retry, and a failure is logged, never raised, exactly
    as the inline notice behaved (apps/pack/notices.py after_commit)."""
    if kind == "pack":
        from apps.pack import notices
    elif kind == "shop":
        from apps.shop import notices
    else:
        logger.error("delivered notice: unknown order kind %r", kind)
        return
    try:
        notices.order_delivered(order_pk)
    except Exception:  # noqa: BLE001 - a notice never fails; a failed email is already recorded as failed
        logger.exception("%s delivered notice failed", kind)
