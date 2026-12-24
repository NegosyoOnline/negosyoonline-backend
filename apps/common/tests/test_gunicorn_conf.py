import os
import runpy
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from config.access_log import MaskingLogger

CONF = Path(__file__).resolve().parents[3] / "gunicorn.conf.py"


def load(web_concurrency=None):
    with mock.patch.dict(os.environ):
        os.environ.pop("WEB_CONCURRENCY", None)
        if web_concurrency is not None:
            os.environ["WEB_CONCURRENCY"] = web_concurrency
        return runpy.run_path(str(CONF))


class GunicornConfTests(SimpleTestCase):
    def test_defaults(self):
        conf = load()
        self.assertEqual(conf["workers"], 2)
        self.assertEqual(conf["timeout"], 60)
        self.assertEqual(conf["graceful_timeout"], 30)
        self.assertIs(conf["logger_class"], MaskingLogger)

    def test_web_concurrency_override(self):
        self.assertEqual(load("3")["workers"], 3)
