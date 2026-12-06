# feat/affiliate-shop-be (Affiliate Shop, backend)

Ruling: LEGACY-AFFILIATES-AND-AFFILIATE-SHOP part B (Coach Ed, 2026-12-07); answers AFFILIATES-BATCH-1-ANSWERS
(Xendit only, SRP less 20% configurable, free-shipping minimum, shop.0003 approved).

TWCinc sources read and adapted (no runtime import): `app/commerce/views/order.py`,
`app/commerce/views/ajax.py`, `app/commerce/services/catalog.py` (SRP-only product list, recipient book,
server repricing, idempotency key). The Xendit invoice flow is adapted from this repo's `apps/pack/xendit.py`
(itself a TWCinc port).

- Migration `shop.0003_affiliate_orders`: buyer_kind "affiliate" (max_length 12), Xendit fields and
  payment statuses on ShopOrder, `returned_at`, `shipment_recorded_at`, event kinds, `ShopRecipient`,
  `ShopSettings`. No data migration.
- Affiliate identity: `apps/shop/affiliate.is_affiliate` is a stub for `apps.members.types.is_affiliate`
  (swap once SANTE's branch is on main).
- Price: `SHOP_AFFILIATE_DISCOUNT_PCT` env (0-50, default 0).
- Xendit references are `sp-{site}-{24 hex}` (pack: `np-`), dispatched by prefix in
  `apps/payments/webhooks.py` and `apps/payments/reconcile.py`.
