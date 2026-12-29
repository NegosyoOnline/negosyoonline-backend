"""Which line of the roster a claim looks like. A help for the admin; it approves nothing."""
from apps.fraternity.models import FraternityRosterEntry


def find(claim):
    """The unused roster entry with the claim's email, else its mobile, else its name and batch."""
    free = FraternityRosterEntry.objects.filter(site_id=claim.site_id, profile__isnull=True)
    for lookup in (
        {"email": claim.email}, {"mobile": claim.mobile},
        {"first_name__iexact": claim.first_name, "last_name__iexact": claim.last_name, "batch": claim.batch},
    ):
        if all(lookup.values()):
            entry = free.filter(**lookup).first()
            if entry is not None:
                return entry
    return None


def same(claim, entry):
    """The fields that agree, for the admin's screen."""
    found = []
    if entry.email and entry.email == claim.email:
        found.append("email")
    if entry.mobile and entry.mobile == claim.mobile:
        found.append("mobile")
    if (entry.first_name.casefold(), entry.last_name.casefold()) == (claim.first_name.casefold(), claim.last_name.casefold()):
        found.append("name")
    if entry.batch == claim.batch:
        found.append("batch")
    return found
