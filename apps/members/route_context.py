"""The route the storefront surface is answering right now, as (resolved route, its path arguments).

Set by apps/storefront/auth.py around each call and cleared after it. A session that may use only
some routes (apps/members/reviewer.py) is refused while nothing is set."""
from contextlib import contextmanager
from contextvars import ContextVar

_current = ContextVar("storefront_route", default=None)


def current():
    return _current.get()


@contextmanager
def serving(request):
    match = getattr(request, "resolver_match", None)
    token = _current.set((match.route, match.kwargs) if match else None)
    try:
        yield
    finally:
        _current.reset(token)
