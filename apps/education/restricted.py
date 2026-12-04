"""Restricted PIC files (D2, BILLING Supervisor 2026-12-04; spec 32: no restricted files via direct
links). A distributor marketing resource, or any download not meant for every member, is stored
through apps.common.private_files under FOLDER and has no URL of its own. The member API names a
member-gated route instead (`route_url`); that route checks the host, the live member session and
(unless the resource is member-visible) is_distributor, then streams the bytes
(apps/education/api_pic.py). A key anywhere else is a public media key (apps/catalog/media.py)."""
from apps.catalog import media

FOLDER = "pic/resources"
MAX_BYTES = 20 * 1024 * 1024
ALLOWED_TYPES = ("application/pdf", "image/jpeg", "image/png", "image/webp")
FILE, PREVIEW = "file", "preview"
KIND_URL = {FILE: "download", PREVIEW: "preview"}  # the last path part of the member route
URL_KIND = {value: key for key, value in KIND_URL.items()}


def is_private(key):
    return isinstance(key, str) and key.startswith(FOLDER + "/")


def route_url(resource_id, kind):
    """The member route (relative to /storefront/v1, a POST with {host, token}) that streams it."""
    return f"/member/pic/files/{resource_id}/{KIND_URL[kind]}/"


def url_for(resource_id, kind, key):
    """What the member API shows for a file key: the gated route for a private file, the public
    media URL for a public key, None for no file."""
    if not key:
        return None
    return route_url(resource_id, kind) if is_private(key) else media.url_for(key)
