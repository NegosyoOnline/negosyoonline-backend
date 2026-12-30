"""The inquiries switch needs a valid credential encryption key. Website chat needs the
inquiries and storefront switches."""
import re

from django.conf import settings
from django.core.checks import Error, register

from apps.common import private_files
from apps.inquiries import crypto


@register(deploy=True)
def check_inquiries_dependencies(app_configs, **kwargs):
    if not settings.INQUIRIES_ENABLED or crypto.key_ready():
        return []
    return [Error(
        "INQUIRIES_ENABLED is on but the credential encryption key is missing or invalid.",
        hint="Set PAYMENT_CREDENTIALS_ENCRYPTION_KEY to a Fernet key on the api service.",
        id="inquiries.E001",
    )]


@register(deploy=True)
def check_webchat_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_WEBCHAT_ENABLED:
        return []
    missing = [
        name for name in ("INQUIRIES_ENABLED", "STOREFRONT_ENABLED") if not getattr(settings, name)
    ]
    if not missing:
        return []
    return [Error(
        f"INQUIRY_WEBCHAT_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
        hint="Website chat is reached through the storefront surface and stored by the inquiries app: turn both on, or turn chat off.",
        id="inquiries.E002",
    )]


@register(deploy=True)
def check_contact_inbox_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_CONTACT_INBOX_ENABLED:
        return []
    missing = [
        name for name in ("INQUIRIES_ENABLED", "STOREFRONT_ENABLED") if not getattr(settings, name)
    ]
    if not missing:
        return []
    return [Error(
        f"INQUIRY_CONTACT_INBOX_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
        hint="The contact form is reached through the storefront surface and its copy is stored by the inquiries app: turn both on, or turn this off.",
        id="inquiries.E003",
    )]


@register(deploy=True)
def check_messenger_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_MESSENGER_ENABLED:
        return []
    found = []
    if not settings.INQUIRIES_ENABLED:
        found.append(Error(
            "INQUIRY_MESSENGER_ENABLED is on but INQUIRIES_ENABLED is off.",
            hint="The Messenger inbox is part of the inquiries app: turn both on, or turn Messenger off.",
            id="inquiries.E004",
        ))
    missing = [
        name for name in ("META_MESSENGER_APP_ID", "META_MESSENGER_APP_SECRET", "MESSENGER_VERIFY_TOKEN")
        if not getattr(settings, name)
    ]
    if missing:
        found.append(Error(
            f"INQUIRY_MESSENGER_ENABLED is on but {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set.",
            hint="Set the variable(s) on the api service; the app secret goes straight from the Meta dashboard into the server variables.",
            id="inquiries.E005",
        ))
    return found


@register(deploy=True)
def check_comments_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_COMMENTS_ENABLED:
        return []
    if settings.INQUIRY_MESSENGER_ENABLED and settings.INQUIRIES_ENABLED:
        return []
    return [Error(
        "INQUIRY_COMMENTS_ENABLED is on but the Messenger inbox is not (INQUIRY_MESSENGER_ENABLED and INQUIRIES_ENABLED).",
        hint="Comments arrive through the Messenger Page connection: turn the Messenger inbox on, or turn comments off.",
        id="inquiries.E006",
    )]


@register(deploy=True)
def check_comment_automation_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_COMMENT_AUTOMATION_ENABLED:
        return []
    if settings.INQUIRY_COMMENTS_ENABLED and settings.INQUIRY_MESSENGER_ENABLED and settings.INQUIRIES_ENABLED:
        return []
    return [Error(
        "INQUIRY_COMMENT_AUTOMATION_ENABLED is on but comments are not (INQUIRY_COMMENTS_ENABLED, INQUIRY_MESSENGER_ENABLED and INQUIRIES_ENABLED).",
        hint="Auto-replies answer stored comments: turn comments on, or turn auto-replies off.",
        id="inquiries.E007",
    )]


@register(deploy=True)
def check_sms_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_SMS_ENABLED:
        return []
    missing = [name for name in ("INQUIRIES_ENABLED", "SMS_GATEWAY_ENABLED") if not getattr(settings, name)]
    if not missing:
        return []
    return [Error(
        f"INQUIRY_SMS_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
        hint="A store's text conversations are stored by the inquiries app and sent through the SMS gateway: turn both on, or turn this off.",
        id="inquiries.E008",
    )]


