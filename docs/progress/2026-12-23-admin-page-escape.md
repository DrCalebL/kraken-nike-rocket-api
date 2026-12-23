# Script injection on /admin and /dashboard (2026-12-23)

`POST /api/log-error` needs no login and `/admin` printed its `error_type` and `api_key` as raw HTML, on a page that holds the admin
password. Anyone could have run a script in the owner's browser and taken the password. Now every text value from the database is escaped
(`_esc`, as the HL follower already does). No route, query or customer page changed.

- Evidence: 30 days of Railway HTTP logs (2026-11-23 to 12-23) show no request to `/api/log-error`. Older use can't be ruled out from logs.
- Branch `claude/admin-page-hotfix` from main `872fa7c`. A push to `main` deploys: owner's yes needed.
- Rest of the account and billing fixes: see the plan in hyperliquid-nike-rocket-api `docs/superpowers/plans/2026-12-23-account-billing-fixes.md`.
- Second hole, same branch: `/dashboard?key=` was written raw into the page script, so a crafted link could read the service key a customer
  has stored in the browser. A key with any character outside `A-Za-z0-9_-` is now ignored (login form shown). Real keys are unaffected.
- Independent Opus review of the admin part: PASS; it reported the dashboard hole.
