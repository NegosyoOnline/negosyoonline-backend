"""Sign-in for one designated email address, without a code (z8uq9myu18, ruling
META-REVIEWER-EMAIL-NO-OTP), on the owner sign-in only (META-REVIEWER-NEGOSYOONLINE-ONLY). Staging and
local runs, and production only with its own second switch; off by default, and every doubt fails closed
to the normal behaviour. See docs/runbooks/meta-reviewer-signin.md.

An owner session made here is marked in `Session.device_label` and, on every request, is checked again
(`session_valid`) and held to a default-deny list of reads and writes (`request_allowed`). The address is never
written to a log, an audit row, an answer or a URL.
"""
import hmac
import logging
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import Account, Session
from apps.accounts.sessions import client_ip, start_session
from apps.common import throttle
from apps.common.errors import ApiError

logger = logging.getLogger(__name__)

# sessions.device_label() only ever builds "<fixed browser> on <fixed system>", so no user agent can make this.
MARKER = "Review sign-in: "
LABEL_MAX = 80  # Session.device_label max_length
IP_LIMIT = 10  # email-shaped attempts per IP per hour, counted only while the feature is usable
SUCCESS_LIMIT = 20  # successful sign-ins per hour
WINDOW = 3600
EMAIL_MAX = 254

_SITE = r"v1/sites/<site_id>/inquiries/"
# (method, resolved route): the only writes a reviewer session may make.
ALLOWED_WRITES = frozenset({
    ("POST", _SITE + "messenger/connect/"),
    ("DELETE", _SITE + "messenger/connection/"),
    ("POST", _SITE + "conversations/<ref>/reply/"),
    ("POST", _SITE + "conversations/<ref>/read/"),
    ("POST", _SITE + "conversations/<ref>/close/"),
    ("POST", _SITE + "conversations/<ref>/reopen/"),
    ("POST", "v1/auth/logout/"),
})
# (method, resolved route): the only reads. Any other GET or HEAD is a 403, a route added later too.
ALLOWED_READS = frozenset({
    ("GET", "v1/me/"),  # dash sign-in and every page: who is signed in
    ("GET", "v1/sites/"),  # dash shell, and the "Moved to your Santé Dashboard" card
    ("GET", "v1/account/setup/"),  # dash home: without it, "We couldn't load your setup"
    ("GET", _SITE + "channels/"),  # Inbox Settings
    ("GET", _SITE + "messenger/start/"),  # Messenger connect
    ("GET", "v1/inquiries/messenger/callback/"),  # ... back from Facebook (no site in the path)
    ("GET", _SITE + "messenger/pages/"),  # ... page choice
    ("GET", _SITE + "messenger/connection/"),  # ... status
    ("GET", _SITE + "messenger/latest-post/"),  # Inbox Settings: the Page's latest post
    ("GET", _SITE + "conversations/"),  # Messenger conversations only (apps/inquiries/api_owner.py)
    ("GET", _SITE + "unread/"),  # Messenger only
    ("GET", _SITE + "conversations/<ref>/"),  # fm_ refs only
})
MESSENGER_REF_PREFIX = "fm_"  # a Messenger conversation's ref (InquiryConversation.REF_PREFIX)


@dataclass(frozen=True)
class Config:
    email: str  # ASCII, lower case
    account_id: str
    site_id: str
    expires_at: datetime
    refusal: str  # "" when it may be used, else one word: off, expired or environment


def _address(value):
    """`value` trimmed and lower-cased when it is one plausible ASCII email address, else None."""
    value = (value or "").strip()
    if not value.isascii() or len(value) > EMAIL_MAX:  # before lower(): U+212A lower-cases to "k"
        return None
    value = value.lower()
    try:
        validate_email(value)
    except ValidationError:
        return None
    return value


def config():
    """The settings as one value, or None when the address or an id is missing or malformed, or the
    expiry is not a date-time with a time zone. `refusal` says why a readable one may not be used."""
    try:
        email = _address(settings.META_REVIEWER_EMAIL_SECRET)
        account_id = settings.META_REVIEWER_ACCOUNT_ID
        site_id = settings.META_REVIEWER_SITE_ID
        expires_at = datetime.fromisoformat(settings.META_REVIEWER_EXPIRES_AT)
    except (ValueError, TypeError):
        return None
    if not email or not account_id or not site_id or expires_at.utcoffset() is None:
        return None
    name = settings.APP_ENVIRONMENT
    if not settings.META_REVIEWER_SIGNIN_ENABLED:
        refusal = "off"
    elif not (
        name == "staging"
        or (name == "production" and settings.META_REVIEWER_PRODUCTION_ENABLED)
        or (settings.DEBUG and name in ("", "local"))
    ):
        refusal = "environment"
    elif expires_at <= timezone.now():
        refusal = "expired"
    else:
        refusal = ""
    return Config(email, account_id, site_id, expires_at, refusal)


