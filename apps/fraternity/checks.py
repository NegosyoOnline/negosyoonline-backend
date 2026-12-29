"""Deploy check: the fraternity switch must not be on without what it stands on."""
from django.conf import settings
from django.core.checks import Error, Tags, register


@register(Tags.security, deploy=True)
def fraternity_needs(app_configs, **kwargs):
    if not settings.FRATERNITY_ENABLED or (settings.MEMBERS_ENABLED and settings.STOREFRONT_ENABLED):
        return []
    return [Error("FRATERNITY_ENABLED needs MEMBERS_ENABLED and STOREFRONT_ENABLED.", id="fraternity.E001")]
