"""The store owner's Orders in the Santé Dashboard (ClickUp z8uq9mptz0, S1), mounted under
/storefront/v1/member/owner/ next to the S0 owner router (apps/members/api_owner_store.py).

Each route is the dash owner route of apps/pack/api_owner.py, apps/shop/api_owner.py and
apps/members/api_owner.py with the `sites/{site_id}/` part left out, called with POST because the member
session token travels in the body: the dash query parameters and JSON fields are body fields next to
{host, token, visitor_ip}. The answers are the dash's own (the same functions build them), so a status
code or a JSON shape never differs from the dash route. One difference: the dash's recovery SAVE is POST
.../members/{id}/recovery/, which collides with the detail read here, so the save is .../recovery/save/.

    pack/orders/                                       {filter?}            -> {orders}
    pack/orders/{order}/                                                    -> detail
    pack/orders/{order}/proofs/{proof}/                                     -> the file
    pack/orders/{order}/approve|reject|shipment|shipment/correct|delivery|return|address/  the dash's JSON fields
    pack/registrations/                                {filter?}            -> {registrations}
    pack/registrations/{member}/start|registered/                           the dash's JSON fields
    members/by-order/                                  {ids}                -> {members}
    members/{member}/recovery/ | recovery/check/ | recovery/save/
    shop/orders/ ... proofs/{proof}/ ... confirm-receipt|cancel|ship|deliver/

The gate is the S0 owner check (404 for anything else, see api_owner_store.py); then the dash's own
switches (PACK_ENABLED, SHOP_ENABLED, MEMBERS_ENABLED answer 404 while off) and its Billing-only rule
(403 `billing_only`). Writes run as the site's Account with the audit label "<owner name> (Santé Dashboard)".
Unknown body keys answer 422. Every answer is Cache-Control: no-store (the surface wrapper sets it, the
proof file included).
"""
from django.conf import settings
from ninja import Router, Schema

from apps.billing import services as billing
from apps.common.errors import ApiError
from apps.pack import api_owner as pack
from apps.shop import api_owner as shop

from . import api_owner as recovery_routes, owner_link
from .api import _ip
from .api_owner_store import OwnerIn, owner_context

router = Router()


class Gate:
    """The owner's call, past the S0 gate: the site, the Account that acts, and the audit label."""

    def __init__(self, body, switch):
        self.site, self.member = owner_context(body)
        if not switch():
            raise ApiError("not_found", "Not found.", status=404)
        if billing.position(self.site).billing_only:  # the dash's _owner_site rule
            raise ApiError(
                "billing_only", "This site is limited to Billing until its subscription continues.",
                status=403, event="billing_only", reason="billing_only",
            )
        self.account, self.label = owner_link.owner_actor(self.site)
        self.ip = _ip(body.visitor_ip)


def need(**values):
    """A field the dash schema requires. It is checked after the gate, so a caller that is not the owner
    gets the gate's 404 whatever the body holds (the dash's own 400 `invalid_request` shape)."""
    missing = [k for k, v in values.items() if v is None]
    if missing:
        raise ApiError("invalid_request", "Some values are missing or invalid.", status=400,
                       fields={k: ["Field required"] for k in missing})


def _pack_on():
    return settings.PACK_ENABLED


def _shop_on():
    return settings.SHOP_ENABLED


def _members_on():
    return settings.MEMBERS_ENABLED


# --- Package orders ---------------------------------------------------------------------------

class PackFilterIn(OwnerIn):
    filter: str = "all"


class RegFilterIn(OwnerIn):
    filter: str = "to_register"


class PackVersionIn(OwnerIn, pack.VersionIn):
    state_version: int | None = None


class PackRejectIn(OwnerIn, pack.RejectIn):
    state_version: int | None = None


class PackShipmentIn(OwnerIn, pack.ShipmentIn):
    state_version: int | None = None


class PackDeliveryIn(OwnerIn, pack.DeliveryIn):
    state_version: int | None = None


class PackRegisteredIn(OwnerIn, pack.RegisteredIn):
    state_version: int | None = None


@router.post("/pack/orders/")
def pack_orders(request, body: PackFilterIn):
    return pack.list_orders(Gate(body, _pack_on).site, body.filter)


@router.post("/pack/orders/{order_id}/")
def pack_order_detail(request, order_id: str, body: OwnerIn):
    return pack.order_out(Gate(body, _pack_on).site, order_id)


@router.post("/pack/orders/{order_id}/proofs/{proof_id}/")
def pack_order_proof(request, order_id: str, proof_id: str, body: OwnerIn):
    g = Gate(body, _pack_on)
    return pack.proof_file(g.account, g.site, order_id, proof_id)