@register(deploy=True)
def check_store_bulk_dependencies(app_configs, **kwargs):
    if not settings.STORE_BULK_SMS_ENABLED:
        return []
    missing = [
        name for name in ("INQUIRY_SMS_ENABLED", "SMS_GATEWAY_ENABLED", "SMS_SITE_LINES_ENABLED")
        if not getattr(settings, name)
    ]
    if not missing:
        return []
    return [Error(
        f"STORE_BULK_SMS_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
        hint="A store's bulk texts go out from its own paired phone as text conversations: turn those on, or turn this off.",
        id="inquiries.E009",
    )]


@register(deploy=True)
def check_site_incoming_dependencies(app_configs, **kwargs):
    if not settings.SMS_SITE_INCOMING_ENABLED:
        return []
    missing = [
        name for name in ("SMS_INBOX_ENABLED", "INQUIRY_SMS_ENABLED", "SMS_GATEWAY_ENABLED", "SMS_SITE_LINES_ENABLED")
        if not getattr(settings, name)
    ]
    if not missing:
        return []
    return [Error(
        f"SMS_SITE_INCOMING_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
        hint="A store phone's replies are kept in the store Inbox through the SMS inbox and the store's own line: turn those on, or turn this off.",
        id="inquiries.E010",
    )]


@register(deploy=True)
def check_broadcast_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_MESSENGER_BROADCAST_ENABLED:
        return []
    missing = [name for name in ("INQUIRIES_ENABLED", "INQUIRY_MESSENGER_ENABLED") if not getattr(settings, name)]
    if not missing:
        return []
    return [Error(
        f"INQUIRY_MESSENGER_BROADCAST_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
        hint="A broadcast goes out through the Messenger inbox: turn that on (on api, worker and beat), or turn this off.",
        id="inquiries.E011",
    )]


@register(deploy=True)
def check_messenger_store_connect(app_configs, **kwargs):
    listed = settings.INQUIRY_MESSENGER_STORE_CONNECT_SITES
    if not listed:
        return []
    found = []
    missing = [
        name for name in ("INQUIRIES_ENABLED", "INQUIRY_MESSENGER_ENABLED", "STOREFRONT_ENABLED", "MEMBERS_ENABLED")
        if not getattr(settings, name)
    ]
    if missing:
        found.append(Error(
            f"INQUIRY_MESSENGER_STORE_CONNECT_SITES is set but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off.",
            hint="A store connects its Page from its own dashboard through the Messenger inbox and the member routes: turn those on, or empty the list.",
            id="inquiries.E012",
        ))
    wrong = sum(not re.fullmatch(r"site_[0-9a-z]{20}", item) for item in listed)
    if wrong:
        found.append(Error(
            f"INQUIRY_MESSENGER_STORE_CONNECT_SITES has {wrong} entr{'y' if wrong == 1 else 'ies'} that is not a site id.",
            hint="Comma-separated site public ids (site_ and 20 letters or digits).",
            id="inquiries.E013",
        ))
    return found


@register(deploy=True)
def check_messenger_image_dependencies(app_configs, **kwargs):
    if not settings.INQUIRY_MESSENGER_IMAGE_ENABLED:
        return []
    missing = [name for name in ("INQUIRIES_ENABLED", "INQUIRY_MESSENGER_ENABLED") if not getattr(settings, name)]
    if not private_files.available():
        missing.append("PRIVATE_BLOB_READ_WRITE_TOKEN")
    if not missing:
        return []
    return [Error(
        f"INQUIRY_MESSENGER_IMAGE_ENABLED is on but {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} off or unset.",
        hint="A picture goes out through the Messenger inbox and is kept in the private file store: set those up, or turn this off.",
        id="inquiries.E014",
    )]


@register(deploy=True)
def check_messenger_limit_sites(app_configs, **kwargs):
    if settings.INQUIRY_MESSENGER_LIMIT_SITES_BLANK:
        return [Error(
            "INQUIRY_MESSENGER_LIMIT_SITES is set but holds no site id, so every store gets the Messenger tab and Broadcast.",
            hint="List comma-separated site public ids, or unset the variable to mean every store.",
            id="inquiries.E016",
        )]
    wrong = sum(not re.fullmatch(r"site_[0-9a-z]{20}", item) for item in settings.INQUIRY_MESSENGER_LIMIT_SITES)
    if not wrong:
        return []
    return [Error(
        f"INQUIRY_MESSENGER_LIMIT_SITES has {wrong} entr{'y' if wrong == 1 else 'ies'} that is not a site id.",
        hint="Comma-separated site public ids (site_ and 20 letters or digits). A wrong entry matches no store.",
        id="inquiries.E015",
    )]
