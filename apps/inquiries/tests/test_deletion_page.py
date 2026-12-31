"""The data deletion status page and its confirmation code (task z8uq9n2e64)."""
import base64
import hashlib
import hmac
import html
import re
from urllib.parse import urlparse

from django.conf import settings
from django.core import signing
from django.test import override_settings
from django.utils.crypto import salted_hmac

from apps.inquiries import api_messenger
from apps.inquiries.tests.test_messenger import MessengerTestCase, signed_request

PATH = "/v1/webhooks/messenger/data-deletion/"
CODE_RE = re.compile(r"^[0-9a-f]{48}$")
# Coach Ed's approved words (FACEBOOK-ID-WORDING-OK), typed here so the test does not read them from the code.
ONE_PERSON = (
    "If more than one person connected a Page to the same store, we deleted only what was stored while you were the "
    "connected person. What was stored in another person’s time stays, including the details of a customer who also "
    "wrote then and a post that still has comments. If another person is connected now, their Page connection stays."
)


def text_of(response):
    """The visible words of the page, one block per line."""
    body = response.content.decode().split("<body>", 1)[1].split("</body>", 1)[0]
    body = re.sub(r"</(h1|p)>", "\n", body)
    return [line.strip() for line in html.unescape(re.sub(r"<[^>]+>", "", body)).split("\n") if line.strip()]


