"""The sale campaign registry (Coach Ed, 2026-12-15, XMAS-GIFT): one description per campaign, read by
sale_order, sale_stock, xendit, the API routers and `shop_sale_stock`. 12.12 (SALE-1212-BUILD), the
Christmas Wellness Gift Sale, the Year-End Mega Clearance Sale (YEAR-END-CLEARANCE-BUILD) and the January 2027
Stock-Up Sale (z8uq9mywgt) are entries; all share the site list and the test clock settings
(SALE_1212_SITE_PUBLIC_IDS, SALE_1212_TEST_NOW, SALE_1212_ALLOW_TEST_NOW). Code, not catalog rows."""
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from apps.shop import constants as C

TZ = ZoneInfo("Asia/Manila")
BEFORE, DURING, AFTER = "before", "during", "after"
CANISTER, BOX = "SPHN01005", "SPHN01001"
MIXER, SHAKER = "GIFT-MIXER", "GIFT-SHAKER"


@dataclass(frozen=True)
class Bundle:
    id: str
    label: str
    name: str
    description: str
    components: tuple  # of (catalog product code, qty)
    retail_centavos: int
    price_centavos: int
    gifts: tuple = ()  # of (gift code, qty): free, stock-counted, written to the order at 0
    line_name: str = ""  # the order line's name when it must say more than `name`
    line_code: str = ""  # the code stored on the order line when it must say more than `id` (which gifts it had)

    @property
    def order_line_name(self):
        return self.line_name or self.name

    @property
    def order_line_code(self):
        return self.line_code or self.id

    def without_gifts(self):
        """The same bundle at the same price with no free gift; the order line then carries the plain id."""
        return replace(self, gifts=(), line_code="")

    @property
    def savings_centavos(self):
        return self.retail_centavos - self.price_centavos


@dataclass(frozen=True)
class OfferStep:
    """From `starts_at` on, the same bundles at another price and with other gifts. Never shown before then."""

    starts_at: datetime  # inclusive
    prices: tuple  # of (bundle id, centavos), one for every bundle on sale
    gifts: tuple = ()  # of (gift code, qty): what every bundle comes with from then on

    def apply(self, bundles):
        prices = dict(self.prices)
        return tuple(replace(b, price_centavos=prices[b.id], gifts=self.gifts, line_code="") for b in bundles)


@dataclass(frozen=True)
class Campaign:
    key: str  # also ShopOrder.campaign and ShopCampaignStock.campaign (max 20)
    slug: str  # the route: /storefront/v1/<slug>/
    title: str
    starts_at: datetime  # inclusive
    ends_at: datetime  # exclusive
    invoice_seconds: int
    return_path: str
    msg_not_started: str
    msg_ended: str
    bundles: tuple
    gift_names: tuple = ()  # of (gift code, name)
    # Bundles no longer sold, kept as they were: existing orders store only the line code, so their stock is
    # counted from here. Never listed, quoted or placed.
    retired: tuple = ()
    # Later offers, oldest first; `bundles` is the offer until the first one. Read through `bundles_at`.
    steps: tuple = ()
    # The J&T remarks list each free gift once with its total, so they fit the template's 200 characters.
    sum_free_lines: bool = False
    # The submit_key is the member's own, and it names the current order (sale_order._retry): a changed second Place
    # Order closes the unpaid first one and places a new one. Without it the first order is answered again, whatever
    # was posted.
    replaces_changed_retry: bool = False
    # When the free gifts run out the bundles keep selling at the same price without them: a cart gets all of its
    # gifts or none (SHAKER-CONTRACT). Without it a missing gift is sold out. The gift-less line codes must be in
    # `held_by_line_code` (January's are its second step's).
    gifts_optional: bool = False

    @property
    def by_id(self):
        """The bundles on sale (their ids; price and gifts come from `bundles_at`)."""
        return {b.id: b for b in self.bundles}

    def bundles_at(self, at):
        """The bundles on sale at `at`, with the price and gifts of that instant."""
        bundles = self.bundles
        for step in self.steps:
            if at >= step.starts_at:
                bundles = step.apply(self.bundles)
        return bundles

    @property
    def held_by_line_code(self):
        """{stored line code: bundle} of everything an order may hold: every offer, on sale or retired."""
        later = (b for step in self.steps for b in step.apply(self.bundles))
        return {b.order_line_code: b for b in (*self.bundles, *later, *self.retired)}

    def public_code(self, code):
        """The id the API shows for a stored line code (a gift or an unknown code is itself)."""
        bundle = self.held_by_line_code.get(code)
        return bundle.id if bundle else code

    @property
    def gift_name(self):
        return dict(self.gift_names)

    @property
    def component_codes(self):
        """The catalog products the bundles are made of, retired ones included."""
        return tuple(dict.fromkeys(code for b in self.held_by_line_code.values() for code, _ in b.components))

    @property
    def stock_codes(self):
        """Every code this campaign holds stock for: components, then gifts."""
        gifts = (code for b in self.held_by_line_code.values() for code, _ in b.gifts)
        return tuple(dict.fromkeys((*self.component_codes, *gifts)))

    def state(self, at=None):
        at = at or now()
        if at < self.starts_at:
            return BEFORE
        return DURING if at < self.ends_at else AFTER

    def required_components(self, lines):
        """{stock code: units} for [(bundle, qty)]: the components and the gifts."""
        need = {}
        for bundle, qty in lines:
            for code, per in (*bundle.components, *bundle.gifts):
                need[code] = need.get(code, 0) + per * qty
        return need


