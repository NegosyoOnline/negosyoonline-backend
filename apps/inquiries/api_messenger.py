"""The direct Messenger inbox's routes.

Owner routes (the session cookie and the site ownership of the other inquiry routes), under
/v1/sites/{site_id}/inquiries/messenger/:
    GET    start/        a browser navigation: 302 to the Facebook Login dialog with a signed state
    GET    connection/   {status, page_id, page_name, connected_at, pick_pending}
    GET    pages/        {items: [{id, name}]} from the server-side pick list (410 pick_expired)
    POST   connect/      {page_id} -> the same shape as connection/
    DELETE connection/   204
    GET    latest-post/  {status: ok|none|unavailable, post: {text, created_at, permalink} or null}
The store owner's own dashboard has the same steps (apps/members/api_owner_inbox.py, messenger_store.py);
they call the `*_out` functions below.
Public routes:
    GET    /v1/inquiries/messenger/callback/        the fixed OAuth redirect URI: 302 to the dashboard, or, for a
                                                    start from a store, to that store's own host
    GET    /v1/webhooks/messenger/                  Meta's verification request
    POST   /v1/webhooks/messenger/                  Meta's events (X-Hub-Signature-256)
    POST   /v1/webhooks/messenger/deauthorize/      signed_request
    POST   /v1/webhooks/messenger/data-deletion/    signed_request -> {url, confirmation_code}
    GET    /v1/webhooks/messenger/data-deletion/{code}/   the HTML page the person reads

While INQUIRY_MESSENGER_ENABLED (with INQUIRIES_ENABLED) is off, or the Meta app values are not
set, every owner route answers 404. The webhook GET answers while the switch is off (Meta checks it
when the app is set up); a POST is signature-checked, then dropped. The two callbacks work whenever
the app secret is set: a deletion request must be honoured whatever the switch says."""
import base64
import hmac
import hashlib
import html
import json
import logging
import re
import secrets

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseRedirect
from django.utils import timezone
from django.utils.crypto import salted_hmac
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.accounts import facebook, reviewer
from apps.accounts.api import signed_in
from apps.accounts.models import Account
from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.inquiries import (
    api_owner, comments as comment_logic, crypto, latest_post, messenger, messenger_inbox, messenger_store,
    outcomes,
)
from apps.inquiries.models import InquiryConnection, InquiryPastConnector
from apps.inquiries.switch import (
    comment_tables_exist, comments_on, messenger_on, messenger_tab_open_for, past_connector_table_exists,
    stored_tables_exist,
)
from apps.sites import templates
from apps.sites.models import Site
from apps.sites.services import site_for

logger = logging.getLogger(__name__)

STATE_SALT = "inquiries.messenger.state"
STATE_SECONDS = 600
WEBHOOK_MAX_BYTES = 1_000_000
CALLBACK_PATH = "/v1/inquiries/messenger/callback/"
DELETION_PATH = "/v1/webhooks/messenger/data-deletion/"
DELETION_SALT = "inquiries.messenger.data-deletion"
DELETION_MAX_BYTES = 16_384
CHALLENGE_RE = re.compile(r"^[0-9]{1,32}$")
DONE_PATH = "/settings/inbox/"


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def messenger_site(request):
    """The owner router's sign-in step: closed unless Messenger is on and configured."""
    if not messenger_on() or not messenger.configured():
        raise _not_found()
    return api_owner.inquiries_site(request)


owner = Router(tags=["inquiries"], auth=messenger_site)
public = Router(tags=["inquiries"], auth=None)


class ConnectIn(Schema):
    model_config = ConfigDict(extra="forbid")
    page_id: str


def _redirect_uri(request):
    return request.build_absolute_uri(CALLBACK_PATH)


def _comments_allowed(request):
    """A reviewer's session never turns on comment collection, whatever Facebook has granted."""
    return comments_on() and not reviewer.is_reviewer_session(request.account_session)


def _nonce_key(nonce):
    return f"inq:fm:nonce:{nonce}"


# -- owner routes -----------------------------------------------------------------------------