class DeletionPageTests(MessengerTestCase):
    def new_code(self):
        response = self.client.post(PATH, {"signed_request": signed_request("nobody")}, secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(set(body), {"url", "confirmation_code"})
        self.assertEqual(body["url"], f"https://testserver{PATH}{body['confirmation_code']}/")
        self.assertEqual(urlparse(body["url"]).path, f"{PATH}{body['confirmation_code']}/")
        return body["confirmation_code"]

    def page(self, code):
        return self.client.get(f"{PATH}{code}/", secure=True)

    def assert_page_headers(self, response):
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        policy = response["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertRegex(policy, r"style-src 'sha256-[A-Za-z0-9+/]{43}='")
        source = response.content.decode()
        [style] = re.findall(r"<style>(.*?)</style>", source, re.S)
        self.assertIn(base64.b64encode(hashlib.sha256(style.encode()).digest()).decode(), policy)
        for wanted in ('<html lang="en">', '<meta charset="utf-8">', 'name="viewport"',
                       '<meta name="robots" content="noindex">'):
            self.assertIn(wanted, source)
        for banned in ("<script", "<link", "<img", "src=", "@import", "url(", " style="):
            self.assertNotIn(banned, source)

    def test_a_new_code_is_letters_and_numbers_and_opens_the_page_with_the_exact_words(self):
        code = self.new_code()
        self.assertRegex(code, CODE_RE)
        self.assertTrue(code.isalnum())
        self.assertNotEqual(code, self.new_code())
        response = self.page(code)
        self.assertEqual(response.status_code, 200)
        self.assert_page_headers(response)
        self.assertIn("<title>Your data deletion request has been processed</title>", response.content.decode())
        self.assertEqual(text_of(response), [
            "Your data deletion request has been processed",
            "You asked Facebook to have NegosyoOnline delete your data. We received the request and processed it as "
            "described here.",
            "We looked for store Inbox connections recorded with your Facebook user ID. For each one we found, we "
            "removed the Facebook Page connection and deleted the Messenger messages, customer details, Page "
            "comments and broadcasts we held for it, together with the Page access and your Facebook user ID stored "
            "with it.",
            ONE_PERSON,
            "We keep a record that replies were sent, without their text or the customer’s details. If a picture "
            "file could not be deleted at once, a copy may stay in our file storage until it is removed. If you "
            "signed in with Facebook but did not finish choosing a Page, that list of Pages expires by itself within "
            "30 minutes.",
            "We may not find an older connection that no longer carries your Facebook user ID, for example because "
            "another person later connected a Page to the same store. If you think we still hold your data, email "
            "support@negosyoonline.com and include your confirmation code.",
            "Our encrypted backups may hold a copy for a limited time, until those backups are deleted.",
            "This request does not delete a NegosyoOnline account. To ask for that, or if you have a question, "
            "email support@negosyoonline.com and include your confirmation code.",
            "Data Deletion",
            f"Confirmation code: {code}",
        ])
        source = response.content.decode()
        self.assertEqual(source.count('<a href="mailto:support@negosyoonline.com">support@negosyoonline.com</a>'), 2)
        self.assertIn('<a href="https://www.negosyoonline.com/data-deletion">Data Deletion</a>', source)

    def test_the_one_person_paragraph_follows_what_was_deleted_and_only_on_a_known_code(self):
        source = self.page(self.new_code()).content.decode()
        # its own paragraph, the apostrophe as the character itself, right after what was deleted
        self.assertIn(f"stored with it.</p><p>{ONE_PERSON}</p><p>We keep", source)
        self.assertEqual(source.count(ONE_PERSON), 1)
        self.assertNotIn("more than one person", self.page("forged").content.decode())

    def test_the_page_needs_no_session_and_no_switch_or_app_secret(self):
        code = self.new_code()
        with override_settings(INQUIRY_MESSENGER_ENABLED=False, META_MESSENGER_APP_SECRET=""):
            self.assertEqual(self.client_class().get(f"{PATH}{code}/", secure=True).status_code, 200)

    def assert_unknown(self, code):
        response = self.page(code)
        self.assertEqual(response.status_code, 404, code)
        self.assert_page_headers(response)
        self.assertEqual(text_of(response), [
            "We could not find this request",
            "Check that you opened the full link from Facebook, or email support@negosyoonline.com.",
        ])
        self.assertNotIn(code, response.content.decode())

    def test_any_changed_character_or_length_is_404(self):
        code = self.new_code()
        for i, char in enumerate(code):
            self.assert_unknown(code[:i] + ("0" if char != "0" else "1") + code[i + 1:])
        for changed in (code[:-1], code + "0", code.upper() if code.upper() != code else code + "A",
                        "0" * 48, "g" * 48, "forged", "é" * 48, "a:b:c"):
            self.assert_unknown(changed)

    def test_a_code_made_with_another_salt_is_404(self):
        nonce = "0123456789abcdef"
        good = api_messenger.deletion_code(nonce)
        self.assertEqual(self.page(good).status_code, 200)
        other = salted_hmac("another.salt", nonce, algorithm="sha256").hexdigest()[:32]
        self.assert_unknown(nonce + other)
        self.assert_unknown(signing.dumps(nonce, salt="accounts.facebook.data-deletion"))

    def test_the_code_survives_a_rotated_secret_key_and_dies_with_it(self):
        code = self.new_code()
        old = settings.SECRET_KEY
        with override_settings(SECRET_KEY="new-key-" + "k" * 50, SECRET_KEY_FALLBACKS=[old]):
            self.assertEqual(self.page(code).status_code, 200)
        with override_settings(SECRET_KEY="new-key-" + "k" * 50, SECRET_KEY_FALLBACKS=[]):
            self.assert_unknown(code)

    def test_an_old_code_still_works_and_is_escaped(self):
        code = signing.dumps("0123456789abcdef", salt=api_messenger.DELETION_SALT)
        response = self.page(code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(text_of(response)[-1], f"Confirmation code: {code}")
        # whatever is shown is escaped
        self.assertEqual(api_messenger._deletion_page(200, "<b>&\"").content.decode().count("<b>"), 0)

    @override_settings(SECRET_KEY="fixed-secret-for-the-code-test-" + "s" * 30)
    def test_the_code_is_an_hmac_under_its_own_fixed_salt(self):
        # worked out with the standard library, as django.utils.crypto.salted_hmac does it
        salt = b"inquiries.messenger.data-deletion.code"
        key = hashlib.sha256(salt + settings.SECRET_KEY.encode()).digest()
        nonce = "0123456789abcdef"
        expected = nonce + hmac.new(key, nonce.encode(), hashlib.sha256).hexdigest()[:32]
        self.assertEqual(api_messenger.deletion_code(nonce), expected)
        self.assertEqual(self.page(expected).status_code, 200)

    def test_the_content_security_policy_is_exact_and_allows_only_the_served_style(self):
        for code in (self.new_code(), "forged"):
            response = self.page(code)
            [style] = re.findall(r"<style>(.*?)</style>", response.content.decode(), re.S)
            digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
            self.assertEqual(
                response["Content-Security-Policy"],
                f"default-src 'none'; style-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'",
            )

    def test_other_methods_are_refused_as_before(self):
        code = self.new_code()
        for method in ("post", "put", "delete", "head"):
            self.assertEqual(getattr(self.client, method)(f"{PATH}{code}/", secure=True).status_code, 405, method)
