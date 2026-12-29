# Year-End bundles A and B changed (ClickUp z8uq9mywgu, parent z8uq9mywgt)

- Ruling YEAR-END-BUNDLES-AB-UPDATE (Coach Ed, 2026-12-28): Bundle A is 6 boxes of SB 10's, Bundle B is 1 canister + 3 boxes; C is unchanged.
- New ids `YE-A6` and `YE-B3`. `YE-A` and `YE-B` stay, unchanged, in `Campaign.retired` so existing unpaid orders release and reclaim the old quantities. They are never listed or sold; a quote or new placement gets 409 `bundle_updated`.
- New order lines of `YE-A6` and `YE-B3` carry the contents in the line name. Existing orders are not rewritten.
- No migration, no new setting, no stock change: the component codes are the same.
