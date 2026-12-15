"""The Celery task of the site deletion executor. `beat` queues it every 5 minutes and `worker`
runs it. With SITE_ERASURE_ENABLED off it returns at once and reads no lifecycle table; on, it runs
only batches a person approved (plan z8uq9mb22v, section 6.4). `lifecycle.due_reminder` is the
daily email to staff that stores are due and waiting for a proposal (ClickUp z8uq9mu7v3)."""
import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.billing.clock import MANILA
from apps.lifecycle import workflow
from apps.notifications.services import EmailNotSent, send_email

logger = logging.getLogger(__name__)

OVERDUE_AFTER = timedelta(days=3)  # the oldest due date older than this adds the overdue line


@shared_task(name="lifecycle.run_approved", ignore_result=True)
def run_approved():
    """Run the approved batches. Returns counts only."""
    return workflow.run_approved()


def _day(moment):
    local = moment.astimezone(MANILA)
    return f"{local.day} {local:%B %Y}"


def _reminder(count, oldest, now):
    """Subject and body of the reminder. A count and dates only: no store, account or person."""
    where = (
        f"Open the Lifecycle page in HQ: {settings.HQ_STAFF_ORIGIN}/lifecycle/"
        if settings.HQ_STAFF_ORIGIN else "Open the Lifecycle page in HQ."
    )
    noun = "store is" if count == 1 else "stores are"
    lines = [
        f"{count} {noun} due for data erasure and not in a batch yet.",
        f"The oldest was due on {_day(oldest)}.",
    ]
    if now - oldest > OVERDUE_AFTER:
        lines.append(f"Overdue: the oldest has been due for {(now - oldest).days} days.")
    lines += [where, "No store or customer details are in this email."]
    return f"Stores due for data erasure: {count}", "\n\n".join(lines)


@shared_task(name="lifecycle.due_reminder", ignore_result=True)
def due_reminder():
    """Email staff when stores are due for erasure and in no open batch. Does nothing, and reads
    no lifecycle table, while SITE_ERASURE_ENABLED is off. Sends nothing for a count of 0, and
    with no address set logs one warning and sends nothing. Never raises. Returns counts only."""
    if not settings.SITE_ERASURE_ENABLED:
        return {"due": 0, "sent": False}
    now = timezone.now()
    due = workflow.unbatched_due(now)
    if not due:
        return {"due": 0, "sent": False}
    to = settings.LIFECYCLE_ALERT_EMAIL or settings.BILLING_STAFF_ALERT_EMAIL
    if not to:
        logger.warning("Erasure reminder not sent: no alert address is set (due=%s).", len(due))
        return {"due": len(due), "sent": False}
    oldest = min(c.subscription.deletion_due_at for c in due)
    subject, body = _reminder(len(due), oldest, now)
    try:
        send_email(to=to, category="lifecycle_due_reminder", subject=subject, body=body)
    except EmailNotSent:
        logger.warning("Erasure reminder not sent (due=%s); the next day tries again.", len(due))
        return {"due": len(due), "sent": False}
    return {"due": len(due), "sent": True}
