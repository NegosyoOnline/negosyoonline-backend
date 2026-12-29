"""The order of the checks on every route, through the real storefront address."""
from django.test import override_settings

from apps.billing.tests.base import make_subscription
from apps.fraternity.models import SUSPENDED, FraternityProfile
from apps.members import services, sessions

from .base import NOT_FOUND, OTHER_HOST, FraternityTestCase

SANTE_HOST = "anas-store.negosyotest.com"


class SiteRouteTests(FraternityTestCase):
    def test_site_answers_for_a_fraternity_host_only(self):
        response = self.post("site/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"display_name": "Broadsword Clan", "privacy_contact": ""})
        self.assertEqual(response["Cache-Control"], "no-store")
        make_subscription()  # a Santé site
        for host in (SANTE_HOST, "nobody.negosyotest.com", ""):
            response = self.post("site/", host=host)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), host)

    def test_the_server_credential_is_required(self):
        self.assertEqual(self.post("site/", secret=None).status_code, 401)
        self.assertEqual(self.post("site/", secret="x" * 40).status_code, 401)

    def test_off_is_404_everywhere_even_with_a_bad_body(self):
        token = self.token(self.admin())
        for switches in ({"FRATERNITY_ENABLED": False}, {"MEMBERS_ENABLED": False}):
            with override_settings(**switches):
                for path in ("site/", "me/", "admin/summary/"):
                    response = self.post(path, token=token)
                    self.assertEqual(response.status_code, 404, (switches, path, response.content))
                    self.assertEqual(self.post(path, nonsense=1).status_code, 404, (switches, path))

    def test_unknown_fields_are_refused(self):
        self.assert_error(self.post("site/", extra="x"), 400, "invalid_request")


class GateTests(FraternityTestCase):
    def test_a_member_is_signed_in_by_a_session_of_this_site(self):
        member = self.person()
        response = self.as_(member, "me/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["me"]["id"], member.public_id)

    def test_no_session_or_another_sites_session_is_signed_out(self):
        self.assert_error(self.post("me/"), 401, "signed_out")
        self.assert_error(self.post("me/", token="not-a-token"), 401, "signed_out")
        rival = self.person(self.other_site)
        self.assert_error(self.post("me/", token=self.token(rival)), 401, "signed_out")
        self.assert_error(self.post("me/", host=OTHER_HOST, token=self.token(self.person())), 401, "signed_out")

    def test_a_sante_session_does_not_work_and_a_fraternity_session_does_not_work_there(self):
        sante = make_subscription().site
        buyer = services.create_member(
            sante, full_name="Sample Buyer", email="buyer@example.test", mobile="09179999999")
        token = sessions.create_session(sante, buyer)[1]
        self.assert_error(self.post("me/", token=token), 401, "signed_out")
        self.assertEqual(self.post("me/", host=SANTE_HOST, token=token).status_code, 404)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self._secret()}"}
        response = self.client.post(
            "/storefront/v1/member/me/", {"host": SANTE_HOST, "token": self.token(self.person())},
            content_type="application/json", secure=True, **headers)
        self.assertEqual(response.status_code, 401, response.content)

    def _secret(self):
        from apps.storefront.tests.base import SECRET
        return SECRET

    def test_a_member_of_the_site_without_a_profile_is_signed_out(self):
        stray = services.create_member(
            self.site, full_name="Sample Stray", email="stray@example.test", mobile="09178888888")
        self.assert_error(
            self.post("me/", token=sessions.create_session(self.site, stray)[1]), 401, "signed_out")

    def test_a_suspended_profile_is_signed_out_with_an_open_session(self):
        member = self.person()
        token = self.token(member)
        FraternityProfile.objects.filter(pk=member.pk).update(status=SUSPENDED)
        self.assert_error(self.post("me/", token=token), 401, "signed_out")

    def test_admin_routes_answer_404_to_a_member(self):
        response = self.as_(self.person(), "admin/summary/")
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))

    def test_admin_summary_counts_this_site_only(self):
        self.admin(self.other_site)
        self.person(self.other_site)
        response = self.as_(self.admin(), "admin/summary/")
        self.assertEqual(response.json(), {
            "pending_claims": 0, "pending_batches": 0, "active": 1, "suspended": 0, "roster": 0})
