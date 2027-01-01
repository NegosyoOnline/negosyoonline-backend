"""The store owner's Orders in the Santé Dashboard (ClickUp z8uq9mptz0, S1), mounted under
/storefront/v1/member/owner/ next to the S0 owner router (apps/members/api_owner_store.py).

Each route is the dash owner route of apps/pack/api_owner.py, apps/shop/api_owner.py and
apps/members/api_owner.py with the `sites/{site_id}/` part left out, called with POST because the member
session token travels in the body: the dash query parameters and JSON fields are body fields next to
{host, token, visitor_ip}. The answers are the dash's own (the same functions build them), so a status
code or a JSON shape never differs from the dash route.

    pack/orders/                                       {filter?}            -> {orders}
    pack/orders/{order}/                                                    -> detail
    pack/orders/{order}/proofs/{proof}/                                     -> the file
    pack/orders/{order}/approve|reject|shipment|shipment/correct|delivery|return|address|contact|onboarding-link|registration-entry/  the dash's JSON fields
    pack/payment-problems/                             {}                   -> {count, cards}
    pack/payment-problems/{order}/recheck|accept|contact|close/   the dash's JSON fields (apps/pack/resolution.py)
    pack/registrations/                                {filter?}            -> {registrations}
    pack/registrations/{member}/start|registered/                           the dash's JSON fields
    pack/registrations/{member}/card/, card/not-working/, card/put-back/    the dash's JSON fields
    pack/activation-cards/, load/, {card}/restore/                          the dash's JSON fields
    shop/orders/ ... proofs/{proof}/ ... confirm-receipt|cancel|ship|shipment/correct|deliver|return/
    jnt-export/                                        {}                   -> the J&T bulk .xls of every Ready-to-ship order (apps/pack/jnt_export.py)
    jnt-tracking/                                      multipart {host, token, visitor_ip, file} -> {updated, skipped} (apps/pack/jnt_import.py)
    jnt-status-export/                                 {}                   -> the shipped-orders .xlsx of the Shipped card (apps/pack/jnt_status.py)
    jnt-status-upload/                                 multipart {host, token, visitor_ip, file, apply} -> {applied, delivered, returned, unchanged, skipped, counts}

The gate is the S0 owner check (404 for anything else, see api_owner_store.py); then the dash's own
switches (PACK_ENABLED, SHOP_ENABLED, MEMBERS_ENABLED answer 404 while off) and its Billing-only rule
(403 `billing_only`). Writes run as the site's Account with the audit label "<owner name> (Santé Dashboard)".
Unknown body keys answer 422. Every answer is Cache-Control: no-store (the surface wrapper sets it, the
proof file included).
"""
from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile

from apps.activation_cards import services as cards
from apps.activation_cards.api_schemas import CardIn, ConfirmIn, LoadIn
from apps.billing import services as billing
from apps.common.errors import ApiError
from apps.pack import api_owner as pack, jnt_export, jnt_import, jnt_status
from apps.shop import api_owner as shop

from . import owner_link
from .api import _ip
from .api_owner_store import OwnerIn, owner_context

router = Router()


class Gate:
    """The owner's call, past the S0 gate: the site, the Account that acts, and the audit label."""

    def __init__(self, body, switch, site_switch=None):
        self.site, self.member = owner_context(body)
        if not switch() or (site_switch and not site_switch(self.site)):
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


def _members_on():  # kept: apps/members/api_owner_contacts.py gates on it
    return settings.MEMBERS_ENABLED


def _shop_on():
    return settings.SHOP_ENABLED


def _cards_on():
    return settings.PACK_ENABLED and cards.enabled()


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


class PackContactIn(OwnerIn, pack.ContactIn):
    pass


@router.post("/pack/orders/{order_id}/contact/")
def pack_order_contact(request, order_id: str, body: PackContactIn):
    g = Gate(body, _pack_on)
    return pack.update_order_contact(g.account, g.site, order_id, body, g.label, ip=g.ip)


@router.post("/pack/orders/{order_id}/onboarding-link/")
def pack_order_onboarding_link(request, order_id: str, body: OwnerIn):
    g = Gate(body, _pack_on)
    return pack.send_onboarding_link(g.account, g.site, order_id, g.label)


# Payment problems (ClickUp z8uq9mbbkk): the dash's pack/payment-problems routes, same bodies and answers.

class ProblemIn(OwnerIn, pack.ProblemIn):
    state_version: int | None = None