def _either(field, addresses):
    """`field` is any of the addresses, ignoring case."""
    return Q(*[(f"{field}__iexact", address) for address in addresses], _connector=Q.OR)


def account_refusal(account, cfg):
    """One word saying why this account may not be used, or "" when it may. The account's own email and the
    designated address must both belong to nobody else."""
    # Lazy: these apps are later layers than accounts.
    from apps.members.models import DistributorInvite, Member
    from apps.operators.models import AdminIdentity, User
    from apps.sites.models import Site

    if account.closed_at is not None:
        return "closed"
    owned = Site.objects.filter(account=account, deleted_at__isnull=True)
    if list(owned.values_list("public_id", flat=True)) != [cfg.site_id]:
        return "site"
    addresses = {account.email.lower(), cfg.email}
    staff = _either("email", addresses)
    if User.objects.filter(staff).exists() or AdminIdentity.objects.filter(staff).exists():
        return "staff"
    if Account.objects.filter(email__iexact=cfg.email).exclude(pk=account.pk).exists():
        return "account"
    if (
        Member.objects.filter(_either("email", addresses) | _either("alt_email", addresses)).exists()
        or DistributorInvite.objects.filter(_either("email", addresses)).exists()
        or Site.objects.filter(account=account, owner_member__isnull=False).exists()
    ):
        return "member"
    return ""


def try_sign_in(value, request):
    """An owner session token when `value` is the designated address and every check passes, else None.
    None means: carry on exactly as if this did not exist."""
    try:
        found = match(value, client_ip(request))
        return None if found is None else _start(request, *found)
    except Exception as error:  # noqa: BLE001 - fail closed; only the class name, never the values
        logger.warning("Reviewer sign-in unavailable (%s)", type(error).__name__)
        return None


def _within(scope, key, limit):
    try:
        throttle.hit(scope, key, limit=limit, window=WINDOW)
    except ApiError:
        return False
    return True


def match(value, ip):
    """(settings, account) when `value` is the designated address and it may sign in now, else None."""
    cfg = config()
    typed = value.strip()
    if cfg is None or "@" not in typed:
        return None
    within = not cfg.refusal and _within("reviewer-ip", ip or "unknown", IP_LIMIT)  # nothing is counted while refused
    # non-ASCII is refused before lower(): some Unicode letters lower-case to ASCII ones
    if not typed.isascii() or not hmac.compare_digest(typed.lower().encode(), cfg.email.encode()):
        return None
    account = Account.objects.filter(public_id=cfg.account_id).first()
    if account is None:
        return None
    reason = cfg.refusal or ("" if within else "rate_limited") or account_refusal(account, cfg)
    if not reason and not _within("reviewer-success", "all", SUCCESS_LIMIT):
        reason = "rate_limited"
    if reason:
        from apps.accounts.services import record_event  # services imports sessions, which looks here

        record_event(account, "reviewer_refused", reason=reason, where="owner")
        return None
    return cfg, account


def _start(request, cfg, account):
    from apps.accounts.services import record_event

    with transaction.atomic():
        session, token = start_session(account, request)
        session.device_label = (MARKER + session.device_label)[:LABEL_MAX]
        session.expires_at = min(session.expires_at, cfg.expires_at)
        session.save(update_fields=["device_label", "expires_at"])
        record_event(account, "reviewer_signin", where="owner", session=session.public_id)
    return token


def is_reviewer_session(session: Session):
    return session.device_label.startswith(MARKER)


def session_valid(session, cfg):
    """Whether a marked session still counts. Asked on every request it makes; False gets it revoked, so it
    must mean a real refusal. A failure to find out has to stay an exception."""
    return (
        cfg is not None
        and not cfg.refusal
        and session.account.public_id == cfg.account_id
        and not account_refusal(session.account, cfg)
    )


def request_allowed(request, cfg):
    """Default deny: only the listed reads and writes, on the configured store and Messenger refs.
    OPTIONS passes: it runs no handler and returns no data."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        return False
    if request.method == "OPTIONS":
        return True
    key = (request.method, match.route)
    if key not in ALLOWED_READS and key not in ALLOWED_WRITES:
        return False
    if match.kwargs.get("site_id", cfg.site_id) != cfg.site_id:
        return False
    return str(match.kwargs.get("ref", MESSENGER_REF_PREFIX)).startswith(MESSENGER_REF_PREFIX)
