# z8uq9mr0fj: 12.12 Mega Sale (backend)

Branch `feat/sale-1212-be`. Source: ruling SALE-1212-BUILD (Coach Ed, 2026-12-08), contract and spec from the BILLING Supervisor. Runbook: `docs/runbooks/sale-1212.md`.

Adapted from this repository's own Affiliate Shop (`api_affiliate.py`, `quote.py`, `placement.py`, `xendit.py`); no TWCinc code.

- `apps/shop/sale_1212.py` campaign config, clock, state. `sale_order.py` eligibility, state, quote, placement. `sale_stock.py` lock, deduct, release/reclaim (guarded by `stock_released` / `stock_reclaimed` order events, under the order row lock). `api_sale_1212.py` routes, mounted in `apps/storefront/api.py`.
- Hooks: `xendit.py` (webhook expiry, invoice-less expiry, window expiry release; late payment reclaims; sale invoices last 2 h; no pay-again for a sale order), `review.py` cancel releases.
- Migration `shop.0004_sale_stock` (additive). Command `shop_sale_stock`.
- Decisions inside the contract: `not_eligible` and `sold_out` are 409 with `error.fields` (`reason: [..]`, `bundles: [ids]`); the sale order refuses with `method_unavailable` (409) when the site has no Xendit key, so no stock is held by an invoice-less order; the regular Shop (`refuse_member`) is untouched.
