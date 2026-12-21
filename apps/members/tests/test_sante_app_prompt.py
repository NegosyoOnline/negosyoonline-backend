"""The Santé Mobile App install prompt flag and its one-time confirmation (z8uq9mwyub)."""
from django.utils import timezone

from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_SIGNED_IN, OTHER_HOST, MembersTestCase


class SanteAppPromptTests(MembersTestCase):
    def token(self, member):
        return sessions.create_session(member.site, member)[1]

    def me(self, member):
        return self.post("me/", token=self.token(member)).json()["member"]

    def set_type(self, member, kind):
        Member.objects.filter(pk=member.pk).update(membership_type=kind)
        member.refresh_from_db()

    def test_prompt_is_true_for_a_member_and_a_distributor(self):
        self.assertIs(self.me(self.member)["sante_app_prompt"], True)
        self.set_type(self.member, "distributor")
        self.assertIs(self.me(self.member)["sante_app_prompt"], True)

    def test_prompt_is_false_for_an_affiliate(self):
        self.set_type(self.member, "affiliate")
        self.assertIs(self.me(self.member)["sante_app_prompt"], False)

    def test_prompt_is_false_for_the_store_owner(self):
        self.site.owner_member = self.member
        self.site.save(update_fields=["owner_member"])
        self.assertIs(self.me(self.member)["sante_app_prompt"], False)

    def test_confirm_sets_it_and_me_then_shows_false(self):
        token = self.token(self.member)
        response = self.post("sante-app/confirm/", token=token)
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["member"]["sante_app_prompt"], False)
        self.member.refresh_from_db()
        self.assertIsNotNone(self.member.sante_app_confirmed_at)
        self.assertIs(self.post("me/", token=token).json()["member"]["sante_app_prompt"], False)

    def test_a_second_confirm_keeps_the_first_time(self):
        token = self.token(self.member)
        self.post("sante-app/confirm/", token=token)
        self.member.refresh_from_db()
        first = self.member.sante_app_confirmed_at
        self.assertEqual(self.post("sante-app/confirm/", token=token).status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual(self.member.sante_app_confirmed_at, first)

    def test_a_bad_or_missing_token_is_refused(self):
        for token in ("not-a-real-token", ""):
            response = self.post("sante-app/confirm/", token=token)
            self.assertEqual((response.status_code, response.json()), (401, NOT_SIGNED_IN))
        self.member.refresh_from_db()
        self.assertIsNone(self.member.sante_app_confirmed_at)

    def test_a_session_of_one_site_does_not_work_on_another(self):
        token = self.token(self.member)
        response = self.post("sante-app/confirm/", host=OTHER_HOST, token=token)
        self.assertEqual((response.status_code, response.json()), (401, NOT_SIGNED_IN))
        self.member.refresh_from_db()
        self.assertIsNone(self.member.sante_app_confirmed_at)