@owner.get("/sites/{site_id}/inquiries/messenger/start/", response={302: None})
def start(request, site_id: str, comments: str = ""):
    """`?comments=1` asks for the two comments permissions too (the reconnect that turns comments on);
    it counts only while the comments switch is on, and never for a reviewer's session."""
    hit("inq-write", request.account.pk, limit=api_owner.WRITE_LIMIT, window=api_owner.WINDOW)
    nonce = secrets.token_urlsafe(16)
    cache.set(_nonce_key(nonce), 1, STATE_SECONDS)
    want = comments == "1" and _comments_allowed(request)
    payload = {"s": request.inquiry_site.pk, "a": request.account.pk, "n": nonce}
    if want:
        payload["c"] = 1
    state = signing.dumps(payload, salt=STATE_SALT)
    return HttpResponseRedirect(messenger.authorization_url(_redirect_uri(request), state, comments=want))


@owner.get("/sites/{site_id}/inquiries/messenger/connection/")
def connection(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    api_owner._need_stored()
    return messenger_inbox.connection_out(request.inquiry_site, request.account)


@owner.get("/sites/{site_id}/inquiries/messenger/latest-post/")
def latest(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    api_owner._need_stored()
    return latest_post.latest(request.inquiry_site)


@owner.delete("/sites/{site_id}/inquiries/messenger/connection/", response={204: None})
def disconnect(request, site_id: str):
    hit("inq-write", request.account.pk, limit=api_owner.WRITE_LIMIT, window=api_owner.WINDOW)
    api_owner._need_stored()
    disconnect_out(request.inquiry_site, request.account)
    return 204, None


def disconnect_out(site, account):
    messenger_inbox.disconnect(site)
    cache.delete(messenger_inbox.pick_key(site, account))


def _pick(site, account):
    pick = cache.get(messenger_inbox.pick_key(site, account))
    if not pick:
        raise ApiError("pick_expired", "Connect to Facebook again to pick a Page.", status=410)
    return pick


@owner.get("/sites/{site_id}/inquiries/messenger/pages/")
def pages(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return pages_out(request.inquiry_site, request.account)


def pages_out(site, account):
    return {"items": [{"id": p["id"], "name": p["name"]} for p in _pick(site, account)["pages"]]}


@owner.post("/sites/{site_id}/inquiries/messenger/connect/")
def connect(request, site_id: str, payload: ConnectIn):
    hit("inq-write", request.account.pk, limit=api_owner.WRITE_LIMIT, window=api_owner.WINDOW)
    api_owner._need_stored()
    return connect_out(request.inquiry_site, request.account, payload.page_id, _comments_allowed(request))


def connect_out(site, account, page_id, comments_allowed):
    """Connect the picked Page to the store: one-Page-one-site, subscribe, save, drop the old Page."""
    pick = _pick(site, account)
    page = next((p for p in pick["pages"] if p["id"] == page_id), None)
    if page is None:
        raise ApiError("not_in_pick_list", "That Page is not in your list.", status=400)
    taken = InquiryConnection.objects.filter(
        provider=messenger_inbox.PROVIDER, external_page_id=page["id"],
    ).exclude(site=site).exists()
    if taken:  # D5: a Page is connected to one site at a time
        raise ApiError("page_taken", "That Page is already connected to another site.", status=409)
    try:
        token = crypto.decrypt(page["token"])
        encrypted = crypto.encrypt(token)
    except crypto.TokenKeyError:
        raise ApiError("provider_down", "Facebook could not be reached. Try again.", status=502) from None
    with_comments = bool(pick.get("comments_ok")) and comments_allowed and comment_tables_exist()
    result = messenger.subscribe_page(page["id"], token, comments=with_comments)
    if not result.ok:
        raise ApiError("provider_down", "Facebook could not be reached. Try again.", status=502)
    existing = messenger_inbox.connection_of(site)
    # The old Page to drop once the switch is saved. `existing` is its own in-memory instance (get_or_create
    # below returns another one), so it keeps the old Page id and token while the stored row is overwritten.
    old_row = existing if existing and existing.external_page_id and existing.external_page_id != page["id"] \
        and existing.status == InquiryConnection.ACTIVE else None
    try:
        # One transaction, the row locked: the person being replaced is read and remembered with the overwrite,
        # and a lost race leaves neither.
        with transaction.atomic():
            row, _ = InquiryConnection.objects.select_for_update(no_key=True).get_or_create(
                site=site, provider=messenger_inbox.PROVIDER)
            previous = row.meta_user_id
            row.status, row.token_encrypted = InquiryConnection.ACTIVE, encrypted
            row.external_page_id, row.label, row.meta_user_id = page["id"], page["name"][:60], pick.get("user_id", "")
            row.save()
            if previous and previous != row.meta_user_id and past_connector_table_exists():
                InquiryPastConnector.objects.create(connection=row, meta_user_id=previous, ended_at=timezone.now())
    except IntegrityError:  # the unique constraint on the Page decides a race
        # no unsubscribe: the Page's subscription now belongs to the site that won the race
        raise ApiError("page_taken", "That Page is already connected to another site.", status=409) from None
    if comment_tables_exist():
        if with_comments or comment_logic.settings_of(site) is not None:
            comment_logic.mark_subscribed(site, row, with_comments)
    if old_row is not None:  # only after the save won: a lost race leaves the old Page's webhooks alone
        messenger_inbox.unsubscribe_row(old_row)  # best effort, with the old Page's own token
    cache.delete(messenger_inbox.pick_key(site, account))
    return messenger_inbox.connection_out(site, account)


# -- the store dashboard's start and finish -----------------------------------------------------

def store_start_out(request, site, account, session_hash):
    """{url}: the Facebook Login dialog for a start from the store's own dashboard. The comments permissions
    are asked for while comments are on, so that reconnecting does not switch comments off."""
    if messenger_store.return_url(site) is None:
        raise ApiError(
            "store_address_unavailable", "Your store address is not ready, so Facebook cannot be connected here.",
            status=409,
        )
    want = comments_on()
    state = messenger_store.sign_state(site, account, messenger_store.new_nonce(site, account, session_hash), want)
    return {"url": messenger.authorization_url(_redirect_uri(request), state, comments=want)}


def store_finish_out(site, account, session_hash, ticket):
    """The ticket the store page took from its address becomes the pick list, for its own starter only."""
    held = messenger_store.take_ticket(ticket)
    if held is None or (held["site"], held["account"], held["session"]) != (site.pk, account.pk, session_hash):
        raise ApiError("ticket_expired", "Connect to Facebook again to pick a Page.", status=409)
    cache.set(messenger_inbox.pick_key(site, account), held["pick"], messenger_inbox.PICK_SECONDS)
    return pages_out(site, account)


# -- the OAuth callback -----------------------------------------------------------------------

def _back(code=None, site=None):
    query = "?messenger=pick" if code is None else f"?messenger=error&code={code}"
    if site is not None:
        query += f"&site={site.public_id}"
    return HttpResponseRedirect(f"{settings.DASHBOARD_URL}{DONE_PATH}{query}")


def _log(outcome, detail=""):
    """One line per callback: the outcome word only, never the code, state, tokens or Page data.
    LOGGING in settings.py configures only the `security` logger, so INFO from this module is dropped
    on a server; failures go out as warnings, which the root handler prints, and a pick as info."""
    text = f"{outcome} ({detail})" if detail else outcome
    (logger.info if outcome == "pick" else logger.warning)("Messenger callback: %s", text)


def _reply(outcome, detail="", site=None):
    """Log, then redirect. `pick` is the success outcome (no error code in the URL). `site` names the store
    in the address; it is only ever the one of the verified state."""
    _log(outcome, detail)
    return _back(None if outcome == "pick" else outcome, site)


def _crawler(request):
    agent = request.META.get("HTTP_USER_AGENT", "").lower()
    return "facebookexternalhit" in agent or "facebot" in agent


def _gather(request, code, error, wants_comments):
    """What Facebook's return holds, for either flow: (outcome, detail, pick). `pick` is None unless the
    outcome is "pick"; its Page tokens are already encrypted."""
    if error or not code:
        return "cancelled", "", None
    token = messenger.exchange_code(code, _redirect_uri(request))
    if not token.ok:
        return "provider_down", "", None
    granted = messenger.granted_permissions(token.value)
    if not granted.ok:
        return "provider_down", "", None
    needed = messenger.REQUIRED_PERMISSIONS + (messenger.COMMENT_PERMISSIONS if wants_comments else ())
    missing = sorted(set(needed) - set(granted.value))
    if missing:
        return "permission_missing", "missing: " + ", ".join(missing), None
    who = messenger.user_id(token.value)
    pages = messenger.list_pages(token.value)
    if not who.ok or not pages.ok:
        return "provider_down", "", None
    if not pages.value:
        return "no_pages", "", None
    try:
        kept = [{"id": p["id"], "name": p["name"], "token": crypto.encrypt(p["access_token"])} for p in pages.value]
    except crypto.TokenKeyError:
        return "provider_down", "", None
    return "pick", "", {
        "pages": kept, "user_id": who.value,
        "comments_ok": comments_on() and set(messenger.COMMENT_PERMISSIONS) <= set(granted.value),
    }


def _store_redirect(url):
    response = HttpResponseRedirect(url)
    response["Cache-Control"] = "no-store"
    return response


def _store_dead_end(detail):
    """No usable store address to return to: say so here. Never the request's own host."""
    _log("state_invalid", f"store {detail}")
    response = HttpResponse(
        "Facebook could not be connected. Go back to your store dashboard and try again.",
        status=400, content_type="text/plain; charset=utf-8",
    )
    response["Cache-Control"] = "no-store"
    return response


def _store_callback(request, data, expired, code, error):
    """A start from a store dashboard: no NegosyoOnline session is read. What it keeps is usable only
    through the one-use ticket, by the member session that started."""
    try:
        site = Site.objects.get(pk=data["s"], deleted_at__isnull=True)
        account = Account.objects.get(pk=data["a"])
        nonce = data["n"]
    except (Account.DoesNotExist, Site.DoesNotExist, KeyError, TypeError, ValueError):
        return _store_dead_end("bad_state")
    if not messenger_store.open_for(site):
        return _store_dead_end("unlisted")
    url = messenger_store.return_url(site)
    if url is None:
        return _store_dead_end("host")
    if _crawler(request):  # a link preview must not use up the nonce
        return _store_dead_end("crawler")

    def back(outcome, detail=""):
        _log(outcome, detail)
        return _store_redirect(f"{url}#messenger_error={outcome}")

    if expired:
        return back("state_invalid", "expired")
    started = messenger_store.take_nonce(nonce)  # one use
    if started is None or (started["site"], started["account"]) != (site.pk, account.pk):
        return back("state_invalid", "nonce_used")
    if site.account_id != account.pk or not api_owner._may_connect(site, account):
        return back("state_invalid", "site")
    if not messenger_store.owner_session_live(site, started["session"]):
        return back("state_invalid", "signed_out")
    outcome, detail, pick = _gather(request, code, error, bool(data.get("c")) and comments_on())
    if pick is None:
        return back(outcome, detail)
    ticket = messenger_store.new_ticket(site, account, started["session"], pick)
    _log("pick")
    return _store_redirect(f"{url}#messenger_ticket={ticket}")


@public.get("/inquiries/messenger/callback/", response={302: None})
def callback(request, code: str = "", state: str = "", error: str = ""):
    if not messenger_on() or not messenger.configured():
        raise _not_found()
    from_store = messenger_store.read_state(state)
    if from_store is not None:
        return _store_callback(request, *from_store, code=code, error=error)
    try:
        data = signing.loads(state, salt=STATE_SALT, max_age=STATE_SECONDS)
        # Bound to the browser that started it: a state link sent to someone else must not work.
        browser = signed_in(request)
        if browser is None:
            return _reply("state_invalid", "signed_out, crawler" if _crawler(request) else "signed_out")
        if browser.pk != data["a"]:
            return _reply("state_invalid", "foreign_browser")
        account = Account.objects.get(pk=data["a"])
        site = Site.objects.get(pk=data["s"])
        nonce = data["n"]
        wants_comments = bool(data.get("c")) and _comments_allowed(request)
    except (signing.BadSignature, Account.DoesNotExist, Site.DoesNotExist, KeyError, TypeError):
        return _reply("state_invalid", "bad_state")
    if not cache.delete(_nonce_key(nonce)):  # one use
        return _reply("state_invalid", "nonce_used")

    try:
        site_for(account, site.public_id, template=templates.SANTE)
    except ApiError:
        return _reply("state_invalid", "site")
    named = site if messenger_tab_open_for(site) else None  # the dash opens the oldest store without it
    outcome, detail, pick = _gather(request, code, error, wants_comments)
    if pick is not None:
        cache.set(messenger_inbox.pick_key(site, account), pick, messenger_inbox.PICK_SECONDS)
    return _reply(outcome, detail, site=named)


# -- the webhook ------------------------------------------------------------------------------

def _signature_ok(body, header):
    secret = settings.META_MESSENGER_APP_SECRET
    if not secret or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):].strip().lower())


