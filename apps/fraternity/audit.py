"""The only way to write a FraternityAudit row. Call it inside the transaction of the change.
Detail holds ids, codes, counts and field names only: never a name, a contact or free text.

It is `note`, not `record`: the operator audit's test reads every `record(x, "action")` call in apps/."""
from apps.fraternity.models import FraternityAudit


def note(site, actor, action, target="", **detail):
    """`actor` is the acting profile, or None for an operator."""
    return FraternityAudit.objects.create(site=site, actor=actor, action=action, target=target, detail=detail)
