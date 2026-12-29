"""No query string, fragment or userinfo of any address leaves in a Sentry event (z8uq9n1fn7).

The real SDK, started by our own `init()`, with a transport that keeps what would be sent; the
calls go to a server on this machine. Every secret here is made up.
"""
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import sentry_sdk
from django.test import SimpleTestCase, override_settings

from apps.accounts import facebook
from apps.common import sentry
from apps.file_backup.destination import DestinationError, S3Destination
from apps.inquiries import messenger

# Joined at run time, so the source lines Sentry sends around a stack frame never hold them.
SECRET = "-".join(["fake", "zq9", "secret"])
TOKEN = "-".join(["fake", "zq9", "token"])
logger = logging.getLogger("apps.test_sentry_urls")


class _Keep(sentry_sdk.transport.Transport):
    def __init__(self):
        super().__init__()
        self.sent = []  # (item type, its payload)
        self.wire = []  # whole envelopes, headers included

    def capture_envelope(self, envelope):
        self.wire.append(envelope.serialize().decode())
        for item in envelope.items:
            if item.type in ("event", "transaction"):
                self.sent.append((item.type, item.payload.get_bytes().decode()))


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"/ok?session={TOKEN}#part={TOKEN}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status = {"/ok": 200, "/token": 200}.get(path, 404)
        body = json.dumps({"access_token": TOKEN}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class SentryAddressTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        no_proxy = mock.patch.dict("os.environ", {"no_proxy": "127.0.0.1"})
        no_proxy.start()
        self.addCleanup(no_proxy.stop)
        global_scope = sentry_sdk.get_global_scope()
        before = global_scope.client
        scope = sentry_sdk.isolation_scope()
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        self.assertTrue(sentry.init("http://key@127.0.0.1:9/1"))
        client = sentry_sdk.get_client()
        self.transport = client.transport = _Keep()
        self.addCleanup(global_scope.set_client, before)
        self.addCleanup(client.close)
        sentry_sdk.get_isolation_scope().clear()
        sentry_sdk.get_current_scope().clear()

    def events(self):
        self.assertTrue(self.transport.sent, "nothing was sent")
        return [json.loads(text) for _, text in self.transport.sent]

    def assert_no_secret(self):
        for text in self.transport.wire:
            for secret in (SECRET, TOKEN):
                self.assertFalse(secret in text, f"{secret} left: {text[:300]}")

    def crumbs(self, event):
        return [c["data"] for c in event["breadcrumbs"]["values"] if c.get("category") == "httplib"]

    def assert_call_kept(self, data, path, status):
        self.assertEqual(data["url"], self.base + path)
        self.assertEqual(data["http.method"], "GET")
        self.assertEqual(data["http.response.status_code"], status)
        self.assertNotIn("http.query", data)
        self.assertNotIn("http.fragment", data)

    def test_answered_call(self):
        with urllib.request.urlopen(f"{self.base}/ok?client_secret={SECRET}#t={TOKEN}") as response:
            response.read()
        sentry_sdk.capture_exception(ValueError("later"))
        self.assert_no_secret()
        data = self.crumbs(self.events()[0])[-1]
        self.assert_call_kept(data, "/ok", 200)
        self.assertEqual(data["reason"], "OK")

    def test_http_error(self):
        try:
            urllib.request.urlopen(f"{self.base}/missing?code={SECRET}")
        except urllib.error.HTTPError:
            sentry_sdk.capture_exception()
        self.assert_no_secret()
        event = self.events()[0]
        self.assert_call_kept(self.crumbs(event)[-1], "/missing", 404)
        self.assertIn("404", event["exception"]["values"][-1]["value"])

    def test_failed_connection(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        url = f"http://127.0.0.1:{port}/down?access_token={TOKEN}"
        try:
            urllib.request.urlopen(url, timeout=5)
        except urllib.error.URLError as error:
            with self.assertLogs(logger, "ERROR"):
                logger.error("call to %s failed: %s", url, error, exc_info=True)
        self.assert_no_secret()
        self.assertIn(f"http://127.0.0.1:{port}/down failed", self.events()[0]["logentry"]["formatted"])

    def test_redirect(self):
        with urllib.request.urlopen(f"{self.base}/redirect?code={SECRET}") as response:
            response.read()
        sentry_sdk.capture_exception(ValueError("later"))
        self.assert_no_secret()
        first, second = self.crumbs(self.events()[0])[-2:]
        self.assert_call_kept(first, "/redirect", 302)
        self.assert_call_kept(second, "/ok", 200)

    def test_address_in_messages_exception_extra_context_and_tags(self):
        url = f"https://api.example.test/v1/x?key={SECRET}"
        other = f"https://user:{TOKEN}@other.example.test/y#access_token={TOKEN}"
        sentry_sdk.set_tag("source", url)
        sentry_sdk.set_context("call", {"url": url, "seen": [other], "pair": (url, other)})
        with self.assertLogs(logger, "ERROR"):
            logger.error(f"GET ('{url}'), then <{other}>. {url} %s", other, extra={"link": url})
        sentry_sdk.capture_exception(ValueError(f'"{url}": refused; {other}, {url}!'))
        self.assert_no_secret()
        log, error = self.events()
        self.assertEqual(log["tags"]["source"], "https://api.example.test/v1/x")
        self.assertEqual(log["extra"]["link"], "https://api.example.test/v1/x")
        self.assertEqual(log["contexts"]["call"]["seen"], ["https://other.example.test/y"])
        self.assertEqual(log["logentry"]["params"], ["https://other.example.test/y"])
        self.assertEqual(
            error["exception"]["values"][-1]["value"],
            '"https://api.example.test/v1/x": refused; https://other.example.test/y, https://api.example.test/v1/x!',
        )

    def test_bare_path_from_http_client(self):
        # http.client refuses a space in the address and shows the whole path in its error.
        try:
            urllib.request.urlopen(f"{self.base}/pay?name=a b&key={SECRET}")
        except Exception:  # noqa: BLE001 - InvalidURL
            sentry_sdk.capture_exception()
        with self.assertLogs(logger, "ERROR"):
            logger.error("Internal Server Error: %s", f"<WSGIRequest: GET '/v1/cb?code={SECRET}'>")
        self.assert_no_secret()
        first, second = self.events()
        self.assertIn("'/pay'", first["exception"]["values"][-1]["value"])
        self.assertIn("'/v1/cb'", second["logentry"]["formatted"])

    def test_bare_path_with_an_address_in_its_query(self):
        for path in (
            f"/oauth?access_token={SECRET}&redirect_uri=https://foo.test/bar",
            f"/login?code={SECRET}&next=https://x.test/y",
        ):
            with self.assertLogs(logger, "ERROR"):
                logger.error("Max retries exceeded with url: %s (%r)", path, path)
        self.assert_no_secret()
        first, second = self.events()
        self.assertEqual(first["logentry"]["formatted"], "Max retries exceeded with url: /oauth ('/oauth')")
        self.assertEqual(second["logentry"]["params"], ["/login", "/login"])

    def test_celery_task(self):
        from config.celery import app

        @app.task(name="tests.sentry_address")
        def fails():
            with urllib.request.urlopen(f"{self.base}/ok?token={TOKEN}") as response:
                response.read()
            raise ValueError(f"bad answer from {self.base}/ok?token={TOKEN}")

        self.addCleanup(app.tasks.pop, "tests.sentry_address", None)
        fails.apply(throw=False)
        self.assert_no_secret()
        event = self.events()[0]
        self.assert_call_kept(self.crumbs(event)[-1], "/ok", 200)
        self.assertEqual(event["exception"]["values"][-1]["value"], f"bad answer from {self.base}/ok")

    def test_sampled_incoming_trace_sends_no_transaction(self):
        # A sentry-trace header saying "sampled" outranks traces_sample_rate=0, and before_send
        # never sees a transaction.
        headers = {"sentry-trace": f"{'a' * 32}-{'b' * 16}-1"}
        with sentry_sdk.start_transaction(sentry_sdk.continue_trace(headers, name="incoming")):
            with urllib.request.urlopen(f"{self.base}/ok?code={SECRET}") as response:
                response.read()
        sentry_sdk.capture_message("after")
        self.assert_no_secret()
        self.assertEqual([kind for kind, _ in self.transport.sent], ["event"])

    def test_boto3_call(self):
        destination = S3Destination(
            bucket="b", endpoint=self.base, region="auto", access_key_id="fake-id", secret_access_key="fake-key"
        )
        with self.assertLogs("apps.file_backup.destination", "WARNING"):
            with self.assertRaises(DestinationError):
                list(destination.list(SECRET))
        sentry_sdk.capture_exception(ValueError("later"))
        self.assert_no_secret()
        crumbs = [c.get("data", {}) for c in self.events()[0]["breadcrumbs"]["values"]]
        aws = [data for data in crumbs if "aws.request.url" in data]
        self.assertEqual(aws[0]["aws.request.url"], f"{self.base}/b")
        self.assertEqual(aws[0]["http.method"], "GET")

    @override_settings(FACEBOOK_APP_ID="fake-app", FACEBOOK_APP_SECRET=SECRET)
    def test_facebook_sign_in(self):
        with mock.patch.object(facebook, "TOKEN_URL", f"{self.base}/token"), mock.patch.object(
            facebook, "ME_URL", f"{self.base}/me"
        ):
            with self.assertLogs("apps.accounts.facebook", "WARNING"):
                with self.assertRaises(facebook.FacebookSignInFailed):
                    facebook.fetch_profile(TOKEN, "https://example.test/back")
        sentry_sdk.capture_exception(ValueError("later"))
        self.assert_no_secret()
        token, me = self.crumbs(self.events()[0])[-2:]
        self.assert_call_kept(token, "/token", 200)
        self.assert_call_kept(me, "/me", 404)

    @override_settings(META_MESSENGER_APP_ID="fake-app", META_MESSENGER_APP_SECRET=SECRET)
    def test_messenger_debug_token(self):
        with mock.patch.object(messenger, "GRAPH_URL", self.base):
            with self.assertLogs("apps.inquiries.messenger", "WARNING"):
                self.assertFalse(messenger._granted_target_ids(TOKEN).ok)
        sentry_sdk.capture_exception(ValueError("later"))
        self.assert_no_secret()
        self.assert_call_kept(self.crumbs(self.events()[0])[-1], "/debug_token", 404)


class AddressTextTests(SimpleTestCase):
    def clean(self, text):
        return sentry.before_send({"message": text}, {})["message"]

    def test_addresses_lose_query_fragment_and_userinfo(self):
        for text, expected in (
            ("https://a.test/p?k=v", "https://a.test/p"),
            ("(https://a.test/p?k=v).", "(https://a.test/p)."),
            ("[https://a.test/p#k=v], next", "[https://a.test/p], next"),
            ("https://a.test?k=v", "https://a.test"),
            ("redis://:pass@cache.test:6379/0", "redis://cache.test:6379/0"),
            ("https://user:pass@a.test/p", "https://a.test/p"),
            ("see /a/b?k=v and /c?d", "see /a/b and /c"),
            ("unknown url type: 'graph.test/me?k=v'", "unknown url type: 'graph.test/me'"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.clean(text), expected)

    def test_query_is_found_wherever_the_scheme_is(self):
        later = "https://foo.test/bar"
        for text, expected in (
            # An address inside the query of a bare path.
            (f"url: /oauth?access_token={SECRET}&redirect_uri={later}", "url: /oauth"),
            (f"'/oauth?access_token={SECRET}&redirect_uri={later}'", "'/oauth'"),
            (f"/login?code={SECRET}&next={later}", "/login"),
            (f"(/cb#access_token={SECRET}&u={later}).", "(/cb)."),
            (f"/cb?{SECRET}&u={later}", "/cb"),
            (f"/cb?a:b={SECRET}&u={later}", "/cb"),
            (f"'/pay?name=a b&u={later}&key={SECRET}'", "'/pay'"),
            (f"url=/a?k={SECRET}&u={later}", "url=/a"),
            # No slash before the query.
            (f"debug_token?access_token={SECRET}", "debug_token"),
            (f"debug_token?access_token={SECRET}&u={later}", "debug_token"),
            (f"me?debug&access_token={SECRET}", "me"),
            (f"params ?ids[]={SECRET}", "params "),
            (f"example.test#access_token={SECRET}", "example.test"),
            # "(?" that is not a pattern.
            (f"/x(?token={SECRET}", "/x("),
            # What already worked.
            (f"url=https://a.test/b?token={SECRET}", "url=https://a.test/b"),
            (f"see/https://a.test/p#{SECRET}", "see/https://a.test/p"),
            # Userinfo of an address without a scheme.
            (f"//user:{SECRET}@a.test/p", "//a.test/p"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.clean(text), expected)

    def test_ordinary_text_is_untouched(self):
        for text in (
            "Why? Order #12 of 3/4?",
            "and/or? yes/no",
            "Item A/B#2 failed",
            "pattern ^v1/(?P<id>[0-9]+)/$",
            "ratio 1/2 (really?)",
            "pattern ^/a(?:b=1)(?=c)(?!d=)(?<=e)$",
            "See https://a.test/p then ask: why?",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.clean(text), text)

    def test_long_text_is_quick(self):
        # The address rules alone: the older email mask is slow on its own on such text.
        for unit in ("a", "a.", "'/", "?)", "://", "?a", "#&", "(?", "//a", "/(?"):
            text = unit * (200_000 // len(unit)) + "/x?k=v"
            with self.subTest(unit=unit):
                started = time.monotonic()
                sentry.strip_addresses(text)
                # Linear work takes milliseconds; quadratic work on this length takes minutes.
                self.assertLess(time.monotonic() - started, 5)

    def test_odd_shapes_do_not_raise(self):
        from sentry_sdk.utils import AnnotatedValue

        for event in (
            {"breadcrumbs": [None, "x", 3]},
            {"breadcrumbs": {"values": [None, {"data": None}, {"message": None}]}},
            {"breadcrumbs": AnnotatedValue([], {"len": 1})},
            {"exception": None, "threads": "x", "contexts": "x", "request": None},
            {"exception": [1], "threads": {"values": None}},
            {"exception": {"values": [None, {"stacktrace": "x"}, {"stacktrace": {"frames": [None]}}]}},
            {"request": {"url": None}, "extra": {1: b"\xff", None: (None, 2)}, "logentry": {"params": ()}},
        ):
            with self.subTest(event=event):
                self.assertIsNotNone(sentry.before_send(event, {}))

    def test_tuples_and_bytes_are_cleaned(self):
        url = f"https://a.test/p?k={SECRET}"
        out = sentry.before_send({"extra": {"t": (url,), "b": url.encode()}}, {})
        self.assertEqual(out["extra"], {"t": ["https://a.test/p"], "b": "https://a.test/p"})