@public.get("/webhooks/messenger/")
def webhook_verify(request):
    expected = settings.MESSENGER_VERIFY_TOKEN
    given = request.GET.get("hub.verify_token", "")
    challenge = request.GET.get("hub.challenge", "")
    ok = bool(expected) and request.GET.get("hub.mode") == "subscribe" \
        and hmac.compare_digest(given.encode(), expected.encode())
    if not ok:
        return HttpResponse("Forbidden", status=403, content_type="text/plain")
    if not CHALLENGE_RE.match(challenge):
        return HttpResponse("Bad request", status=400, content_type="text/plain")
    return HttpResponse(challenge, content_type="text/plain")


@public.post("/webhooks/messenger/")
def webhook_receive(request):
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > WEBHOOK_MAX_BYTES:
        return HttpResponse("Too large", status=413, content_type="text/plain")
    body = request.body
    if len(body) > WEBHOOK_MAX_BYTES:
        return HttpResponse("Too large", status=413, content_type="text/plain")
    if not _signature_ok(body, request.META.get("HTTP_X_HUB_SIGNATURE_256", "")):
        return HttpResponse("Forbidden", status=403, content_type="text/plain")
    if messenger_on() and stored_tables_exist():
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        messenger_inbox.receive(payload)
    return HttpResponse("EVENT_RECEIVED", content_type="text/plain")


