# 2026-12-23 account, billing and page fixes (port of the reviewed HL follower work)

Branch `claude/account-billing` from live main `b5693d0`; source `hyperliquid-nike-rocket-api` `f6ba819..d608e29`.
Spec sections 3.1-3.5 (3.5 in its Kraken part 1 form), 3.8, 3.9, 4, 5.

- Retired: `/api/report-pnl`, `/api/latest-signal`, `/api/mark-signal-failed` (410).
- Coinbase webhook needs `COINBASE_WEBHOOK_SECRET` (503 without it, 401 on a bad signature); the old address forwards to it.
- Payment, waive and cycle end are transactional; setup/start/verify keep hand suspensions; a second account on the same
  Kraken account is refused while the first owes or has an open trade.
- Key out of page addresses, mails and Coinbase data; CSV downloads and portfolio reads send `X-API-Key`.
- Part 2 (`claude/kraken-renewed-key`): 3.7 (renewed key used at once) and 3.6 (recognise the Kraken account by recorded
  fill/order ids; an overdue customer stays on their own account). Also check `position_fills` exists with `user_id`,
  `fill_id`, `kraken_order_id` before that deploy: without it every setup without an open trade answers 500.
- `tests/test_billing_sql_pg.py`: 8 of 8 on a real Postgres 17.12. Pages checked in a real browser, desktop and phone.
- Independent Opus reviews: part 1 PASS; part 2 failed twice on real holes, all fixed (see below).
- **Part 1 LIVE 2026-12-24 00:32 UTC (438f5ee)** after a database backup. `position_fills` has the three columns (checked live).

Checked read-only in the live database on 2026-12-23: `billing_invoices` and `billing_cycles` have every column the SQL uses, with no CHECK
constraint; nobody has access off, so no customer is stuck from the old verify (reason `Monthly fee overdue` with nothing pending).

Before a deploy (owner, names only): Railway has `COINBASE_WEBHOOK_SECRET`, `COINBASE_COMMERCE_API_KEY`, `ADMIN_PASSWORD`. Repeat the stuck
check: `SELECT id FROM follower_users WHERE NOT access_granted AND pending_invoice_id IS NULL`.

## Review fixes (part 2); where this differs from spec 3.5 / 3.6
- Other accounts are asked only about a Kraken account that is new to the user: if the key shows any fill or order id
  already recorded for them (and there is no open row), neither the second-account check nor the overdue rule runs.
- No key change while an entry is in flight (409, try again); entries read the stored keys under the in-flight token.
  Unreadable keys: no entry, the delivery stays unacknowledged and is retried inside its 15 minutes.
- Overdue text: "... Renewing the key for the same account works while it still shows trades we recorded. ..."
- Kraken key permissions are not checked: ccxt's `krakenfutures` lists no call that reads them.
- The key read before an entry allows 60 s (synchronous exchange calls of the batch hold it up); a deferral writes
  `ENTRY_KEY_READ_FAILED`.
- Accepted limit: the narrow bill case (it needs a second account that already traded on that Kraken account) is not
  closed.
