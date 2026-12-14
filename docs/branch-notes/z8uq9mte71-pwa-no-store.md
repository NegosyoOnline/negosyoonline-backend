# z8uq9mte71: PWA no-store on personal API replies (backend)

Branch `feat/z8uq9m92fv-pwa-no-store`. No TWCinc code. No migration, no new switch, no new dependency.

`apps/common/middleware.py` `NoStoreMiddleware` (registered in `config/settings.py` right after SecurityMiddleware, so it also sees the replies of the origin, size-cap and HQ middleware and Django's own errors): every reply under `/v1/`, `/storefront/v1/` and `/gateway/v1/` gets `Cache-Control: private, no-store`, unless (a) the request is a GET or HEAD to the exact public allowlist below, or (b) the reply already carries a Cache-Control (kept as it is). OPTIONS preflights are untouched. Nothing else changes: no body, status or other header.

Public allowlist (GET/HEAD only; a write to these paths is no-store): `/v1/plan/`, `/v1/openapi.json`, `/v1/public/sites/by-host/`, `/storefront/v1/site/`, `/storefront/v1/seal/`, `/storefront/v1/pack/`, `/storefront/v1/policies/<slug>/`, `/storefront/v1/pack/agreement/<id>/pdf/`, `/storefront/v1/payment-accounts/<id>/qr/`.

## Route inventory
- Gained the header (no Cache-Control before): the whole dashboard API under `/v1/` (me, account, sites and every site-scoped route, auth/email-code request and verify, logout, billing, referrals incl. `/v1/referrals/<code>/` which is now no-store, errors and 404s of `/v1/`), Django-Ninja error replies, origin/size refusals (403/413), and any `/storefront/v1/` or `/gateway/v1/` reply that lacked one.
- Already had it, kept: storefront member/owner/checkout/onboarding (`no-store`, apps/storefront, sante/api_shared, domains/training/education owner APIs), sante pack API, shop owner, pack API (`private, no-store`), inquiries SMS device status, gateway-adjacent staff replies; the SSE stream `/v1/sites/<id>/inquiries/stream/` (`no-cache, no-transform`); `/staff/` and HQ hosts (`no-store` from HqHostMiddleware).
- Public, unchanged: the allowlist above. `/storefront/v1/seal/` and the pack agreement PDF/QR keep `private, no-cache`; the by-host read keeps its `public, max-age`. `/healthz/` and `/readyz/` are outside the prefixes and untouched.

Tests: `apps/common/tests/test_no_store.py` (unit allowlist and near-misses, dashboard, OTP/sign-in, storefront member/owner/checkout, staff, health).