# -- Meta's callbacks -------------------------------------------------------------------------

class DeletionOut(Schema):
    url: str
    confirmation_code: str


def _signed_user(request):
    """The Facebook user id of Meta's signed_request, or an ApiError. 404 until the secret is set."""
    if not settings.META_MESSENGER_APP_SECRET or not stored_tables_exist():
        raise _not_found()
    if len(request.body) > DELETION_MAX_BYTES:
        raise ApiError("payload_too_large", "The request is too large.", status=413)
    try:
        return facebook.parse_signed_request(
            request.POST.get("signed_request", ""), secret=settings.META_MESSENGER_APP_SECRET,
        )
    except facebook.StaleSignedRequest:
        raise ApiError("stale_request", "The request is too old or from the future.") from None
    except facebook.BadSignedRequest:
        raise ApiError("invalid_signature", "The request is not signed by Meta.") from None


@public.post("/webhooks/messenger/deauthorize/")
def deauthorize(request):
    messenger_inbox.deauthorize(_signed_user(request))
    return {}


# -- the data deletion confirmation code and its page -----------------------------------------
# A code is a random nonce and 128 bits of its HMAC, in hex: letters and numbers only, and nothing is
# stored. Codes issued before 2026-12-31 are django.core.signing values and still open the page.

CODE_NONCE_BYTES = 8
CODE_MAC_CHARS = 32  # 128 bits
CODE_RE = re.compile(r"[0-9a-f]{%d}" % (2 * CODE_NONCE_BYTES + CODE_MAC_CHARS))


