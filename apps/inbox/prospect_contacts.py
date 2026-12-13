"""PROSPECT-CONTACT-OWNER-AND-DELETE (z8uq9mtbwh, Coach Ed 2026-12-13): a funnel visitor's saved mobile becomes ONE Contact
of the member or distributor who got the prospect (the visit's referrer), never the store owner's; with no referrer, or the store
owner's own link, it is the store's. The contact has no built-in group, so its main group reads as Prospect (derived, nothing
stored). A list that already holds the number is left alone (type and name kept). Never raises into the visitor flow."""
import logging

from django.db import IntegrityError, transaction

from apps.common.phones import normalise_mobile

logger = logging.getLogger(__name__)
NAME_MAX = 80


def split_name(name):
    """(first, last): the first word, then the rest. No name: ("", "")."""
    words = (name or "").split()
    return (words[0][:NAME_MAX], " ".join(words[1:])[:NAME_MAX]) if words else ("", "")


def _owner(site, referrer):
    """The referrer member whose list gets the prospect, or None for the store's list."""
    if referrer is None or referrer.site_id != site.pk or site.owner_member_id == referrer.pk:
        return None
    return referrer


def upsert(site, referrer, name, mobile):
    """"created" | "exists" | "invalid": one Contact for this number in the one right list. Raises nothing for a bad number."""
    from apps.inbox.models import Contact

    try:
        number = normalise_mobile(mobile if isinstance(mobile, str) else "")
    except ValueError:
        return "invalid"
    owner = _owner(site, referrer)
    base = (Contact.objects.filter(owner_kind="member", member=owner) if owner is not None
            else Contact.objects.filter(owner_kind="site", site=site))
    if base.filter(mobile=number).exists():
        return "exists"
    first, last = split_name(name)
    fields = {"first_name": first or number, "last_name": last, "mobile": number, "auto_created": True, "site": site}
    if owner is not None:
        fields.update(owner_kind="member", member=owner)
    else:
        fields.update(owner_kind="site", created_by_account=site.account)
    try:
        with transaction.atomic():
            Contact.objects.create(**fields)
    except IntegrityError:  # a racing save made it first
        return "exists"
    return "created"


def capture(site, referrer, name, mobile):
    """`upsert` for the visitor flow: a failure is logged (no number, no name) and never raised."""
    if not mobile:
        return None
    try:
        return upsert(site, referrer, name, mobile)
    except Exception:  # noqa: BLE001 - the visitor must never see an error from this
        logger.warning("prospect contact skipped", exc_info=False)
        return None


def exists(site, referrer, mobile):
    """True when the right list already holds this (valid) number: the dry run of `upsert`. None for an invalid number."""
    from apps.inbox.models import Contact

    try:
        number = normalise_mobile(mobile if isinstance(mobile, str) else "")
    except ValueError:
        return None
    owner = _owner(site, referrer)
    base = (Contact.objects.filter(owner_kind="member", member=owner) if owner is not None
            else Contact.objects.filter(owner_kind="site", site=site))
    return base.filter(mobile=number).exists()


def list_key(site, referrer, mobile):
    owner = _owner(site, referrer)
    return (owner.pk if owner is not None else None, normalise_mobile(mobile))