SALE_1212 = Campaign(
    key="sale_1212", slug="sale-1212", title="12.12 Mega Sale",
    starts_at=datetime(2026, 12, 10, 0, 0, 0, tzinfo=TZ),
    ends_at=datetime(2026, 12, 16, 0, 0, 0, tzinfo=TZ),  # shown as Dec 15, 11:59 PM
    invoice_seconds=2 * 3600, return_path=C.SALE_RETURN_PATH,
    msg_not_started="The 12.12 Mega Sale starts on December 10.",
    msg_ended="The 12.12 Mega Sale has ended.",
    bundles=(
        Bundle("SALE1212-A", "Bundle A", "Canister Duo Pack", "2 Canisters (200g each)",
               ((CANISTER, 2),), 560000, 168000),
        Bundle("SALE1212-B", "Bundle B", "SB 10's Value Pack", "8 Boxes of SB 10's",
               ((BOX, 8),), 592000, 177600),
        Bundle("SALE1212-C", "Bundle C", "Canister + SB 10's Pack", "1 Canister + 4 Boxes of SB 10's",
               ((CANISTER, 1), (BOX, 4)), 576000, 172800),
    ),
)

XMAS_GIFT_2026 = Campaign(
    key="xmas_gift_2026", slug="sale-xmas", title="Christmas Wellness Gift Sale",
    starts_at=datetime(2026, 12, 16, 0, 0, 0, tzinfo=TZ),
    ends_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=TZ),  # shown as Dec 25, 11:59 PM
    invoice_seconds=2 * 3600, return_path=C.XMAS_RETURN_PATH,
    msg_not_started="The Christmas Wellness Gift Sale starts on December 16.",
    msg_ended="The Christmas Wellness Gift Sale has ended.",
    gift_names=((MIXER, "Electric Mixer"), (SHAKER, "Shaker")),
    bundles=(
        Bundle("XMAS-A", "Bundle A", "Christmas Gift Pack", "4 Boxes of SB 10's",
               ((BOX, 4),), 296000, 118400, gifts=((MIXER, 1),)),
        Bundle("XMAS-B", "Bundle B", "Christmas Combo Pack", "1 SB Canister + 2 Boxes of SB 10's",
               ((CANISTER, 1), (BOX, 2)), 428000, 171200, gifts=((MIXER, 1),)),
        Bundle("XMAS-C", "Bundle C", "Premium Gift Pack", "2 SB Canisters",
               ((CANISTER, 2),), 560000, 224000, gifts=((SHAKER, 1), (MIXER, 1))),
    ),
)