def _code_mac(nonce, secret):
    return salted_hmac(DELETION_SALT + ".code", nonce, secret=secret, algorithm="sha256").hexdigest()[:CODE_MAC_CHARS]


def deletion_code(nonce):
    return nonce + _code_mac(nonce, settings.SECRET_KEY)


def _code_ok(code):
    if CODE_RE.fullmatch(code):
        nonce, mac = code[:2 * CODE_NONCE_BYTES], code[2 * CODE_NONCE_BYTES:]
        return any(
            hmac.compare_digest(mac, _code_mac(nonce, secret))
            for secret in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
        )
    try:
        signing.loads(code, salt=DELETION_SALT)
    except signing.BadSignature:
        return False
    return True


# The page's words, approved by the Manager (z8uq9n2e64): change them only with a new approval.
DONE_TITLE = "Your data deletion request has been processed"
DONE_ASKED = (
    "You asked Facebook to have NegosyoOnline delete your data. We received the request and processed it as "
    "described here."
)
DONE_DELETED = (
    "We looked for store Inbox connections recorded with your Facebook user ID. For each one we found, we removed "
    "the Facebook Page connection and deleted the Messenger messages, customer details, Page comments and broadcasts "
    "we held for it, together with the Page access and your Facebook user ID stored with it."
)
# Coach Ed's words (FACEBOOK-ID-WORDING-OK), for a store whose Page changed hands (z8uq9n2hhf).
DONE_ONE_PERSON = (
    "If more than one person connected a Page to the same store, we deleted only what was stored while you were the "
    "connected person. What was stored in another person’s time stays, including the details of a customer who also "
    "wrote then and a post that still has comments. If another person is connected now, their Page connection stays."
)
DONE_KEPT = (
    "We keep a record that replies were sent, without their text or the customer’s details. If a picture file could "
    "not be deleted at once, a copy may stay in our file storage until it is removed. If you signed in with Facebook "
    "but did not finish choosing a Page, that list of Pages expires by itself within 30 minutes."
)
DONE_OLDER = (
    "We may not find an older connection that no longer carries your Facebook user ID, for example because another "
    "person later connected a Page to the same store. If you think we still hold your data, email {email} and "
    "include your confirmation code."
)
DONE_BACKUPS = "Our encrypted backups may hold a copy for a limited time, until those backups are deleted."
DONE_ACCOUNT = (
    "This request does not delete a NegosyoOnline account. To ask for that, or if you have a question, email "
    "{email} and include your confirmation code."
)
DONE_LINK_TEXT, DONE_LINK = "Data Deletion", "https://www.negosyoonline.com/data-deletion"
DONE_CODE_LABEL = "Confirmation code: "
UNKNOWN_TITLE = "We could not find this request"
UNKNOWN_TEXT = "Check that you opened the full link from Facebook, or email {email}."
SUPPORT_EMAIL = "support@negosyoonline.com"

