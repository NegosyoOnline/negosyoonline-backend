"""Philippine mobile numbers, stored as +639XXXXXXXXX."""
import re

_STRIP = re.compile(r"[\s\-().]")
_FULL = re.compile(r"^639\d{9}$")


def normalise_ph_mobile(raw):
    digits = _STRIP.sub("", raw or "").removeprefix("+")
    if re.fullmatch(r"09\d{9}", digits):
        digits = "63" + digits[1:]
    elif re.fullmatch(r"9\d{9}", digits):
        digits = "63" + digits
    if not _FULL.match(digits):
        raise ValueError("Enter a valid Philippine mobile number.")
    return "+" + digits


_E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")
_INTL_STRIP = re.compile(r"[\s\-().]")


def is_ph_mobile(value):
    return bool(re.fullmatch(r"\+639\d{9}", value or ""))


def normalise_mobile(raw):
    """E.164 for a Philippine or an overseas mobile (the E.164 migration, members.0017). A Philippine input (09...,
    9..., 639..., +639...) gives +639XXXXXXXXX exactly as normalise_ph_mobile; "+CC..." or "00CC..." (CC not 63) gives that
    international number. A "+63" number that is not a valid Philippine mobile is refused (a corrupt PH number, never
    an overseas one). ValueError otherwise. Every other caller keeps normalise_ph_mobile."""
    text = _INTL_STRIP.sub("", raw or "")
    if text.startswith("00") and not text.startswith("0063"):
        text = "+" + text[2:]
    if text.startswith("+") and not text.startswith("+63"):
        if _E164.match(text) and text.isascii():
            return text
        raise ValueError("Enter a valid mobile number.")
    return normalise_ph_mobile(text)
