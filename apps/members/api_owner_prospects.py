"""The store owner's Prospect List in the Santé Dashboard (ClickUp z8uq9mpu7g, S5), mounted under
/storefront/v1/member/owner/ next to the S1 Orders router (apps/members/api_owner_orders.py).

The dash has two prospect-list routes (apps/pack/api_journey.py), both reads. Each is called here with POST
(the member session token travels in the body) with the `sites/{site_id}/` part left out, and the dash query
parameters become body fields next to {host, token, visitor_ip}. The answers and the 422 codes are the dash's
own (the same functions build them). `funnel` is "" (all), "upgrade_sale" or "pack_page" (ClickUp z8uq9mqbcc);
it narrows the list and the stage counts, and any other value is 422 invalid_funnel.

    pack/journey/                {period?}              -> the journey counts
    pack/journey/prospects/      {stage?, q?, page?, funnel?} -> {results, ...}

The gate is S1's: the S0 owner check (404 for anything else), PACK_ENABLED off = 404, Billing-only = 403.
Nothing here writes, so there is no audit label. Every answer is Cache-Control: no-store.
"""
from ninja import Router

from apps.pack import api_journey as journey
from apps.pack import journey as read

from .api_owner_orders import Gate, _pack_on
from .api_owner_store import OwnerIn

router = Router()


class PeriodIn(OwnerIn):
    period: str = read.DEFAULT_PERIOD


class ProspectsIn(OwnerIn):
    stage: str = ""
    q: str = ""
    page: str | int = "1"
    funnel: str = ""


@router.post("/pack/journey/")
def journey_counts(request, body: PeriodIn):
    return journey.journey_out(Gate(body, _pack_on).site, body.period)


@router.post("/pack/journey/prospects/")
def prospects(request, body: ProspectsIn):
    site = Gate(body, _pack_on).site
    page = body.page if isinstance(body.page, str) else str(body.page)
    return journey.prospect_list_out(site, body.stage, body.q, page, body.funnel)
