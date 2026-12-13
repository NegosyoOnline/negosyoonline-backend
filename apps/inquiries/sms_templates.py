"""A store's quick reply templates for texts (z8uq9mtbu8): shortcut and message, per store, owner-managed.
The browser fills #{FIRST_NAME} in; the message is stored as typed. The audit entries carry the shortcut only
(never the message), and `via` is the Santé Dashboard's audit label ("" on the dash).

Templates are private to their owner (Coach Ed, 2026-12-13): `owner` is the site's Account (the dash and the Santé
Dashboard) or a distributor Member, and every read and write is scoped to it, so another user's id answers 404.
A distributor's writes have no audit entry: no audit table takes a member as its actor (as store_bulk)."""
import re

from django.db import IntegrityError, transaction

from apps.accounts import services as account_services
from apps.common.errors import ApiError
from apps.inquiries.models import SmsQuickReply
from apps.members.models import Member

SHORTCUT_RE = re.compile(r"[A-Za-z0-9_-]+")
MAX_SHORTCUT, MAX_MESSAGE = 30, 160
MAX = SmsQuickReply.MAX_PER_OWNER


def _refuse(field, message):
    return ApiError("invalid_request", message, status=400, fields={field: [message]})


def _shortcut(value):
    if not isinstance(value, str) or not value:
        raise _refuse("shortcut", "Write a shortcut first.")
    if len(value) > MAX_SHORTCUT:
        raise _refuse("shortcut", f"A shortcut is at most {MAX_SHORTCUT} characters.")
    if not SHORTCUT_RE.fullmatch(value):
        raise _refuse("shortcut", "A shortcut can only have letters, numbers, - and _.")
    return value


def _message(value):
    if not isinstance(value, str) or not value.strip():
        raise _refuse("message", "Write the message first.")
    if len(value) > MAX_MESSAGE:
        raise _refuse("message", f"A message is at most {MAX_MESSAGE} characters.")
    return value


def _duplicate():
    return _refuse("shortcut", "You already have a quick reply with that shortcut.")


def _out(row):
    return {"id": row.public_id, "shortcut": row.shortcut, "message": row.message}


def _mine(site, owner):
    """This owner's templates of this site."""
    return SmsQuickReply.objects.filter(site=site, member=owner) if isinstance(owner, Member) else \
        SmsQuickReply.objects.filter(site=site, account=owner)


def _taken(site, owner, shortcut, exclude=None):
    rows = _mine(site, owner).filter(shortcut__iexact=shortcut)
    return rows.exclude(pk=exclude.pk).exists() if exclude else rows.exists()


def _get(site, owner, public_id):
    row = _mine(site, owner).filter(public_id=public_id).first()
    if row is None:
        raise ApiError("not_found", "Not found.", status=404)
    return row


def _audit(owner, event, site, row, via):
    if isinstance(owner, Member):
        return
    account_services.record_event(owner, event, site=site.public_id, template=row.public_id, shortcut=row.shortcut, via=via)


def list_out(site, owner):
    rows = _mine(site, owner)
    return {"templates": [_out(r) for r in sorted(rows, key=lambda r: (r.shortcut.lower(), r.pk))], "max": MAX}


def create(site, owner, shortcut, message, via=""):
    shortcut, message = _shortcut(shortcut), _message(message)
    who = {"member": owner} if isinstance(owner, Member) else {"account": owner}
    try:
        with transaction.atomic():
            if _mine(site, owner).count() >= MAX:
                raise _refuse("shortcut", f"You can have at most {MAX} quick replies. Delete one first.")
            if _taken(site, owner, shortcut):
                raise _duplicate()
            row = SmsQuickReply.objects.create(site=site, shortcut=shortcut, message=message, **who)
    except IntegrityError:
        raise _duplicate()
    _audit(owner, "sms_quick_reply_added", site, row, via)
    return _out(row)


def update(site, owner, public_id, data, via=""):
    """`data`: the fields the caller sent (shortcut, message); a field not sent stays as it is."""
    row = _get(site, owner, public_id)
    if data.get("shortcut") is not None:
        row.shortcut = _shortcut(data["shortcut"])
    if data.get("message") is not None:
        row.message = _message(data["message"])
    try:
        with transaction.atomic():
            if _taken(site, owner, row.shortcut, exclude=row):
                raise _duplicate()
            row.save()
    except IntegrityError:
        raise _duplicate()
    _audit(owner, "sms_quick_reply_edited", site, row, via)
    return _out(row)


def delete(site, owner, public_id, via=""):
    row = _get(site, owner, public_id)
    _audit(owner, "sms_quick_reply_deleted", site, row, via)
    row.delete()
