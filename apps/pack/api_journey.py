"""The Subscriber's buyer journey (ClickUp z8uq9meyqk):

    GET /v1/sites/{site_id}/pack/journey/?period=7d|30d|all   (default 30d)

Counts only, no buyer's name, mobile, email, address or proof. Sign-in, site lookup, the
Billing-only rule and the PACK_ENABLED switch are the pack owner routes' own (`pack_site`).
Any other period answers 422 `invalid_period`.

    GET /v1/sites/{site_id}/pack/journey/prospects/?stage=&q=&page=   (ClickUp z8uq9mfw14)

The people who placed an order, visited the Membership Pack page or wrote to the site, newest activity
first, 10 to a page: a name, the order number, the source, the furthest stage (landing_page,
start_watching, done_watching, checked_out, purchased, activated: Checked Out is an order with no
payment details yet, Purchased a bank order with a proof or a paid Xendit order, Activated a finished
onboarding; an unmerged message is landing_page), the video progress (null
when unknown: an inquiry, or an order with no linked visit)
and the last activity. Each row also has a mobile and an email, in full, where one is already stored
(Coach Ed, 2026-11-16, D2: an order the buyer's, a visit the contact captured, a stored message its
email; "" otherwise). An order row adds placed_at, payment_status, price_centavos and currency (null on
other rows), the fields the Orders page already shows, for the order summary.
An unknown `stage` or a `page` that is not a whole number from 1 answers 422 `invalid_stage` or `invalid_page`.
"""
from ninja import Router

from apps.common.errors import ApiError
from apps.pack import journey as read
from apps.pack import prospects as people
from apps.pack.api_owner import pack_site

router = Router(tags=["pack-journey"], auth=pack_site)


@router.get("/sites/{site_id}/pack/journey/")
def journey(request, site_id: str, period: str = read.DEFAULT_PERIOD):
    return journey_out(request.pack_site, period)


@router.get("/sites/{site_id}/pack/journey/prospects/")
def prospect_list(request, site_id: str, stage: str = "", q: str = "", page: str = "1", funnel: str = ""):
    return prospect_list_out(request.pack_site, stage, q, page, funnel)


# The work of each route, shared with the owner's Santé Dashboard (apps/members/api_owner_prospects.py).
def journey_out(site, period):
    if period not in read.PERIODS:
        raise ApiError("invalid_period", "Period must be 7d, 30d or all.", status=422)
    return read.journey(site, period)


def prospect_list_out(site, stage, q, page, funnel=""):
    if stage and stage not in people.STAGES:
        raise ApiError("invalid_stage", "Stage is not one of the listed stages.", status=422)
    if funnel and funnel not in people.FUNNELS:
        raise ApiError("invalid_funnel", "Funnel must be upgrade_sale or pack_page.", status=422)
    if not page.isascii() or not page.isdigit() or int(page) < 1:
        raise ApiError("invalid_page", "Page must be a whole number from 1.", status=422)
    return people.prospects(site, stage=stage, q=q[:120], page=int(page), funnel=funnel)
