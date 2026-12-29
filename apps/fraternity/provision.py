"""Setting up one fraternity client: its site under an existing verified account, and its first admin.
Nothing here is self-service; only the operator commands call it."""
from django.db import transaction

from apps.accounts.models import Account
from apps.common.errors import ApiError
from apps.fraternity import audit
from apps.fraternity.models import ADMIN, FraternityProfile
from apps.members import services as members
from apps.members.models import FRATERNITY_CLAIM, PENDING
from apps.operators import audit as operator_audit
from apps.sites import services as sites
from apps.sites import templates


def add_profile(site, *, first_name, last_name, batch, email, mobile, role="member", approved_by=None,
                email_state=PENDING):
    """A new Member of this fraternity site and its profile, or neither. Contacts start unconfirmed
    (`email_state=PENDING`: a sign-in code to the email confirms it).
    Raises ApiError (contact_in_use for a contact held here or on another fraternity site)."""
    with transaction.atomic():
        member = members.create_member(
            site, full_name=f"{first_name} {last_name}", mobile=mobile, email=email,
            source=FRATERNITY_CLAIM, email_state=email_state,
        )
        return FraternityProfile.objects.create(
            site=site, member=member, first_name=first_name, last_name=last_name, batch=batch, role=role,
            approved_by=approved_by,
        )


def provision(*, owner_email, display_name, subdomain, admin, apply=False):
    """(site, admin profile). `admin` holds first_name, last_name, batch, email, mobile. Without
    `apply` everything is done and then rolled back, so every refusal shows in the dry run."""
    account = Account.objects.filter(email=(owner_email or "").strip().lower(), closed_at__isnull=True).first()
    if account is None:
        raise ApiError("account_not_found", "No open account has that email.")
    with transaction.atomic():
        site = sites.create_first_site(
            account, template=templates.FRATERNITY, subdomain=subdomain, display_name=display_name,
            allowed=(templates.FRATERNITY,),
        )
        profile = add_profile(site, role=ADMIN, **admin)
        audit.note(site, None, "site_provisioned", profile.public_id)
        operator_audit.record(
            None, "fraternity_provisioned", target_type="site", target_id=site.public_id,
            detail={"member": profile.member.public_id},
        )
        if not apply:
            transaction.set_rollback(True)
    return site, profile
