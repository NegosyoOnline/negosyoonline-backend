"""The Messenger connect run from the store's own dashboard (ClickUp z8uq9n1e5e, MESSENGER-SETTINGS-PLAN),
for the stores on INQUIRY_MESSENGER_STORE_CONNECT_SITES only (empty by default: off everywhere).

The owner has a member session on the store host and no NegosyoOnline session, and Facebook returns to
the API, which never sees that cookie. So the callback keeps the Pages under a one-use ticket and sends
the browser back to the store's own stored host with the ticket after `#`; only the member session that
started can turn it into a pick list. The nonce and the ticket live in the cache; no ticket, state or
token is ever logged."""
import hashlib
import re
import secrets

from django.conf import settings
from django.core import signing
from django.core.cache import cache

from apps.inquiries.switch import messenger_on
from apps.members import owner_link, sessions
from apps.sites import custom_hosts
from apps.storefront.services import served_sante_site

STATE_SALT = "inquiries.messenger.store-state"  # its own salt: a dashboard state never verifies here, nor this there
STATE_MARK = "store"
STATE_SECONDS = 600
TICKET_SECONDS = 600
TICKET_MAX = 200
# The owner's Inbox page of the storefronts app (its STORE_INBOX_PATH).
STORE_INBOX_PATH = "/dashboard/partnership/store-inbox/"
_HOST_RE = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")


def open_for(site):
    return messenger_on() and site.public_id in settings.INQUIRY_MESSENGER_STORE_CONNECT_SITES


def return_url(site):
    """The Inbox address on the site's own stored host, or None when there is no usable one. Never built
    from a request: the host must be a bare host name that serves exactly this store."""
    host = custom_hosts.public_host(site)
    if not host or not _HOST_RE.match(host):
        return None
    served = served_sante_site(host, include_held=True)
    if served is None or served.pk != site.pk:
        return None
    return f"https://{host}{STORE_INBOX_PATH}"


def sign_state(site, account, nonce, comments):
    payload = {"d": STATE_MARK, "s": site.pk, "a": account.pk, "n": nonce}
    if comments:
        payload["c"] = 1
    return signing.dumps(payload, salt=STATE_SALT)


def read_state(state):
    """(data, expired) for a store state, or None for anything else (a dashboard state included)."""
    expired = False
    try:
        try:
            data = signing.loads(state, salt=STATE_SALT, max_age=STATE_SECONDS)
        except signing.SignatureExpired:
            data, expired = signing.loads(state, salt=STATE_SALT), True
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or data.get("d") != STATE_MARK:
        return None
    return data, expired


def _nonce_key(nonce):
    return f"inq:fm:store-nonce:{nonce}"


def new_nonce(site, account, session_hash):
    nonce = secrets.token_urlsafe(16)
    cache.set(_nonce_key(nonce), {"site": site.pk, "account": account.pk, "session": session_hash}, STATE_SECONDS)
    return nonce


def _take(key):
    """The value at `key` for one caller only: the delete decides a race."""
    held = cache.get(key)
    if held is None or not cache.delete(key):
        return None
    return held


def take_nonce(nonce):
    return _take(_nonce_key(nonce))


def owner_session_live(site, session_hash):
    """Whether the member session that started is still signed in and its member still owns the store."""
    session = sessions.find_by_hash(site, session_hash)
    return session is not None and owner_link.is_owner(site, session.member)


def ticket_key(ticket):
    return f"inq:fm:ticket:{hashlib.sha256(ticket.encode()).hexdigest()}"


def new_ticket(site, account, session_hash, pick):
    """`pick` is the pick list as the dashboard flow keeps it: the Page tokens in it are encrypted."""
    ticket = secrets.token_urlsafe(32)
    cache.set(ticket_key(ticket), {"site": site.pk, "account": account.pk, "session": session_hash, "pick": pick},
              TICKET_SECONDS)
    return ticket


def take_ticket(ticket):
    if not 0 < len(ticket) <= TICKET_MAX:
        return None
    return _take(ticket_key(ticket))