@router.post("/pack/orders/{order_id}/approve/")
def pack_order_approve(request, order_id: str, body: PackVersionIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.approve_order(g.account, g.site, order_id, body.state_version, g.label)


@router.post("/pack/orders/{order_id}/reject/")
def pack_order_reject(request, order_id: str, body: PackRejectIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.reject_order(g.account, g.site, order_id, body.state_version, body.reason_code, body.other_text, g.label)


@router.post("/pack/orders/{order_id}/shipment/")
def pack_order_ship(request, order_id: str, body: PackShipmentIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.ship_order(g.account, g.site, order_id, body, g.label)


@router.post("/pack/orders/{order_id}/shipment/correct/")
def pack_order_correct_shipment(request, order_id: str, body: PackShipmentIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.correct_order_shipment(g.account, g.site, order_id, body, g.label)


@router.post("/pack/orders/{order_id}/delivery/")
def pack_order_deliver(request, order_id: str, body: PackDeliveryIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.deliver_order(g.account, g.site, order_id, body.state_version, body.delivered_on, g.label)


class PackReturnIn(OwnerIn, pack.ReturnIn):
    state_version: int | None = None


@router.post("/pack/orders/{order_id}/return/")
def pack_order_return(request, order_id: str, body: PackReturnIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.return_order(g.account, g.site, order_id, body.state_version, g.label)


class PackAddressIn(OwnerIn, pack.AddressIn):
    state_version: int | None = None


@router.post("/pack/orders/{order_id}/address/")
def pack_order_address(request, order_id: str, body: PackAddressIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.add_order_address(g.account, g.site, order_id, body, g.label)


# --- Santé registrations ----------------------------------------------------------------------

@router.post("/pack/registrations/")
def pack_registrations(request, body: RegFilterIn):
    return pack.list_registrations(Gate(body, _pack_on).site, body.filter)


@router.post("/pack/registrations/{member_id}/start/")
def pack_registration_start(request, member_id: str, body: PackVersionIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.start_registration(g.account, g.site, member_id, body.state_version, g.label)


@router.post("/pack/registrations/{member_id}/registered/")
def pack_registration_registered(request, member_id: str, body: PackRegisteredIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.finish_registration(g.account, g.site, member_id, body, g.label)


# --- Member recovery from the Orders list -----------------------------------------------------

class ByOrderIn(OwnerIn):
    ids: str = ""


class CheckIn(OwnerIn, recovery_routes.CheckIn):
    answers: dict[str, str] | None = None


class SaveIn(OwnerIn, recovery_routes.RecoverIn):
    check_id: str | None = None


@router.post("/members/by-order/")
def members_by_order(request, body: ByOrderIn):
    return recovery_routes.by_order(Gate(body, _members_on).site, body.ids)


@router.post("/members/{member_id}/recovery/")
def member_recovery(request, member_id: str, body: OwnerIn):
    return recovery_routes.recovery_out(Gate(body, _members_on).site, member_id)


@router.post("/members/{member_id}/recovery/check/")
def member_recovery_check(request, member_id: str, body: CheckIn):
    g = Gate(body, _members_on)
    need(answers=body.answers)
    return recovery_routes.check_out(g.account, g.site, member_id, body.answers)


@router.post("/members/{member_id}/recovery/save/")
def member_recovery_save(request, member_id: str, body: SaveIn):
    g = Gate(body, _members_on)
    need(check_id=body.check_id)
    return recovery_routes.save_recovery(g.account, g.site, member_id, body, ip=g.ip, actor_label=g.label)


# --- Product orders ---------------------------------------------------------------------------

class ShopVersionIn(OwnerIn, shop.VersionIn):
    state_version: int | None = None


class ShopCancelIn(OwnerIn, shop.CancelIn):
    state_version: int | None = None


class ShopShipIn(OwnerIn, shop.ShipIn):
    state_version: int | None = None


class ShopDeliverIn(OwnerIn, shop.DeliverIn):
    state_version: int | None = None


@router.post("/shop/orders/")
def shop_orders(request, body: PackFilterIn):
    return shop.list_orders(Gate(body, _shop_on).site, body.filter)


@router.post("/shop/orders/{order_id}/")
def shop_order_detail(request, order_id: str, body: OwnerIn):
    return shop.order_out(Gate(body, _shop_on).site, order_id)


@router.post("/shop/orders/{order_id}/proofs/{proof_id}/")
def shop_order_proof(request, order_id: str, proof_id: str, body: OwnerIn):
    g = Gate(body, _shop_on)
    return shop.proof_file(g.account, g.site, order_id, proof_id)


@router.post("/shop/orders/{order_id}/confirm-receipt/")
def shop_order_confirm(request, order_id: str, body: ShopVersionIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.confirm_order(g.account, g.site, order_id, body.state_version, g.label)


@router.post("/shop/orders/{order_id}/cancel/")
def shop_order_cancel(request, order_id: str, body: ShopCancelIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.cancel_order(g.account, g.site, order_id, body.state_version, body.note, g.label)


@router.post("/shop/orders/{order_id}/ship/")
def shop_order_ship(request, order_id: str, body: ShopShipIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.ship_order(
        g.account, g.site, order_id, body.state_version, body.courier, body.tracking_no, body.shipped_on, g.label,
    )


@router.post("/shop/orders/{order_id}/deliver/")
def shop_order_deliver(request, order_id: str, body: ShopDeliverIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.deliver_order(g.account, g.site, order_id, body.state_version, body.delivered_on, g.label)
