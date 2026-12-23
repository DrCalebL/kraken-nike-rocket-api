"""
Nike Rocket - Hosted Trading Loop v2.1 (Race Condition Fix)
==================================================================================
Background task that polls for signals and executes trades for ALL active users.
Runs on Railway as part of main.py startup.

Features:
- Polls for latest signal ONCE per cycle (batched, not per-user)
- Checks which users haven't acknowledged the signal
- Decrypts user Kraken credentials from database
- Calculates position size (2-3% risk formula)
- Executes 3-order bracket (Entry + TP + SL) WITH RETRY LOGIC
- ORDER RETRY: 3 attempts with exponential backoff (1s -> 2s -> 4s)
- DISCORD NOTIFICATIONS: Admin notified on order failures
- Logs all activity for admin dashboard
- ENFORCES 30-DAY BILLING: Skips users with overdue invoices
- ERROR LOGGING: All errors logged to error_logs table for admin visibility

v2.1 CHANGES (2026-01-23):
- CRITICAL BUG FIX: Race condition allowing same signal to execute twice
- Root cause: Fast TP fills (< 10 seconds) caused position to close before
  poll cycle completed, allowing next poll to re-execute same signal
- Fix 1: Signal acknowledged at START of execute_trade() (not end)
- Fix 2: check_any_open_positions_or_orders() now checks DB for existing
  positions/trades on the same signal before allowing execution
- Impact: Jan 19 bug caused ~$24.52 false profit for Users 4 and 6

OPTIMIZED:
- Batched signal fetching (1 query instead of N queries)
- Cached exchange instances
- Scales to 100+ users without hitting rate limits

SCALED FOR 5000+ USERS:
- Random shuffle for fair execution order (no user always first/last)
- Parallel batch execution (25 users per batch)
- 50ms stagger delay between batches (under Kraken limits)
- 5000 users executes in ~10-15 seconds per signal

FAILSAFE:
- Entry order fails → Trade aborted, admin notified
- TP/SL fails → Position recorded, admin notified IMMEDIATELY
- All failures logged to error_logs table

Author: Nike Rocket Team
Updated: January 23, 2026 - Race condition fix v2.1
"""

import asyncio
import ccxt
import logging
import math
import json
import random
import socket
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, Dict, List
import os

import bracket_guard as bg
import close_guard
import follower_guard
import hold_guard

# Import order utilities with retry logic
from order_utils import (
    place_entry_order_with_retry,
    place_tp_order_with_retry,
    place_sl_order_with_retry,
    notify_admin,
    notify_entry_failed,
    notify_bracket_incomplete,
    notify_signal_invalid,
    notify_signal_invalid_values,
    notify_critical_error
)
from position_guardian import MODES as GUARDIAN_MODES

# Logging setup
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('HOSTED_TRADING')


def _is_transient_connection_error(exc: Exception) -> bool:
    """Check if an exception is a transient connection/DNS error."""
    transient_indicators = (
        "name resolution",
        "connection refused",
        "connection reset",
        "network is unreachable",
        "connection timed out",
        "temporary failure",
    )
    msg = str(exc).lower()
    return (
        isinstance(exc, (socket.gaierror, ConnectionRefusedError, ConnectionResetError, OSError))
        or any(indicator in msg for indicator in transient_indicators)
    )


async def log_error_to_db(pool, api_key: str, error_type: str, error_message: str, context: Optional[Dict] = None):
    """Log error to error_logs table for admin dashboard visibility.
    Skips DB logging for transient connection errors to avoid cascading failures.
    """
    if _is_transient_connection_error(Exception(error_message or "")):
        logger.warning(f"Skipping DB error log (DB likely unreachable): {error_type}")
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO error_logs (api_key, error_type, error_message, context)
                   VALUES ($1, $2, $3, $4)""",
                api_key[:20] + "..." if api_key and len(api_key) > 20 else api_key,
                error_type,
                error_message[:500] if error_message else None,
                json.dumps(context) if context else None
            )
    except Exception as e:
        logger.error(f"Failed to log error to DB: {e}")

# ==================== CONFIGURATION ====================

# Risk settings (default if not specified in signal)
DEFAULT_RISK_PERCENTAGE = 0.02  # 2% default, but signal can override

# Wave 1 safety timings
VERIFY_FLAT_GAP_S = 2.0           # _verified_flat: two symbol-matched position reads this far apart
CANCEL_VERIFY_ATTEMPTS = 3        # _cancel_order_verified: single-order cancel attempts

# Polling settings
POLL_INTERVAL_SECONDS = 10
ACTIVE_MINUTES_PER_HOUR = 3  # Poll first 3 minutes of each hour

# Symbol mapping: API format → Kraken Futures format
SYMBOL_MAP = {
    'BTC/USDT': 'PF_XBTUSD',
    'ETH/USDT': 'PF_ETHUSD',
    'ADA/USDT': 'PF_ADAUSD',
    'SOL/USDT': 'PF_SOLUSD',
    'DOT/USDT': 'PF_DOTUSD',
    'LINK/USDT': 'PF_LINKUSD',
    'AVAX/USDT': 'PF_AVAXUSD',
    'MATIC/USDT': 'PF_MATICUSD',
    'XRP/USDT': 'PF_XRPUSD',
    'DOGE/USDT': 'PF_DOGEUSD',
    'LTC/USDT': 'PF_LTCUSD',
    'BNB/USDT': 'PF_BNBUSD',      # T1LIVE-7 hold only; startup check: hold disabled + alarm if the market is missing
}


def convert_symbol_to_kraken(api_symbol: str) -> str:
    """Convert API symbol format to Kraken Futures format"""
    # Direct mapping
    if api_symbol in SYMBOL_MAP:
        return SYMBOL_MAP[api_symbol]
    
    # Try dynamic conversion: BTC/USDT → PF_XBTUSD
    if '/' in api_symbol:
        base = api_symbol.split('/')[0]
        # Special case for BTC
        if base == 'BTC':
            base = 'XBT'
        return f"PF_{base}USD"
    
    return api_symbol


# ==================== MASTER CLOSE (T1 168 h time exit; spec 2026-10-06 sections 19.6-19.8, 21) ====================
# POST /api/broadcast-close (follower_endpoints) records master_closes + one close_jobs row per matched
# open_positions row. Each loop cycle runs the open jobs BEFORE new signals: execute_close() cancels the TP by id,
# writes exit_hint='TIME', sends ONE reduce-only market close of min(venue, row remainder), verifies flat, then
# cancels the SL by id. Kill switch: CLOSE_JOBS_ENABLED=0 (jobs wait, but a job older than 24 h from created_at
# expires with an alarm when the switch is back on). CLOSE_SKIP_INACTIVE_USERS=1 skips users that
# are stopped / unpaid / without access (default: close them too; a CLOSE only removes risk).

CLOSE_SERVICE = 'kraken-nike-rocket-api'
CLOSE_JOB_BATCH = 25
_TRUE = ('1', 'true', 'yes', 'on')
_FALSE = ('0', 'false', 'no', 'off')

SQL_CLOSE_JOBS_DUE = """
    SELECT cj.position_id, cj.user_id, cj.master_trade_id, cj.status, cj.attempts, cj.created_at,
           mc.side AS payload_side, mc.symbol AS payload_symbol, mc.reason AS payload_reason,
           u.api_key, u.email, u.kraken_api_key_encrypted, u.kraken_api_secret_encrypted,
           u.agent_active, u.credentials_set, u.access_granted, u.pending_invoice_id, u.invoice_due_date
    FROM close_jobs cj
    JOIN master_closes mc ON mc.master_trade_id = cj.master_trade_id
    JOIN follower_users u ON u.id = cj.user_id
    WHERE cj.status IN ('pending', 'deferred')
    ORDER BY cj.created_at
"""
SQL_CLOSE_ROW = """
    SELECT id, user_id, signal_id, tp_order_id, sl_order_id, symbol, kraken_symbol, side, quantity, status,
           exit_hint, close_fill_qty, kind
    FROM open_positions WHERE id = $1
"""
SQL_CLOSE_JOB_SET = """
    UPDATE close_jobs SET status = $2, attempts = $3, last_error = $4, updated_at = NOW()
    WHERE position_id = $1 AND status IN ('pending', 'deferred')
"""
SQL_SET_EXIT_HINT = """
    UPDATE open_positions SET exit_hint = $2 WHERE id = $1 AND status IN ('open', 'needs_recovery')
"""
SQL_ADD_CLOSE_FILL = """
    UPDATE open_positions SET close_fill_qty = COALESCE(close_fill_qty, 0) + $2 WHERE id = $1
"""


# ==================== BNB HOLD (T1LIVE-7; Kraken followers copy Binance's hold) ====================
# Pipeline: POST /api/broadcast-hold -> signals(strategy='hold') + signal_deliveries(offer_ms) -> get_pending_holds_batched
# -> execute_hold_entry: market entry -> _wait_for_position -> stop-market SL sized to the fill, NO TP. One slot per
# strategy: an ADA bracket and a BNB hold can stand together, nothing else. Switches: HOLD_ENABLED (default 0),
# HOLD_USER_ALLOWLIST. A leader exit arrives as a CLOSE with reason 'leader_exit' (exit_hint 'LEADER').

T1_API_SYMBOLS = ('ADA/USDT',)     # the T1 TP bracket trades ADA only; BNB is reachable through execute_hold_entry only
HOLD_SERVICE = 'kraken-nike-rocket-api'
HOLD_SYMBOL_API = hold_guard.HOLD_SYMBOL
HOLD_MARKET_RECHECK_S = 600.0
SQL_PENDING_HOLDS = """
    SELECT
        u.id as user_id, u.api_key, u.email, u.kraken_api_key_encrypted, u.kraken_api_secret_encrypted,
        sd.id as delivery_id, sd.offer_ms, sd.delivered_at,
        s.id as signal_db_id, s.signal_id, s.master_trade_id, s.symbol, s.entry_price, s.stop_loss,
        s.hold_r_b, s.hold_n2, s.hold_leader_trade_id
    FROM follower_users u
    JOIN signal_deliveries sd ON sd.user_id = u.id
    JOIN signals s ON sd.signal_id = s.id
    WHERE s.strategy = 'hold'
      AND COALESCE(u.hold_enabled, true) = true
      AND u.agent_active = true
      AND u.credentials_set = true
      AND u.access_granted = true
      AND (u.pending_invoice_id IS NULL OR u.invoice_due_date IS NULL OR u.invoice_due_date > CURRENT_TIMESTAMP)
      AND sd.acknowledged = false
      AND COALESCE(sd.failed, false) = false
      AND sd.delivered_at > NOW() - INTERVAL '15 minutes'
    ORDER BY sd.delivered_at
"""
# the pair stored now (execute_trade / execute_hold_entry, under the in-flight token)
SQL_CURRENT_KEYS = "SELECT kraken_api_key_encrypted, kraken_api_secret_encrypted FROM follower_users WHERE id = $1"
# generous on purpose: the exchange client is synchronous, so the read also waits out the other entries of its batch
ENTRY_KEY_READ_TIMEOUT_S = 60
SQL_ACK_DELIVERY = """
    UPDATE signal_deliveries
    SET acknowledged = true, acknowledged_at = NOW(), executed = true, executed_at = NOW()
    WHERE id = $1 AND acknowledged = false
    RETURNING id
"""
# After ANY open_positions row of a trade is recorded: if the master already closed that master_trade_id (a CLOSE that
# raced the entry), queue the close job now; the CLOSE endpoint matched no row when it arrived.
SQL_LATE_CLOSE_JOB = """
    INSERT INTO close_jobs (position_id, user_id, master_trade_id, status, attempts, created_at, updated_at)
    SELECT op.id, op.user_id, mc.master_trade_id, 'pending', 0, NOW(), NOW()
    FROM open_positions op
    JOIN signals s ON op.signal_id = s.id
    JOIN master_closes mc ON mc.master_trade_id = s.master_trade_id
    WHERE op.user_id = $1 AND op.signal_id = $2 AND op.status IN ('open', 'needs_recovery')
    ON CONFLICT (position_id) DO NOTHING
"""
# Once per process_close_jobs cycle: any open/needs_recovery row of a trade the master already closed that has no job
# yet (an entry that raced the CLOSE and whose own late check failed or never ran) gets one. Idempotent.
SQL_LATE_CLOSE_SWEEP = """
    INSERT INTO close_jobs (position_id, user_id, master_trade_id, status, attempts, created_at, updated_at)
    SELECT op.id, op.user_id, mc.master_trade_id, 'pending', 0, NOW(), NOW()
    FROM open_positions op
    JOIN signals s ON op.signal_id = s.id
    JOIN master_closes mc ON mc.master_trade_id = s.master_trade_id
    WHERE op.status IN ('open', 'needs_recovery')
    ON CONFLICT (position_id) DO NOTHING
"""
SQL_HOLD_CLOSED = "SELECT 1 FROM master_closes WHERE master_trade_id = $1"
# the SAME Binance hold under another master_trade_id (a master that lost its state): this user already has it
SQL_HOLD_SAME_LEADER = """
    SELECT 1 FROM open_positions op JOIN signals s ON op.signal_id = s.id
    WHERE op.user_id = $1 AND op.status IN ('open', 'needs_recovery') AND s.strategy = 'hold'
      AND s.hold_leader_trade_id = (SELECT hold_leader_trade_id FROM signals WHERE id = $2)
    LIMIT 1
"""
SQL_HOLD_SITOUT = "SELECT 1 FROM hold_sitouts WHERE user_id = $1 AND master_trade_id = $2"
SQL_OTHER_KIND_ROWS = """
    SELECT id, kraken_symbol, side, tp_order_id, sl_order_id, COALESCE(kind, 't1') AS kind
    FROM open_positions
    WHERE user_id = $1 AND status = 'open' AND COALESCE(kind, 't1') <> $2
"""
SQL_PROMOTE_HOLD_ROW = """
    UPDATE open_positions SET status = 'open', entry_order_id = $2, sl_order_id = $3, quantity = $4,
           entry_fill_price = $5, target_sl = $6, leverage = $7
    WHERE id = $1 AND status = 'needs_recovery'
"""
# CHECK 0 for a hold: any row of this signal blocks, EXCEPT a pre-entry row that never got an entry order (a failed or
# crashed attempt that never traded): that must not block a later re-offer.
SQL_HOLD_SIGNAL_ROWS = """
    SELECT COUNT(*) FROM open_positions
    WHERE user_id = $1 AND signal_id = $2
      AND NOT (status = 'closed_manual' AND entry_order_id = 'pending-hold-entry')
"""
SQL_HOLD_ROW_SL = """
    UPDATE open_positions SET sl_order_id = $2 WHERE id = $1 AND status = 'needs_recovery'
"""
SQL_HOLD_ROW_ENTRY = """
    UPDATE open_positions SET entry_order_id = $2, quantity = $3, entry_fill_price = $4
    WHERE id = $1 AND status = 'needs_recovery'
"""
SQL_HOLD_ROW_CLOSE = """
    UPDATE open_positions SET status = 'closed_manual', last_fill_at = NOW()
    WHERE id = $1 AND status = 'needs_recovery'
"""
SQL_INSERT_HOLD_RECOVERY = """
    INSERT INTO open_positions
    (user_id, signal_id, entry_order_id, tp_order_id, sl_order_id, symbol, kraken_symbol, side, quantity, leverage,
     entry_fill_price, target_tp, target_sl, opened_at, status, kind)
    VALUES ($1, $2, $3, NULL, $4, $5, $6, $7, $8, $9, $10, NULL, $11, NOW(), 'needs_recovery', 'hold')
    RETURNING id
