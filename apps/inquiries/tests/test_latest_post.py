"""The connected Page's latest post (task z8uq9n2e64), with fake Meta answers only."""
import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from apps.inquiries import api_owner, messenger
from apps.inquiries.models import InquiryConnection, InquiryConversation, InquiryMessage
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, MessengerTestCase

NONE = {"status": "none", "post": None}
UNAVAILABLE = {"status": "unavailable", "post": None}


def post(n=1, when="2026-12-01T10:00:00+0000", **more):
    return {"id": f"{PAGE_A}_{n}", "message": f"Post number {n}", "created_time": when,
            "permalink_url": f"https://www.facebook.com/{PAGE_A}/posts/{n}", "is_published": True, **more}


class LatestPostTests(MessengerTestCase):
    def setUp(self):
        super().setUp()
        self.row = self.connect_row()
        self.url = self.base + "latest-post/"
        self.answer = (200, {"data": [post()]})
        self.calls = []
        patch = mock.patch.object(messenger, "_transport", self.transport)
        patch.start()
        self.addCleanup(patch.stop)

    def transport(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def latest(self):
        response = self.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def state(self):
        return list(InquiryConnection.objects.values()), InquiryConversation.objects.count(), InquiryMessage.objects.count()

    def test_ok_has_the_fixed_contract_and_asks_graph_once(self):
        self.assertEqual(self.latest(), {"status": "ok", "post": {
            "text": "Post number 1", "created_at": "2026-12-01T10:00:00+00:00",
            "permalink": f"https://www.facebook.com/{PAGE_A}/posts/1",
        }})
        [(method, path, kwargs)] = self.calls
        self.assertEqual((method, path), ("GET", f"/{PAGE_A}/published_posts"))
        self.assertEqual(kwargs["params"], {
            "fields": "id,message,created_time,permalink_url,is_published", "limit": "5",
            "appsecret_proof": messenger._proof(PAGE_TOKEN),
        })
        self.assertEqual((kwargs["token"], kwargs["timeout"], kwargs["form"]),
                         (PAGE_TOKEN, messenger.PROFILE_TIMEOUT, None))

    def test_none_when_facebook_answers_with_no_published_post(self):
        for data in ([], [post(is_published=False)]):
            with self.subTest(data=data):
                self.answer = (200, {"data": data})
                self.assertEqual(self.latest(), NONE)

    def test_the_newest_is_chosen_from_an_unordered_list_in_both_time_formats(self):
        self.answer = (200, {"data": [
            post(1, "2026-12-01T10:00:00+0000"), post(2, "2026-12-03T01:00:00+0800"),
            post(3, "2026-12-02T10:00:00+0000"),
        ]})
        self.assertEqual(self.latest()["post"]["text"], "Post number 2")
        self.answer = (200, {"data": [post(1), post(2, 1893456000), post(3, "1700000000")]})
        self.assertEqual(self.latest()["post"], {
            "text": "Post number 2", "created_at": "2030-01-01T00:00:00+00:00",
            "permalink": f"https://www.facebook.com/{PAGE_A}/posts/2",
        })

    def test_unpublished_posts_are_skipped(self):
        self.answer = (200, {"data": [post(1), post(2, "2027-01-01T00:00:00+0000", is_published=False)]})
        self.assertEqual(self.latest()["post"]["text"], "Post number 1")

    def test_a_photo_only_post_or_blank_message_has_null_text(self):
        photo = post()
        del photo["message"]
        for row in (photo, post(message="  \n "), post(message=None), post(message=12)):
            with self.subTest(row=row):
                self.answer = (200, {"data": [row]})
                self.assertEqual(self.latest()["status"], "ok")
                self.assertIsNone(self.latest()["post"]["text"])

    def test_long_text_is_trimmed_and_cut(self):
        self.answer = (200, {"data": [post(message="  " + "a" * 500 + "  ")]})
        self.assertEqual(self.latest()["post"]["text"], "a" * 500)
        self.answer = (200, {"data": [post(message="b" * 501)]})
        self.assertEqual(self.latest()["post"]["text"], "b" * 499 + "…")

    def test_a_lone_surrogate_does_not_break_the_answer(self):
        self.answer = (200, {"data": [post(message="ok \ud800 ok")]})
        self.assertEqual(self.latest()["post"]["text"], "ok ? ok")

    def test_only_https_facebook_permalinks_are_passed_on(self):
        for link in ("https://facebook.com/1", "https://web.facebook.com/x?story_fbid=1"):
            with self.subTest(link=link):
                self.answer = (200, {"data": [post(permalink_url=link)]})
                self.assertEqual(self.latest()["post"]["permalink"], link)
        for link in (
            "http://www.facebook.com/1", "https://facebook.com.evil.test/1", "https://evilfacebook.com/1",
            "https://user@www.facebook.com/1", "https://www.facebook.com@evil.test/1",
            "https://www.facebook.com:8443/1", "https://evil.test\\@www.facebook.com/1",
            "https://www.face\nbook.com/1", " https://www.facebook.com/1", "javascript:alert(1)",
            "//www.facebook.com/1", "https://[::1", "https://www.facebook.com/" + "a" * 3000, None, 7, ["x"],
        ):
            with self.subTest(link=link):
                self.answer = (200, {"data": [post(permalink_url=link)]})
                body = self.latest()
                self.assertEqual(body["status"], "ok")
                self.assertIsNone(body["post"]["permalink"])

    def test_bad_shapes_are_unavailable_and_never_an_error(self):
        for body in (
            {}, {"data": None}, {"data": "x"}, {"data": {"a": 1}}, {"data": ["x", 1, None, []]},
            {"data": [post(when=None)]}, {"data": [post(when="yesterday")]}, {"data": [post(when=True)]},
            {"data": [post(when="9" * 40)]}, {"data": [post(when=10 ** 20)]},
            {"data": [post(when="0001-01-01T00:00:00+0800")]}, {"data": [post(is_published="false")]},
        ):
            with self.subTest(body=body):
                self.answer = (200, body)
                self.assertEqual(self.latest(), UNAVAILABLE)

    def test_an_unreadable_row_beside_a_good_one_is_ignored(self):
        self.answer = (200, {"data": ["x", post(when="nope"), post(2)]})
        self.assertEqual(self.latest()["post"]["text"], "Post number 2")

    def test_timeouts_and_refusals_change_nothing_and_log_codes_only(self):
        secret_words = "SECRETPOSTWORDS"
        refusal = lambda code, status=400: (status, {"error": {  # noqa: E731
            "code": code, "message": f"{secret_words} {PAGE_A} {PAGE_TOKEN}", "fbtrace_id": secret_words}})
        before = self.state()
        for answer in (
            TimeoutError(), OSError(secret_words), ValueError(secret_words), messenger.http.client.IncompleteRead(b""),
            refusal(190, 401), refusal(10), refusal(200, 403), refusal(100), refusal(4, 429), (500, {}),
        ):
            with self.subTest(answer=answer):
                self.answer = answer
                with self.assertLogs("apps.inquiries", "DEBUG") as logs:
                    self.assertEqual(self.latest(), UNAVAILABLE)
                text = "\n".join(logs.output)
                self.assertIn("/{page}/published_posts", text)
                for hidden in (secret_words, PAGE_A, PAGE_TOKEN):
                    self.assertNotIn(hidden, text)
                self.assertEqual(self.state(), before)

    def test_a_good_read_saves_and_logs_nothing(self):
        before = self.state()
        with self.assertNoLogs("apps.inquiries", "DEBUG"):
            self.latest()
        self.assertEqual(self.state(), before)

    def test_unavailable_without_a_usable_connection_and_no_call(self):
        for change in (
            {"status": InquiryConnection.INVALID}, {"status": InquiryConnection.UNSET},
            {"token_encrypted": ""}, {"token_encrypted": "not-a-token"}, {"external_page_id": ""},
        ):
            with self.subTest(change=change):
                InquiryConnection.objects.filter(pk=self.row.pk).update(**{
                    "status": self.row.status, "token_encrypted": self.row.token_encrypted,
                    "external_page_id": self.row.external_page_id, **change})
                self.assertEqual(self.latest(), UNAVAILABLE)
        InquiryConnection.objects.all().delete()
        self.assertEqual(self.latest(), UNAVAILABLE)
        self.assertEqual(self.calls, [])

    def test_another_owners_site_and_a_signed_out_visitor_are_refused(self):
        ben = self.other_client()
        self.create_site(client=ben, subdomain="ben-store")
        self.assertEqual(self.get(self.url, client=ben).status_code, 404)
        self.assertEqual(self.get(self.url, client=self.client_class()).status_code, 401)
        self.assertEqual(self.calls, [])

    def test_each_store_reads_only_its_own_page(self):
        ben = self.other_client()
        ben_site = self.create_site(client=ben, subdomain="ben-store")["id"]
        response = self.get(f"/v1/sites/{ben_site}/inquiries/messenger/latest-post/", client=ben)
        self.assertEqual(json.loads(response.content), UNAVAILABLE)
        self.assertEqual(self.calls, [])

    def test_over_the_inbox_read_limit_it_answers_429_like_the_connection_route(self):
        cache.set(f"throttle:inq-read:{self.account.pk}", api_owner.READ_LIMIT, api_owner.WINDOW)
        neighbour, latest = self.get(self.base + "connection/"), self.get(self.url)
        self.assertEqual((latest.status_code, latest.json()["error"]["code"]), (429, "rate_limited"))
        self.assertEqual((latest.status_code, latest.content), (neighbour.status_code, neighbour.content))
        self.assertEqual(self.calls, [])

    def test_without_the_stored_tables_it_answers_like_the_connection_route(self):
        with mock.patch.object(api_owner, "stored_tables_exist", return_value=False):
            neighbour, latest = self.get(self.base + "connection/"), self.get(self.url)
        self.assertEqual(latest.status_code, 404)
        self.assertEqual((latest.status_code, latest.content), (neighbour.status_code, neighbour.content))
        self.assertEqual(self.calls, [])

    def test_404_while_the_switch_is_off(self):
        with override_settings(INQUIRY_MESSENGER_ENABLED=False):
            self.assertEqual(self.get(self.url).status_code, 404)
        self.assertEqual(self.calls, [])
