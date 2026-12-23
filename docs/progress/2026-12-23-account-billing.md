# 2026-12-23 account, billing and page fixes (port of the reviewed HL follower work)

Branch `claude/account-billing` from live main `b5693d0`; source `hyperliquid-nike-rocket-api` `f6ba819..d608e29`.
Spec sections 3.1-3.5 (3.5 in its Kraken part 1 form), 3.8, 3.9, 4, 5. Not pushed.

- Retired: `/api/report-pnl`, `/api/latest-signal`, `/api/mark-signal-failed` (410).
- Coinbase webhook needs `COINBASE_WEBHOOK_SECRET` (503 without it, 401 on a bad signature); the old address forwards to it.
- Payment, waive and cycle end are transactional; setup/start/verify keep hand suspensions; a second account on the same
  Kraken account is refused while the first owes or has an open trade.
- Key out of page addresses, mails and Coinbase data; CSV downloads and portfolio reads send `X-API-Key`.
- Not done: spec 3.6 (recognise the Kraken account, incl. the overdue-wallet-change refusal) and 3.7 (renewed key).
- `tests/test_billing_sql_pg.py`: 8 of 8 on a real Postgres 17.12. No real browser yet.
- Independent Opus review (money, access, regression) of `d543ea1`: PASS, no blocker or major.

Checked read-only in the live database on 2026-12-23: `billing_invoices` and `billing_cycles` have every column the SQL uses, with no CHECK
constraint; nobody has access off, so no customer is stuck from the old verify (reason `Monthly fee overdue` with nothing pending).

Before a deploy (owner, names only): Railway has `COINBASE_WEBHOOK_SECRET`, `COINBASE_COMMERCE_API_KEY`, `ADMIN_PASSWORD`. Repeat the stuck
check: `SELECT id FROM follower_users WHERE NOT access_granted AND pending_invoice_id IS NULL`.