"""


def hold_flags() -> Dict:
    """HOLD_ENABLED (default OFF) is EFFECTIVE only when GUARDIAN_MODE=enforce (a hold's missing stop is re-placed by
    the enforce guardian only; HOLD_REQUESTED shows the raw switch), and whether HOLD_USER_ALLOWLIST is set. A blank/unset allowlist means NOBODY is
    allowed ('*' = everyone), so HOLD_ENABLED alone enters no one."""
    requested = _env_flag('HOLD_ENABLED', False)
    enforce = follower_guard.guardian_mode(GUARDIAN_MODES) == 'enforce'
    return {'HOLD_ENABLED': requested and enforce,        # EFFECTIVE: the hold SL repair exists only in enforce
            'HOLD_REQUESTED': requested, 'GUARDIAN_ENFORCE': enforce,
            'HOLD_USER_ALLOWLIST': bool((os.getenv('HOLD_USER_ALLOWLIST') or '').strip())}


def _hold_user_allowed(user_id, email) -> bool:
    return hold_guard.user_allowed(hold_guard.parse_allowlist(os.getenv('HOLD_USER_ALLOWLIST')), user_id, email)


def _free_margin(balance) -> Optional[float]:
    """Free (available) margin from a ccxt krakenfutures balance, or None when unreadable (the hold then skips)."""
    try:
        flex = ((balance.get('info') or {}).get('accounts') or {}).get('flex') or {}
        for key in ('availableMargin', 'available_margin'):
            if flex.get(key) is not None:
                return float(flex[key])
        usd = balance.get('USD')
        if isinstance(usd, dict) and usd.get('free') is not None:
            return float(usd['free'])
        free = balance.get('free')
        if isinstance(free, dict) and free.get('USD') is not None:
            return float(free['USD'])
    except (TypeError, ValueError, AttributeError):
        return None
    return None


def _mark_price(ticker) -> Optional[float]:
    """The follower's own live mark: ticker info markPrice, else last. None when unreadable or not positive."""
    try:
        info = ticker.get('info') or {}
        for v in (info.get('markPrice'), ticker.get('mark'), ticker.get('last')):
            if v is not None and float(v) > 0 and math.isfinite(float(v)):
                return float(v)
    except (TypeError, ValueError, AttributeError):
        pass
    return None


def _env_flag(name: str, default: bool) -> bool:
    v = (os.getenv(name) or '').strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    return default


def close_flags() -> Dict:
    """The close-path env flags (logged at startup; their sha is in every close event)."""
    return {'CLOSE_JOBS_ENABLED': _env_flag('CLOSE_JOBS_ENABLED', True),
            'CLOSE_SKIP_INACTIVE_USERS': _env_flag('CLOSE_SKIP_INACTIVE_USERS', False)}


def make_close_event_log(path: str = close_guard.LOG_PATH_DEFAULT):
    return close_guard.CloseEventLog(path, venue='kraken', service=CLOSE_SERVICE, config=close_flags())


CLOSE_EVENTS = make_close_event_log()


def close_events():
    """The process-wide section-21 close event log (logs/close_events.jsonl + the 'close_events' logger)."""
    return CLOSE_EVENTS


def _monotonic() -> float:
    return time.monotonic()


def _utcnow() -> datetime:
    return datetime.utcnow()


def _close_venue_pos(p):
    """ccxt krakenfutures position (from _get_open_position) -> bracket_guard.Pos; None = flat; an unreadable side or
    size -> bg.UNKNOWN (never acts). Uses contracts only, never contractSize (the market multiplier)."""
    if p is None:
        return None
    side = {'long': 1, 'short': -1}.get(str(p.get('side') or '').lower())
    qty = bg._f(p.get('contracts'))
    if side is None or qty is None:
        return bg.UNKNOWN
    entry = bg._pos(p.get('entryPrice'))
    ts = bg._pos(p.get('timestamp'))
    return bg.Pos(side, abs(qty), entry, ts / 1000.0 if ts else None)


def _user_is_active(job: Dict) -> bool:
    """The trading loop's own entry filter (agent on, credentials set, access granted, no overdue invoice)."""
    if not (job.get('agent_active') and job.get('credentials_set') and job.get('access_granted')):
        return False
    if job.get('pending_invoice_id') and job.get('invoice_due_date') is not None:
        due = job['invoice_due_date']
        if getattr(due, 'tzinfo', None) is not None:
            due = due.replace(tzinfo=None) - (due.utcoffset() or timedelta(0))
        return due > _utcnow()
    return True


def should_poll_now() -> bool:
    """Check if we're in active polling window (first 3 minutes of hour)"""
    now = datetime.now()
    return now.minute < ACTIVE_MINUTES_PER_HOUR


def get_sleep_until_next_window() -> int:
    """Calculate seconds until next polling window"""
    now = datetime.now()
    
    if now.minute < ACTIVE_MINUTES_PER_HOUR:
        return 0  # Already in window
    
    # Calculate next hour start
    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    sleep_seconds = (next_hour - now).total_seconds()
    
    # Minimum sleep of 5 seconds to prevent tight loop at edge cases
    return max(5, int(sleep_seconds))


