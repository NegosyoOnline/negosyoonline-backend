"""Who may use the Legacy Distributor tab (Coach Ed, 2026-12-06: "make sure that this legacy distributor is only
available to my account = evgeronilla"). Only the Santé Barley store, identified by its stable public id (never by
a username), answers the Legacy Distributor routes; any other site answers the same 404 as an unknown route.
The default lives in code; LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID overrides it (empty = no store at all).
"""
import os

from django.conf import settings

from apps.common.errors import ApiError

DEFAULT_SITE_PUBLIC_ID = "site_1tqtmvvpn6ksqv3b8b16"


def allowed_site_public_id():
    value = getattr(settings, "LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID", None)
    if value is None:
        value = os.environ.get("LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID", DEFAULT_SITE_PUBLIC_ID)
    return (value or "").strip()


def is_allowed(site):
    allowed = allowed_site_public_id()
    return bool(allowed) and site is not None and site.public_id == allowed


def require(site):
    """The site, or the plain 404 (no hint that the routes exist)."""
    if not is_allowed(site):
        raise ApiError("not_found", "Not found.", status=404)
    return site
