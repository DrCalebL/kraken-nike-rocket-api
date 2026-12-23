# 2026-12-23 account, billing and page fixes (port of the reviewed HL follower work)

Branch `claude/account-billing` from live main `b5693d0`; source `hyperliquid-nike-rocket-api` `f6ba819..d608e29`.
Spec sections 3.1-3.5 (3.5 in its Kraken part 1 form), 3.8, 3.9, 4, 5. Not pushed.

- Retired: `/api/report-pnl`, `/api/latest-signal`, `/api/mark-signal-failed` (410).
- Coinbase webhook needs `COINBASE_WEBHOOK_SECRET` (503 without it, 401 on a bad signature); the old address forwards to it.
- Payment, waive and cycle end are transactional; setup/start/verify keep hand suspensions; a second account on the same
  Kraken account is refused while the first owes or has an open trade.
- Key out of page addresses, mails and Coinbase data; CSV downloads and portfolio reads send `X-API-Key`.
- Part 2 (`claude/kraken-renewed-key`): 3.7 (renewed key used at once) and 3.6 (recognise the Kraken account by recorded
  fill/order ids; an overdue customer stays on their own account). Also check `position_fills` exists with `user_id`,
  `fill_id`, `kraken_order_id` before that deploy: without it every setup without an open trade answers 500.
- Not run: `tests/test_billing_sql_pg.py` (no Postgres here); no real browser.

Before a deploy (owner, names and counts only): Railway has `COINBASE_WEBHOOK_SECRET`, `COINBASE_COMMERCE_API_KEY`,
`ADMIN_PASSWORD`; `billing_invoices` / `billing_cycles` have the columns the billing SQL uses and no CHECK that forbids
`'waived'`; accounts with access off and an empty or unknown reason (Setup no longer lifts those).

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

