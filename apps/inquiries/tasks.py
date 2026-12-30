"""Inquiry background work: a Messenger customer's name and photo (apps/inquiries/profile.py)."""
import logging

from celery import shared_task
from django.conf import settings

from apps.inquiries import comment_media, profile

logger = logging.getLogger(__name__)


@shared_task(name="inquiries.fetch_messenger_profile", ignore_result=True)
def fetch_messenger_profile(conversation_pk):
    """One Graph read for one conversation. The argument is a table id, never a customer id."""
    profile.fetch(conversation_pk)


@shared_task(name="inquiries.evaluate_comment_rules", ignore_result=True)
def evaluate_comment_rules(comment_pk):
    """Match one stored comment against the site's auto-reply rules and queue the replies. The
    argument is a table id, never a customer id or a text."""
    from apps.inquiries import comment_automation
    comment_automation.evaluate(comment_pk)


@shared_task(name="inquiries.send_comment_auto_reply", ignore_result=True)
def send_comment_auto_reply(action_pk):
    """Send one queued automatic reply (after its random delay). It re-checks the switches, the pause
    and the rule first. The argument is a table id."""
    from apps.inquiries import comment_automation
    comment_automation.send(action_pk)


@shared_task(name="inquiries.fetch_comment_avatar", ignore_result=True)
def fetch_comment_avatar(comment_pk):
    """One Graph read for one comment's author. The argument is a table id, never a customer id."""
    comment_media.fetch_avatar(comment_pk)


@shared_task(name="inquiries.fetch_post_text", ignore_result=True)
def fetch_post_text(post_pk):
    """One Graph read for one post's text and link."""
    comment_media.fetch_post(post_pk)


@shared_task(name="inquiries.store_bulk_start_due", ignore_result=True)
def store_bulk_start_due():
    """Start the store bulk batches whose scheduled time has come (apps/inquiries/store_bulk_schedule.py).
    Does nothing while the store bulk switches are off."""
    from apps.inquiries import store_bulk_schedule
    store_bulk_schedule.start_due()


@shared_task(name="inquiries.broadcast_drain", ignore_result=True)
def broadcast_drain(broadcast_pk):
    """Send one Messenger broadcast for about ten seconds, then queue the next run, so other work gets
    the worker in between. The argument is a table id."""
    from apps.inquiries import broadcast

    eager = getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)  # no broker (local work): no countdown
    result, delay = broadcast.drain(broadcast_pk)
    while eager and result == broadcast.MORE:
        result, delay = broadcast.drain(broadcast_pk)
    if not eager and (result == broadcast.MORE or (result == broadcast.WAIT and delay)):
        broadcast_drain.apply_async(args=[broadcast_pk], countdown=delay or 1)


@shared_task(name="inquiries.broadcast_tick", ignore_result=True)
def broadcast_tick():
    """The beat tick: settle what dead runs left and queue the active broadcasts (apps/inquiries/broadcast.py
    `tick`), start the scheduled ones that are due, and settle dead picture replies. Each part checks the schema it
    needs, and one that fails does not stop the others."""
    from apps.inquiries import broadcast, broadcast_schedule, pictures

    for name, part in (("tick", broadcast.tick), ("start_due", broadcast_schedule.start_due),
                       ("settle_dead_replies", pictures.settle_dead_replies)):
        try:
            part()
        except Exception as error:  # noqa: BLE001 - only the part's name and the class
            logger.error("Broadcast tick part failed part=%s error=%s", name, type(error).__name__)
