"""Sign-in codes live in the database; the request throttles and the flood monitor live in the
Django cache. Without REDIS_URL that cache is per process, so the limits are per worker."""
from django.conf import settings
from django.core.checks import Error, Warning, register


@register(deploy=True)
def check_members_cache(app_configs, **kwargs):
    if not settings.MEMBERS_ENABLED or settings.REDIS_URL:
        return []
    return [
        Warning(
            "MEMBERS_ENABLED is on but REDIS_URL is not set.",
            hint="Member sign-in throttles would be counted in each process's own memory.",
            id="members.W001",
        )
    ]


@register(deploy=True)
def check_distributor_switches(app_configs, **kwargs):
    found = []
    for name, id_ in (("DISTRIBUTOR_CLAIM_ENABLED", "members.E001"), ("DISTRIBUTOR_SMS_ENABLED", "members.E002")):
        if getattr(settings, name) and not settings.MEMBERS_ENABLED:
            found.append(Error(
                f"{name} is on but MEMBERS_ENABLED is not.",
                hint="Distributors are Santé members; turn MEMBERS_ENABLED on first.",
                id=id_,
            ))
    return found
