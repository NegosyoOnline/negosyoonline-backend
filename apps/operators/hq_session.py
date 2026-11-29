"""The hq cookies and the session they name: shared by the hq host middleware and the staff routes."""
from django.conf import settings
from django.core import signing

from apps.operators import hq_auth
from apps.operators.models import AdminSession

PRE_SALT = "hq-pre"
PRE_SECONDS = 600


def _cookie_names():
    """(session, pre-sign-in). The __Host- prefix needs https, which local development lacks."""
    return ("no_hq", "no_hq_pre") if settings.DEBUG else ("__Host-no_hq", "__Host-no_hq_pre")


def _set_cookie(response, name, value, max_age):
    response.set_cookie(
        name, value, max_age=max_age, path="/", secure=not settings.DEBUG, httponly=True,
        samesite="Strict",
    )


def _drop_cookies(response, *names):
    for name in names:
        response.delete_cookie(name, path="/", samesite="Strict")
    return response


def load_session(request):
    return hq_auth.load_session(request.COOKIES.get(_cookie_names()[0]))


def _session(request):
    """The session HqUserMiddleware read for this request."""
    if hasattr(request, "hq_session"):
        return request.hq_session
    return load_session(request)


def is_verified(session):
    return session is not None and session.stage == AdminSession.Stage.VERIFIED


def _pre(request):
    """The {email, nonce, typed} this browser asked a code for in the last 10 minutes, or None."""
    try:
        return signing.loads(
            request.COOKIES.get(_cookie_names()[1], ""), salt=PRE_SALT, max_age=PRE_SECONDS
        )
    except signing.BadSignature:
        return None