class HostedTradingLoop:
    """
    Main hosted trading loop that executes for all users
    """
    
    def __init__(self, db_pool):
        """
        Initialize with database pool
        
        Args:
            db_pool: asyncpg database pool from main.py
        """
        self.db_pool = db_pool
        self.active_exchanges = {}  # Cache of user exchanges: {api_key: exchange}
        self._exchange_creds = {}   # {api_key: (kraken key, secret)} each cached client was built with
        self.logger = logging.getLogger('HOSTED_TRADING')
        self.hold_available = None   # None = unchecked; True/False after check_hold_market
        self._hold_checked = 0.0
        self._hold_enforce_alarmed = 0.0
    
    async def get_active_users(self) -> List[Dict]:
        """Get all users with active agents and valid credentials"""
        async with self.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT 
                    id,
                    api_key,
                    email,
                    kraken_api_key_encrypted,
                    kraken_api_secret_encrypted,
                    credentials_set,
                    agent_active
                FROM follower_users
                WHERE agent_active = true
                AND credentials_set = true
                AND access_granted = true
                AND (
                    pending_invoice_id IS NULL 
                    OR invoice_due_date IS NULL 
                    OR invoice_due_date > CURRENT_TIMESTAMP
                )
            """)
            
            return [dict(row) for row in rows]
    
    async def get_pending_signals_batched(self) -> List[Dict]:
        """
        OPTIMIZED: Get all pending signals with user info in ONE query.
        
        Instead of N queries (one per user), this fetches everything at once.
        Returns list of {user_info + signal_info} dicts.
        """
        async with self.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT 
                    u.id as user_id,
                    u.api_key,
                    u.email,
                    u.kraken_api_key_encrypted,
                    u.kraken_api_secret_encrypted,
                    sd.id as delivery_id,
                    s.signal_id,
                    s.action,
                    s.symbol,
                    s.entry_price,
                    s.stop_loss,
                    s.take_profit,
                    s.leverage,
                    COALESCE(s.risk_pct, 0.02) as risk_pct,
                    s.created_at as signal_created_at,
                    COALESCE(u.hold_enabled, true) as hold_enabled
                FROM follower_users u
                JOIN signal_deliveries sd ON sd.user_id = u.id
                JOIN signals s ON sd.signal_id = s.id
                WHERE u.agent_active = true
                  AND u.credentials_set = true
                  AND u.access_granted = true
                  AND (
                      u.pending_invoice_id IS NULL 
                      OR u.invoice_due_date IS NULL 
                      OR u.invoice_due_date > CURRENT_TIMESTAMP
                  )
                  AND sd.acknowledged = false
                  AND COALESCE(s.strategy, 't1') = 't1'
                  AND s.created_at > NOW() - INTERVAL '15 minutes'
                ORDER BY s.created_at DESC
            """)
            
            return [dict(row) for row in rows]
    
    async def _hold_enforce_check(self):
        """HOLD_ENABLED=1 without GUARDIAN_MODE=enforce: the hold stays OFF and this raises HOLD_NEEDS_GUARDIAN_ENFORCE
        (error_logs + admin mail, at most once an hour). Startup and every cycle."""
        flags = hold_flags()
        if not flags['HOLD_REQUESTED'] or flags['GUARDIAN_ENFORCE']:
            return
        now = _monotonic()
        if self._hold_enforce_alarmed and now - self._hold_enforce_alarmed < 3600:
            return
        self._hold_enforce_alarmed = now
        self.logger.critical("🚨 HOLD_ENABLED=1 but GUARDIAN_MODE is not 'enforce': the BNB hold is DISABLED")
        await log_error_to_db(self.db_pool, 'system', 'HOLD_NEEDS_GUARDIAN_ENFORCE',
                              "HOLD_ENABLED=1 needs GUARDIAN_MODE=enforce; hold disabled",
                              {"guardian_mode": follower_guard.guardian_mode(GUARDIAN_MODES)})
        await notify_admin(title="HOLD_NEEDS_GUARDIAN_ENFORCE (Kraken follower)",
                           details={"Action": "set GUARDIAN_MODE=enforce, or HOLD_ENABLED=0; hold disabled until then"},
                           level="error")

    async def get_pending_holds_batched(self) -> List[Dict]:
        """Unacknowledged, fresh (< 15 min) hold deliveries. Empty unless HOLD_ENABLED is on AND PF_BNBUSD was found
        at startup. Allowlisted users only. A read error raises (the cycle's hold leg is skipped, never guessed)."""
        if not hold_flags()['HOLD_ENABLED'] or self.hold_available is not True:
            return []
        async with self.db_pool.acquire() as conn:
            rows = [dict(r) for r in await conn.fetch(SQL_PENDING_HOLDS)]
        return [r for r in rows if _hold_user_allowed(r.get('user_id'), r.get('email'))]

    async def check_hold_market(self, force: bool = False) -> bool:
        """Startup (and every HOLD_MARKET_RECHECK_S while unavailable) check that PF_BNBUSD is in load_markets via a
        public, key-less client. Missing or unreadable -> hold disabled + alarm HOLD_MARKET_MISSING."""
        now = _monotonic()
        if not force and self.hold_available is not None and (
                self.hold_available or now - self._hold_checked < HOLD_MARKET_RECHECK_S):
            return bool(self.hold_available)
        self._hold_checked = now
        err = None
        try:
            markets = await asyncio.to_thread(self._load_public_markets)
            ok = any(str((m or {}).get('id')) == SYMBOL_MAP[HOLD_SYMBOL_API] for m in (markets or {}).values())
        except Exception as e:
            ok, err = False, f"{type(e).__name__}: {str(e)[:150]}"
        if not ok and self.hold_available is not False:
            await log_error_to_db(self.db_pool, 'system', 'HOLD_MARKET_MISSING',
                                  err or f"{SYMBOL_MAP[HOLD_SYMBOL_API]} not in load_markets; BNB hold disabled",
                                  {"symbol": SYMBOL_MAP[HOLD_SYMBOL_API]})
            await notify_admin(title="HOLD_MARKET_MISSING (Kraken follower)",
                               details={"Symbol": SYMBOL_MAP[HOLD_SYMBOL_API], "Error": err or "market not listed",
                                        "Action": "BNB hold disabled until the market is found"}, level="error")
        self.hold_available = bool(ok)
        return self.hold_available

    @staticmethod
    def _load_public_markets():
        return ccxt.krakenfutures({'enableRateLimit': True}).load_markets()

    def decrypt_credentials(self, encrypted_key: str, encrypted_secret: str) -> tuple:
        """Decrypt Kraken credentials"""
        from cryptography.fernet import Fernet
        
        encryption_key = os.getenv("CREDENTIALS_ENCRYPTION_KEY")
        if not encryption_key:
            raise Exception("CREDENTIALS_ENCRYPTION_KEY not set")
        
        cipher = Fernet(encryption_key.encode())
        
        api_key = cipher.decrypt(encrypted_key.encode()).decode()
        api_secret = cipher.decrypt(encrypted_secret.encode()).decode()
        
        return api_key, api_secret
    
    def get_or_create_exchange(self, user: Dict) -> ccxt.krakenfutures:
        """
        Get or create CCXT exchange instance for user
        
        Raises:
            ValueError: If credentials are missing or decryption fails
        """
        api_key = user['api_key']
        
        # Return cached if there is nothing to compare it with (put there by hand, or no credentials given)
        cached = self.active_exchanges.get(api_key)
        has_creds = bool(user.get('kraken_api_key_encrypted') and user.get('kraken_api_secret_encrypted'))
        if cached is not None and (api_key not in self._exchange_creds or not has_creds):
            return cached
        
        # Check if encrypted credentials exist
        if not has_creds:
            raise ValueError(f"No encrypted credentials for user {api_key[:15]}...")
        
        # Decrypt credentials
        kraken_key, kraken_secret = self.decrypt_credentials(
            user['kraken_api_key_encrypted'],
            user['kraken_api_secret_encrypted']
        )
        
        # Validate decryption was successful
        if not kraken_key or not kraken_secret:
            raise ValueError(f"Failed to decrypt credentials for user {api_key[:15]}...")
        
        # Same key: keep the client (nonce, rate limiter, markets). Compared decrypted: re-saving re-encrypts.
        if cached is not None and self._exchange_creds.get(api_key) == (kraken_key, kraken_secret):
            return cached
        # Renewed key: the old client goes first, so a failed build never leaves it for a new entry
        self.active_exchanges.pop(api_key, None)
        
        # Create exchange
        exchange = ccxt.krakenfutures({
            'apiKey': kraken_key,
            'secret': kraken_secret,
            'enableRateLimit': True,
        })
        
        # Load markets
        exchange.load_markets()
        
        # Cache it
        self.active_exchanges[api_key] = exchange
        self._exchange_creds[api_key] = (kraken_key, kraken_secret)
        
        return exchange
    
    async def get_latest_signal(self, user_api_key: str) -> Optional[Dict]:
        """Get latest unacknowledged signal for user"""
        async with self.db_pool.acquire() as conn:
            # Get user ID
            user_row = await conn.fetchrow(
                "SELECT id FROM follower_users WHERE api_key = $1",
                user_api_key
            )
            
            if not user_row:
                return None
            
            user_id = user_row['id']
            
            # Get latest unacknowledged signal
            row = await conn.fetchrow("""
                SELECT 
                    sd.id as delivery_id,
                    s.signal_id,
                    s.action,
                    s.symbol,
                    s.entry_price,
                    s.stop_loss,
                    s.take_profit,
                    s.leverage,
                    COALESCE(s.risk_pct, 0.02) as risk_pct,
                    s.created_at
                FROM signal_deliveries sd
                JOIN signals s ON sd.signal_id = s.id
                WHERE sd.user_id = $1
                AND sd.acknowledged = false
                AND COALESCE(s.strategy, 't1') = 't1'
                ORDER BY s.created_at DESC
                LIMIT 1
            """, user_id)
            
            if not row:
                return None
            
            # Check if signal is too old (> 15 minutes)
            signal_age = (datetime.utcnow() - row['created_at']).total_seconds()
            if signal_age > 900:  # 15 minutes
                self.logger.info(f"   Signal expired ({signal_age/60:.1f} min old)")
                # Mark as acknowledged (expired)
                await conn.execute(
                    "UPDATE signal_deliveries SET acknowledged = true WHERE id = $1",
                    row['delivery_id']
                )
                return None
            
            return dict(row)
    
    async def acknowledge_signal(self, delivery_id: int) -> bool:
        """Mark the delivery acknowledged. ATOMIC (T1LIVE-7 review M1): True only when THIS call moved it from
        unacknowledged to acknowledged. False means someone else already did (e.g. broadcast-close acknowledged a
        delivery of a trade the leader already left): the caller must not enter."""
        async with self.db_pool.acquire() as conn:
            got = await conn.fetchval(SQL_ACK_DELIVERY, delivery_id)
        return got is not None
    
    async def _with_current_keys(self, user: Dict) -> tuple:
        """The cycle's row may predate a key change: the entry is built from the pair stored NOW. Call only under the
        in-flight token (setup-agent changes no key while one is held). Returns (user, None), or (None, why) = do not
        enter; nothing is acknowledged."""
        async def read():
            async with self.db_pool.acquire() as conn:
                return await conn.fetchrow(SQL_CURRENT_KEYS, user['id'])
        try:
            row = await asyncio.wait_for(read(), ENTRY_KEY_READ_TIMEOUT_S)
        except Exception as e:
            row, why = None, type(e).__name__
        else:
            why = 'no stored keys'
        if not row or not row['kraken_api_key_encrypted'] or not row['kraken_api_secret_encrypted']:
            return None, why
        return dict(user, kraken_api_key_encrypted=row['kraken_api_key_encrypted'],
                    kraken_api_secret_encrypted=row['kraken_api_secret_encrypted']), None

    async def _entry_deferred(self, user: Dict, why: str, function: str) -> bool:
        """The alarm for a deferred entry. Called after the in-flight token is released. Never raises; returns False."""
        self.logger.warning(f"   ⏭️ {user['api_key'][:15]}...: entry deferred - current keys unreadable ({why})")
        try:
            await log_error_to_db(self.db_pool, user['api_key'], 'ENTRY_KEY_READ_FAILED',
                                  f"entry deferred, current keys unreadable ({why})", {"function": function})
        except Exception as e:
            self.logger.error(f"   ⚠️ could not record ENTRY_KEY_READ_FAILED: {type(e).__name__}")
        return False

    async def get_user_equity(self, exchange: ccxt.krakenfutures) -> float:
        """Get user's Kraken Futures equity"""
        try:
            balance = exchange.fetch_balance()
            
            # Try different balance keys
            for key in ['USD', 'USDT', 'total']:
                if key in balance and isinstance(balance[key], (int, float)):
                    return float(balance[key])
                if key in balance and isinstance(balance[key], dict):
                    if 'total' in balance[key]:
                        return float(balance[key]['total'])
            
            # Fallback to info
            if 'info' in balance:
                info = balance['info']
                if isinstance(info, dict):
                    for field in ['equity', 'balance', 'portfolioValue', 'pv']:
                        if field in info:
                            return float(info[field])
            
            self.logger.warning("Could not determine equity from balance")
            return 0.0
            
        except Exception as e:
            self.logger.error(f"Error fetching balance: {e}")
            await log_error_to_db(
                self.db_pool, "exchange", "EQUITY_FETCH_ERROR",
                str(e), {"function": "get_user_equity"}
            )
            return 0.0
    
    async def check_existing_position(self, exchange: ccxt.krakenfutures, symbol: str) -> bool:
        """Check if user already has position in this symbol"""
        try:
            positions = exchange.fetch_positions([symbol])
            
            for pos in positions:
                if pos.get('contracts', 0) != 0 or pos.get('contractSize', 0) != 0:
                    size = pos.get('contracts') or pos.get('contractSize') or 0
                    if abs(float(size)) > 0:
                        return True
            
            return False
            
        except Exception as e:
            self.logger.warning(f"Error checking positions: {e}")
            return False
    
    async def check_any_open_positions_or_orders(self, exchange: ccxt.krakenfutures, user_short: str, user_id: int = None, signal_id: str = None, strategy: str = 't1') -> tuple:
        """
        SAFETY CHECK: Verify user has NO open positions or orders on ANY symbol
        
        Returns:
            tuple: (has_open, reason_string)
            - (True, "reason") if there ARE open positions/orders (should SKIP trade)
            - (False, None) if account is clear (safe to trade)
        
        This prevents:
        1. Double positions on same symbol (entry filled, exit didn't, new signal comes)
        2. Multiple symbols open (risk management assumes single position)
        3. Orphaned TP/SL orders affecting new trades
        4. v2.1: Race condition where same signal executes twice (DB check)

        T1LIVE-7 ONE SLOT PER STRATEGY: `strategy` ('t1' ADA bracket | 'hold' BNB hold) is the entry being
        considered. The position and the orders of the user's OWN active service row of the OTHER strategy
        (exactly one 'open' row; matched by unified symbol + side + recorded order ids) are ignored; everything
        unowned still blocks, and any read error fails closed.
        """
        try:
            # ===== CHECK 0: Database check for existing position on same signal =====
            # v2.1 FIX: Prevents race condition where fast TP fills cause double execution
            if user_id and signal_id:
                async with self.db_pool.acquire() as conn:
                    # First, get the integer signal ID from the signals table
                    # signal_id param is VARCHAR like 'x-hIb7RDW3tHT_H6dIzoHA'
                    # open_positions.signal_id is INTEGER (references signals.id)
                    # trades.signal_id is VARCHAR but stores the integer as string ('122')
                    signal_int_id = await conn.fetchval("""
                        SELECT id FROM signals WHERE signal_id = $1 LIMIT 1
                    """, signal_id)
                    
                    if signal_int_id:
                        # Check if we already have a position for this signal (open or closed)
                        # Cast to handle any type mismatches between model and actual DB
                        existing_position = await conn.fetchval(
                            SQL_HOLD_SIGNAL_ROWS if strategy == 'hold' else """
                            SELECT COUNT(*) FROM open_positions 
                            WHERE user_id = $1 AND signal_id = $2
                        """, user_id, int(signal_int_id))
                        
                        if existing_position and existing_position > 0:
                            self.logger.warning(
                                f"   🚫 {user_short}: Position already exists for signal {signal_id[:20]}..."
                            )
                            return (True, f"Position already exists for this signal")
                        
                        # Also check for very recent trade on this signal (within 60 seconds)
                        # This catches the case where position closed very quickly
                        # trades.signal_id stores integer as string, so cast for comparison
                        recent_trade = await conn.fetchval("""
                            SELECT COUNT(*) FROM trades 
                            WHERE user_id = $1 AND signal_id = $2::text
                            AND closed_at > NOW() - INTERVAL '60 seconds'
                        """, user_id, str(signal_int_id))
                        
                        if recent_trade and recent_trade > 0:
                            self.logger.warning(
                                f"   🚫 {user_short}: Trade recently closed for signal {signal_id[:20]}..."
                            )
                            return (True, f"Trade recently closed for this signal")
            
            # ===== SLOT: the other strategy's own row (T1LIVE-7) =====
            owned = await self._other_slot(exchange, user_id, strategy, user_short)
            if owned is False:
                return (True, "Other-strategy slot check failed - skipping to avoid stacking")

            # ===== CHECK 1: Any open positions (any symbol) =====
            try:
                positions = exchange.fetch_positions()
                
                for pos in positions:
                    size = pos.get('contracts') or pos.get('contractSize') or 0
                    if abs(float(size)) > 0:
                        if owned and pos.get('symbol') == owned['symbol'] and str(pos.get('side') or '').lower() == owned['side']:
                            continue   # the user's own other-strategy position
                        symbol = pos.get('symbol', 'Unknown')
                        side = pos.get('side', 'Unknown')
                        self.logger.warning(
                            f"   🚫 {user_short}: Found open position - {symbol} {side} ({size} contracts)"
                        )
                        return (True, f"Open position exists: {symbol} {side}")
            except Exception as e:
                # Fail CLOSED: a failed read must never let a second position stack.
                self.logger.warning(f"   ⚠️ {user_short}: Error fetching positions: {e} - skipping trade")
                await log_error_to_db(
                    self.db_pool, user_short, "DEDUP_SKIPPED_READ_ERROR",
                    str(e)[:200], {"function": "check_any_open_positions_or_orders", "check": "positions"}
                )
                return (True, f"Position check failed ({type(e).__name__}) - skipping to avoid stacking")
            
            # ===== CHECK 2: Any open orders (TP/SL leftovers) =====
            try:
                open_orders = exchange.fetch_open_orders()
                
                if owned:
                    open_orders = [o for o in open_orders or []
                                   if not (str(o.get('id')) in owned['order_ids'] and o.get('symbol') == owned['symbol'])]
                if open_orders and len(open_orders) > 0:
                    # Group by symbol for cleaner logging
                    symbols_with_orders = set()
                    for order in open_orders:
                        symbols_with_orders.add(order.get('symbol', 'Unknown'))
                    
                    symbols_list = ', '.join(symbols_with_orders)
                    self.logger.warning(
                        f"   🚫 {user_short}: Found {len(open_orders)} open order(s) on: {symbols_list}"
                    )
                    return (True, f"Open orders exist: {len(open_orders)} orders on {symbols_list}")
            except Exception as e:
                # Fail CLOSED: an unreadable order book may hide a live bracket.
                self.logger.warning(f"   ⚠️ {user_short}: Error fetching open orders: {e} - skipping trade")
                await log_error_to_db(
                    self.db_pool, user_short, "DEDUP_SKIPPED_READ_ERROR",
                    str(e)[:200], {"function": "check_any_open_positions_or_orders", "check": "orders"}
                )
                return (True, f"Order check failed ({type(e).__name__}) - skipping to avoid stacking")
            
            # ===== ALL CLEAR =====
            return (False, None)
            
        except Exception as e:
            self.logger.error(f"   ❌ {user_short}: Error in safety check: {e}")
            await log_error_to_db(
                self.db_pool, user_short, "DEDUP_SKIPPED_READ_ERROR",
                str(e)[:200], {"function": "check_any_open_positions_or_orders", "check": "outer"}
            )
            # Fail CLOSED: skip this signal rather than risk stacking a second position
            return (True, "Safety check error - skipping")
    
    async def _other_slot(self, exchange, user_id, strategy, user_short):
        """The user's own active row of the OTHER strategy as {'symbol','side','order_ids'}; None when there is none
        (or it is ambiguous / unreadable-as-owned: nothing is then ignored); False when the DB read FAILED."""
        if not user_id:
            return None
        try:
            async with self.db_pool.acquire() as conn:
                rows = [dict(r) for r in await conn.fetch(SQL_OTHER_KIND_ROWS, user_id, strategy)]
        except Exception as e:
            self.logger.warning(f"   ⚠️ {user_short}: slot read failed: {e} - skipping trade")
            await log_error_to_db(self.db_pool, user_short, "DEDUP_SKIPPED_READ_ERROR", str(e)[:200],
                                  {"function": "_other_slot"})
            return False
        if len(rows) != 1:
            if len(rows) > 1:
                self.logger.warning(f"   ⚠️ {user_short}: {len(rows)} active rows of the other strategy - not ignored")
            return None
        r = rows[0]
        try:
            symbol = exchange.market(r['kraken_symbol'])['symbol']
        except Exception:
            return None
        ids = {follower_guard.real_oid(r.get('tp_order_id')), follower_guard.real_oid(r.get('sl_order_id'))}
        ids.discard(None)
        side = 'long' if str(r.get('side') or '').upper() in ('BUY', 'LONG') else 'short'
        return {'symbol': symbol, 'side': side, 'order_ids': {str(i) for i in ids}}

    async def execute_trade(self, user: Dict, signal: Dict) -> bool:
        """
        Execute trade for a user
        
        Position sizing formula (2% risk):
        - risk_amount = equity * 0.02
        - risk_per_unit = |entry - stop_loss|
        - position_size = (risk_amount / risk_per_unit) * leverage
        
        Then places 3-order bracket:
        1. Market entry order
        2. Stop-loss order (stop, reduce-only) - FIRST, sized to the confirmed fill
        3. Limit take-profit order (reduce-only)
        
        v2.1 UPDATE: Acknowledges signal at START to prevent race condition
        where the same signal executes twice during fast TP fills.
        Wave 1: an in-flight token (follower_guard) is held for the whole
        execution; the guardian never acts on a user while one is held.
        """
        if str(signal.get('strategy') or 't1').lower() == 'hold':
            self.logger.critical("   🚨 a hold signal reached execute_trade (T1 bracket path) - refused")
            return False
        if str(signal.get('symbol')) not in T1_API_SYMBOLS:
            # the BNB mapping exists for the hold path only: a TP-bracket trade on anything but ADA is refused
            self.logger.critical(f"   🚨 T1 path refused symbol {signal.get('symbol')!r} (ADA/USDT only)")
            return False
        if follower_guard.is_inflight(user['id']):
            # T1LIVE-7: one entry per user at a time; the delivery stays unacknowledged and is retried next cycle
            self.logger.warning("   ⏭️ user has an execution in flight - entry deferred")
            return False
        tok = follower_guard.mark(user['id'])
        try:
            current, why = await self._with_current_keys(user)
            if current is not None:
                return await self._execute_trade_locked(current, signal)
        finally:
            follower_guard.clear(user['id'], tok)
        return await self._entry_deferred(user, why, 'execute_trade')

    async def _execute_trade_locked(self, user: Dict, signal: Dict) -> bool:
        """Body of execute_trade; runs while the user's in-flight token is held."""
        user_api_key = user['api_key']
        user_short = user_api_key[:15] + "..."
        delivery_id = signal.get('delivery_id')
        
        # ==================== EARLY ACKNOWLEDGMENT ====================
        # Acknowledge signal IMMEDIATELY to prevent race condition
        # where another poll cycle picks up the same signal while this one is executing.
        # If trade fails, we do NOT unacknowledge - signal is considered "attempted".
        # This prevents the Jan 19 bug where fast TP fills caused double execution.
        if delivery_id:
            if not await self.acknowledge_signal(delivery_id):
                self.logger.warning(f"   ⏭️ {user_short}: delivery already acknowledged (executed or closed) - not entering")
                return False
            self.logger.info(f"   🔒 {user_short}: Signal acknowledged (preventing re-execution)")
        
        # Post-entry bookkeeping (R3-H1): 'pre_entry' -> 'entry_sent' -> 'done'.
        stage = 'pre_entry'
        sl_order = None
        tp_order = None
        bracket_qty = None
        kraken_symbol = None
        action = signal.get('action')
        try:
            # Get exchange (may raise ValueError if credentials missing/invalid)
            try:
                exchange = self.get_or_create_exchange(user)
            except ValueError as cred_error:
                # Credential error - log and skip this user
                self.logger.warning(f"   ⚠️ {user_short}: Skipping - {cred_error}")
                await log_error_to_db(
                    self.db_pool,
                    user_api_key,
                    "CREDENTIALS_NOT_FOUND",
                    str(cred_error),
                    {"function": "execute_trade", "signal_id": signal.get('signal_id')}
                )
                return False
            
            # Convert symbol
            api_symbol = signal['symbol']
            kraken_symbol = convert_symbol_to_kraken(api_symbol)
            
            self.logger.info(f"   📊 {user_short}: Executing {signal['action']} {api_symbol}")
            
            # ===== SAFETY CHECK: No open positions or orders on ANY symbol =====
            # This prevents:
            # - Double trades (position exists, new signal comes)
            # - Multi-symbol exposure (risk management assumes single position)
            # - Orphaned orders interfering with new trades
            # v2.1: Also checks DB for existing positions on the same signal
            has_open, reason = await self.check_any_open_positions_or_orders(
                exchange, user_short, user_id=user['id'], signal_id=signal.get('signal_id')
            )
            if has_open:
                self.logger.warning(f"   ⏭️ {user_short}: SKIPPING TRADE - {reason}")
                self.logger.warning(f"   ℹ️ {user_short}: Clean up positions/orders on Kraken before next signal")
                return False
            
            # Get equity
            equity = await self.get_user_equity(exchange)
            if equity <= 0:
                self.logger.error(f"   ❌ {user_short}: No equity found")
                return False
            
            # ==================== VALIDATE SL/TP PRESENCE ====================
            # CRITICAL: Do not take trades without both SL and TP
            if not signal.get('stop_loss') or not signal.get('take_profit'):
                missing = []
                if not signal.get('stop_loss'):
                    missing.append('stop_loss')
                if not signal.get('take_profit'):
                    missing.append('take_profit')
                
                self.logger.error(f"   ❌ {user_short}: Signal missing {', '.join(missing)} - SKIPPING TRADE")
                
                # Notify admin via Discord
                await notify_signal_invalid(
                    signal_id=signal.get('signal_id'),
                    symbol=signal.get('symbol'),
                    action=signal.get('action'),
                    missing_fields=missing,
                    reason=f"Signal missing required fields: {', '.join(missing)}"
                )
                
                await log_error_to_db(
                    self.db_pool,
                    user.get('api_key', 'unknown'),
                    "SIGNAL_MISSING_SL_TP",
                    f"Signal missing: {', '.join(missing)}",
                    {"signal_id": signal.get('signal_id'), "symbol": signal.get('symbol')}
                )
                return False
            
            # Extract signal data
            action = signal['action']  # BUY or SELL
            entry_price = float(signal['entry_price'])
            stop_loss = float(signal['stop_loss'])
            take_profit = float(signal['take_profit'])
            leverage = float(signal.get('leverage', 5.0))
            
            # Validate SL/TP are non-zero
            if stop_loss <= 0 or take_profit <= 0:
                self.logger.error(f"   ❌ {user_short}: Invalid SL ({stop_loss}) or TP ({take_profit}) - SKIPPING TRADE")
                
                # Notify admin via Discord
                await notify_signal_invalid_values(
                    signal_id=signal.get('signal_id'),
                    symbol=signal.get('symbol'),
                    action=action,
                    entry_price=entry_price,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    reason=f"SL ({stop_loss}) or TP ({take_profit}) is zero or negative"
                )
                
                await log_error_to_db(
                    self.db_pool,
                    user.get('api_key', 'unknown'),
                    "SIGNAL_INVALID_SL_TP",
                    f"Invalid SL ({stop_loss}) or TP ({take_profit})",
                    {"signal_id": signal.get('signal_id'), "symbol": signal.get('symbol')}
                )
                return False
            
            # Get risk percentage from signal (2% aggressive, 3% conservative)
            # Falls back to default if not specified
            risk_pct = float(signal.get('risk_pct', DEFAULT_RISK_PERCENTAGE))
            
            # ==================== POSITION SIZING ====================
            # 2% (or 3%) risk formula - leverage does NOT multiply position size
            # Leverage only affects margin required, not the actual risk
            risk_amount = equity * risk_pct
            risk_per_unit = abs(entry_price - stop_loss)
            
            if risk_per_unit <= 0:
                self.logger.error(f"   ❌ {user_short}: Invalid SL distance")
                
                # Notify admin via Discord
                await notify_signal_invalid_values(
                    signal_id=signal.get('signal_id'),
                    symbol=signal.get('symbol'),
                    action=action,
                    entry_price=entry_price,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    reason=f"SL distance is zero (entry={entry_price}, SL={stop_loss})"
                )
                
                return False
            
            # Position size = risk amount / risk per unit (NO leverage multiplication)
            position_size = risk_amount / risk_per_unit
            
            # Round to exchange precision
            quantity = float(exchange.amount_to_precision(kraken_symbol, position_size))
            
            # Calculate position value for margin check
            position_value = quantity * entry_price
            
            # ✅ KRAKEN-SPECIFIC: Verify leverage meets margin requirements
            # Kraken requires: (position_value / leverage) × 1.5 ≤ available_balance
            # Therefore: leverage ≥ (position_value × 1.5) / available_balance
            #
            # The signal includes leverage calculated by the main algo for its account.
            # This code recalculates for THIS account's available margin as a safety net.
            # Use the HIGHER of:
            #   1. Signal's leverage (from main algo)
            #   2. Calculated min leverage (for this account's available margin)
            #
            # Why? If user has manual trades open or other margin usage, they might need
            # higher leverage than the signal indicates. This prevents "insufficient funds" errors.
            available_balance = equity * 0.95  # Use 95% for safety
            min_leverage_for_margin = (position_value * 1.5) / available_balance
            
            # Adjust leverage if needed (take the maximum)
            original_leverage = leverage
            if min_leverage_for_margin > leverage:
                leverage = int(math.ceil(min_leverage_for_margin))
                # Cap at reasonable max (50x); T1LIVE-7: 10x for followers who can also hold BNB (one account
                # margin), never below the signal's own leverage
                raise_cap = 50
                if hold_flags()['HOLD_ENABLED'] and user.get('hold_enabled', True) and                         _hold_user_allowed(user.get('id'), user.get('email')):
                    raise_cap = max(hold_guard.HOLD_LEVERAGE, int(math.ceil(original_leverage)))
                leverage = min(leverage, raise_cap)
                
                if leverage > original_leverage:
                    self.logger.warning(
                        f"   ⚠️ Leverage increased to fit Kraken margin requirements: "
                        f"{original_leverage}x → {leverage}x (manual trades or margin usage detected)"
                    )
            
            self.logger.info(f"   💰 Equity: ${equity:,.2f}")
            self.logger.info(f"   🎯 Risk: ${risk_amount:,.2f} ({risk_pct*100:.2f}%)")
            self.logger.info(f"   📐 Position: {quantity} units @ {leverage}x leverage")
            self.logger.info(f"   💵 Position value: ${position_value:,.2f}, Margin needed: ${position_value/leverage:,.2f}")
            
            # ==================== SET LEVERAGE ====================
            try:
                exchange.set_leverage(int(leverage), kraken_symbol)
                self.logger.info(f"   ⚙️ Leverage set to {int(leverage)}x")
            except Exception as e:
                self.logger.warning(f"   ⚠️ Could not set leverage: {e}")
            
            # ==================== EXECUTE 3-ORDER BRACKET WITH RETRY ====================

            side = action.lower()  # 'buy' or 'sell'
            exit_side = 'sell' if side == 'buy' else 'buy'
            user_email = user.get('email', 'unknown')
            user_api_key = user.get('api_key', 'unknown')

            # Resolve signal DB ID early (needed for recovery if bracket fails)
            signal_db_id = None
            try:
                async with self.db_pool.acquire() as conn:
                    signal_db_id = await conn.fetchval(
                        "SELECT id FROM signals WHERE signal_id = $1",
                        signal.get('signal_id')
                    )
            except Exception as e:
                self.logger.warning(f"   ⚠️ Could not resolve signal DB ID: {e}")

            # 1. Entry order (market) - WITH RETRY
            self.logger.info(f"   📝 Placing entry order...")
            entry_order = await place_entry_order_with_retry(
                exchange=exchange,
                symbol=kraken_symbol,
                side=side,
                quantity=quantity,
                user_email=user_email,
                user_api_key=user_api_key,
                confirm_position_fn=lambda: self._position_is_open(exchange, kraken_symbol),
            )
            
            if not entry_order:
                self.logger.error(f"   ❌ Entry order FAILED after all retries - ABORTING TRADE")
                await notify_entry_failed(
                    user_email=user_email,
                    user_api_key=user_api_key,
                    symbol=kraken_symbol,
                    side=side,
                    quantity=quantity,
                    error="All retry attempts exhausted"
                )
                await log_error_to_db(
                    self.db_pool,
                    user_api_key,
                    "ENTRY_ORDER_FAILED",
                    "Entry order failed after all retries",
                    {"symbol": kraken_symbol, "side": side, "quantity": quantity}
                )
                return False
            
            stage = 'entry_sent'
            self.logger.info(f"   ✅ Entry: {entry_order['id']}")
            
            # Confirm the entry fill is registered on the exchange BEFORE placing
            # reduce-only protective orders. Submitting a reduce-only TP/SL before
            # the opening fill is registered makes Kraken reject it ("would not
            # reduce position") — the race that briefly left positions unprotected.
            # Poll the actual position instead of blindly sleeping.
            position_confirmed, confirmed_contracts, confirmed_fill_price = await self._wait_for_position(
                exchange=exchange,
                symbol=kraken_symbol,
                entry_side=side,
            )
            if position_confirmed and confirmed_contracts and confirmed_contracts > 0:
                bracket_qty = float(exchange.amount_to_precision(kraken_symbol, confirmed_contracts))
            else:
                bracket_qty = quantity
            if position_confirmed:
                self.logger.info(f"   📊 Position confirmed: {confirmed_contracts} contracts @ {confirmed_fill_price}")
                if confirmed_contracts and confirmed_contracts + 1e-9 < quantity:
                    self.logger.warning(
                        f"   ⚠️ Partial fill: confirmed {confirmed_contracts} < requested {quantity}; "
                        f"bracket sized to {bracket_qty}"
                    )
            else:
                # Couldn't confirm. Proceed best-effort: a bracket rejection will
                # trigger the emergency-close / needs_recovery safety net rather
                # than leave a real-but-unconfirmed position silently unprotected.
                self.logger.critical(
                    "   🚨 Entry fill not confirmed within timeout — proceeding; "
                    "bracket failure will trigger emergency close / guardian recovery"
                )
            
            # 2. Stop-loss order (stop, reduce-only) - WITH RETRY. SL FIRST (I6).
            self.logger.info(f"   📝 Placing stop-loss order...")
            sl_price = float(exchange.price_to_precision(kraken_symbol, stop_loss))
            sl_order = await place_sl_order_with_retry(
                exchange=exchange,
                symbol=kraken_symbol,
                exit_side=exit_side,
                quantity=bracket_qty,
                sl_price=sl_price,
                user_email=user_email,
                user_api_key=user_api_key
            )

            if sl_order is None:
                self.logger.error(f"   ❌ SL order FAILED - ABORTING TRADE!")
                # Emergency close the entry position (records needs_recovery if the close fails)
                sl_close_outcome = {}
                closed = await self._emergency_close_position(
                    exchange, kraken_symbol, exit_side, bracket_qty,
                    user_email, user_api_key, entry_order['id'],
                    reason="SL order failed after all retries",
                    user_id=user['id'],
                    signal_db_id=signal_db_id,
                    signal_symbol=api_symbol,
                    side=action.upper(),
                    leverage=leverage,
                    entry_fill_price=entry_price,
                    target_tp=take_profit,
                    target_sl=stop_loss,
                    outcome=sl_close_outcome,
                )
                # CA-B7-1 + QC round 2: flat reads prove a close only after a close order was SENT (as in the TP
                # branch). A "success" resting on flat reads alone may be false-empty reads of a live, SL-less
                # position, so it always gets a needs_recovery row; the guardian retires it once flat persists.
                if closed and not (sl_close_outcome.get('sent')
                                   and await self._verified_flat(exchange, kraken_symbol)):
                    await self._record_unprotected_position(
                        user_id=user['id'], user_api_key=user_api_key, signal_db_id=signal_db_id,
                        entry_order_id=entry_order['id'], signal_symbol=api_symbol,
                        kraken_symbol=kraken_symbol, side=action.upper(), quantity=bracket_qty,
                        leverage=leverage, entry_fill_price=entry_price, target_tp=take_profit,
                        target_sl=stop_loss, reason='SL_FAILED_CLOSE_UNVERIFIED',
                    )
                stage = 'done'
                return False
            self.logger.info(f"   ✅ SL @ ${sl_price}: {sl_order['id']}")

            # 3. Take-profit order (limit, reduce-only) - WITH RETRY
            self.logger.info(f"   📝 Placing take-profit order...")
            tp_price = float(exchange.price_to_precision(kraken_symbol, take_profit))
            tp_order = await place_tp_order_with_retry(
                exchange=exchange,
                symbol=kraken_symbol,
                exit_side=exit_side,
                quantity=bracket_qty,
                tp_price=tp_price,
                user_email=user_email,
                user_api_key=user_api_key
            )

            if tp_order is not None:
                self.logger.info(f"   ✅ TP @ ${tp_price}: {tp_order['id']}")
            elif follower_guard.guardian_mode(GUARDIAN_MODES) == 'enforce':
                # Keep the SL-protected position; the enforce-mode guardian re-places the TP.
                self.logger.error(f"   ❌ TP order FAILED - keeping the position (SL live, guardian re-places TP)")
                await log_error_to_db(
                    self.db_pool, user_api_key, "TP_PLACE_FAILED",
                    "TP order failed after all retries; SL live, position kept for the guardian",
                    {"symbol": kraken_symbol, "sl_order_id": str(sl_order['id']), "tp_price": tp_price}
                )
                await notify_admin(
                    title="TP_PLACE_FAILED (Kraken follower)",
                    details={
                        "User": user_email,
                        "Symbol": kraken_symbol,
                        "SL Order": str(sl_order['id']),
                        "TP Price": tp_price,
                        "Action": "Position kept with its SL; guardian (enforce) re-places the TP",
                    },
                    level="warning"
                )
            else:
                # Close FIRST while the SL is live (R3-M1); cancel the SL only once flat is verified.
                self.logger.error(f"   ❌ TP order FAILED - closing while the SL stays live")
                sl_oid = str(sl_order['id'])
                close_outcome = {}
                closed = await self._emergency_close_position(
                    exchange, kraken_symbol, exit_side, bracket_qty,
                    user_email, user_api_key, entry_order['id'],
                    reason="TP order failed after all retries",
                    user_id=user['id'],
                    signal_db_id=signal_db_id,
                    signal_symbol=api_symbol,
                    side=action.upper(),
                    leverage=leverage,
                    entry_fill_price=entry_price,
                    target_tp=take_profit,
                    target_sl=stop_loss,
                    sl_order_id=sl_oid,
                    outcome=close_outcome,
                )
                # QC correctness-followers-2: flat reads prove a close only after a close order was SENT. A
                # "success" that rests on flat reads alone (no order sent) may be false-empty reads of a live
                # position; its SL is kept and a needs_recovery row carries the SL id.
                if closed and close_outcome.get('sent') and await self._verified_flat(exchange, kraken_symbol):
                    if not await self._cancel_order_verified(exchange, sl_oid, kraken_symbol):
                        await self._record_unprotected_position(
                            user_id=user['id'], user_api_key=user_api_key, signal_db_id=signal_db_id,
                            entry_order_id=entry_order['id'], signal_symbol=api_symbol,
                            kraken_symbol=kraken_symbol, side=action.upper(), quantity=bracket_qty,
                            leverage=leverage, entry_fill_price=entry_price, target_tp=take_profit,
                            target_sl=stop_loss, reason='LEFTOVER_SL_CANCEL_FAILED', sl_order_id=sl_oid,
                        )
                elif closed:
                    await self._record_unprotected_position(
                        user_id=user['id'], user_api_key=user_api_key, signal_db_id=signal_db_id,
                        entry_order_id=entry_order['id'], signal_symbol=api_symbol,
                        kraken_symbol=kraken_symbol, side=action.upper(), quantity=bracket_qty,
                        leverage=leverage, entry_fill_price=entry_price, target_tp=take_profit,
                        target_sl=stop_loss, reason='TP_FAILED_CLOSE_UNVERIFIED', sl_order_id=sl_oid,
                    )
                stage = 'done'
                return False

            # ==================== RECORD OPEN POSITION ====================
            # Entry fill price (may differ from signal due to slippage). Use the
            # confirmed position's entry price; krakenfutures has no fetch_order,
            # so fall back to the signal price when the position wasn't confirmed.
            if position_confirmed and confirmed_fill_price:
                entry_fill_price = confirmed_fill_price
                self.logger.info(f"   📊 Entry fill price: {entry_fill_price}")
            else:
                entry_fill_price = entry_price  # signal price fallback
            
            # Save to open_positions table. CA-B7-2: the INSERT runs in its own try, separate from the
            # billing_cycle_start UPDATE below, so a billing-only failure never claims the row is missing.
            # Use consistent UTC timestamp for both position and billing cycle
            position_opened_at = datetime.utcnow()
            position_recorded = False
            try:
                async with self.db_pool.acquire() as conn:
                    # signal_db_id already resolved earlier (before bracket placement)
                    await conn.execute("""
                        INSERT INTO open_positions 
                        (user_id, signal_id, entry_order_id, tp_order_id, sl_order_id,
                         symbol, kraken_symbol, side, quantity, leverage,
                         entry_fill_price, target_tp, target_sl, opened_at, status)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                    """, 
                        user['id'],
                        signal_db_id,
                        entry_order['id'],
                        tp_order['id'] if tp_order else None,
                        sl_order['id'] if sl_order else None,
                        signal['symbol'],  # BTC/USDT format
                        kraken_symbol,  # PF_XBTUSD format
                        action.upper(),  # BUY or SELL
                        bracket_qty,
                        leverage,
                        entry_fill_price,
                        tp_price,
                        sl_price,
                        position_opened_at,
                        'open'
                    )
                position_recorded = True
                self.logger.info(f"   📝 Open position recorded in database")
            except Exception as e:
                self.logger.error(f"   ⚠️ Failed to record position (trade still placed): {e}")
                await log_error_to_db(
                    self.db_pool, user_api_key, "POSITION_RECORD_FAILED",
                    str(e)[:200],
                    {"symbol": kraken_symbol, "entry_order_id": str(entry_order['id']),
                     "sl_order_id": str(sl_order['id']), "tp_order_id": str(tp_order['id']) if tp_order else None}
                )
                await notify_admin(
                    title="POSITION_RECORD_FAILED (Kraken follower)",
                    details={
                        "User": user_email,
                        "Symbol": kraken_symbol,
                        "Entry Order": str(entry_order['id']),
                        "SL Order": str(sl_order['id']),
                        "TP Order": str(tp_order['id']) if tp_order else "none",
                        "Error": str(e)[:300],
                        "Impact": "Position keeps its SL/TP but has no open_positions row",
                    },
                    level="error"
                )

            if position_recorded:
                await self._late_close_check(user, signal_db_id, user_api_key)
                # Start billing cycle if not started (first trade OPEN)
                # Use position's opened_at to ensure the trade is included in the cycle
                try:
                    async with self.db_pool.acquire() as conn:
                        await conn.execute("""
                            UPDATE follower_users SET 
                                billing_cycle_start = $2
                            WHERE id = $1 AND billing_cycle_start IS NULL
                        """, user['id'], position_opened_at)
                except Exception as e:
                    self.logger.error(f"   ⚠️ Failed to start the billing cycle (position recorded): {e}")
                    await log_error_to_db(
                        self.db_pool, user_api_key, "BILLING_CYCLE_START_FAILED",
                        str(e)[:200], {"function": "execute_trade", "user_id": user['id'], "symbol": kraken_symbol}
                    )
            
            stage = 'done'
            self.logger.info(f"   🎉 {user_short}: Trade executed successfully!")
            
            return True
            
        except ccxt.InsufficientFunds as e:
            self.logger.error(f"   ❌ {user_short}: Insufficient funds - {str(e)[:100]}")
            await log_error_to_db(
                self.db_pool, user_api_key, "INSUFFICIENT_FUNDS",
                str(e)[:200], {"symbol": kraken_symbol, "side": action, "function": "execute_trade"}
            )
            if stage == 'entry_sent':
                await self._post_entry_exception(e, exchange, user, signal, kraken_symbol, entry_order,
                                                 bracket_qty or quantity, leverage, signal_db_id, sl_order, tp_order)
            return False
            
        except ccxt.InvalidOrder as e:
            self.logger.error(f"   ❌ {user_short}: Invalid order - {str(e)[:100]}")
            await log_error_to_db(
                self.db_pool, user_api_key, "INVALID_ORDER",
                str(e)[:200], {"symbol": kraken_symbol, "side": action, "function": "execute_trade"}
            )
            if stage == 'entry_sent':
                await self._post_entry_exception(e, exchange, user, signal, kraken_symbol, entry_order,
                                                 bracket_qty or quantity, leverage, signal_db_id, sl_order, tp_order)
            return False
            
        except ccxt.AuthenticationError as e:
            self.logger.error(f"   ❌ {user_short}: Auth failed - credentials may be invalid")
            await log_error_to_db(
                self.db_pool, user_api_key, "AUTH_ERROR",
                "Kraken API authentication failed - credentials may be invalid",
                {"function": "execute_trade"}
            )
            if stage == 'entry_sent':
                await self._post_entry_exception(e, exchange, user, signal, kraken_symbol, entry_order,
                                                 bracket_qty or quantity, leverage, signal_db_id, sl_order, tp_order)
            # Remove from cache so it re-authenticates next time
            if user_api_key in self.active_exchanges:
                del self.active_exchanges[user_api_key]
            return False
            
        except Exception as e:
            self.logger.error(f"   ❌ {user_short}: Error - {type(e).__name__}: {str(e)[:100]}")
            await log_error_to_db(
                self.db_pool, user_api_key, f"TRADE_EXECUTION_ERROR",
                str(e)[:200], {"symbol": kraken_symbol, "side": action, "error_type": type(e).__name__, "function": "execute_trade"}
            )
            if stage == 'entry_sent':
                await self._post_entry_exception(e, exchange, user, signal, kraken_symbol, entry_order,
                                                 bracket_qty or quantity, leverage, signal_db_id, sl_order, tp_order)
            return False
    
    async def _late_close_check(self, user: Dict, signal_db_id, api_key: str):
        """Review M1/M3: the master may have CLOSEd this trade between our delivery check and the row insert, in which
        case broadcast-close matched nothing. Queue the close job for the row we just wrote. Never raises."""
        if not signal_db_id:
            return
        try:
            async with self.db_pool.acquire() as conn:
                res = await conn.execute(SQL_LATE_CLOSE_JOB, user['id'], signal_db_id)
            if str(res).split()[-1].isdigit() and int(str(res).split()[-1]) > 0:
                await log_error_to_db(self.db_pool, api_key, "LATE_ENTRY_AFTER_CLOSE",
                                      "position opened after the master's CLOSE; close job queued",
                                      {"signal_db_id": signal_db_id, "user_id": user['id']})
                await notify_admin(title="LATE_ENTRY_AFTER_CLOSE (Kraken follower)",
                                   details={"User ID": user['id'], "Signal": signal_db_id,
                                            "Action": "close job queued"}, level="warning")
        except Exception as e:
            self.logger.error(f"   ⚠️ late-close check failed: {e}")
            await log_error_to_db(self.db_pool, api_key, "LATE_CLOSE_CHECK_FAILED", str(e)[:200],
                                  {"signal_db_id": signal_db_id})

    # ==================== BNB HOLD ENTRY (T1LIVE-7) ====================

    async def _execute_hold_for_user(self, item: Dict):
        """One hold delivery for one user (the hold twin of _execute_signal_for_user). Never raises."""
        user_short = str(item.get('api_key') or '')[:15] + "..."
        try:
            user = {'id': item['user_id'], 'api_key': item['api_key'], 'email': item.get('email'),
                    'kraken_api_key_encrypted': item['kraken_api_key_encrypted'],
                    'kraken_api_secret_encrypted': item['kraken_api_secret_encrypted'], 'hold_enabled': True}
            hold = {'delivery_id': item['delivery_id'], 'offer_ms': item.get('offer_ms'),
                    'signal_db_id': item.get('signal_db_id'), 'signal_id': item.get('signal_id'),
                    'master_trade_id': item.get('master_trade_id'), 'symbol': item.get('symbol'),
                    'ref_entry': item.get('entry_price'), 'stop_loss': item.get('stop_loss'),
                    'r_b': item.get('hold_r_b'), 'n2': item.get('hold_n2')}
            self.logger.info(f"✨ {user_short}: Hold offer found - BUY {hold['symbol']}")
            ok = await self.execute_hold_entry(user, hold)
            self.logger.info(f"{'✅' if ok else '⚠️'} {user_short}: hold entry {'executed' if ok else 'not executed'}")
        except Exception as e:
            self.logger.error(f"❌ {user_short}: Hold error - {e}")
            await log_error_to_db(self.db_pool, item.get('api_key', 'unknown'), "SIGNAL_PROCESSING_ERROR",
                                  str(e)[:200], {"signal_id": item.get('signal_id'),
                                                 "function": "_execute_hold_for_user"})

    async def execute_hold_entry(self, user: Dict, hold: Dict) -> bool:
        """Open the BNB hold for one follower: market entry -> _wait_for_position -> stop-market SL sized to the
        fill, NO TP, row kind='hold'. Refused (False, nothing sent) when the service switch is off, PF_BNBUSD was not
        found, the user is off the allowlist or has an execution in flight (the delivery then stays open and retries
        next cycle). Runs under the user's in-flight token."""
        if not hold_flags()['HOLD_ENABLED'] or self.hold_available is not True:
            return False
        if not _hold_user_allowed(user.get('id'), user.get('email')) or not user.get('hold_enabled', True):
            return False
        if follower_guard.is_inflight(user['id']):
            self.logger.warning("   ⏭️ user has an execution in flight - hold entry deferred")
            return False
        tok = follower_guard.mark(user['id'])
        try:
            current, why = await self._with_current_keys(user)
            if current is not None:
                return await self._execute_hold_locked(current, hold)
        finally:
            follower_guard.clear(user['id'], tok)
        return await self._entry_deferred(user, why, 'execute_hold_entry')

    async def _hold_refuse(self, user, hold, code, detail='', ack=True):
        """A refusal. ack=True (default) = definitive: the delivery is acknowledged so it is not retried (and alarmed)
        every 10 s for 15 min; ack=False = an unreadable state: it stays open for the next cycle."""
        self.logger.warning(f"   ⏭️ {user['api_key'][:15]}...: hold refused - {code} {detail}")
        if ack and hold.get('delivery_id'):
            try:
                await self.acknowledge_signal(hold['delivery_id'])
            except Exception as e:
                self.logger.error(f"   ⚠️ could not acknowledge the refused hold delivery: {e}")
        await log_error_to_db(self.db_pool, user['api_key'], code, f"{code} {detail}"[:200],
                              {"master_trade_id": hold.get('master_trade_id'), "function": "execute_hold_entry"})
        return False

    async def _execute_hold_locked(self, user: Dict, hold: Dict) -> bool:
        user_api_key = user['api_key']
        user_short = user_api_key[:15] + "..."
        user_email = user.get('email', 'unknown')
        delivery_id, mtid = hold.get('delivery_id'), hold.get('master_trade_id')
        api_symbol = hold.get('symbol') or HOLD_SYMBOL_API
        kraken_symbol = SYMBOL_MAP.get(HOLD_SYMBOL_API)
        if api_symbol != HOLD_SYMBOL_API or not kraken_symbol or not hold_guard.is_master_trade_id(mtid):
            return await self._hold_refuse(user, hold, 'HOLD_BAD_DELIVERY')

        # Reads that decide whether the entry may happen AT ALL. A read error leaves the delivery open (retried next
        # cycle, still inside its 15 min window); a definitive "no" acknowledges it.
        now_ms = int(time.time() * 1000)
        try:
            async with self.db_pool.acquire() as conn:
                closed = await conn.fetchval(SQL_HOLD_CLOSED, mtid)
                sat_out = await conn.fetchval(SQL_HOLD_SITOUT, user['id'], mtid)
                same_leader = await conn.fetchval(SQL_HOLD_SAME_LEADER, user['id'], hold.get('signal_db_id'))
        except Exception as e:
            await self._hold_refuse(user, hold, 'HOLD_SKIPPED_READ_ERROR', str(e)[:100], ack=False)
            return False
        refusal = None
        if closed:
            refusal = 'HOLD_ALREADY_CLOSED'
        elif sat_out:
            refusal = 'HOLD_SAT_OUT'
        elif same_leader:
            refusal = 'HOLD_DUPLICATE_LEADER_TRADE'
        elif not hold_guard.offer_is_fresh(hold.get('offer_ms'), now_ms):
            refusal = 'HOLD_OFFER_STALE'
        if refusal:
            return await self._hold_refuse(user, hold, refusal)

        # ---- every read-only check FIRST (audit 5): a refusal here costs nothing and an unreadable state keeps the
        # delivery open for the next cycle (inside its 15 min window); a DEFINITIVE refusal acknowledges it.
        stage = 'pre_entry'
        exchange = None
        entry_order = sl_order = None
        bracket_qty = quantity = None
        pre_row_id = None
        lev = hold_guard.HOLD_LEVERAGE
        signal_db_id = hold.get('signal_db_id')
        signal = {'symbol': api_symbol, 'action': 'BUY', 'entry_price': hold.get('ref_entry'),
                  'stop_loss': hold.get('stop_loss'), 'take_profit': None}
        try:
            try:
                exchange = self.get_or_create_exchange(user)
            except ValueError as cred_error:
                await log_error_to_db(self.db_pool, user_api_key, "CREDENTIALS_NOT_FOUND", str(cred_error),
                                      {"function": "execute_hold_entry", "master_trade_id": mtid})
                return False
            try:
                market = exchange.market(kraken_symbol)
                lot = float(market['precision']['amount'])
            except Exception as e:
                return await self._hold_refuse(user, hold, 'HOLD_MARKET_UNKNOWN', str(e)[:100])

            has_open, reason = await self.check_any_open_positions_or_orders(
                exchange, user_short, user_id=user['id'], signal_id=hold.get('signal_id'), strategy='hold')
            if has_open:
                self.logger.warning(f"   ⏭️ {user_short}: SKIPPING HOLD - {reason}")
                if delivery_id and not any(k in str(reason) for k in ('failed', 'error')):
                    await self.acknowledge_signal(delivery_id)          # a real block: do not retry every cycle
                return False

            equity = await self.get_user_equity(exchange)
            if equity <= 0:
                return await self._hold_refuse(user, hold, 'HOLD_NO_EQUITY')
            try:
                balance = await asyncio.to_thread(exchange.fetch_balance)
                free = _free_margin(balance)
                ticker = await asyncio.to_thread(exchange.fetch_ticker, kraken_symbol)
            except Exception as e:
                return await self._hold_refuse(user, hold, 'HOLD_READ_ERROR', f"{type(e).__name__}: {str(e)[:100]}",
                                               ack=False)
            mark = _mark_price(ticker)
            if mark is None:
                return await self._hold_refuse(user, hold, 'HOLD_MARK_UNKNOWN', ack=False)
            size = hold_guard.size_hold(equity, mark, hold.get('ref_entry'), hold.get('stop_loss'), hold.get('r_b'),
                                        hold.get('n2'), lot, free)
            if not size.ok:
                if size.reason == hold_guard.HOLD_MARGIN_SKIP:
                    await notify_admin(title="HOLD_MARGIN_SKIP (Kraken follower)",
                                       details={"User": user_email, "Detail": size.detail}, level="warning")
                return await self._hold_refuse(user, hold, size.reason, size.detail)
            quantity = float(exchange.amount_to_precision(kraken_symbol, size.qty))
            if quantity <= 0:
                return await self._hold_refuse(user, hold, hold_guard.HOLD_SIZE_ZERO)
            stop_loss = float(hold['stop_loss'])
            lev = size.leverage
            self.logger.info(f"   💰 Equity: ${equity:,.2f}  hold {quantity} @ mark {mark} stop {stop_loss} "
                             f"({lev}x{', shrunk to margin' if size.shrunk else ''})")

            # Leverage is chosen from the stop distance (liquidation must sit beyond the stop), at most 10x, and
            # NEVER raised: if it cannot be set, no entry (the account's preference could be higher)
            try:
                await asyncio.to_thread(exchange.set_leverage, lev, kraken_symbol)
            except Exception as e:
                return await self._hold_refuse(user, hold, 'HOLD_LEVERAGE_SET_FAILED', str(e)[:100])

            # ---- the atomic acknowledge, IMMEDIATELY before the entry (a hold entry is never re-sent after it was
            # attempted; False = someone else already acknowledged it, e.g. broadcast-close)
            if delivery_id:
                if not await self.acknowledge_signal(delivery_id):
                    self.logger.warning(f"   ⏭️ {user_short}: hold delivery already acknowledged (executed or closed) "
                                        f"- not entering")
                    return False
                self.logger.info(f"   🔒 {user_short}: Hold delivery acknowledged (preventing re-execution)")

            # ---- the recovery row BEFORE the entry order (audit 4): a restart between the entry and the SL / row
            # leaves a needs_recovery hold row the guardian's recovery lane acts on (a naked position is closed at
            # market, a never-filled entry ends closed_manual). It also blocks a double entry and a re-offer.
            try:
                pre_row_id = await self._hold_exec_fetchval(
                    SQL_INSERT_HOLD_RECOVERY, user['id'], signal_db_id, 'pending-hold-entry', None, api_symbol,
                    kraken_symbol, 'BUY', quantity, float(lev), mark, stop_loss)
            except Exception as e:
                await log_error_to_db(self.db_pool, user_api_key, "HOLD_PRE_ROW_FAILED", str(e)[:200],
                                      {"master_trade_id": mtid})
                await notify_admin(title="HOLD_PRE_ROW_FAILED (Kraken follower)",
                                   details={"User": user_email, "Error": str(e)[:300],
                                            "Action": "no entry was sent"}, level="error")
                return False

            entry_order = await place_entry_order_with_retry(
                exchange=exchange, symbol=kraken_symbol, side='buy', quantity=quantity, user_email=user_email,
                user_api_key=user_api_key, confirm_position_fn=lambda: self._position_is_open(exchange, kraken_symbol))
            if not entry_order:
                await self._hold_exec_quiet(SQL_HOLD_ROW_CLOSE, pre_row_id)       # nothing was entered
                await log_error_to_db(self.db_pool, user_api_key, "HOLD_DELIVERY_ACKED_NO_ENTRY",
                                      "the hold delivery was acknowledged and no entry order was accepted; "
                                      "the never-filled recovery row does not block a re-offer",
                                      {"master_trade_id": mtid, "delivery_id": delivery_id})
                await notify_entry_failed(user_email=user_email, user_api_key=user_api_key, symbol=kraken_symbol,
                                          side='buy', quantity=quantity, error="All retry attempts exhausted (hold)")
                await log_error_to_db(self.db_pool, user_api_key, "ENTRY_ORDER_FAILED",
                                      "Hold entry order failed after all retries",
                                      {"symbol": kraken_symbol, "side": 'buy', "quantity": quantity})
                return False
            stage = 'entry_sent'
            self.logger.info(f"   ✅ Hold entry: {entry_order['id']}")

            confirmed, contracts, fill_price = await self._wait_for_position(
                exchange=exchange, symbol=kraken_symbol, entry_side='buy')
            if confirmed and contracts and contracts > 0:
                bracket_qty = float(exchange.amount_to_precision(kraken_symbol, contracts))
            else:
                bracket_qty = quantity
                self.logger.critical("   🚨 Hold entry fill not confirmed within timeout - proceeding; SL failure "
                                     "triggers the emergency close")
            entry_fill_price = fill_price if (confirmed and fill_price) else mark
            await self._hold_exec_quiet(SQL_HOLD_ROW_ENTRY, pre_row_id, str(entry_order['id']), bracket_qty,
                                        entry_fill_price)

            sl_price = float(exchange.price_to_precision(kraken_symbol, stop_loss))
            sl_order = await place_sl_order_with_retry(
                exchange=exchange, symbol=kraken_symbol, exit_side='sell', quantity=bracket_qty, sl_price=sl_price,
                user_email=user_email, user_api_key=user_api_key)
            if sl_order is None:
                self.logger.error("   ❌ Hold SL order FAILED - ABORTING (emergency close)")
                outcome = {}
                closed = await self._emergency_close_position(
                    exchange, kraken_symbol, 'sell', bracket_qty, user_email, user_api_key, entry_order['id'],
                    reason="Hold SL order failed after all retries", user_id=user['id'], signal_db_id=signal_db_id,
                    signal_symbol=api_symbol, side='BUY', leverage=lev, entry_fill_price=entry_fill_price,
                    target_tp=None, target_sl=stop_loss, outcome=outcome, kind='hold', skip_record=True)
                if closed and outcome.get('sent') and await self._verified_flat(exchange, kraken_symbol):
                    await self._hold_exec_quiet(SQL_HOLD_ROW_CLOSE, pre_row_id)
                # else: the row stays needs_recovery and the guardian's recovery lane finishes the job
                stage = 'done'
                return False
            self.logger.info(f"   ✅ Hold SL @ ${sl_price}: {sl_order['id']}")
            # the live stop is referenced by the recovery row IMMEDIATELY (a crash / failed promotion must never leave
            # a stop no row knows about: the recovery lane then cancels it with the row)
            await self._hold_exec_quiet(SQL_HOLD_ROW_SL, pre_row_id, str(sl_order['id']))

            opened_at = datetime.utcnow()
            try:
                await self._hold_exec(SQL_PROMOTE_HOLD_ROW, pre_row_id, str(entry_order['id']), str(sl_order['id']),
                                      bracket_qty, entry_fill_price, sl_price, float(lev))
            except Exception as e:
                # The position is open WITH its SL but the row cannot be promoted: close it at market, then cancel the
                # stop (audit M1). The row stays needs_recovery (guardian recovery) if the close cannot be verified.
                self.logger.error(f"   ⚠️ Failed to promote the hold row (trade placed): {e}")
                await log_error_to_db(self.db_pool, user_api_key, "POSITION_RECORD_FAILED", str(e)[:200],
                                      {"symbol": kraken_symbol, "entry_order_id": str(entry_order['id']),
                                       "sl_order_id": str(sl_order['id']), "kind": "hold"})
                await notify_admin(title="POSITION_RECORD_FAILED (Kraken follower hold)",
                                   details={"User": user_email, "Symbol": kraken_symbol,
                                            "Entry Order": str(entry_order['id']), "SL Order": str(sl_order['id']),
                                            "Error": str(e)[:300], "Action": "closing the hold at market"},
                                   level="error")
                outcome = {}
                closed = await self._emergency_close_position(
                    exchange, kraken_symbol, 'sell', bracket_qty, user_email, user_api_key, entry_order['id'],
                    reason="Hold row could not be recorded", user_id=user['id'], signal_db_id=signal_db_id,
                    signal_symbol=api_symbol, side='BUY', leverage=lev, entry_fill_price=entry_fill_price,
                    target_tp=None, target_sl=stop_loss, sl_order_id=str(sl_order['id']), outcome=outcome,
                    kind='hold', skip_record=True)
                if closed and outcome.get('sent') and await self._verified_flat(exchange, kraken_symbol):
                    if await self._cancel_order_verified(exchange, str(sl_order['id']), kraken_symbol):
                        await self._hold_exec_quiet(SQL_HOLD_ROW_CLOSE, pre_row_id)
                    # else: the row stays needs_recovery WITH the stop's id; the guardian cancels it with the row
                stage = 'done'
                return False
            await self._late_close_check(user, signal_db_id, user_api_key)
            try:
                async with self.db_pool.acquire() as conn:
                    await conn.execute("""
                        UPDATE follower_users SET
                            billing_cycle_start = $2
                        WHERE id = $1 AND billing_cycle_start IS NULL
                    """, user['id'], opened_at)
            except Exception as e:
                await log_error_to_db(self.db_pool, user_api_key, "BILLING_CYCLE_START_FAILED", str(e)[:200],
                                      {"function": "execute_hold_entry", "user_id": user['id']})
            stage = 'done'
            self.logger.info(f"   🎉 {user_short}: Hold entered")
            return True
        except Exception as e:
            self.logger.error(f"   ❌ {user_short}: Hold error - {type(e).__name__}: {str(e)[:100]}")
            await log_error_to_db(self.db_pool, user_api_key, "TRADE_EXECUTION_ERROR", str(e)[:200],
                                  {"symbol": kraken_symbol, "side": 'BUY', "error_type": type(e).__name__,
                                   "function": "execute_hold_entry"})
            if stage == 'entry_sent':
                await self._post_entry_exception(e, exchange, user, signal, kraken_symbol, entry_order,
                                                 bracket_qty or quantity, lev, signal_db_id,
                                                 sl_order, None, kind='hold', pre_row_id=pre_row_id)
            return False

    async def _hold_exec(self, sql, *args, tries=3):
        """One write with a short retry (the hold row bookkeeping must not be lost to a DB blip). Raises after the last."""
        last = None
        for attempt in range(tries):
            try:
                async with self.db_pool.acquire() as conn:
                    return await conn.execute(sql, *args)
            except Exception as e:
                last = e
                if attempt < tries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise last

    async def _hold_exec_fetchval(self, sql, *args, tries=3):
        last = None
        for attempt in range(tries):
            try:
                async with self.db_pool.acquire() as conn:
                    return await conn.fetchval(sql, *args)
            except Exception as e:
                last = e
                if attempt < tries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise last

    async def _hold_exec_quiet(self, sql, *args):
        """A best-effort row write: failure is logged, never raised (the recovery row already protects the position)."""
        try:
            await self._hold_exec(sql, *args)
        except Exception as e:
            self.logger.error(f"   ⚠️ hold row bookkeeping failed: {e}")

    async def _post_entry_exception(self, exc, exchange, user, signal, kraken_symbol, entry_order, quantity,
                                    leverage, signal_db_id, sl_order=None, tp_order=None, kind='t1', pre_row_id=None):
        """
        R3-H1: an exception after the entry was sent. Position open or unknown ->
        needs_recovery row carrying the signal levels, qty and every known leg id.
        Verified flat -> cancel the known service legs; a failed cancel -> a
        needs_recovery row with the leftover ids. Never raises.
        """
        try:
            reason = f"POST_ENTRY_EXCEPTION:{type(exc).__name__}"
            user_api_key = user.get('api_key', 'unknown')
            sl_oid = str(sl_order['id']) if sl_order else None
            tp_oid = str(tp_order['id']) if tp_order else None
            await log_error_to_db(
                self.db_pool, user_api_key, "POST_ENTRY_EXCEPTION", str(exc)[:200],
                {"symbol": kraken_symbol, "entry_order_id": str(entry_order['id']) if entry_order else None,
                 "sl_order_id": sl_oid, "tp_order_id": tp_oid, "error_type": type(exc).__name__}
            )
            record = dict(
                user_id=user['id'], user_api_key=user_api_key, signal_db_id=signal_db_id,
                entry_order_id=str(entry_order['id']) if entry_order else 'unknown',
                signal_symbol=signal.get('symbol'), kraken_symbol=kraken_symbol,
                side=str(signal.get('action') or '').upper(), quantity=quantity, leverage=leverage,
                entry_fill_price=float(signal['entry_price']),
                target_tp=float(signal['take_profit']) if kind != 'hold' else None,
                target_sl=float(signal['stop_loss']), kind=kind,
            )
            if not await self._verified_flat(exchange, kraken_symbol):
                self.logger.critical(f"   🚨 Post-entry exception with the position open or unknown - recording needs_recovery")
                if pre_row_id:                       # the hold's recovery row already carries it (no duplicate row)
                    await self._hold_exec_quiet(SQL_HOLD_ROW_ENTRY, pre_row_id,
                                                str(entry_order['id']) if entry_order else 'unknown', quantity,
                                                float(signal['entry_price']))
                    if sl_oid:
                        await self._hold_exec_quiet(SQL_HOLD_ROW_SL, pre_row_id, sl_oid)
                    return
                await self._record_unprotected_position(**record, reason=reason, sl_order_id=sl_oid, tp_order_id=tp_oid)
                return
            leftover_sl = sl_oid if (sl_oid and not await self._cancel_order_verified(exchange, sl_oid, kraken_symbol)) else None
            leftover_tp = tp_oid if (tp_oid and not await self._cancel_order_verified(exchange, tp_oid, kraken_symbol)) else None
            if leftover_sl or leftover_tp:
                if pre_row_id:
                    if leftover_sl:                  # the stop we could not cancel is referenced by the row
                        await self._hold_exec_quiet(SQL_HOLD_ROW_SL, pre_row_id, leftover_sl)
                    return                           # stays needs_recovery; the guardian cancels / closes
                await self._record_unprotected_position(**record, reason='POST_ENTRY_EXCEPTION_LEFTOVER',
                                                        sl_order_id=leftover_sl, tp_order_id=leftover_tp)
            elif pre_row_id:
                await self._hold_exec_quiet(SQL_HOLD_ROW_CLOSE, pre_row_id)       # flat and clean
        except Exception as e:
            self.logger.critical(f"   ❌ Post-entry exception handling failed: {e}")
            await notify_admin(
                title="POST_ENTRY_EXCEPTION handling failed (Kraken follower)",
                details={"User": user.get('email', 'unknown'), "Symbol": kraken_symbol, "Error": str(e)[:300]},
                level="error"
            )

    async def _verified_flat(self, exchange, symbol: str) -> bool:
        """Two symbol-matched position reads VERIFY_FLAT_GAP_S apart, both flat. Any read error -> False."""
        try:
            if await self._get_open_position(exchange, symbol) is not None:
                return False
            await asyncio.sleep(VERIFY_FLAT_GAP_S)
            return await self._get_open_position(exchange, symbol) is None
        except Exception as e:
            self.logger.warning(f"   ⚠️ Flat verification failed for {symbol}: {str(e)[:120]}")
            return False

    async def _cancel_order_verified(self, exchange, order_id, symbol: str) -> bool:
        """Cancel one order (up to CANCEL_VERIFY_ATTEMPTS). OrderNotFound counts as done."""
        for attempt in range(1, CANCEL_VERIFY_ATTEMPTS + 1):
            try:
                await asyncio.to_thread(exchange.cancel_order, order_id, symbol)
                self.logger.info(f"   ✅ Cancelled order {order_id}")
                return True
            except ccxt.OrderNotFound:
                self.logger.info(f"   ✅ Order {order_id} already gone")
                return True
            except Exception as e:
                self.logger.warning(f"   ⚠️ Cancel {order_id} attempt {attempt}/{CANCEL_VERIFY_ATTEMPTS} failed: {str(e)[:120]}")
                if attempt < CANCEL_VERIFY_ATTEMPTS:
                    await asyncio.sleep(attempt)
        return False

    async def _get_open_position(self, exchange, symbol: str):
        """
        Return the live position dict for `symbol` (abs contracts > 0), or None if flat.

        krakenfutures' fetch_positions(symbols=[...]) filters on the *unified*
        symbol (e.g. 'ADA/USD:USD') and does NOT resolve native 'PF_' ids, so
        passing the PF_ symbol returns [] (verified against ccxt 4.5.x). We
        therefore fetch all positions and match client-side, mirroring
        position_monitor / position_guardian. The blocking ccxt call is offloaded
        with asyncio.to_thread so it does not stall the event loop / the rest of
        the gather() batch. Raises on API error so callers decide how to fail.
        """
        try:
            want_symbol = exchange.market(symbol)['symbol']  # unified, e.g. 'ADA/USD:USD'
        except Exception:
            want_symbol = None
        base = symbol.replace('PF_', '').replace('USD', '').upper()

        positions = await asyncio.to_thread(exchange.fetch_positions)
        for pos in positions or []:
            pos_symbol = str(pos.get('symbol') or '')
            if want_symbol:
                if pos_symbol != want_symbol:
                    continue
            elif base and base not in pos_symbol.upper():
                continue
            if abs(float(pos.get('contracts') or pos.get('contractSize') or 0)) > 0:
                return pos
        return None

    async def _position_is_open(self, exchange, symbol: str) -> bool:
        """
        Return True if the exchange currently reports a non-zero position for
        `symbol`. On error, assume open — it is safer to attempt a close than to
        skip a real one.
        """
        try:
            pos = await self._get_open_position(exchange, symbol)
            return pos is not None
        except Exception as e:
            self.logger.warning(f"   ⚠️ Could not check position state for {symbol}: {str(e)[:120]}")
            return True

    async def _wait_for_position(
        self,
        exchange,
        symbol: str,
        entry_side: str,
        timeout: float = 8.0,
        poll_interval: float = 1.0,
    ):
        """
        Wait until the exchange registers the just-opened position, so the
        reduce-only TP/SL aren't rejected for "no position to reduce" (the race
        that left positions briefly unprotected and crashed the recovery insert).

        A market entry on Kraken Futures normally registers in <2s; we poll up to
        `timeout`. Returns (confirmed: bool, contracts: float, entry_price | None).
        krakenfutures has no fetch_order, so the position itself is the only
        reliable confirmation signal.
        """
        want_side = 'long' if (entry_side or '').lower() == 'buy' else 'short'
        poll_interval = max(poll_interval, 0.1)
        max_attempts = max(1, int(timeout / poll_interval))

        for attempt in range(1, max_attempts + 1):
            try:
                pos = await self._get_open_position(exchange, symbol)
                if pos is not None:
                    pos_side = (pos.get('side') or '').lower()
                    if pos_side in (want_side, ''):
                        contracts = abs(float(pos.get('contracts') or pos.get('contractSize') or 0))
                        entry_px = None
                        try:
                            entry_px = float(pos.get('entryPrice') or 0) or None
                        except (TypeError, ValueError):
                            entry_px = None
                        self.logger.info(
                            f"   ✅ Position registered ({pos_side or 'n/a'} {contracts}) after {attempt} check(s)"
                        )
                        return True, contracts, entry_px
            except Exception as e:
                self.logger.warning(
                    f"   ⚠️ Position check failed (attempt {attempt}/{max_attempts}): {str(e)[:120]}"
                )

            if attempt < max_attempts:
                await asyncio.sleep(poll_interval)

        self.logger.error(f"   ❌ Position not confirmed for {symbol} after ~{timeout:.0f}s")
        return False, 0.0, None

    async def _emergency_close_position(
        self,
        exchange,
        symbol: str,
        exit_side: str,
        quantity: float,
        user_email: str,
        user_api_key: str,
        entry_order_id: str,
        reason: str,
        user_id: int = None,
        signal_db_id: int = None,
        signal_symbol: str = None,
        side: str = None,
        leverage: float = None,
        entry_fill_price: float = None,
        target_tp: float = None,
        target_sl: float = None,
        sl_order_id: str = None,
        tp_order_id: str = None,
        outcome: Optional[Dict] = None,
        kind: str = 't1',
        skip_record: bool = False,
    ):
        """
        Emergency market close when TP/SL placement fails.

        Returns True when a close order was accepted OR the symbol read flat. `outcome` (optional dict)
        receives 'sent': True only when a reduce-only close order was actually accepted (QC
        correctness-followers-2: a flat read alone is never proof of a close).

        Retries up to 5 times with exponential backoff (2s, 4s, 8s, 16s, 32s).
        If all retries fail, records an unprotected position in the DB (with any
        known service leg ids) so the position guardian can pick it up for recovery.
        """
        EMERGENCY_MAX_RETRIES = 5
        EMERGENCY_INITIAL_BACKOFF = 2.0

        self.logger.critical(f"   🚨🚨🚨 EMERGENCY CLOSE TRIGGERED 🚨🚨🚨")
        self.logger.critical(f"   Reason: {reason}")
        self.logger.critical(f"   Symbol: {symbol}, Side: {exit_side}, Qty: {quantity}")

        close_success = False
        close_sent = False
        close_order_id = None

        # If there's no live position (entry never filled, or it already closed),
        # a reduce-only market close is rejected for "no position to reduce".
        # Check first so we don't burn retries, and treat "already flat" as done.
        if not await self._position_is_open(exchange, symbol):
            self.logger.critical(f"   ✅ No open position for {symbol} — nothing to emergency-close")
            close_success = True

        for attempt in range(1, EMERGENCY_MAX_RETRIES + 1):
            if close_success:
                break
            try:
                close_order = exchange.create_order(
                    symbol=symbol,
                    type='market',
                    side=exit_side,
                    amount=quantity,
                    params={'reduceOnly': True}
                )
                close_order_id = close_order.get('id')
                close_success = True
                close_sent = True
                self.logger.critical(f"   ✅ EMERGENCY CLOSE SUCCESSFUL (attempt {attempt}/{EMERGENCY_MAX_RETRIES}): {close_order_id}")
                self.logger.critical(f"   Position closed at market - check for slippage!")
                break

            except Exception as e:
                self.logger.critical(f"   ❌ EMERGENCY CLOSE attempt {attempt}/{EMERGENCY_MAX_RETRIES} FAILED: {e}")
                # The position may simply not exist (yet/anymore); if flat, stop retrying.
                if not await self._position_is_open(exchange, symbol):
                    self.logger.critical(f"   ✅ Position now flat for {symbol} — treating as closed")
                    close_success = True
                    break
                if attempt < EMERGENCY_MAX_RETRIES:
                    backoff = EMERGENCY_INITIAL_BACKOFF * (2 ** (attempt - 1))
                    self.logger.critical(f"   ⏳ Retrying in {backoff:.0f}s...")
                    await asyncio.sleep(backoff)

        if not close_success and skip_record:
            self.logger.critical(f"   ❌❌❌ ALL {EMERGENCY_MAX_RETRIES} EMERGENCY CLOSE ATTEMPTS FAILED ❌❌❌ "
                                 f"(the caller's needs_recovery row already carries the position)")
        if not close_success and not skip_record:
            self.logger.critical(f"   ❌❌❌ ALL {EMERGENCY_MAX_RETRIES} EMERGENCY CLOSE ATTEMPTS FAILED ❌❌❌")
            self.logger.critical(f"   🚨 Recording unprotected position for guardian recovery")

            # Record unprotected position so the position guardian can recover it
            await self._record_unprotected_position(
                user_id=user_id,
                user_api_key=user_api_key,
                signal_db_id=signal_db_id,
                entry_order_id=entry_order_id,
                signal_symbol=signal_symbol,
                kraken_symbol=symbol,
                side=side,
                quantity=quantity,
                leverage=leverage,
                entry_fill_price=entry_fill_price,
                target_tp=target_tp,
                target_sl=target_sl,
                reason=reason,
                sl_order_id=sl_order_id,
                tp_order_id=tp_order_id,
                kind=kind,
            )

        if outcome is not None:
            outcome['sent'] = close_sent

        # Notify admin via email
        await notify_bracket_incomplete(
            user_email=user_email,
            user_api_key=user_api_key,
            symbol=symbol,
            entry_order_id=entry_order_id,
            tp_placed=tp_order_id is not None,
            sl_placed=sl_order_id is not None,
            error=f"{reason} - Emergency close {'SUCCESSFUL' if close_success else f'FAILED after {EMERGENCY_MAX_RETRIES} attempts - GUARDIAN RECOVERY PENDING'}",
            close_outcome='closed' if close_sent else ('flat' if close_success else 'failed'),
        )

        # Log to database
        await log_error_to_db(
            self.db_pool,
            user_api_key,
            "EMERGENCY_CLOSE" if close_success else "EMERGENCY_CLOSE_FAILED",   # QC voice-19: distinct failure row
            f"{reason}. Close: {'OK' if close_success else f'FAILED after {EMERGENCY_MAX_RETRIES} attempts'}",
            {
                "symbol": symbol,
                "entry_order_id": entry_order_id,
                "close_order_id": close_order_id,
                "close_success": close_success,
                "attempts": EMERGENCY_MAX_RETRIES,
            }
        )

        return close_success

    async def _record_unprotected_position(
        self,
        user_id: int,
        user_api_key: str,
        signal_db_id: int,
        entry_order_id: str,
        signal_symbol: str,
        kraken_symbol: str,
        side: str,
        quantity: float,
        leverage: float = None,
        entry_fill_price: float = None,
        target_tp: float = None,
        target_sl: float = None,
        reason: str = None,
        sl_order_id: str = None,
        tp_order_id: str = None,
        kind: str = 't1',
    ):
        """
        Record an unprotected position in the DB with status='needs_recovery'.

        This creates visibility for the position guardian to pick up. Known
        service leg ids are stored (the defaults write NULL exactly as before) so
        the guardian can cancel or keep them. An INSERT failure is escalated as
        NEEDS_RECOVERY_RECORD_FAILED: the position would otherwise be invisible.
        """
        if not user_id:
            self.logger.error("Cannot record unprotected position: missing user_id")
            await notify_admin(
                title="NEEDS_RECOVERY_RECORD_FAILED (Kraken follower)",
                details={"Symbol": kraken_symbol, "Reason": reason, "Error": "missing user_id"},
                level="error"
            )
            return

        try:
            # target_tp / target_sl are NOT NULL on open_positions. In enforce mode
            # the guardian re-brackets needs_recovery rows at these levels (legacy and
            # shadow close them at market); the constraint must be satisfied — otherwise this insert
            # throws and a live, unprotected position is left untracked (exactly
            # the failure mode this safety net exists to prevent). Fall back to the
            # entry fill price if the signal targets weren't supplied so the insert
            # can never fail on these columns.
            fallback_price = entry_fill_price or 0.0
            tp_value = target_tp if target_tp is not None else fallback_price
            sl_value = target_sl if target_sl is not None else fallback_price
            async with self.db_pool.acquire() as conn:
              if kind == 'hold':
                # a hold has no TP: target_tp stays NULL (never the entry-price fallback), kind='hold'
                await conn.execute(SQL_INSERT_HOLD_RECOVERY, user_id, signal_db_id, entry_order_id, sl_order_id,
                                   signal_symbol or kraken_symbol, kraken_symbol,
                                   side.upper() if side else 'UNKNOWN', quantity, leverage or 1.0,
                                   entry_fill_price or 0.0, sl_value)
                self.logger.critical(f"   📝 Unprotected hold recorded (status='needs_recovery') for guardian")
              else:
                await conn.execute("""
                    INSERT INTO open_positions
                    (user_id, signal_id, entry_order_id, tp_order_id, sl_order_id,
                     symbol, kraken_symbol, side, quantity, leverage,
                     entry_fill_price, target_tp, target_sl, opened_at, status)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, NOW(), 'needs_recovery')
                """,
                    user_id,
                    signal_db_id,
                    entry_order_id,
                    tp_order_id,
                    sl_order_id,
                    signal_symbol or kraken_symbol,
                    kraken_symbol,
                    side.upper() if side else 'UNKNOWN',
                    quantity,
                    leverage or 1.0,
                    entry_fill_price or 0.0,
                    tp_value,
                    sl_value,
                )
                self.logger.critical(f"   📝 Unprotected position recorded (status='needs_recovery') for guardian")
        except Exception as e:
            self.logger.error(f"   ❌ Failed to record unprotected position: {e}")
            await notify_admin(
                title="NEEDS_RECOVERY_RECORD_FAILED (Kraken follower)",
                details={
                    "User ID": user_id,
                    "Symbol": kraken_symbol,
                    "Reason": reason,
                    "SL Order": sl_order_id or "none",
                    "TP Order": tp_order_id or "none",
                    "Error": str(e)[:300],
                    "Action Required": "Position may be open with no row - check the account manually",
                },
                level="error"
            )
            return
        await log_error_to_db(
            self.db_pool, user_api_key, "NEEDS_RECOVERY_RECORDED", reason or "needs_recovery",
            {"symbol": kraken_symbol, "sl_order_id": sl_order_id, "tp_order_id": tp_order_id}
        )
        await notify_admin(
            title="Position recorded for guardian recovery (Kraken follower)",
            details={
                "User ID": user_id,
                "Symbol": kraken_symbol,
                "Reason": reason,
                "SL Order": sl_order_id or "none",
                "TP Order": tp_order_id or "none",
            },
            level="error"
        )
    
    # ==================== MASTER CLOSE JOBS (spec 19.6 / 19.7 / 19.8) ====================

    async def process_close_jobs(self) -> int:
        """Run every pending/deferred close job once, CLOSE_JOB_BATCH per asyncio.gather batch; called each loop
        cycle BEFORE new signals. CLOSE_JOBS_ENABLED=0 -> nothing at all (the endpoint still records the closes
        and their jobs, so setting it back to 1 runs the backlog; jobs past 24 h then expire). Returns the job count."""
        if not close_flags()['CLOSE_JOBS_ENABLED']:
            return 0
        try:                                   # T1LIVE-7: the late-entry sweep (never blocks the jobs below)
            async with self.db_pool.acquire() as conn:
                res = await conn.execute(SQL_LATE_CLOSE_SWEEP)
            n = str(res).split()[-1]
            if n.isdigit() and int(n) > 0:
                await log_error_to_db(self.db_pool, 'system', "LATE_ENTRY_AFTER_CLOSE",
                                      f"{n} position(s) of already-closed trades got a close job", {"count": int(n)})
        except Exception as e:
            self.logger.error(f"   ⚠️ late-close sweep failed: {close_guard.redact_text(str(e))[:150]}")
        async with self.db_pool.acquire() as conn:
            jobs = [dict(r) for r in await conn.fetch(SQL_CLOSE_JOBS_DUE)]
        if not jobs:
            return 0
        self.logger.info(f"🧾 {len(jobs)} master close job(s) due")
        for i in range(0, len(jobs), CLOSE_JOB_BATCH):
            await asyncio.gather(*[self._run_close_job(j) for j in jobs[i:i + CLOSE_JOB_BATCH]],
                                 return_exceptions=True)
        return len(jobs)

    async def _run_close_job(self, job: Dict):
        """Gates in order: 24 h expiry -> CLOSE_SKIP_INACTIVE_USERS policy -> user in flight (skip, retry next
        cycle) -> execute_close under the user's in-flight token (the guardian and execute_trade yield to it).
        Never raises: an error leaves the job pending with attempts + 1."""
        uid, pid, mtid = job.get('user_id'), job.get('position_id'), job.get('master_trade_id')
        try:
            created = job.get('created_at')
            if created is not None and getattr(created, 'tzinfo', None) is not None:
                created = created.astimezone(timezone.utc).replace(tzinfo=None)
            age_s = (_utcnow() - created).total_seconds() if created is not None else 0.0
            if age_s > close_guard.CLOSE_JOB_MAX_AGE_S:
                await self._close_job_set(job, 'expired', error='older than %ds; the position keeps its SL/TP'
                                          % close_guard.CLOSE_JOB_MAX_AGE_S)
                await self._close_alarm(job, close_guard.EV_JOB_EXPIRED, 'critical', {'age_s': round(age_s)},
                                        email=True)
                return
            if close_flags()['CLOSE_SKIP_INACTIVE_USERS'] and not _user_is_active(job):
                await self._close_job_set(job, 'skipped', error='inactive user (CLOSE_SKIP_INACTIVE_USERS=1)')
                await self._close_alarm(job, close_guard.EV_JOB_SKIPPED, 'warning', {'reason': 'inactive_user'})
                return
            if follower_guard.is_inflight(uid):
                close_events().emit(close_guard.EV_JOB_SKIPPED, master_trade_id=mtid, user_id=uid, position_id=pid,
                                    reason='user_in_flight')
                return
            tok = follower_guard.mark(uid)
            try:
                await self.execute_close(job)
            finally:
                follower_guard.clear(uid, tok)
        except Exception as e:
            err = close_guard.redact_text(f"{type(e).__name__}: {e}")[:300]
            self.logger.error(f"   ❌ Close job position={pid} user={uid}: {err}")
            close_events().emit('CLOSE_JOB_ERROR', 'error', master_trade_id=mtid, user_id=uid, position_id=pid,
                                error=err)
            try:
                await self._close_job_retry(job, err)
            except Exception as e2:
                self.logger.error(f"   ❌ Close job position={pid}: status write failed: "
                                  f"{close_guard.redact_text(str(e2))[:200]}")

    async def execute_close(self, job: Dict):
        """19.7 for one job (the money-safety core). Runs under follower_guard.mark(user_id).
        1 re-read the row (inactive -> done, needs_recovery -> deferred: the recovery lane owns it);
        2 read the venue (a read error never acts); 3 flat -> done (the monitor labels the exit);
        4 side mismatch -> failed + CLOSE_SIDE_MISMATCH, no order; 5 cancel the TP by recorded id, re-read;
        6 exit_hint='TIME' BEFORE the order; 7 ONE reduce-only market close of min(venue, row remainder), verify
        flat, add the fill to close_fill_qty; not flat -> keep the SL, CLOSE_RESIDUAL, retry (failed after
        CLOSE_JOB_MAX_ATTEMPTS); 8 flat -> cancel the SL by recorded id (failure: CLOSE_LEG_LEFT; the guardian
        removes it). Never cancel-all, never a non-reduce-only order, never another row's ids. Every ccxt call runs
        in asyncio.to_thread; positions are read with the no-arg fetch_positions() (gotcha 2)."""
        pid, side = job['position_id'], job.get('payload_side')
        async with self.db_pool.acquire() as conn:
            rec = await conn.fetchrow(SQL_CLOSE_ROW, pid)
        row = dict(rec) if rec is not None else None
        if row is None:
            self._close_step(job, 'read_row', found=False)
            await self._close_job_set(job, 'done', error='open_positions row not found')
            return
        pre = close_guard.plan_close_step(row, bg.UNKNOWN, side, lot=1.0)    # status rules only, before any read
        self._close_step(job, 'read_row', found=True, row_status=row.get('status'), plan=pre.as_log())
        if pre.code in (close_guard.DONE_ROW_INACTIVE, close_guard.DEFER_RECOVERY):
            await self._close_finish(job, row, None, None, pre)
            return
        symbol = row['kraken_symbol']
        exchange = await asyncio.to_thread(self.get_or_create_exchange, {
            'api_key': job['api_key'], 'kraken_api_key_encrypted': job.get('kraken_api_key_encrypted'),
            'kraken_api_secret_encrypted': job.get('kraken_api_secret_encrypted')})
        lot = self._close_lot(exchange, symbol)
        pos, err = await self._close_read(exchange, symbol)
        plan = close_guard.plan_close_step(row, pos, side, lot=lot)
        self._close_step(job, 'read_venue', kraken_symbol=symbol, plan=plan.as_log(), error=err)
        if plan.code != close_guard.CLOSE:
            await self._close_finish(job, row, exchange, symbol, plan, err)
            return

        # 5. the TP first, by its recorded id (not-found = done); a failed cancel ends this attempt
        tp_oid = follower_guard.real_oid(row.get('tp_order_id'))
        tp_ok = True if tp_oid is None else await self._cancel_order_verified(exchange, tp_oid, symbol)
        self._close_step(job, 'cancel_tp', order_id=tp_oid, ok=tp_ok)
        if not tp_ok:
            await self._close_job_retry(job, 'TP cancel failed')
            return
        pos, err = await self._close_read(exchange, symbol)                 # a TP partial fill shrinks it
        plan = close_guard.plan_close_step(row, pos, side, lot=lot)
        self._close_step(job, 'reread_venue', kraken_symbol=symbol, plan=plan.as_log(), error=err)
        if plan.code == close_guard.DONE_ALREADY_FLAT:
            await self._close_cancel_sl(job, row, exchange, symbol)
            await self._close_job_set(job, 'done')
            return
        if plan.code != close_guard.CLOSE:
            await self._close_finish(job, row, exchange, symbol, plan, err)
            return

        # 6. the hint goes on the row BEFORE the order (the monitor labels the exit TIME once a fill is recorded)
        async with self.db_pool.acquire() as conn:
            res = await conn.execute(SQL_SET_EXIT_HINT, pid, close_guard.exit_hint_for(job.get('payload_reason')) or 'TIME')
        self._close_step(job, 'set_exit_hint', result=str(res))
        if str(res) == 'UPDATE 0':
            await self._close_job_retry(job, 'row left open/needs_recovery before the close')
            return

        # 7. one reduce-only close of the planned qty, then flat verification
        out = await self._close_existing_position(exchange, symbol, plan.exit_side, plan.qty, venue_qty=plan.venue_qty)
        self._close_step(job, 'close', kraken_symbol=symbol, qty=plan.qty, exit_side=plan.exit_side,
                         reduce_only=True, residual=plan.residual, venue_qty=plan.venue_qty, sent=out['sent'],
                         order_id=out['order_id'], filled=out['filled'], error=out['error'])
        if out['filled'] and out['filled'] > 0:
            async with self.db_pool.acquire() as conn:                       # NUMERIC column: pass a Decimal
                await conn.execute(SQL_ADD_CLOSE_FILL, pid, Decimal(repr(float(out['filled']))))
        self._close_step(job, 'verify_flat', flat=out['flat'])
        if not out['flat']:
            attempts = (job.get('attempts') or 0) + 1
            code = close_guard.EV_RESIDUAL if out['sent'] else 'CLOSE_ORDER_FAILED'
            ctx = {'qty': plan.qty, 'venue_qty': plan.venue_qty, 'filled': out['filled'], 'attempts': attempts,
                   'error': out['error']}
            await self._close_alarm(job, code, 'critical' if out['sent'] else 'warning', ctx, email=out['sent'])
            if attempts >= close_guard.CLOSE_JOB_MAX_ATTEMPTS:
                await self._close_job_set(job, 'failed', attempts=attempts, error='%s after %d attempts' % (code, attempts))
                await self._close_alarm(job, close_guard.EV_JOB_FAILED, 'critical', dict(ctx, reason=code), email=True)
            else:
                await self._close_job_set(job, 'pending', attempts=attempts, error=code)
            return

        # 8. flat: the SL by its recorded id
        await self._close_cancel_sl(job, row, exchange, symbol)
        await self._close_job_set(job, 'done')

    async def _close_finish(self, job, row, exchange, symbol, plan, err=None):
        """Every non-CLOSE planner code: nothing here places an order."""
        c = plan.code
        if c in (close_guard.DONE_ROW_INACTIVE, close_guard.DONE_ALREADY_FLAT):
            await self._close_job_set(job, 'done', error=None if c == close_guard.DONE_ALREADY_FLAT else plan.detail)
        elif c == close_guard.DEFER_RECOVERY:
            if job.get('status') != 'deferred':
                await self._close_job_set(job, 'deferred', error=plan.detail)
        elif c == close_guard.RETRY_READ_UNKNOWN:
            await self._close_job_retry(job, err or plan.detail)
        elif c == close_guard.FAIL_SIDE_MISMATCH:
            await self._close_job_set(job, 'failed', error=plan.detail)
            await self._close_alarm(job, close_guard.EV_SIDE_MISMATCH, 'critical', plan.as_log(), email=True)
        elif c == close_guard.DONE_ROW_SHARE_CLOSED:
            await self._close_alarm(job, close_guard.EV_RESIDUAL_NOT_OURS, 'warning', plan.as_log())
            await self._close_cancel_sl(job, row, exchange, symbol)
            await self._close_job_set(job, 'done', error=plan.detail)
        elif c == close_guard.DONE_DUST:
            await self._close_alarm(job, close_guard.EV_DUST, 'warning', plan.as_log())
            await self._close_job_set(job, 'done', error=plan.detail)
        else:                                                               # FAIL_BAD_QTY or an unknown code
            await self._close_job_set(job, 'failed', error=plan.detail)
            await self._close_alarm(job, close_guard.EV_JOB_FAILED, 'critical', dict(plan.as_log(), reason=c),
                                    email=True)

    async def _close_cancel_sl(self, job, row, exchange, symbol) -> bool:
        """19.7 step 8: cancel this row's SL by its recorded id only (not-found = done). A failure is
        CLOSE_LEG_LEFT (warning); the guardian's _cancel_row_legs / the monitor remove the leftover."""
        sl_oid = follower_guard.real_oid(row.get('sl_order_id'))
        ok = True if sl_oid is None else await self._cancel_order_verified(exchange, sl_oid, symbol)
        self._close_step(job, 'cancel_sl', order_id=sl_oid, ok=ok)
        if not ok:
            await self._close_alarm(job, close_guard.EV_LEG_LEFT, 'warning', {'order_id': sl_oid})
        return ok

    async def _close_read(self, exchange, symbol):
        """(bracket_guard.Pos | None (flat) | bg.UNKNOWN, redacted error or None)."""
        try:
            return _close_venue_pos(await self._get_open_position(exchange, symbol)), None
        except Exception as e:
            return bg.UNKNOWN, close_guard.redact_text(f"{type(e).__name__}: {e}")[:300]

    @staticmethod
    def _close_lot(exchange, symbol):
        """The market's amount step (krakenfutures TICK_SIZE precision: 1 contract for PF_ADAUSD); None if unknown
        (the planner then fails the job without an order)."""
        try:
            return float(exchange.market(symbol)['precision']['amount'])
        except Exception:
            return None

    async def _close_existing_position(self, exchange, symbol: str, exit_side: str, qty: float,
                                       venue_qty: float = None) -> Dict:
        """ONE reduce-only market close of `qty` for a position that already has its open_positions row, then
        _verified_flat. Unlike _emergency_close_position it writes NO rows (a needs_recovery insert would duplicate
        the existing row) and never re-sends the order: the close job retries next cycle after a fresh read.
        Returns {'sent', 'order_id', 'filled', 'flat', 'error'}: filled = how much the position shrank (capped at
        qty). A failed read leaves the fill unknown: it counts only once the position is verified flat (QC review 2
        #3: an over-count would mark the row share closed and the next attempt would cancel the SL of a position that
        is still open)."""
        out = {'sent': False, 'order_id': None, 'filled': 0.0, 'flat': False, 'error': None}
        before = venue_qty
        if before is None:
            try:
                p = await self._get_open_position(exchange, symbol)
                before = abs(float(p.get('contracts') or 0)) if p is not None else 0.0
            except Exception:
                before = None
        try:
            order = await asyncio.to_thread(exchange.create_order, symbol, 'market', exit_side, qty, None,
                                            {'reduceOnly': True})
            out['sent'] = True
            out['order_id'] = str(order.get('id')) if isinstance(order, dict) and order.get('id') else None
            self.logger.info(f"   🧾 Close sent: {exit_side} {qty} {symbol} reduce-only ({out['order_id']})")
        except Exception as e:
            out['error'] = close_guard.redact_text(f"{type(e).__name__}: {e}")[:300]
            self.logger.warning(f"   ⚠️ Close order for {symbol} failed: {out['error'][:160]}")
        after = None
        if out['sent']:
            try:
                p = await self._get_open_position(exchange, symbol)
                after = abs(float(p.get('contracts') or 0)) if p is not None else 0.0
            except Exception:
                after = None
            if after is not None and before is not None:
                out['filled'] = max(0.0, min(float(qty), float(before) - after))
        out['flat'] = await self._verified_flat(exchange, symbol)
        if out['sent'] and out['flat'] and (after is None or before is None):
            out['filled'] = float(qty) if before is None else min(float(qty), float(before))
        return out

    def _close_step(self, job, name, **fields):
        close_events().emit(close_guard.EV_JOB_STEP, master_trade_id=job.get('master_trade_id'), step_name=name,
                            user_id=job.get('user_id'), position_id=job.get('position_id'),
                            attempt=(job.get('attempts') or 0) + 1, **fields)

    async def _close_job_set(self, job, status, attempts=None, error=None):
        attempts = (job.get('attempts') or 0) if attempts is None else attempts
        error = close_guard.redact_text(str(error))[:500] if error is not None else None
        async with self.db_pool.acquire() as conn:
            await conn.execute(SQL_CLOSE_JOB_SET, job['position_id'], status, attempts, error)
        job['status'], job['attempts'] = status, attempts
        close_events().emit(close_guard.EV_JOB_OUTCOME, master_trade_id=job.get('master_trade_id'),
                            user_id=job.get('user_id'), position_id=job.get('position_id'), status=status,
                            attempts=attempts, error=error)

    async def _close_job_retry(self, job, error):
        await self._close_job_set(job, 'pending', attempts=(job.get('attempts') or 0) + 1, error=error)

    async def _close_alarm(self, job, code, severity, ctx=None, email=False):
        """Section 21 event + error_logs row named `code` (+ admin email when `email`)."""
        ctx = {k: v for k, v in dict(ctx or {}).items()}
        pid, uid, mtid = job.get('position_id'), job.get('user_id'), job.get('master_trade_id')
        close_events().emit(code, severity, master_trade_id=mtid, user_id=uid, position_id=pid, **ctx)
        await log_error_to_db(self.db_pool, job.get('api_key') or 'system', code,
                              f"{code} ({severity}) position {pid}",
                              close_guard.redact(dict(ctx, master_trade_id=mtid, position_id=pid, user_id=uid,
                                                      severity=severity)))
        if email:
            await notify_admin(
                title=f"🧾 {code} (Kraken follower)",
                details={'User ID': uid, 'Position': pid, 'Master trade': mtid,
                         **{k: str(v)[:200] for k, v in close_guard.redact(ctx).items()}},
                level='error'
            )

    async def poll_and_execute(self):
        """
        Single poll cycle - check all users for signals
        
        OPTIMIZED: Uses batched query to get all pending signals at once
        instead of querying per-user. Reduces N queries to 1 query.
        
        SCALED FOR 5000+ USERS:
        - Random shuffle for complete fairness
        - Parallel batch execution (25 users per batch)
        - 50ms delay between batches to stay within rate limits
        - 5000 users executes in ~10-15 seconds
        """
        # T1 master CLOSE jobs first (spec 19.6); a failure here never blocks new signals
        try:
            await self.process_close_jobs()
        except Exception as e:
            self.logger.error(f"❌ Close jobs cycle failed: {close_guard.redact_text(str(e))[:200]}")
            close_events().emit('CLOSE_CYCLE_ERROR', 'error', error=str(e)[:300])

        # OPTIMIZED: Single query gets all pending signals with user info
        pending = await self.get_pending_signals_batched()

        # T1LIVE-7: BNB hold deliveries (empty unless HOLD_ENABLED and PF_BNBUSD found); a failure here never
        # blocks the ADA signals
        holds = []
        try:
            await self._hold_enforce_check()
            if hold_flags()['HOLD_ENABLED']:
                await self.check_hold_market()
                holds = await self.get_pending_holds_batched()
        except Exception as e:
            self.logger.error(f"❌ Hold deliveries cycle failed: {close_guard.redact_text(str(e))[:200]}")

        if not pending and not holds:
            return  # No pending signals, skip silently
        
        # FAIRNESS: Randomize execution order so no user is always first/last
        random.shuffle(pending)
        random.shuffle(holds)

        # SERIALISE per user: at most ONE entry delivery per user per cycle (ADA first); the other stays
        # unacknowledged and runs next cycle (close jobs always run first, above)
        seen, entries = set(), []
        for kind, items in (('t1', pending), ('hold', holds)):
            for it in items:
                if it['user_id'] in seen:
                    continue
                seen.add(it['user_id'])
                entries.append((kind, it))
        pending = entries
        
        self.logger.info(f"📡 Found {len(pending)} pending entry delivery(ies) to execute")
        
        # PARALLEL BATCH EXECUTION
        # Batch size 25 = ~100 tokens per batch (safe under 500 limit)
        BATCH_SIZE = 25
        BATCH_DELAY = 0.05  # 50ms between batches
        
        for i in range(0, len(pending), BATCH_SIZE):
            batch = pending[i:i + BATCH_SIZE]
            
            # Execute batch in parallel
            await asyncio.gather(*[
                (self._execute_hold_for_user(item) if kind == 'hold' else self._execute_signal_for_user(item))
                for kind, item in batch
            ], return_exceptions=True)
            
            # Rate limit delay between batches
            if i + BATCH_SIZE < len(pending):
                await asyncio.sleep(BATCH_DELAY)
    
    async def _execute_signal_for_user(self, item: Dict):
        """
        Execute a single signal for a single user.
        Extracted for parallel batch execution.
        
        v2.1 UPDATE: Signal is acknowledged at START of execute_trade() to prevent
        race conditions. No retry on failure - signal is considered "attempted".
        """
        user_short = item['api_key'][:15] + "..."
        
        try:
            # Build user dict for execute_trade
            user = {
                'id': item['user_id'],
                'api_key': item['api_key'],
                'email': item['email'],
                'kraken_api_key_encrypted': item['kraken_api_key_encrypted'],
                'kraken_api_secret_encrypted': item['kraken_api_secret_encrypted'],
                'hold_enabled': item.get('hold_enabled', True),
            }
            
            # Build signal dict for execute_trade
            signal = {
                'delivery_id': item['delivery_id'],
                'signal_id': item['signal_id'],
                'action': item['action'],
                'symbol': item['symbol'],
                'entry_price': item['entry_price'],
                'stop_loss': item['stop_loss'],
                'take_profit': item['take_profit'],
                'leverage': item['leverage'],
                'risk_pct': item['risk_pct'],
                'created_at': item['signal_created_at'],
            }
            
            self.logger.info(f"✨ {user_short}: Signal found - {signal['action']} {signal['symbol']}")
            
            # Execute trade (signal is acknowledged at start of execute_trade)
            success = await self.execute_trade(user, signal)
            
            if success:
                self.logger.info(f"✅ {user_short}: Trade executed successfully")
            else:
                # Signal was already acknowledged at start - no retry to prevent double execution
                self.logger.warning(f"⚠️ {user_short}: Trade failed (signal already acknowledged, no retry)")
                
        except Exception as e:
            self.logger.error(f"❌ {user_short}: Error - {e}")
            await log_error_to_db(
                self.db_pool, item.get('api_key', 'unknown'), "SIGNAL_PROCESSING_ERROR",
                str(e)[:200], {"signal_id": item.get('signal_id'), "function": "_execute_signal_for_user"}
            )
    
    async def run(self):
        """
        Main loop - polls continuously every 10 seconds
        
        Note: Unlike standalone follower agents that sync with algo timing,
        the hosted model should always be ready since signals come via broadcast.
        """
        self.logger.info("=" * 60)
        self.logger.info("🚀 HOSTED TRADING LOOP STARTED")
        self.logger.info("=" * 60)
        self.logger.info(f"🔄 Poll interval: {POLL_INTERVAL_SECONDS} seconds")
        self.logger.info(f"💰 Risk per trade: From signal (2-3%), default {DEFAULT_RISK_PERCENTAGE*100:.0f}%")
        self.logger.info(f"🧾 Master CLOSE flags: {close_flags()}")
        self.logger.info("=" * 60)
        close_events().emit('CLOSE_CONFIG', 'info', flags=close_flags())
        self.logger.info(f"🐗 BNB hold flags: {hold_flags()}")
        try:
            await self._hold_enforce_check()
        except Exception as e:
            self.logger.error(f"❌ Hold enforce check failed: {e}")
        if hold_flags()['HOLD_ENABLED']:
            try:
                ok = await self.check_hold_market(force=True)
                self.logger.info(f"🐗 PF_BNBUSD market {'found' if ok else 'MISSING - hold disabled'}")
            except Exception as e:
                self.logger.error(f"❌ Hold market check failed: {e}")
        
        poll_count = 0
        last_status_log = datetime.now()
        consecutive_conn_failures = 0
        MAX_BACKOFF_SECONDS = 300  # Cap at 5 minutes

        while True:
            try:
                poll_count += 1

                await self.poll_and_execute()

                # Reset backoff on success
                if consecutive_conn_failures > 0:
                    self.logger.info(f"✅ DB connection recovered after {consecutive_conn_failures} consecutive failures")
                    consecutive_conn_failures = 0

                # Log status every 5 minutes to show we're alive
                if (datetime.now() - last_status_log).total_seconds() >= 300:
                    users = await self.get_active_users()
                    self.logger.info(f"💓 Trading loop alive - Poll #{poll_count}, {len(users)} active users")
                    last_status_log = datetime.now()

                # Wait before next poll
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

            except asyncio.CancelledError:
                self.logger.info("🛑 Trading loop cancelled")
                break

            except Exception as e:
                if _is_transient_connection_error(e):
                    consecutive_conn_failures += 1
                    backoff = min(10 * (2 ** (consecutive_conn_failures - 1)), MAX_BACKOFF_SECONDS)
                    self.logger.warning(
                        f"⚠️ DB connection error (attempt {consecutive_conn_failures}), "
                        f"retrying in {backoff}s: {e}"
                    )
                    await asyncio.sleep(backoff)
                else:
                    self.logger.error(f"❌ Error in trading loop: {e}")
                    import traceback
                    traceback.print_exc()
                    await log_error_to_db(
                        self.db_pool, "system", "TRADING_LOOP_ERROR",
                        str(e)[:200], {"poll_count": poll_count, "traceback": traceback.format_exc()[:500]}
                    )
                    # Critical system error - notify
                    await notify_critical_error(
                        error_type="TRADING_LOOP_ERROR",
                        error=str(e),
                        location="hosted_trading_loop.run",
                        context={"poll_count": poll_count, "traceback": traceback.format_exc()[:200]}
                    )
                    # Wait before retrying
                    await asyncio.sleep(10)


async def start_hosted_trading(db_pool):
    """
    Start the hosted trading loop.
    
    Call this from main.py startup:
    
    ```python
    from hosted_trading_loop import start_hosted_trading
    
    @app.on_event("startup")
    async def startup_event():
        # ... existing code ...
        
        # Start hosted trading loop
        asyncio.create_task(start_hosted_trading(db_pool))
    ```
    """
    # Wait for database to be ready
    await asyncio.sleep(35)  # Wait after balance checker starts
    
    loop = HostedTradingLoop(db_pool)
    await loop.run()


# For testing standalone
if __name__ == "__main__":
    print("This module should be imported and run from main.py")
    print("See start_hosted_trading() function")
