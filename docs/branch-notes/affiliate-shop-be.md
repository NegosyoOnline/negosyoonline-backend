# feat/affiliate-shop-be (Affiliate Shop, backend)

Ruling: LEGACY-AFFILIATES-AND-AFFILIATE-SHOP part B (Coach Ed, 2026-12-07).

TWCinc sources read and adapted (no runtime import): `app/commerce/views/order.py`,
`app/commerce/views/ajax.py`, `app/commerce/services/catalog.py` (SRP-only product list, recipient
fields name/mobile/province/city/barangay/street/landmark, server repricing, idempotency key).

Waiting on the migration OK (`shop.0003_affiliate_orders`): `buyer_kind` "affiliate" (set
`AFFILIATE_BUYER_KIND` in apps/shop/constants.py; max_length 8 -> 9 is needed), `returned_at`,
`shipment_recorded_at`, `state_version`, `ShopRecipient`. Until then an affiliate order is stored as
buyer_kind "member", ship_mode "guest". `apps/shop/affiliate.is_affiliate` is a stub for
`apps.members.types.is_affiliate`. Price: SHOP_AFFILIATE_DISCOUNT_PCT (0-50, default 0).
