# BNB hold risk notice (DRAFT for the owner to check and send)

Not sent to anyone. Kraken customers now; the Hyperliquid version is the same text with the swaps listed at the end.

---

**Subject: BNB holds on your Massive Rocket account: how they work and the risk**

Hi,

Your Massive Rocket agent can open two kinds of trade on your Kraken account: the usual ADA trades, and BNB holds. BNB holds
work differently and can lose more, so please read this.

**What a BNB hold is**
- It buys BNB with leverage and keeps it while our main bot stays in its own BNB hold. That can be days, weeks or months.
- It has a stop loss. It has no profit target, so an open profit can shrink or turn into a loss before the hold ends.
- It can be open at the same time as an ADA trade.
- If our main bot is already in a hold, your account may join it later, at that day's price.

**What you can lose**
- **A BNB hold risks more than an ADA trade.** If the stop is hit, expect to lose roughly 8 to 10% of your account. An ADA
  trade normally risks about 2%.
- We don't copy a hold planned to risk more than 15% of your account. That is a limit on the plan, not a guarantee: in a
  fast market the stop can fill at a worse price, and fees and funding costs come on top.
- Leverage is at most 10x. With leverage, a position can be liquidated, which means Kraken closes it at a loss.

**Please be careful with withdrawals and deposits**
- **We don't resize a hold that is already open.**
- If you withdraw, the hold stays the same size on a smaller account, so you risk a bigger share of what is left. Example: a
  hold risking $100 is 10% of a $1,000 account. After you withdraw $500, it is 20%. It also leaves less money to keep the
  position open.
- If you deposit, the open hold doesn't grow. The new money counts from the next trade.
- If you can, wait until the hold has closed before you withdraw.

**If you want to stop**
- **No BNB holds, only ADA:** reply to this e-mail and we will switch BNB holds off for you.
- **Stop Agent** on your dashboard stops new trades. It doesn't close a trade that is already open. That trade keeps its stop
  loss, and we still close it when our main bot's hold ends.
- You can close a position yourself on Kraken at any time. We won't put you back into that same hold. Please also cancel the
  leftover BNB stop order there and tell us, because an order left open can hold up your next trades.

Past results don't promise future results. Only trade with money you can afford to lose. This is information about how the
service works, not financial advice.

Questions? Just reply.

$NIKEPIG's Massive Rocket

---

## For the owner, before sending
- **Replies:** the service's own mails come from a no-reply address. Send this from an inbox you read, or change "reply to this
  e-mail" to your support contact.
- **Switching BNB off for one customer** is a per-customer setting in the database (`follower_users.hold_enabled = false`). There
  is no button for it yet. It blocks new holds only.
- **Where the numbers come from:** 8 to 10% is the planners' estimate in the 2026-11-13 design (section 7), not a measured
  result. 15% is the code's default limit (`HOLD_MAX_RISK_PCT`); check it was not changed on Railway. 10x is `HOLD_LEVERAGE`.
- Not legal advice. If you have someone who checks customer terms, let them see it first.

## Hyperliquid version (only when BNB holds are switched on there)
- "Kraken" becomes "Hyperliquid".
- After "Leverage is at most 10x", add: "Your ADA trade and BNB hold can share the same money, so a loss on one leaves less for the other."
