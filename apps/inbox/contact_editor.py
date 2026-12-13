"""The one contact editor's save (CONTACT-PANEL-EDIT, z8uq9mtbwh; Coach Ed 2026-12-13): a store owner saves every detail of a
person in ONE request: the contact's first and last name, mobile and groups (apps/inbox/contacts.py) plus, for a person the store
knows as a Legacy distributor or a member, the main group (Affiliate | Member | Distributor), the username, and the Sponsor and
Diamond (apps/members/upline.py). It is a thin layer over the functions that already do each write, so every rule, message and
audit entry is theirs; this module only resolves the person once (by the number the contact HAD), runs the steps in order inside
one transaction and gathers every field error into one 400 `fields{}` (nothing is saved when any step fails).

A key that is not sent, or is sent as null, is left alone; a value equal to the current one is skipped (so a form that sends every
field never fails on "Nothing was changed."). Only a store (site) scope may send these keys; a distributor's scope answers 400.
Audit: the existing entries of each step (store_contact_edited, members_distributor_main_group_changed, members_distributor_edited,
members_referral_username_changed, members_upline_changed); ids, codes and field names only, never a name or a number."""
from django.db import transaction

from apps.common.errors import ApiError
from apps.inbox import contact_main_group as cmg
from apps.members import referral, services, upline
from apps.members.models import Member

EXTRA_KEYS = ("main_group", "username", "sponsor_username", "diamond_username", "reason")
_REASON = "Some values are missing or invalid."


def split(data):
    """(contact data, extras): the extras the caller really sent (not None), the rest for the contact functions."""
    data = dict(data)
    extras = {k: data.pop(k) for k in EXTRA_KEYS if k in data and data[k] is not None}
    data.pop("main_group", None)
    for k in EXTRA_KEYS:
        data.pop(k, None)
    return data, extras


def _person(scope, mobile):
    """(invite, member) of the person this number is in the store, either may be None."""
    invite = cmg.invite_for(scope.site, mobile)
    if invite is not None:
        return invite, invite.claimed_member
    member = Member.objects.filter(site=scope.site, mobile=mobile, mobile_state="verified").first()
    return None, member


def _refuse(field, message):
    return ApiError("invalid_request", _REASON, fields={field: [message]})


def _run(errors, field_map, step):
    """Run one step in its own savepoint; a refused step adds its field errors (renamed by `field_map`) and goes on."""
    try:
        with transaction.atomic():
            step()
    except ApiError as exc:
        if exc.status != 400 or not exc.fields:
            raise
        for key, messages in exc.fields.items():
            errors.setdefault(field_map.get(key, key), []).extend(messages)


def apply(scope, old_mobile, extras, contact_step=None):
    """Run `contact_step` (the contact write, which may change the number) and then the extras for the person found by
    `old_mobile`. Returns nothing; raises one ApiError 400 with every field error. Call inside the caller's transaction."""
    if extras and not scope.is_site:
        raise _refuse("main_group", "This can't be changed here.")
    invite, member = _person(scope, old_mobile) if extras else (None, None)
    errors = {}
    if contact_step is not None:
        _run(errors, {}, contact_step)
    site = scope.site

    if "main_group" in extras:
        code = extras["main_group"]
        block = cmg.main_group(scope, old_mobile)
        if block is not None and block["kind"] == code:
            pass  # unchanged (a ranked distributor sent as Distributor keeps its rank)
        else:
            def step():
                chosen = cmg.validate(scope, old_mobile, code)
                cmg.apply(site, chosen.pk, code)
            _run(errors, {}, step)

    if "username" in extras:
        wanted = (extras["username"] or "").strip()
        current = (member.referral_username if member is not None else invite.username if invite is not None else "")
        if wanted != (current or ""):
            def step():
                if invite is None and member is None:
                    raise _refuse("username", "This person has no username here.")
                if invite is not None:
                    services.edit_distributor(site, invite.public_id, {"username": wanted}, None, via=scope.via)
                else:
                    referral.owner_set_username(site, member.public_id, wanted)
            _run(errors, {"referral_username": "username"}, step)

    for field, key in (("sponsor", "sponsor_username"), ("diamond", "diamond_username")):
        if key not in extras:
            continue
        wanted = (extras[key] or "").strip()
        if invite is None and member is None:
            if wanted:
                errors.setdefault(key, []).append("This person has no upline here.")
            continue
        current = upline.read(site, member, invite)[key]
        if wanted.lower() == (current or "").lower():
            continue

        def step(field=field, wanted=wanted):
            upline.set_upline(site, field, wanted, member_id=None if invite is not None else member.public_id,
                              invite_id=invite.public_id if invite is not None else None,
                              reason=extras.get("reason", ""), via=scope.via)
        _run(errors, {"username": key}, step)

    if errors:
        raise ApiError("invalid_request", _REASON, fields=errors)
