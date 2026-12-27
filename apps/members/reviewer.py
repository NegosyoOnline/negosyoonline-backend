"""The designated-number sign-in on ONE configured test store's member sign-in page (z8uq9myu18,
scope extension). The settings, the switch, the account checks, the limits and the audit words are
apps/accounts/reviewer.py's; see docs/runbooks/meta-reviewer-signin.md.

The session is an ordinary MemberSession whose raw token starts with `sessions.REVIEW_PREFIX`. Only
the SHA-256 of the whole token is stored, so the prefix cannot be removed or added. Such a session is
checked again on every use and works on the listed routes only; every other route answers 403.
"""
import logging

from django.db import transaction
from django.utils import timezone

from apps.accounts import reviewer as checks
from apps.accounts.services import record_event
from apps.common.errors import ApiError
from apps.members import route_context, sessions
from apps.members.models import Member

logger = logging.getLogger(__name__)

_MEMBER = "storefront/v1/member/"
_INBOX = _MEMBER + "owner/inquiries/"
# Every route a reviewer's member session may use: what the store-inbox page and its shell call for the
# Messenger walk. Everything else, and every route added later, is refused.
ALLOWED_ROUTES = frozenset({
    _MEMBER + "me/",
    _MEMBER + "signout/",
    _MEMBER + "owner/ping/",
    _INBOX + "conversations/",
    _INBOX + "unread/",
    _INBOX + "channels/",
    _INBOX + "email/status/",
    _INBOX + "conversations/<ref>/",
    _INBOX + "conversations/<ref>/reply/",
    _INBOX + "conversations/<ref>/read/",
    _INBOX + "conversations/<ref>/close/",
    _INBOX + "conversations/<ref>/reopen/",
})


def try_sign_in(site, value, *, ip=""):
    """A marked session token when this is the configured store, `value` is the designated number and
    every check passes, else None. None means: carry on exactly as if this did not exist."""
    try:
        found = checks.match(value, ip, where="store", site_id=site.public_id)
        return None if found is None else _start(site, *found, ip=ip)
    except Exception as error:  # noqa: BLE001 - fail closed; only the class name, never the values
        logger.warning("Number sign-in unavailable (%s)", type(error).__name__)
        return None


def _start(site, cfg, account, *, ip):
    with transaction.atomic():
        member = Member.objects.select_for_update().get(public_id=cfg.member_id, site=site, deactivated_at__isnull=True)
        now = timezone.now()
        session, raw = sessions.create_session(
            site, member, ip=ip, now=now, prefix=sessions.REVIEW_PREFIX, not_after=cfg.expires_at
        )
        record_event(account, "reviewer_signin", where="store", member=member.public_id)
    return raw


def guard(session):
    """A live marked session: None when it has ended (signed out, as any dead token), 403 on a route
    that is not on the list, else the session."""
    cfg = checks.config()
    if (
        cfg is None
        or cfg.refusal
        or session.site.public_id != cfg.site_id
        or session.member.public_id != cfg.member_id
        or session.site.account.public_id != cfg.account_id
        or checks.account_refusal(session.site.account, cfg)
    ):
        return None
    route, kwargs = route_context.current() or (None, {})
    if route not in ALLOWED_ROUTES or not str(kwargs.get("ref", checks.MESSENGER_REF_PREFIX)).startswith(
        checks.MESSENGER_REF_PREFIX
    ):
        raise ApiError("forbidden", "This sign-in cannot do that.", status=403,
                       event="reviewer_refused", reason="not_allowed")
    return session
