"""A Xendit HTTP error played at the client's one network call (xendit_client._open): no fake, no network."""
import json
import urllib.error
from contextlib import contextmanager
from io import BytesIO
from unittest import mock

from django.test import override_settings

from apps.payments import xendit_client


@contextmanager
def xendit_answers(status, error_code=None, *, body=None):
    """Every call of the real client is answered with this HTTP error. `body` (bytes) replaces the JSON
    body built from error_code. Yields the requests that were sent."""
    if body is None:
        body = json.dumps({"error_code": error_code, "message": "body-text-never-logged"}).encode()
    requests = []

    def answer(request):
        requests.append(request)
        raise urllib.error.HTTPError(request.full_url, status, "error", {}, BytesIO(body))

    with override_settings(XENDIT_FAKE=False), mock.patch.object(xendit_client, "_open", answer):
        yield requests