PAGE_STYLE = (
    "body{font-family:sans-serif;line-height:1.5;max-width:32rem;margin:2rem auto;padding:0 1rem;"
    "overflow-wrap:anywhere}h1{font-size:1.4rem;line-height:1.3}"
)
PAGE_CSP = (
    "default-src 'none'; style-src 'sha256-"
    + base64.b64encode(hashlib.sha256(PAGE_STYLE.encode()).digest()).decode()
    + "'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _words(text):
    """Escaped, with the support address as a mail link."""
    link = f'<a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a>'
    return html.escape(text, quote=False).replace("{email}", link)


def _deletion_page(status, code=None):
    """The page of a known request (`code` is shown) or, with none, of an unknown one."""
    if code is None:
        title, body = UNKNOWN_TITLE, f"<p>{_words(UNKNOWN_TEXT)}</p>"
    else:
        title = DONE_TITLE
        body = "".join(f"<p>{_words(text)}</p>" for text in (
            DONE_ASKED, DONE_DELETED, DONE_ONE_PERSON, DONE_KEPT, DONE_OLDER, DONE_BACKUPS, DONE_ACCOUNT))
        body += f'<p><a href="{DONE_LINK}">{DONE_LINK_TEXT}</a></p>'
        body += f"<p>{DONE_CODE_LABEL}{html.escape(code)}</p>"
    response = HttpResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
        f"<title>{title}</title><style>{PAGE_STYLE}</style></head><body><h1>{title}</h1>{body}</body></html>",
        status=status, content_type="text/html; charset=utf-8",
    )
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = PAGE_CSP
    response["X-Content-Type-Options"] = "nosniff"
    return response


@public.post("/webhooks/messenger/data-deletion/", response=DeletionOut)
def data_deletion(request):
    user_id = _signed_user(request)
    messenger_inbox.erase_user(user_id)  # the same answer whether or not we knew the user
    code = deletion_code(secrets.token_hex(CODE_NONCE_BYTES))
    return {"url": request.build_absolute_uri(f"{DELETION_PATH}{code}/"), "confirmation_code": code}


@public.get("/webhooks/messenger/data-deletion/{code}/")
def data_deletion_status(request, code: str):
    return _deletion_page(200, code) if _code_ok(code) else _deletion_page(404)
