"""The member's own Santé referral code (SANTE-REF-PER-MEMBER): the cleaner, the save route, /me/ and the
Partnership overview."""
from django.test import SimpleTestCase

from apps.members.models import Member
from apps.members.sante_ref import clean_sante_ref
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, OTHER_HOST
from apps.members.tests.test_account_settings import AccountSettingsBase

LINK = "https://partner.mysante.com/p/storefront-sphv01023?ref=MjE5Njc0&country=PH&cart=premium"


class CleanSanteRefTests(SimpleTestCase):
    def test_accepts(self):
        for given, want in [("MjE5Njc0", "MjE5Njc0"), ("  MjE5Njc0  ", "MjE5Njc0"), (LINK, "MjE5Njc0"),
                            ("ref=MjE5Njc0", "MjE5Njc0"), ("?ref=MjE5Njc0&country=PH", "MjE5Njc0"),
                            ("partner.mysante.com/p/x?country=PH&ref=Ab_-c=", "Ab_-c="),
                            ("abcREF=", "abcREF="), ("", ""), ("   ", ""), ("a" * 64, "a" * 64)]:
            self.assertEqual(clean_sante_ref(given), want, given)

    def test_rejects_with_a_plain_message(self):
        for bad in ["https://partner.mysante.com/p/x?country=PH", "https://partner.mysante.com/p/x?ref=",
                    "a" * 65, "ab cd", "ab<cd", 'ab"cd', "ab'cd", "ab/cd", "<script>", "MjE5 Njc0",
                    "https://x.test/?ref=bad%20code"]:
            with self.assertRaises(ValueError, msg=bad) as caught:
                clean_sante_ref(bad)
            self.assertTrue(str(caught.exception).endswith("."), bad)


class SanteRefRouteTests(AccountSettingsBase):
    def test_save_then_clear(self):
        body = self.call("account/sante-ref/", sante_ref_code=LINK).json()
        self.assertEqual(body, {"sante_ref_code": "MjE5Njc0"})
        self.assertEqual(Member.objects.get(pk=self.member.pk).sante_ref_code, "MjE5Njc0")
        self.assertEqual(self.call("account/sante-ref/", sante_ref_code="").json(), {"sante_ref_code": ""})
        self.assertEqual(Member.objects.get(pk=self.member.pk).sante_ref_code, "")

    def test_invalid_is_400_with_a_message(self):
        self.call("account/sante-ref/", sante_ref_code="Keep1")
        response = self.call("account/sante-ref/", sante_ref_code="bad code!")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.err(response), "invalid_request")
        self.assertIn("letters and numbers", response.json()["error"]["fields"]["sante_ref_code"][0])
        self.assertEqual(Member.objects.get(pk=self.member.pk).sante_ref_code, "Keep1")

    def test_refused_without_a_session_or_on_another_site(self):
        path = "account/sante-ref/"
        self.assertEqual(self.call(path, token="", sante_ref_code="X1").json(), NOT_SIGNED_IN)
        self.assertEqual(self.call(path, host=OTHER_HOST, sante_ref_code="X1").json(), NOT_SIGNED_IN)
        self.assertEqual(self.call(path, host="nowhere.example.test", sante_ref_code="X1").json(), NOT_FOUND)
        self.assertEqual(Member.objects.get(pk=self.member.pk).sante_ref_code, "")

    def test_edits_only_the_signed_in_members_row(self):
        self.call("account/sante-ref/", sante_ref_code="MineOnly1")
        self.assertEqual(Member.objects.get(pk=self.other.pk).sante_ref_code, "")
        self.call("account/sante-ref/", token=self.other_raw, host=OTHER_HOST, sante_ref_code="BenCode9")
        self.assertEqual(Member.objects.get(pk=self.member.pk).sante_ref_code, "MineOnly1")
        self.assertEqual(Member.objects.get(pk=self.other.pk).sante_ref_code, "BenCode9")

    def test_me_and_the_account_answer_carry_it(self):
        self.assertEqual(self.call("me/").json()["member"]["sante_ref_code"], "")
        self.call("account/sante-ref/", sante_ref_code="MjE5Njc0")
        self.assertEqual(self.call("me/").json()["member"]["sante_ref_code"], "MjE5Njc0")
        self.assertEqual(self.call("account/").json()["sante_ref_code"], "MjE5Njc0")


class AccountReferralUsernameTests(AccountSettingsBase):
    def test_the_account_answer_carries_the_referral_username_read_only(self):
        self.assertEqual(self.call("account/").json()["referral_username"], "")
        Member.objects.filter(pk=self.member.pk).update(referral_username="twc_maria")
        self.assertEqual(self.call("account/").json()["referral_username"], "twc_maria")
        self.assertEqual(self.call("account/").json()["sante_ref_code"], "")
        self.call("account/profile/", full_name="Maria", gender="", birth_date="")
        self.assertEqual(Member.objects.get(pk=self.member.pk).referral_username, "twc_maria")


class MeAvatarFieldsTests(AccountSettingsBase):
    def test_no_avatar_is_false_and_empty(self):
        member = self.call("me/").json()["member"]
        self.assertIs(member["has_avatar"], False)
        self.assertEqual(member["avatar_v"], "")

    def test_avatar_key_gives_flag_and_a_12_hex_version_that_changes_with_the_key(self):
        Member.objects.filter(pk=self.member.pk).update(avatar_key="private/site/1/avatars/aaa.jpg")
        first = self.call("me/")
        member = first.json()["member"]
        self.assertIs(member["has_avatar"], True)
        self.assertRegex(member["avatar_v"], r"^[0-9a-f]{12}$")
        Member.objects.filter(pk=self.member.pk).update(avatar_key="private/site/1/avatars/bbb.jpg")
        second = self.call("me/").json()["member"]
        self.assertNotEqual(second["avatar_v"], member["avatar_v"])

    def test_the_storage_key_never_appears(self):
        Member.objects.filter(pk=self.member.pk).update(avatar_key="private/site/1/avatars/aaa.jpg")
        self.assertNotIn("avatars/aaa", self.call("me/").content.decode())