YEAR_END_2026 = Campaign(
    key="year_end_2026", slug="sale-year-end", title="Year-End Mega Clearance Sale",
    starts_at=datetime(2026, 12, 26, 0, 0, 0, tzinfo=TZ),
    ends_at=datetime(2027, 1, 1, 0, 0, 0, tzinfo=TZ),  # shown as Dec 31, 11:59 PM
    invoice_seconds=2 * 3600, return_path=C.YEAR_END_RETURN_PATH,
    msg_not_started="The Year-End Mega Clearance Sale starts on December 26.",
    msg_ended="Year-End Clearance Sale Has Ended.",
    bundles=(  # YE-A6 and YE-B3 replaced YE-A and YE-B (YEAR-END-BUNDLES-AB-UPDATE, 2026-12-28)
        Bundle("YE-A6", "Bundle A", "Barley 10's Stock-Up Pack", "6 Boxes of SB 10's",
               ((BOX, 6),), 444000, 111000, line_name="Barley 10's Stock-Up Pack (6 Boxes of SB 10's)"),
        Bundle("YE-B3", "Bundle B", "Barley Combo Pack", "1 SB Canister + 3 Boxes of SB 10's",
               ((CANISTER, 1), (BOX, 3)), 502000, 125500,
               line_name="Barley Combo Pack (1 SB Canister + 3 Boxes of SB 10's)"),
        Bundle("YE-C", "Bundle C", "Canister Duo Pack", "2 SB Canisters",
               ((CANISTER, 2),), 560000, 140000),
    ),
    retired=(
        Bundle("YE-A", "Bundle A", "Barley 10's Stock-Up Pack", "4 Boxes of SB 10's",
               ((BOX, 4),), 296000, 74000),
        Bundle("YE-B", "Bundle B", "Barley Combo Pack", "1 SB Canister + 2 Boxes of SB 10's",
               ((CANISTER, 1), (BOX, 2)), 428000, 107000),
    ),
)

JANUARY_2027 = Campaign(  # JANUARY-PROMO-2027, JANUARY-PROMO-BUNDLES-SHAKER (Coach Ed, 2026-12-31)
    key="january_2027", slug="sale-january", title="January Stock-Up Sale",
    starts_at=datetime(2027, 1, 1, 0, 0, 0, tzinfo=TZ),
    ends_at=datetime(2027, 2, 1, 0, 0, 0, tzinfo=TZ),  # shown as Jan 31, 11:59 PM
    invoice_seconds=2 * 3600, return_path=C.JANUARY_RETURN_PATH,
    msg_not_started="The January Stock-Up Sale starts on January 1.",
    msg_ended="The January Stock-Up Sale has ended.",
    sum_free_lines=True, replaces_changed_retry=True, gifts_optional=True,
    gift_names=((SHAKER, "Shaker"),),
    bundles=(
        Bundle("JAN-A", "Bundle A", "Barley 10's Stock-Up Pack", "6 Boxes of SB 10's",
               ((BOX, 6),), 444000, 177600, gifts=((SHAKER, 1),), line_code="JAN-A-S",
               line_name="Barley 10's Stock-Up Pack (6 Boxes of SB 10's)"),
        Bundle("JAN-B", "Bundle B", "Barley Combo Pack", "1 SB Canister + 3 Boxes of SB 10's",
               ((CANISTER, 1), (BOX, 3)), 502000, 200800, gifts=((SHAKER, 1),), line_code="JAN-B-S",
               line_name="Barley Combo Pack (1 SB Canister + 3 Boxes of SB 10's)"),
        Bundle("JAN-C", "Bundle C", "Canister Duo Pack", "2 SB Canisters",
               ((CANISTER, 2),), 560000, 224000, gifts=((SHAKER, 1),), line_code="JAN-C-S",
               line_name="Canister Duo Pack (2 SB Canisters)"),
    ),
    steps=(
        OfferStep(datetime(2027, 1, 14, 0, 0, 0, tzinfo=TZ),
                  prices=(("JAN-A", 133200), ("JAN-B", 150600), ("JAN-C", 168000))),
    ),
)

ALL = (SALE_1212, XMAS_GIFT_2026, YEAR_END_2026, JANUARY_2027)
BY_KEY = {c.key: c for c in ALL}
BY_SLUG = {c.slug: c for c in ALL}


def get(key):
    """The campaign of an order's `campaign` value, or None (a normal shop order has none)."""
    return BY_KEY.get(key or "")


def enabled_site_ids():
    raw = str(getattr(settings, "SALE_1212_SITE_PUBLIC_IDS", "") or "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def site_enabled(site):
    return site.public_id in enabled_site_ids()


def now():
    """The clock: the real one, unless SALE_1212_TEST_NOW is set and DEBUG or SALE_1212_ALLOW_TEST_NOW allows it."""
    raw = str(getattr(settings, "SALE_1212_TEST_NOW", "") or "").strip()
    if raw and (settings.DEBUG or getattr(settings, "SALE_1212_ALLOW_TEST_NOW", False)):
        try:
            value = datetime.fromisoformat(raw)
        except ValueError:
            return timezone.now().astimezone(TZ)
        return (value if value.tzinfo else value.replace(tzinfo=TZ)).astimezone(TZ)
    return timezone.now().astimezone(TZ)
