"""Email and mobile masking: fast on very long text, and the same result as before (z8uq9n1gcf)."""
import random
import re
import time

from django.test import SimpleTestCase

from apps.common import sentry

# The email mask as it was. It gives the reference result; it is quadratic, so only short text.
_OLD_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PIECES = [*"abXñ_.+-@@@... \n0123456789", "+63", "09", "9171234567", ".com", "a@b.co", "[", "/"]


def _old_mask(text):
    return sentry._PH_MOBILE.sub(sentry.MASK, _OLD_EMAIL.sub(sentry.MASK, text))


class MaskTextTests(SimpleTestCase):
    def assert_same_as_before(self, text):
        self.assertEqual(sentry.mask_text(text), _old_mask(text), repr(text))

    def test_glued_and_edge_cases_mask_as_before(self):
        for text in (
            "a@b.com+x@y.com",
            "a@b.com.x@y.com",
            "a@b.com-x@y.com",
            "a@b.com_x@y.com",
            "a@b.comx@y.com",
            "a@b.com..x@y.com",
            "a@b.c@d.ef",
            "a@b@c.de",
            "a@@b.com",
            "a@b..com",
            "a@b.com.",
            "@b.com",
            "a@b",
            "a.b+c-d@e-f.gh.ij",
            "juan.d@mail.ph09171234567",
            "09171234567@mail.ph",
            "+639171234567+x@y.com",
            "ñ@ñ.ph",
        ):
            with self.subTest(text=text):
                self.assert_same_as_before(text)
        self.assertEqual(sentry.mask_text("a@b.com+x@y.com"), "[masked][masked]")

    def test_random_text_masks_as_before(self):
        rng = random.Random(20261229)
        for _ in range(30_000):
            self.assert_same_as_before("".join(rng.choices(_PIECES, k=rng.randint(1, 30))))


class BeforeSendSpeedTests(SimpleTestCase):
    def test_long_unbroken_text_is_quick(self):
        size = 80_000
        for name, unit in (
            ("letters", "a"),
            ("hex", "0123456789abcdef"),
            ("base64url", "AbCdEfGh-IjKlMn_0123456789"),
            ("letters and dots", "a."),
            ("letters and at signs", "a@"),
            ("digits", "1234567890"),
            ("mobile starts", "09"),
            ("domain without a dot", None),
        ):
            text = (unit * size)[:size] if unit else "a@" + "a" * (size - 2)
            with self.subTest(name):
                started = time.monotonic()
                sentry.before_send({"message": text}, {})
                # Linear work takes milliseconds; the old email mask took many seconds.
                self.assertLess(time.monotonic() - started, 5)
