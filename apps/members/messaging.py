"""What a member is sent: the code emails, the SMS wording the SMS slice uses, and the notices to a
member's previous contacts. Bodies name the store's display name, never the platform. A code appears
only in the body handed to the provider, never in a subject, a log, a row or an error. The email
copy is the approved text; every SMS goes through the hook the SMS slice registers (hooks.py)."""
import logging

from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.members import holds, hooks, otp
from apps.members.models import MemberOtpChallenge
from apps.notifications import sms
from apps.notifications.services import EmailNotSent
from apps.notifications.store_email import send_store_email

logger = logging.getLogger(__name__)

HELD_OUTCOMES = frozenset({"paused", "refused_not_test_number", "offer_email", "sms_unavailable", "held"})
PAUSE_MESSAGE = "Please try again shortly."
NOT_TEST_NUMBER = "This number cannot receive messages yet."
SMS_UNAVAILABLE = "Text messages are not available yet. Please try again later."
MAIL_FAILED = "We could not send the email. Please try again."

# The legacy claim through sign-in (ClickUp z8uq9mrr6p). The storefront shows these as sent.
NOT_FOUND_MOBILE = "This mobile number is not registered in our system."
CLAIM_USERNAME_PROMPT = "Enter your Santé username to activate your account."
CLAIM_MISMATCH = "This username does not match our records. Please check it and try again."
CLAIM_NO_EMAIL = ("We can't send a code to an overseas number without an email address on file. "
                  "Please message our page Cyra with your email address so we can add it.")
CLAIM_CLAIMED = ("This account has already been activated. Sign in with the mobile number or email on that "
                 "account, or contact the store.")
CLAIM_SENT_SMS = "We sent a code by text to the mobile number on your invitation."
CLAIM_SENT_EMAIL = "We sent a code to the email on your invitation, {masked}."


def store_name(site):
    return "".join(ch for ch in (site.display_name or "") if ch not in "\r\n<>").strip() or site.public_id


def sender(site):
    """The store name as From name; the owner Account's email as Reply-To only once it is verified."""
    owner = site.account
    return store_name(site), (owner.email if owner.email_verified_at and owner.email else "")


def sms_available():
    transport = hooks.sms_transport()
    return bool(transport and transport["available"]())


def require_transport():
    if not sms_available():
        raise ApiError("sms_unavailable", SMS_UNAVAILABLE, status=503)


def outcome_error(outcome, *, field="contact"):
    """The ApiError a held outcome answers, or None."""
    if outcome == "paused":
        return ApiError("sms_paused", PAUSE_MESSAGE, status=503)
    if outcome == "refused_not_test_number":
        return ApiError("not_test_number", NOT_TEST_NUMBER, fields={field: [NOT_TEST_NUMBER]})
    if outcome == "sms_unavailable":
        return ApiError("sms_unavailable", SMS_UNAVAILABLE, status=503)
    if outcome == "mail_failed":
        return ApiError("mail_failed", MAIL_FAILED, status=503)
    return None


SMS_SIGNIN = "{name}: your sign-in code is {code}. It expires in 10 minutes. Never share this code with anyone."
SMS_BODIES = {
    "current_proof": "{name}: use code {code} to confirm it is you before changing your contact details. "
                     "It expires in 10 minutes. Never share it.",
    "replacement_proof": "{name}: use code {code} to confirm this number for your account. "
                         "It expires in 10 minutes. Never share it.",
    "alt_email_security": "{name}: use code {code} to confirm it is you before changing your contact details. "
                          "It expires in 10 minutes. Never share it.",
    "onboarding": "{name}: your mobile confirmation code is {code}. It expires in 10 minutes. "
                  "Do not share it.",
    "cod_confirmation": "{name}: your order confirmation code is {code}. It expires in 10 minutes. Do not share it.",
    "claim": "{name}: your distributor code is {code}. It expires in 10 minutes. Never share this code with anyone.",
    "withdrawal": "{name}: your withdrawal confirmation code is {code}. It expires in 10 minutes. Never share it.",
    "payout_destination": "{name}: use code {code} to confirm your payout account. It expires in 10 minutes. "
                          "Never share it.",
}
_IGNORE = "If you did not ask for this code, you can ignore this email. Never share this code with anyone."
EMAIL_SIGNIN = ("Your {name} sign-in code", "Your sign-in code is {code}. It expires in 10 minutes.", _IGNORE)
_CHANGE = ("Your {name} security code", "Your security code is {code}. It expires in 10 minutes.",
           "If you did not ask to change your contact details, ignore this message and contact the store. "
           "Never share this code with anyone.")
EMAIL_TEXTS = {  # purpose -> (subject, first line, closing line)
    "email_verify": ("Verify your email for {name}", "Your verification code is {code}. It expires in 10 minutes.",
                     _IGNORE),
    "current_proof": _CHANGE,
    "replacement_proof": _CHANGE,
    "owner_link": ("Link your Santé Dashboard for {name}",
                   "Your code to link this account to your store owner account is {code}. It expires in 10 minutes.",
                   "If you did not ask for this, ignore this email and do not share the code. "
                   "Never share this code with anyone."),
    "alt_email_security": _CHANGE,
    "alt_email": ("Confirm your alternative email for {name}",
                  "Your confirmation code is {code}. It expires in 10 minutes.", _IGNORE),
    "onboarding": ("Confirm your email for {name}", "Your email confirmation code is {code}. It expires in 10 minutes.",
                   _IGNORE),
    "cod_confirmation": ("Your {name} order confirmation code", "Your order confirmation code is {code}. "
                         "It expires in 10 minutes.", _IGNORE),
    "claim": ("Your {name} activation code", "Your activation code is {code}. It expires in 10 minutes.", _IGNORE),
    "withdrawal": ("Your {name} withdrawal code", "Your withdrawal confirmation code is {code}. It expires in 10 minutes.",
                   "If you did not ask for this code, do not share it and contact the store right away. "
                   "Never share this code with anyone."),
    "payout_destination": ("Confirm your payout account for {name}",
                           "Your payout account confirmation code is {code}. It expires in 10 minutes.",
                           "If you did not ask to change your payout account, do not share this code and contact "
                           "the store right away. Never share this code with anyone."),
}


