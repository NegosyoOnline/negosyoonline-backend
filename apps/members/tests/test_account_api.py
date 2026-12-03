"""The member Account routes: the page's data, the no-session and wrong-host rules, and the retired
verify-email and change routes (gone)."""
from django.core.cache import cache

from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, OTHER_HOST, MembersTestCase


class AccountApiTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        _, self.raw = sessions.create_session(self.site, self.member)

    def call(self, path, **fields):
        return self.post(path, token=fields.pop("token", self.raw), **fields)

    def test_account_shows_masked_contacts_and_states(self):
        body = self.call("account/").json()
        self.assertEqual((body["email_state"], body["mobile_state"]), ("pending", "verified"))
        self.assertNotIn("maria@buyer.test", str(body))
        self.assertNotIn("09171234567", str(body))
        self.assertEqual(body["member_name"], "Maria Santos")

    def test_no_session_a_bad_token_and_another_sites_host(self):
        for path in ("account/",):
            self.assertEqual(self.call(path, token="").json(), NOT_SIGNED_IN, path)
        self.assertEqual(self.call("account/", host=OTHER_HOST).json(), NOT_SIGNED_IN)
        self.assertEqual(self.call("account/", host="nowhere.example.test").json(), NOT_FOUND)

    def test_the_old_verify_email_and_change_routes_are_gone(self):
        for path in ("account/verify-email/", "account/verify-email/send/", "account/verify-email/verify/",
                     "account/change/email/", "account/change/mobile/", "account/change/email/act/",
                     "account/change/mobile/act/"):
            self.assertIn(self.call(path).status_code, (404, 405), path)
