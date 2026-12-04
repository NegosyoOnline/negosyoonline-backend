"""The member's own Santé referral code (SANTE-REF-PER-MEMBER, Coach Ed 2026-12-04). Santé issues each
member a random alphanumeric code (e.g. MjE5Njc0) that rides on its order links as ref=<code>. The member
may paste the bare code or a whole Santé link; we keep only the code. Only URL-safe base64 characters are
kept, so the value can be appended to an order URL without escaping."""
import re
from urllib.parse import parse_qs, urlsplit

CODE_RE = re.compile(r"^[A-Za-z0-9_=-]{1,64}$")
LINKISH_RE = re.compile(r"(^|[?&#/])ref=", re.IGNORECASE)
BAD_CODE = "Enter the code Santé gave you: letters and numbers only, up to 64 characters."
NO_REF = "We could not find ref= in that link. Paste the code itself, or a Santé link that has ref=."


def _from_link(value):
    query = urlsplit(value).query if ("://" in value or "?" in value) else value
    refs = parse_qs(query.split("#")[0], keep_blank_values=True).get("ref")
    if not refs or not refs[0].strip():
        raise ValueError(NO_REF)
    return refs[0].strip()


def clean_sante_ref(value):
    """The code to store: "" clears; a bare code or the ref= of a pasted link; ValueError (a plain,
    member-facing message) when it is not a usable code."""
    value = (value or "").strip()
    if not value:
        return ""
    if "://" in value or LINKISH_RE.search(value) or value.startswith("?"):
        value = _from_link(value)
    if not CODE_RE.match(value):
        raise ValueError(BAD_CODE)
    return value
