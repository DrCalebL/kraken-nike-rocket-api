# A customer cannot save a Kraken key

Setup stores nothing when it refuses. There is no admin override: the checks protect open trades and unpaid bills.

| Customer sees | Why | What to do |
|---|---|---|
| "A trade is being placed on your account right now" | an entry is in flight | try again in a minute |
| "Could not check your key with Kraken" | a Kraken read failed | try again; if it lasts, check Kraken's status |
| "Kraken did not accept this key" | wrong key or secret, or missing rights | make a new Futures key that can read and trade |
| "You have an open trade..." | the key shows no order of the open trade | see below |
| "This Kraken account is already used..." / "...linked to a suspended account" | another Nike Rocket account on this Kraken account owes or is suspended | settle that account first |
| "Please pay your open invoice before changing Kraken accounts" | overdue, and the key shows nothing we recorded for them | pay (or waive), then run setup again |

## "You have an open trade"
1. Check the row (names and ids only, never keys):
   `SELECT id, status, kraken_symbol, opened_at, entry_order_id, sl_order_id, tp_order_id FROM open_positions
    WHERE user_id = <id> AND status IN ('open', 'needs_recovery');`
2. Is the new key really for the same Kraken account? If a trade was just opened, one retry is enough. It is also
   refused when the row has no real order id yet, or its entry has left the last 100 fills and no TP/SL order is open.
   If the old key no longer works, first save a new key for the account the trade is on, wait for the row to end,
   then change accounts. If that is refused too: check on Kraken that the account is flat with no open orders, then ask
   Claude to end the row in the database (owner's yes needed each time).
3. Otherwise the customer closes that position on Kraken (the account the trade is on) and cancels its leftover orders.
4. Wait until the query above returns no row (the monitor and guardian end it; never edit rows outside the exception in step 2).
5. The customer runs setup again.