class ProblemContactIn(OwnerIn, pack.ProblemContactIn):
    state_version: int | None = None


class ProblemCloseIn(OwnerIn, pack.ProblemCloseIn):
    state_version: int | None = None


@router.post("/pack/payment-problems/")
def pack_payment_problems(request, body: OwnerIn):
    return pack.resolution.list_problems(Gate(body, _pack_on).site)


@router.post("/pack/payment-problems/{order_id}/recheck/")
def pack_problem_recheck(request, order_id: str, body: ProblemIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.problem_recheck(g.account, g.site, order_id, body, g.label)


@router.post("/pack/payment-problems/{order_id}/accept/")
def pack_problem_accept(request, order_id: str, body: ProblemIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.problem_accept(g.account, g.site, order_id, body, g.label)


@router.post("/pack/payment-problems/{order_id}/contact/")
def pack_problem_contact(request, order_id: str, body: ProblemContactIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.problem_contact(g.account, g.site, order_id, body, g.label)


@router.post("/pack/payment-problems/{order_id}/close/")
def pack_problem_close(request, order_id: str, body: ProblemCloseIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.problem_close(g.account, g.site, order_id, body, g.label)


class PackAddressIn(OwnerIn, pack.AddressIn):
    state_version: int | None = None


@router.post("/pack/orders/{order_id}/address/")
def pack_order_address(request, order_id: str, body: PackAddressIn):
    g = Gate(body, _pack_on)
    need(state_version=body.state_version)
    return pack.add_order_address(g.account, g.site, order_id, body, g.label)


class PackRegistrationEntryIn(OwnerIn, pack.RegistrationEntryIn):
    pass


@router.post("/pack/orders/{order_id}/registration-entry/")
def pack_order_registration_entry(request, order_id: str, body: PackRegistrationEntryIn):
    g = Gate(body, _pack_on)
    return pack.enter_registration(g.account, g.site, order_id, body, g.label)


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


# --- Activation cards (ClickUp z8uq9n2uth): the dash's routes, same bodies and answers --------

class PackCardIn(OwnerIn, CardIn):
    pass


class PackConfirmIn(OwnerIn, ConfirmIn):
    pass


class PackLoadIn(OwnerIn, LoadIn):
    pass


@router.post("/pack/registrations/{member_id}/card/")
def pack_registration_card(request, member_id: str, body: OwnerIn):
    g = Gate(body, _cards_on)
    return pack.get_card(g.account, g.site, member_id, g.label)


@router.post("/pack/registrations/{member_id}/card/not-working/")
def pack_registration_card_not_working(request, member_id: str, body: PackCardIn):
    g = Gate(body, _cards_on)
    return pack.card_not_working(g.account, g.site, member_id, body, g.label)


@router.post("/pack/registrations/{member_id}/card/put-back/")
def pack_registration_card_put_back(request, member_id: str, body: PackCardIn):
    g = Gate(body, _cards_on)
    return pack.card_put_back(g.account, g.site, member_id, body, g.label)


@router.post("/pack/activation-cards/")
def pack_activation_cards(request, body: OwnerIn):
    return cards.summary(Gate(body, _cards_on).site)


@router.post("/pack/activation-cards/load/")
@sensitive_post_parameters()
@sensitive_variables()
def pack_activation_cards_load(request, body: PackLoadIn):
    g = Gate(body, _cards_on)
    return pack.load_cards(g.account, g.site, body, g.label)


@router.post("/pack/activation-cards/{card_id}/restore/")
def pack_activation_cards_restore(request, card_id: str, body: PackConfirmIn):
    g = Gate(body, _cards_on)
    return pack.restore_card(g.account, g.site, card_id, body, g.label)


# --- Product orders ---------------------------------------------------------------------------

class ShopVersionIn(OwnerIn, shop.VersionIn):
    state_version: int | None = None


class ShopCancelIn(OwnerIn, shop.CancelIn):
    state_version: int | None = None


class ShopShipIn(OwnerIn, shop.ShipIn):
    state_version: int | None = None


class ShopCorrectIn(ShopShipIn):
    pass


class ShopReturnIn(OwnerIn, shop.VersionIn):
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
        courier_other_name=body.courier_other_name,
    )


@router.post("/shop/orders/{order_id}/shipment/correct/")
def shop_order_correct(request, order_id: str, body: ShopCorrectIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.correct_order_shipment(
        g.account, g.site, order_id, body.state_version, body.courier, body.tracking_no, body.shipped_on, g.label,
        courier_other_name=body.courier_other_name,
    )


@router.post("/shop/orders/{order_id}/return/")
def shop_order_return(request, order_id: str, body: ShopReturnIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.return_order(g.account, g.site, order_id, body.state_version, g.label)


@router.post("/shop/orders/{order_id}/deliver/")
def shop_order_deliver(request, order_id: str, body: ShopDeliverIn):
    g = Gate(body, _shop_on)
    need(state_version=body.state_version)
    return shop.deliver_order(g.account, g.site, order_id, body.state_version, body.delivered_on, g.label)


# --- J&T bulk file (ClickUp z8uq9mrmka) ---------------------------------------------------------

JNT_FILE_NAME = "jnt-bulk-orders.xls"


@router.post("/jnt-export/")
def jnt_export_file(request, body: OwnerIn):
    """Every Ready-to-ship order of the site as one .xls (read-only). Nothing to ship answers 422."""
    g = Gate(body, lambda: _pack_on() or _shop_on())
    pack._limit(g.account, pack.LINK_LIMIT)
    data, count = jnt_export.build_file(g.site)
    if data is None:
        raise ApiError("no_ready_orders", "There are no Ready-to-ship orders to export.", status=422)
    response = HttpResponse(data, content_type="application/vnd.ms-excel")
    response["Content-Disposition"] = f'attachment; filename="{JNT_FILE_NAME}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Order-Count"] = str(count)
    return response


@router.post("/jnt-export-check/")
def jnt_export_check(request, body: OwnerIn):
    """Before the download: the Ready-to-ship orders whose province, city or barangay J&T will not recognise
    (ClickUp z8uq9mrxxn). Read-only; order number and address names only, no receiver name or phone."""
    g = Gate(body, lambda: _pack_on() or _shop_on())
    pack._limit(g.account, pack.LINK_LIMIT)
    return jnt_export.check(g.site)


@router.post("/jnt-tracking/")
def jnt_tracking_upload(request, body: Form[OwnerIn], file: File[UploadedFile] = None):
    """The J&T file with a tracking column added (multipart, `file`): each Ready-to-ship order in it is marked
    Shipped through the single flow's services. A bad file answers 422; a bad row is listed, never fatal."""
    g = Gate(body, lambda: _pack_on() or _shop_on())
    pack._limit(g.account, pack.LINK_LIMIT)
    if file is None:
        raise ApiError("invalid_file", "Choose the J&T file with your tracking numbers.", status=422)
    if file.size > jnt_import.FILE_MAX_BYTES:
        raise ApiError("invalid_file", "That file is too large.", status=422)
    return jnt_import.import_tracking(g.site, g.account, g.label, file.read(), pack_on=_pack_on(), shop_on=_shop_on())


# --- J&T daily status file (ClickUp z8uq9mt6n0) --------------------------------------------------------------------

class StatusUploadIn(OwnerIn):
    apply: bool = False


@router.post("/jnt-status-export/")
def jnt_status_export_file(request, body: OwnerIn):
    """Every Shipped-card order (pack and shop) as one .xlsx with blank New status / Delivered on columns (read-only)."""
    g = Gate(body, lambda: _pack_on() or _shop_on())
    pack._limit(g.account, pack.LINK_LIMIT)
    data, count = jnt_status.build_file(g.site)
    if data is None:
        raise ApiError("no_shipped_orders", "There are no Shipped orders to download.", status=422)
    response = HttpResponse(data, content_type=jnt_status.CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{jnt_status.file_name()}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Order-Count"] = str(count)
    return response


@router.post("/jnt-status-upload/")
def jnt_status_upload(request, body: Form[StatusUploadIn], file: File[UploadedFile] = None):
    """The shipped orders file back with New status filled in (multipart, `file`, `apply`). `apply` false is a preview
    that writes nothing; true applies each row through the single flow's services. A bad file answers 422; a bad row is listed."""
    g = Gate(body, lambda: _pack_on() or _shop_on())
    pack._limit(g.account, pack.LINK_LIMIT)
    if file is None:
        raise ApiError("invalid_file", "Choose the shipped orders file with the New status column filled in.", status=422)
    if file.size > jnt_import.FILE_MAX_BYTES:
        raise ApiError("invalid_file", "That file is too large.", status=422)
    return jnt_status.process(
        g.site, g.account, g.label, file.read(), apply=body.apply, pack_on=_pack_on(), shop_on=_shop_on(),
    )
