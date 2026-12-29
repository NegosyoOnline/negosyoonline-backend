"""The order of locks for what an admin changes: the site row first, then the rows. The site lock is
FOR NO KEY UPDATE, so admins wait for each other while a member's own write can still take the key
share a foreign key needs. An approval raises it to FOR UPDATE (members.services.create_member), so
such a write then waits for the approval; it must not hold a row FOR UPDATE that the approval needs a
key share on (hence FOR NO KEY UPDATE in passwords.lock_person)."""
from apps.fraternity import gates
from apps.fraternity.models import ACTIVE, ADMIN, FraternityProfile
from apps.sites.models import Site


def lock_admin(gate):
    """Lock the site, then check again that the caller is still an active admin: the gate was read
    before the lock, and another admin may have demoted or suspended them since. Call inside a
    transaction, before reading what is changed."""
    Site.objects.select_for_update(no_key=True).get(pk=gate.site.pk)
    now = FraternityProfile.objects.filter(pk=gate.profile.pk, site=gate.site).values_list("role", "status").first()
    if now is None or now[1] != ACTIVE:
        raise gates.signed_out()
    if now[0] != ADMIN:
        raise gates.not_found()
