"""Error tracking, off until a DSN exists. Errors only: no traces, no personal data.

`init()` does nothing without `SENTRY_DSN`. It is called from settings, so the API and the
Celery worker (which loads the same settings) both report.
"""
import os
import re

# The domain is optional so a run with no address is consumed once; requiring it made every start
# inside the run try again (quadratic). Only a match with a domain is masked. A lookbehind would
# miss the second of two glued addresses (`a@b.com+x@y.com`).
_EMAIL = re.compile(r"[\w.+-]+(@[\w-]+(?:\.[\w-]+)+)?")
_PH_MOBILE = re.compile(r"(?<!\w)(?:\+?63|0)9\d{9}(?!\d)")
MASK = "[masked]"

# Outgoing calls carry secrets in the query (app secrets, codes, tokens), and the SDK records every
# one. No address in an event keeps its query, fragment or user:password; scheme, host and path stay.
_QUOTED_ADDRESS = re.compile(r"""(['"])((?:/|[A-Za-z][A-Za-z0-9+.-]{0,30}://)(?:(?!\1)[^\n])*)\1""")
_WORD = re.compile(r"\S+")
_USERINFO = re.compile(r"""(?<=//)[^\s/?#'"<>]*@""")
_QUERY_START = re.compile(r"[?#]")
# A query wherever it stands: `?name=`, `#name=`, `?flag&name=`. No regex syntax such as `(?P<`,
# `(?:` or `(?=` has this shape.
_NAMED_QUERY = re.compile(r"[?#][\w.%+$@&;,*~\[\]-]+=")
_CLOSING = ")]}>'\".,;:!"
_QUERY_KEYS = {"http.query", "http.fragment", "url.query", "url.fragment", "query_string"}
_SOURCE_KEYS = {"context_line", "pre_context", "post_context"}  # our source code, not values


def _query_at(address, end):
    """Where the query or fragment of `address` starts; `end` when it has none."""
    named = _NAMED_QUERY.search(address)
    limit = named.start() if named else end
    # Otherwise, any "?" or "#" from the first "/" on.
    start = address.find("/")
    if start < 0:
        return limit
    scheme = address.find("://")
    last_equals = address.rfind("=")
    for match in _QUERY_START.finditer(address, start, limit):
        at = match.start()
        if at + 1 >= end:
            break
        # In a bare path (no "://" before this point), `(?` is a pattern and `#` without `=` is a
        # number, not a fragment.
        bare = scheme < 0 or at < scheme
        if bare and (address[at - 1] == "(" or (match.group() == "#" and last_equals < at)):
            continue
        return at
    return limit


def _clean_address(address):
    """One full address, or one bare path such as `/a?b=c`, without query, fragment and userinfo.
    Closing punctuation after it is kept."""
    if "//" in address:
        address = _USERINFO.sub("", address)
    end = len(address.rstrip(_CLOSING))
    at = _query_at(address, end)
    return address[:at] + address[end:] if at < end else address


def strip_addresses(text):
    """Every address in `text` cleaned. The quoted form comes first: `http.client` shows a refused
    path in quotes, spaces and all."""
    if not ("?" in text or "#" in text or "@" in text):
        return text
    text = _QUOTED_ADDRESS.sub(lambda m: m[1] + _clean_address(m[2]) + m[1], text)
    return _WORD.sub(lambda m: _clean_address(m[0]), text)


def _strip_deep(value):
    if isinstance(value, str):
        return strip_addresses(value)
    if isinstance(value, bytes):
        return strip_addresses(value.decode("utf-8", "replace"))
    if isinstance(value, (list, tuple)):
        return [_strip_deep(item) for item in value]
    if isinstance(value, dict):
        return {
            key: item if key in _SOURCE_KEYS else _strip_deep(item)
            for key, item in value.items()
            if key not in _QUERY_KEYS
        }
    if type(value).__name__ == "AnnotatedValue":  # the SDK's wrapper for a trimmed value
        return type(value)(_strip_deep(value.value), value.metadata)
    return value


def _mask_email(match):
    return MASK if match[1] else match[0]


def mask_text(value):
    return _PH_MOBILE.sub(MASK, _EMAIL.sub(_mask_email, value))


def _mask_deep(value):
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [_mask_deep(item) for item in value]
    if isinstance(value, dict):
        return {key: _mask_deep(item) for key, item in value.items()}
    return value


def _items(container, key):
    """The dicts listed under `key`, for any shape of `container`."""
    found = container.get(key) if isinstance(container, dict) else None
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


def _drop_frame_vars(event):
    """Remove every stack frame's local variables: they can hold codes, tokens and names."""
    for container in (event.get("exception"), event.get("threads")):
        for entry in _items(container, "values"):
            for frame in _items(entry.get("stacktrace"), "frames"):
                frame.pop("vars", None)


def before_send(event, hint):
    """Strip the request's body, cookies, query string and headers, and the user; strip the query,
    fragment and userinfo of every address; mask any email or Philippine mobile number left in
    messages, exception values and breadcrumbs."""
    event.pop("user", None)
    event.pop("server_name", None)
    request = event.get("request")
    if isinstance(request, dict):
        kept = {}
        if "method" in request:
            kept["method"] = request["method"]
        if isinstance(request.get("url"), str):
            kept["url"] = mask_text(request["url"].split("?")[0].split("#")[0])
        event["request"] = kept
    _drop_frame_vars(event)
    contexts = event.get("contexts")
    job = contexts.get("celery-job") if isinstance(contexts, dict) else None
    if isinstance(job, dict):  # keep the task name only, never its arguments
        job.pop("args", None)
        job.pop("kwargs", None)
    for key, value in list(event.items()):
        event[key] = _strip_deep(value)
    for key in ("message", "logentry", "exception", "breadcrumbs", "extra", "contexts"):
        if key in event:
            event[key] = _mask_deep(event[key])
    return event


def before_send_transaction(event, hint):
    """Send none. `before_send` never sees a transaction, and an incoming `sentry-trace` header
    marked as sampled outranks `traces_sample_rate=0`."""
    return None


from apps.common.release import release_commit  # noqa: E402


def init(dsn=None):
    """Start the SDK when a DSN is set. Returns whether it started."""
    dsn = (dsn if dsn is not None else os.environ.get("SENTRY_DSN", "")).strip()
    if not dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration

    sentry_sdk.init(
        dsn=dsn,
        send_default_pii=False,
        include_local_variables=False,
        traces_sample_rate=0,
        before_send=before_send,
        before_send_transaction=before_send_transaction,
        release=release_commit(os.environ),
        environment=os.environ.get("SENTRY_ENVIRONMENT", "") or None,
        integrations=[DjangoIntegration(), CeleryIntegration()],
    )
    return True