NEUTRAL_NAME = "Your store"


def sms_store_name(site):
    """The store name as it may stand in a text: plain GSM-7 letters only, and never a web address.
    A name that cannot be made so, or that pushes the text past one SMS, becomes NEUTRAL_NAME."""
    return "".join(ch for ch in store_name(site) if ch in sms._PLAIN and ch not in "\r\n").strip() or NEUTRAL_NAME


def otp_sms_body(site, code, purpose="signin"):
    """The code text, byte for byte the TWCinc wording. send_sms refuses a text that is over 160
    characters, not plain GSM-7, or holds a web address; the name is the only free part, so it is
    cleaned here and, if the text would still be refused, swapped for the neutral name."""
    template = SMS_BODIES.get(purpose, SMS_SIGNIN)
    body = template.format(name=sms_store_name(site), code=code)
    if sms.text_problem(body):
        body = template.format(name=NEUTRAL_NAME, code=code)
    return body


def otp_email(site, code, purpose="signin"):
    subject, first, last = EMAIL_TEXTS.get(purpose, EMAIL_SIGNIN)
    return subject.format(name=store_name(site)), f"{first.format(code=code)}\n{last}"


def deliver_code(challenge, code, *, sms_category="otp_no_fallback"):
    """sms: whatever the SMS slice's hook answers (queued, offer_email, paused,
    refused_not_test_number), or sms_unavailable with no hook. email: emailed | mail_failed."""
    site = challenge.site
    if challenge.channel == "sms":
        transport = hooks.sms_transport()
        if not transport:
            otp.mark_held(challenge.pk)
            return "sms_unavailable"
        outcome = transport["deliver_code"](challenge, code, sms_category)
        if outcome in HELD_OUTCOMES:
            otp.mark_held(challenge.pk)
        return outcome
    subject, body = otp_email(site, code, challenge.purpose)
    try:
        send_store_email(site, to=challenge.target, category=f"member_{challenge.purpose}", subject=subject,
                         body=body, code=code)
    except (EmailNotSent, ValueError):
        logger.warning("member code email not sent, site %s", site.public_id)
        MemberOtpChallenge.objects.filter(pk=challenge.pk, delivery="sending").update(delivery="failed")
        return "mail_failed"
    MemberOtpChallenge.objects.filter(pk=challenge.pk, delivery="sending").update(delivery="sent")
    return "emailed"


def notice_texts(site, *, kind, field=None, hold_end=None, changed_at=None):
    """(category, sms_body, subject, email_body). Notices never carry a code, the new contact or a link."""
    name = store_name(site)
    if kind == "change":
        what = "mobile number" if field == "mobile" else "email"
        when = holds.display(changed_at or timezone.now())
        sms_body = f"{name}: the {what} on your account was changed on {when}. Not you? Contact the store now."
        email_body = (f"The {what} on your account was changed on {when}. "
                      "If this was not you, contact the store right away.")
        return "member_contact_changed", sms_body, f"Your {name} contact was changed", email_body
    until = holds.display(hold_end)
    sms_body = (f"{name}: your contact was changed after a recovery request. Payout changes and withdrawals are "
                f"paused until {until}. Not you? Contact the store.")
    email_body = ("A recovery request changed the sign-in contact on your account. For your security, payout "
                  f"changes and withdrawals are paused until {until}. If this was not you, contact the store "
                  "right away.")
    return "member_recovery_notice", sms_body, f"Your {name} contact was changed after a recovery request", email_body


def send_contact_notice(site, audit, *, kind, prior_verified, field=None, hold_end=None):
    """To every contact verified before the change: a text through the SMS hook when one is registered,
    and the email to each previous verified address. A failed notice is logged, never raised: the
    change is already committed."""
    category, sms_body, subject, email_body = notice_texts(
        site, kind=kind, field=field, hold_end=hold_end, changed_at=audit.created_at
    )
    transport = hooks.sms_transport()
    if transport and transport.get("send_notice"):
        for n, (kind_, value) in enumerate(v for v in prior_verified if v[0] == "mobile"):
            try:
                transport["send_notice"](site, value, sms_body, f"member_contact:{audit.pk}:sms:{n}")
            except Exception:  # noqa: BLE001 - the change is committed
                logger.exception("member contact notice text failed, site %s", site.public_id)
    for kind_, address in prior_verified:
        if kind_ != "email":
            continue
        try:
            send_store_email(site, to=address, category=category, subject=subject, body=email_body)
        except (EmailNotSent, ValueError):
            logger.warning("member contact notice email not sent, site %s", site.public_id)


ALT_EMAIL_NOTICE = {
    "added": "An alternative email was added to your account.",
    "changed": "The alternative email on your account was changed.",
}


def send_alt_email_notice(site, member, kind):
    """To the member's verified email, when there is one: the alternative email was added, changed or
    removed. It names no address and carries no code or link. A failed notice is logged, never raised:
    the change is already committed."""
    if member.email_state != "verified":
        return
    try:
        send_store_email(site, to=member.email, category="member_alt_email_changed",
                         subject=f"Your {store_name(site)} account was updated",
                         body=f"{ALT_EMAIL_NOTICE[kind]} If this was not you, contact the store right away.")
    except (EmailNotSent, ValueError):
        logger.warning("member alt email notice not sent, site %s", site.public_id)
