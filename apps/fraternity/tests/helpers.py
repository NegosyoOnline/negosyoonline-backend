"""Codes, files and multipart calls for the tests of the routes."""
import io
import re
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from apps.members import hooks, signin
from apps.members.models import MemberOtpChallenge
from apps.payments.tests.base import use_local_private_store
from apps.storefront.tests.base import SECRET

from .base import BASE, HOST, PASSWORD, FraternityTestCase


def png(size=(40, 30)):
    out = io.BytesIO()
    Image.new("RGB", size, (10, 120, 60)).save(out, "PNG")
    return out.getvalue()


class RouteTestCase(FraternityTestCase):
    def setUp(self):
        super().setUp()
        sleeper = mock.patch.object(signin, "_sleep")
        self.slept = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.store = use_local_private_store(self)
        self.texts = []
        saved = dict(hooks._sms_transport)
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=self._text, send_notice=lambda *a: None)

        def restore():
            hooks._sms_transport.clear()
            hooks._sms_transport.update(saved)

        self.addCleanup(restore)

    def _text(self, challenge, code, category):
        self.texts.append((challenge.target, code))
        return "queued"

    def mailed_code(self):
        return re.search(r"\b(\d{6})\b", mail.outbox[-1].body).group(1)

    def age_codes(self, seconds=200):
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=seconds))

    def sign_in(self, email, password=PASSWORD, **extra):
        return self.post("signin/", email=email, password=password, **extra)

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def form(self, profile, path, content=None, *, name="file.csv", content_type="text/csv", token=None, host=HOST,
             **fields):
        data = {"host": host, "visitor_ip": "203.0.113.50", "token": token if token is not None else self.token(profile), **fields}
        if content is not None:
            data["file"] = SimpleUploadedFile(name, content, content_type=content_type)
        return self.client.post(
            BASE + path, data, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
