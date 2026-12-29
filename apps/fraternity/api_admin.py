"""The admin's routes about people, under admin/."""
from apps.fraternity import gates, web
from apps.fraternity.models import (
    ACTIVE, PENDING, SUSPENDED, FraternityBatchChange, FraternityClaim, FraternityProfile, FraternityRosterEntry,
)

router = web.router()


@router.post("/summary/")
def summary(request, body: web.Private):
    site = gates.admin_gate(body.host, body.token).site
    profiles = FraternityProfile.objects.filter(site=site)
    return {
        "pending_claims": FraternityClaim.objects.filter(site=site, state=PENDING).count(),
        "pending_batches": FraternityBatchChange.objects.filter(site=site, state=PENDING).count(),
        "active": profiles.filter(status=ACTIVE).count(),
        "suspended": profiles.filter(status=SUSPENDED).count(),
        "roster": FraternityRosterEntry.objects.filter(site=site).count(),
    }
