"""
Nike Rocket Position Monitor v3.0 - Kraken Realized P&L (Source of Truth)
============================================================================

REFACTORED: Position-based tracking instead of individual fills

Key changes from v2.9:
- CRITICAL BUG FIX: P&L was calculated using signal price instead of actual fill price
- Root cause: entry_fill_price defaulted to signal price when fetch_order() failed
- Impact: P&L could be off by $5-15 per trade (Jan 19 bug: ~$24.52 total error)
- Fix: Now fetches Kraken's realized P&L directly via get_kraken_realized_pnl()
- Kraken P&L is the SOURCE OF TRUTH - accounts for actual fills, slippage, funding
- Falls back to calculated P&L only if Kraken P&L not available
- Added P&L source logging for audit trail
- Date: 2026-01-23

Key changes from v2.8:
- BUG FIX: Fill timestamp race condition in get_aggregated_position()
- Root cause: fill_timestamp > opened_at excluded fills that executed before DB insert
- Example: Fill at 23:00:48, position recorded at 23:00:51 → fill excluded
- Fix: Changed to fill_timestamp >= opened_at - INTERVAL '10 seconds'
- Date: 2026-01-16

Key changes from v2.7:
- CRITICAL BUG FIX: Entry fills were never captured for users with open positions
- Root cause: check_all_positions() only scanned fills for users WITHOUT positions
- Impact: avg_entry_price = NULL when position closed → trade not recorded
- Example: Position 136, 138 closed with filled_quantity=0, avg_entry_price=NULL
- Fix: Now scans fills for ALL active users, not just those without positions
- Entry fills get captured during position lifetime, exit fills handled separately
- Date: 2026-01-16

Key changes from v2.6:
- CRITICAL BUG FIX: Fill scanning before trade close corrupted entry price
- Root cause: scan_exchange_fills() ran BEFORE record_trade_close()
- Impact: Exit fill got aggregated into avg_entry_price → entry = exit → P&L = 0
- Example: 50 ADA position showed entry=$0.4097 = exit=$0.4097 (should be $0.39831)
- Fix: Moved fill scanning to AFTER trade close is recorded
- Added safety check: if entry_price == exit_price, fallback to entry_fill_price
- Date: 2026-01-14

Key changes from v2.5:
- CRITICAL BUG FIX: Fill aggregation included orphaned fills from previous trades
- Root cause: get_aggregated_position() had no time boundary on fill query
- Impact: Entry prices were averaged across multiple trades (e.g., $0.389 instead of $0.370)
- Example: Today's SHORT trade contaminated by Nov 27 fills → wrong side detection
- Fix: Query now uses last closed position timestamp as lower bound
- Also uses base symbol matching (SPLIT_PART) for consistent symbol comparison
- Date: 2025-12-19

Key changes from v2.5:
- CRITICAL BUG FIX: Signal matching query used non-existent 'direction' column
- Root cause: signals table has 'action' column (BUY/SELL), not 'direction'
- Impact: Query would fail, fallback returned all trades as "signal trades"
- Fix: Query now uses 'action' column with proper long->BUY, short->SELL mapping
- Date: 2025-12-18

Key changes from v2.3:
- CRITICAL BUG FIX: P&L sign was inverted for all trades
- Root cause: side field stored as "BUY"/"SELL" but P&L logic expected "long"/"short"
- Example: LONG SL loss of -$9.95 was recorded as +$9.95 profit
- Fix: Normalize side to long/short before P&L calculation (line ~691-695)
- Date: 2025-12-10

Key changes from v2.2:
- SCALED FOR 5000+ USERS with parallel batch execution
- Random shuffle for fair check order (no user always first/last)
- Parallel batches of 50 users (under Kraken limits)
- 100ms delay between batches
- 5000 users completes in ~15-30 seconds per cycle

Key changes from v2.1:
- Added error logging to error_logs table for admin dashboard visibility
- NO IMMEDIATE FEE CHARGING - profits accumulate in billing cycle
- Fee calculation happens at end of 30-day cycle via billing_service_30day.py
- Trades table still records profit_usd but fee_charged is always 0

CRITICAL v2.1 UPDATE - SIGNAL MATCHING:
- Only tracks trades that match a Nike Rocket signal
- Manual/user trades are SKIPPED (no fees charged)
- This ensures users aren't charged for their own trades

30-DAY BILLING FLOW:
1. Trade closes → Record profit in trades table (fee_charged = 0)
2. Update current_cycle_profit in follower_users (accumulated)
3. At end of 30 days, billing service calculates fee on total profit
4. Coinbase invoice sent if profitable

This ensures:
- Dashboard shows "1 position" not "10 trades"
- Accurate weighted-average entry price
- Clean P&L calculation on close
- Better stats that reflect actual round-trip performance
- Users only pay fees on copytraded signals
- Fees billed monthly, not per-trade

Author: Nike Rocket Team
Version: 2.9 (Timestamp race condition fix)
Updated: January 14, 2026
"""

import asyncio
import logging
import os
import random
import secrets
import time
import json
import hashlib
import math
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List

import ccxt
import follower_guard
from cryptography.fernet import Fernet

from config import (
    utc_now, to_naive_utc,
    ERROR_MESSAGE_MAX_LENGTH, ERROR_CONTEXT_MAX_LENGTH,
    get_fee_rate, get_tier_display
)

# Configuration
CHECK_INTERVAL_SECONDS = 60
FILL_LOOKBACK_HOURS = 24  # How far back to look for fills

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("POSITION_MONITOR")

# Encryption for credentials
ENCRYPTION_KEY = os.getenv("CREDENTIALS_ENCRYPTION_KEY")
cipher = Fernet(ENCRYPTION_KEY.encode()) if ENCRYPTION_KEY else None


async def log_error_to_db(pool, api_key: str, error_type: str, error_message: str, context: Optional[Dict] = None):
    """Log error to error_logs table for admin dashboard visibility"""
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO error_logs (api_key, error_type, error_message, context) 
                   VALUES ($1, $2, $3, $4)""",
                api_key[:20] + "..." if api_key and len(api_key) > 20 else api_key,
                error_type,
                error_message[:ERROR_MESSAGE_MAX_LENGTH] if error_message else None,
                json.dumps(context)[:ERROR_CONTEXT_MAX_LENGTH] if context else None
            )
    except Exception as e:
        logger.error(f"Failed to log error to DB: {e}")


def _time_exit_hint(position: dict) -> bool:
    """T08: True only when execute_close marked the row (exit_hint 'TIME') AND recorded a close fill > 0. A hint
    without a fill (the SL/TP filled first, the reduce-only close filled nothing) keeps the distance label."""
    if position.get('exit_hint') != 'TIME':
        return False
    try:
        return float(position.get('close_fill_qty') or 0) > 0
    except (TypeError, ValueError):
        return False


HOLD_FLAT_CONFIRM_GAP_S = 2.0
SQL_EXIT_LABEL = """
    SELECT op.exit_hint, op.close_fill_qty,
           (SELECT 1 FROM close_jobs cj WHERE cj.position_id = op.id AND (cj.status = 'pending'
              OR (cj.status = 'done' AND cj.updated_at > NOW() - INTERVAL '180 seconds')) LIMIT 1) AS job_busy
    FROM open_positions op WHERE op.id = $1
"""
SQL_HOLD_SITOUT_INSERT = """
    INSERT INTO hold_sitouts (user_id, master_trade_id, reason)
    SELECT $1, s.master_trade_id, $3 FROM signals s WHERE s.id = $2 AND s.master_trade_id IS NOT NULL
    ON CONFLICT (user_id, master_trade_id) DO NOTHING
"""


def _is_hold(position: dict) -> bool:
    return str(position.get('kind') or 't1').lower() == 'hold'


def _leader_exit_hint(position: dict) -> bool:
    """T1LIVE-7: execute_close wrote exit_hint='LEADER' AND recorded a close fill > 0 (the leader exit, not the SL)."""
    if position.get('exit_hint') != 'LEADER':
        return False
    try:
        return float(position.get('close_fill_qty') or 0) > 0
    except (TypeError, ValueError):
        return False


def hold_exit_type(position: dict, exit_price) -> Optional[str]:
    """Label of a hold's exit: 'LEADER' (leader_exit close filled), 'SL' (the exit is at/below the stop, within
    HOLD_SL_MATCH_PCT, default 2%, of slippage above it) or None = cannot be told (-> needs_review). A hold has no
    TP, so nothing is ever labelled TP and target_tp is never read."""
    if _leader_exit_hint(position):
        return 'LEADER'
    try:
        sl, px = float(position.get('target_sl')), float(exit_price)
        tol = float(os.getenv('HOLD_SL_MATCH_PCT') or 0.02)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(sl) and math.isfinite(px) and sl > 0 and px > 0 and 0 < tol < 0.5):
        return None
    return 'SL' if px <= sl * (1 + tol) else None


def _position_matches(exchange, pos: dict, kraken_symbol: str) -> bool:
    """True when a ccxt position IS this row's symbol: the unified symbol of the market, else (market unknown) the
    base asset. Symbol-scoped on purpose: another symbol's open position says nothing about this row."""
    pos_symbol = str(pos.get('symbol') or '')
    try:
        return pos_symbol == exchange.market(kraken_symbol)['symbol']
    except Exception:
        base = kraken_symbol.replace('PF_', '').replace('USD', '').upper()
        return bool(base) and base in pos_symbol.upper()


class PositionMonitor:
    """
    Monitors positions and records actual P&L when they close.
    
    v2: Position-based tracking with fill aggregation
    """
    
    def __init__(self, db_pool):
        self.db_pool = db_pool
        self.logger = logger
        self.active_exchanges: Dict[str, ccxt.krakenfutures] = {}
        self._exchange_creds = {}  # {api_key: (kraken key, secret)} each cached client was built with
    
    # ==================== Credential & Exchange Management ====================
    
    def decrypt_credentials(self, encrypted_key: str, encrypted_secret: str):
        """Decrypt Kraken API credentials"""
        if not cipher:
            return None, None
        try:
            api_key = cipher.decrypt(encrypted_key.encode()).decode()
            api_secret = cipher.decrypt(encrypted_secret.encode()).decode()
            return api_key, api_secret
        except Exception:
            return None, None
    
    def get_exchange(self, user_api_key: str, kraken_key: str, kraken_secret: str) -> Optional[ccxt.krakenfutures]:
        """Get or create exchange instance for user"""
        creds = (kraken_key, kraken_secret)
        cached = self.active_exchanges.get(user_api_key)
        if cached is not None and (not all(creds) or self._exchange_creds.get(user_api_key, creds) == creds):
            return cached
        # Renewed key: the old client goes first. It may read another account as flat and close the row
        self.active_exchanges.pop(user_api_key, None)
        
        try:
            exchange = ccxt.krakenfutures({
                'apiKey': kraken_key,
                'secret': kraken_secret,
                'enableRateLimit': True,
            })
            self.active_exchanges[user_api_key] = exchange
            self._exchange_creds[user_api_key] = creds
            return exchange
        except Exception as e:
            self.logger.error(f"Failed to create exchange: {e}")
            return None
    
    @staticmethod
    def get_base_symbol(symbol: str) -> str:
        """
        Extract base symbol from various formats for consistent matching.
        
        Handles:
        - ADA/USD:USD -> ADA
        - ADA/USDT -> ADA  
        - PF_ADAUSD -> ADA
        - ADAUSD -> ADA
        """
        if not symbol:
            return ''
        
        # Remove common prefixes/suffixes
        base = symbol.upper()
        base = base.replace('PF_', '')
        base = base.replace(':USD', '')
        base = base.replace('/USD', '')
        base = base.replace('/USDT', '')
        base = base.replace('USD', '')
        base = base.replace('USDT', '')
        
        return base.strip()
    
    async def update_user_fingerprint(self, user_id: int, exchange: ccxt.krakenfutures):
        """
        Update user's kraken_account_id fingerprint using trade history.
        
        Called after recording a user's first fills to upgrade them from
        API key hash (weak) to trade history fingerprint (strong).
        
        Trade history is immutable and tied to the Kraken account, not the API key.
        This prevents users from creating new accounts to avoid paying invoices.
        """
        try:
            fingerprint_data = []
            
            # Get fills (trade history)
            try:
                fills_response = exchange.privateGetFills()
                if isinstance(fills_response, dict) and 'fills' in fills_response:
                    fills = fills_response['fills']
                    for fill in fills[:50]:
                        if isinstance(fill, dict):
                            fill_id = fill.get('fill_id', fill.get('fillId', ''))
                            trade_id = fill.get('trade_id', fill.get('tradeId', ''))
                            order_id = fill.get('order_id', fill.get('orderId', ''))
                            if fill_id:
                                fingerprint_data.append(f"fill:{fill_id}")
                            if trade_id:
                                fingerprint_data.append(f"trade:{trade_id}")
                            if order_id:
                                fingerprint_data.append(f"order:{order_id}")
            except Exception:
                pass
            
            # Get open orders
            try:
                orders_response = exchange.privateGetOpenorders()
                if isinstance(orders_response, dict) and 'openOrders' in orders_response:
                    for order in orders_response['openOrders'][:20]:
                        if isinstance(order, dict):
                            order_id = order.get('order_id', order.get('orderId', ''))
                            if order_id:
                                fingerprint_data.append(f"open:{order_id}")
            except Exception:
                pass
            
            # Get balance info
            try:
                balance = exchange.fetch_balance()
                if 'info' in balance and isinstance(balance['info'], dict):
                    accounts_info = balance['info'].get('accounts', {})
                    if 'flex' in accounts_info:
                        flex = accounts_info['flex']
                        if isinstance(flex, dict) and 'balances' in flex:
                            for currency, amount in sorted(flex['balances'].items()):
                                if amount and float(amount) != 0:
                                    fingerprint_data.append(f"bal:{currency}:{amount}")
            except Exception:
                pass
            
            # Generate fingerprint if we have data
            if fingerprint_data:
                fingerprint_data.sort()
                fingerprint_string = "|".join(fingerprint_data)
                fingerprint_hash = hashlib.sha256(fingerprint_string.encode()).hexdigest()
                new_fingerprint = f"{fingerprint_hash[:8]}-{fingerprint_hash[8:12]}-{fingerprint_hash[12:16]}-{fingerprint_hash[16:20]}-{fingerprint_hash[20:32]}"
                
                # Update database
                async with self.db_pool.acquire() as conn:
                    # Get current fingerprint
                    current = await conn.fetchval(
                        "SELECT kraken_account_id FROM follower_users WHERE id = $1",
                        user_id
                    )
                    
                    # Only update if different (and we have meaningful data)
                    if current != new_fingerprint and len(fingerprint_data) > 5:
                        await conn.execute(
                            "UPDATE follower_users SET kraken_account_id = $1 WHERE id = $2",
                            new_fingerprint, user_id
                        )
                        self.logger.info(f"🔐 Updated fingerprint for user {user_id}: {new_fingerprint[:20]}... ({len(fingerprint_data)} data points)")
                        
        except Exception as e:
            self.logger.warning(f"Failed to update fingerprint for user {user_id}: {e}")
    
    # ==================== Signal Matching ====================
    
    async def find_matching_signal(self, symbol: str, side: str, lookback_hours: int = 48) -> Optional[dict]:
        """
        Check if there's a Nike Rocket signal that matches this trade.
        
        CRITICAL: This ensures we only track/charge fees on copytraded positions,
        not manual trades the user makes on their own.
        
        Args:
            symbol: Trading pair (e.g., 'ADA/USD:USD', 'BTC/USD:USD')
            side: 'LONG' or 'SHORT'
            lookback_hours: How far back to look for matching signals (default 48h)
            
        Returns:
            Matching signal dict if found, None if no match (manual trade)
        """
        try:
            async with self.db_pool.acquire() as conn:
                # Normalize symbol - extract base (e.g., 'ADA' from 'ADA/USD:USD')
                symbol_base = symbol.split('/')[0].upper() if '/' in symbol else symbol.upper()
                symbol_base = symbol_base.replace('PF_', '').replace('USD', '').replace(':USD', '')
                
                # Look for a recent signal matching this symbol and action
                # NOTE: Signal stores BUY/SELL, side is normalized to LONG/SHORT
                # Map: LONG -> BUY, SHORT -> SELL
                action_map = {'long': 'BUY', 'short': 'SELL'}
                signal_action = action_map.get(side.lower(), side.upper())
                
                # Calculate lookback threshold
                lookback_threshold = to_naive_utc(utc_now() - timedelta(hours=lookback_hours))
                
                # Use parameterized query (not string formatting) for safety
                signal = await conn.fetchrow("""
                    SELECT id, signal_id, symbol, action, created_at
                    FROM signals
                    WHERE UPPER(symbol) LIKE $1
                      AND UPPER(action) = UPPER($2)
                      AND created_at >= $3
                    ORDER BY created_at DESC
                    LIMIT 1
                """, f'%{symbol_base}%', signal_action, lookback_threshold)
                
                if signal:
                    self.logger.info(f"✅ Found matching signal: {signal['symbol']} {signal['action']} (signal_id: {signal['signal_id']})")
                    return dict(signal)
                else:
                    self.logger.info(f"⚠️ No matching signal found for {symbol} {side} - likely manual trade")
                    return None
                    
        except Exception as e:
            self.logger.error(f"Error checking for matching signal: {e}")
            await log_error_to_db(
                self.db_pool, "system", "SIGNAL_MATCH_ERROR",
                str(e), {"symbol": symbol, "side": side, "function": "find_matching_signal"}
            )
            # On error, default to NOT charging - err in favor of the customer
            # Return None to treat as manual trade (no fees)
            self.logger.warning(f"⚠️ Signal matching failed - treating as manual trade (no fees)")
            return None
    
    # ==================== Fill Recording (Audit Trail) ====================
    
    async def record_fill(self, user_id: int, fill: dict) -> bool:
        """
        Record a single execution fill to position_fills table.
        
        This is the audit trail - every execution from the exchange.
        Returns True if new fill was recorded, False if duplicate.
        """
        try:
            order_id = fill.get('order_id') or fill.get('order')
            # Generate fill_id: use exchange's id, or create from order+timestamp
            fill_id = fill.get('id') or fill.get('fill_id')
            if not fill_id:
                fill_id = f"{order_id}_{fill.get('timestamp', int(time.time() * 1000))}"
            
            async with self.db_pool.acquire() as conn:
                # Check if already recorded by fill_id
                existing = await conn.fetchval("""
                    SELECT id FROM position_fills 
                    WHERE user_id = $1 AND fill_id = $2
                """, user_id, fill_id)
                
                if existing:
                    return False  # Already recorded
                
                # Parse timestamp
                fill_timestamp = None
                if fill.get('timestamp'):
                    ts = fill['timestamp']
                    if isinstance(ts, (int, float)):
                        # Convert to naive datetime (PostgreSQL TIMESTAMP without timezone)
                        fill_timestamp = datetime.utcfromtimestamp(ts / 1000)
                    elif isinstance(ts, datetime):
                        # Strip timezone if present
                        fill_timestamp = ts.replace(tzinfo=None) if ts.tzinfo else ts
                
                # Record the fill
                await conn.execute("""
                    INSERT INTO position_fills 
                    (user_id, kraken_order_id, fill_id, symbol, side, price, quantity, cost, fill_timestamp, source)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    ON CONFLICT (user_id, fill_id) DO NOTHING
                """,
                    user_id,
                    order_id,
                    fill_id,
                    fill.get('symbol', 'UNKNOWN'),
                    fill.get('side', 'UNKNOWN'),
                    float(fill.get('price', 0)),
                    float(fill.get('amount', 0) or fill.get('quantity', 0)),
                    float(fill.get('cost', 0) or (fill.get('price', 0) * fill.get('amount', 0))),
                    fill_timestamp,
                    'exchange_api'
                )
                
                self.logger.info(f"   📝 Fill recorded: {fill.get('symbol')} {fill.get('side')} {fill.get('amount')} @ ${fill.get('price', 0):.4f}")
                return True
                
        except Exception as e:
            self.logger.error(f"   Failed to record fill: {e}")
            await log_error_to_db(
                self.db_pool, str(user_id), "FILL_RECORD_ERROR",
                str(e), {"user_id": user_id, "fill": str(fill)[:200], "function": "record_fill"}
            )
            return False
    
    # ==================== Position Aggregation ====================
    
    async def get_aggregated_position(self, user_id: int, symbol: str, after_timestamp: datetime = None) -> dict:
        """
        Calculate aggregated position from unassigned fills.
        
        IMPORTANT: Only aggregates fills AFTER the last closed position to prevent
        contamination from orphaned fills of previous trades.
        
        Args:
            user_id: User ID
            symbol: Trading symbol
            after_timestamp: Only aggregate fills after this time (optional, auto-detected if None)
        
        Returns:
            {
                'net_side': 'long' or 'short',
                'net_quantity': float,
                'avg_entry_price': float,
                'total_cost': float,
                'fill_count': int,
                'first_fill': datetime,
                'last_fill': datetime
            }
        """
        async with self.db_pool.acquire() as conn:
            # Get the timestamp of the last closed position for this user/symbol
            # to avoid aggregating fills from previous trades
            base_symbol = self.get_base_symbol(symbol)
            
            if after_timestamp is None:
                last_closed = await conn.fetchval("""
                    SELECT MAX(last_fill_at)
                    FROM open_positions 
                    WHERE user_id = $1 
                    AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $2
                    AND status IN ('closed', 'closed_manual')
                """, user_id, base_symbol)
                after_timestamp = last_closed
            
            # Build query with optional time filter
            if after_timestamp:
                # Ensure after_timestamp is a proper datetime, not an interval/timedelta
                if isinstance(after_timestamp, timedelta):
                    self.logger.warning(f"after_timestamp was a timedelta, not datetime - skipping time filter")
                    after_timestamp = None
                elif not isinstance(after_timestamp, datetime):
                    self.logger.warning(f"after_timestamp has unexpected type {type(after_timestamp).__name__}: {after_timestamp} - skipping time filter")
                    after_timestamp = None
                else:
                    # Extra safety: ensure it's a valid datetime
                    try:
                        _ = after_timestamp.timestamp()  # Will fail if not a proper datetime
                    except (AttributeError, OSError, TypeError) as e:
                        self.logger.warning(f"after_timestamp validation failed: {e} - skipping time filter")
                        after_timestamp = None
            
            if after_timestamp:
                result = await conn.fetchrow("""
                    SELECT
                        SUM(CASE WHEN side = 'buy' THEN quantity ELSE 0 END) as buy_qty,
                        SUM(CASE WHEN side = 'buy' THEN cost ELSE 0 END) as buy_cost,
                        SUM(CASE WHEN side = 'sell' THEN quantity ELSE 0 END) as sell_qty,
                        SUM(CASE WHEN side = 'sell' THEN cost ELSE 0 END) as sell_cost,
                        COUNT(*) as fill_count,
                        MIN(fill_timestamp) as first_fill,
                        MAX(fill_timestamp) as last_fill
                    FROM position_fills
                    WHERE user_id = $1
                    AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $2
                    AND position_id IS NULL
                    AND fill_timestamp >= $3::timestamp - INTERVAL '10 seconds'
                """, user_id, base_symbol, after_timestamp)
            else:
                result = await conn.fetchrow("""
                    SELECT 
                        SUM(CASE WHEN side = 'buy' THEN quantity ELSE 0 END) as buy_qty,
                        SUM(CASE WHEN side = 'buy' THEN cost ELSE 0 END) as buy_cost,
                        SUM(CASE WHEN side = 'sell' THEN quantity ELSE 0 END) as sell_qty,
                        SUM(CASE WHEN side = 'sell' THEN cost ELSE 0 END) as sell_cost,
                        COUNT(*) as fill_count,
                        MIN(fill_timestamp) as first_fill,
                        MAX(fill_timestamp) as last_fill
                    FROM position_fills
                    WHERE user_id = $1 
                    AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $2 
                    AND position_id IS NULL
                """, user_id, base_symbol)
            
            if not result or result['fill_count'] == 0:
                return None
            
            buy_qty = float(result['buy_qty'] or 0)
            buy_cost = float(result['buy_cost'] or 0)
            sell_qty = float(result['sell_qty'] or 0)
            sell_cost = float(result['sell_cost'] or 0)
            
            # Calculate net position
            if sell_qty > buy_qty:
                net_side = 'SHORT'
                net_quantity = sell_qty - buy_qty
                # For short: we sold high, cost basis is sell_cost - buy_cost
                total_cost = sell_cost - buy_cost
            else:
                net_side = 'LONG'
                net_quantity = buy_qty - sell_qty
                # For long: we bought low, cost basis is buy_cost - sell_cost
                total_cost = buy_cost - sell_cost
            
            # Weighted average entry
            if net_quantity > 0:
                avg_entry = abs(total_cost) / net_quantity
            else:
                avg_entry = 0
            
            return {
                'net_side': net_side,
                'net_quantity': net_quantity,
                'avg_entry_price': avg_entry,
                'total_cost': total_cost,
                'fill_count': result['fill_count'],
                'first_fill': result['first_fill'],
                'last_fill': result['last_fill']
            }
    
    async def sync_user_position(self, user_id: int, symbol: str, current_exchange_qty: float = None):
        """
        Sync fills into an aggregated position record.
        
        Creates or updates open_positions with aggregated data from fills.
        Only aggregates fills from AFTER the position's opened_at to prevent contamination.
        """
        try:
            async with self.db_pool.acquire() as conn:
                # Check if we already have an open position for this symbol
                # Use base symbol matching (handles ADA/USD:USD vs ADA/USDT format differences)
                base_symbol = self.get_base_symbol(symbol)
                existing = await conn.fetchrow("""
                    SELECT id, filled_quantity, avg_entry_price, fill_count, opened_at
                    FROM open_positions 
                    WHERE user_id = $1 
                    AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $2 
                    AND status = 'open'
                """, user_id, base_symbol)
                
                if existing:
                    # Use position's opened_at to filter fills - prevents orphan fill contamination
                    position_opened_at = existing['opened_at']
                    agg = await self.get_aggregated_position(user_id, symbol, after_timestamp=position_opened_at)
                    
                    if not agg or agg['net_quantity'] <= 0:
                        return  # No fills since position opened
                    
                    # Update existing position with new aggregate data
                    if (existing['filled_quantity'] != agg['net_quantity'] or 
                        existing['fill_count'] != agg['fill_count']):
                        
                        await conn.execute("""
                            UPDATE open_positions SET
                                avg_entry_price = $1,
                                filled_quantity = $2,
                                fill_count = $3,
                                total_cost_basis = $4,
                                last_fill_at = $5
                            WHERE id = $6
                        """,
                            agg['avg_entry_price'],
                            agg['net_quantity'],
                            agg['fill_count'],
                            abs(agg['total_cost']),
                            agg['last_fill'],
                            existing['id']
                        )
                        
                        self.logger.info(
                            f"   📊 Position updated: {symbol} "
                            f"{agg['net_quantity']:.2f} @ ${agg['avg_entry_price']:.4f} "
                            f"({agg['fill_count']} fills)"
                        )
                else:
                    # No existing position - get aggregation with auto-detected timestamp
                    agg = await self.get_aggregated_position(user_id, symbol)
                    
                    if agg and agg['net_quantity'] > 0:
                        # This is fill-only tracking - log for now
                        self.logger.info(
                            f"   📊 Aggregated fills: {symbol} {agg['net_side']} "
                            f"{agg['net_quantity']:.2f} @ ${agg['avg_entry_price']:.4f} "
                            f"({agg['fill_count']} fills, no open_positions record)"
                        )
                    
        except Exception as e:
            self.logger.error(f"Error syncing position: {e}")
            await log_error_to_db(
                self.db_pool, str(user_id), "POSITION_SYNC_ERROR",
                str(e), {"user_id": user_id, "symbol": symbol, "function": "sync_position_from_fills"}
            )
    
    # ==================== Exchange History Scanning ====================
    
    async def scan_exchange_fills(self, user_info: dict) -> List[dict]:
        """
        Scan exchange for recent fills and record any new ones.
        
        Returns list of newly recorded fills.
        """
        user_short = user_info['api_key'][:15] + "..."
        
        try:
            kraken_key, kraken_secret = self.decrypt_credentials(
                user_info['kraken_api_key_encrypted'],
                user_info['kraken_api_secret_encrypted']
            )
            
            if not kraken_key:
                return []
            
            exchange = self.get_exchange(user_info['api_key'], kraken_key, kraken_secret)
            if not exchange:
                return []
            
            # Fetch recent trades from Kraken
            trades = exchange.fetch_my_trades(limit=100)
            
            if not trades:
                return []
            
            new_fills = []
            symbols_affected = set()
            
            for trade in trades:
                # Check if recent (within lookback period)
                trade_timestamp = trade.get('timestamp', 0)
                if isinstance(trade_timestamp, (int, float)):
                    trade_age_hours = (time.time() * 1000 - trade_timestamp) / (1000 * 3600)
                    if trade_age_hours > FILL_LOOKBACK_HOURS:
                        continue
                
                # Record the fill
                fill_data = {
                    'order_id': trade.get('order'),
                    'id': trade.get('id'),
                    'symbol': trade.get('symbol'),
                    'side': trade.get('side'),
                    'price': trade.get('price'),
                    'amount': trade.get('amount'),
                    'cost': trade.get('cost'),
                    'timestamp': trade_timestamp,
                }
                
                was_new = await self.record_fill(user_info['id'], fill_data)
                if was_new:
                    new_fills.append(fill_data)
                    symbols_affected.add(trade.get('symbol'))
            
            # Sync positions for affected symbols
            for symbol in symbols_affected:
                await self.sync_user_position(user_info['id'], symbol)
            
            if new_fills:
                self.logger.info(f"⚡ {user_short}: Recorded {len(new_fills)} new fills")
                
                # Update fingerprint if user just got their first trades
                # This upgrades them from API key hash to trade history fingerprint
                await self.update_user_fingerprint(user_info['id'], exchange)
            
            return new_fills
            
        except Exception as e:
            self.logger.debug(f"Could not scan fills for {user_short}: {e}")
            return []
    
    # ==================== Position Monitoring ====================
    
    async def get_active_users(self) -> list:
        """Get all active users with Kraken credentials"""
        async with self.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT 
                    id,
                    api_key,
                    kraken_api_key_encrypted,
                    kraken_api_secret_encrypted,
                    fee_tier
                FROM follower_users
                WHERE kraken_api_key_encrypted IS NOT NULL
            """)
            return [dict(row) for row in rows]
    
    async def get_open_positions(self) -> list:
        """Fetch all open positions from database"""
        async with self.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT 
                    op.id,
                    op.user_id,
                    op.signal_id,
                    op.entry_order_id,
                    op.tp_order_id,
                    op.sl_order_id,
                    op.symbol,
                    op.kraken_symbol,
                    op.side,
                    op.quantity,
                    op.leverage,
                    op.entry_fill_price,
                    op.avg_entry_price,
                    op.filled_quantity,
                    op.fill_count,
                    op.total_cost_basis,
                    op.target_tp,
                    op.target_sl,
                    op.opened_at,
                    op.first_fill_at,
                    op.last_fill_at,
                    op.exit_hint,
                    op.close_fill_qty,
                    op.kind,
                    u.api_key as user_api_key,
                    u.kraken_api_key_encrypted,
                    u.kraken_api_secret_encrypted,
                    u.fee_tier
                FROM open_positions op
                JOIN follower_users u ON op.user_id = u.id
                WHERE op.status = 'open'
            """)
            return [dict(row) for row in rows]
    
    async def get_kraken_realized_pnl(self, exchange: ccxt.krakenfutures, kraken_symbol: str, since_timestamp: datetime = None) -> Dict[str, Any]:
        """
        Fetch realized P&L directly from Kraken trades.
        
        This is the SOURCE OF TRUTH for P&L - Kraken calculates it correctly
        accounting for actual fill prices, partial fills, and funding.
        
        Args:
            exchange: CCXT exchange instance
            kraken_symbol: Kraken symbol (e.g., PF_ADAUSD)
            since_timestamp: Only consider trades after this time
            
        Returns:
            {
                'realized_pnl': float,  # Sum of realized P&L from trades
                'trade_count': int,
                'avg_exit_price': float,
                'total_quantity': float,
                'trades': list  # Raw trade data for debugging
            }
        """
        try:
            # Fetch recent trades from Kraken
            trades = exchange.fetch_my_trades(kraken_symbol, limit=50)
            
            if not trades:
                self.logger.warning(f"No trades found for {kraken_symbol}")
                return None
            
            # Sort by timestamp descending (most recent first)
            trades.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
            
            # Filter to trades since the position opened
            if since_timestamp:
                since_ms = int(since_timestamp.timestamp() * 1000)
                trades = [t for t in trades if t.get('timestamp', 0) >= since_ms]
            
            if not trades:
                self.logger.warning(f"No trades found since {since_timestamp}")
                return None
            
            # Sum up realized P&L from trades
            # Note: CCXT may have this in different fields depending on exchange
            total_pnl = 0
            total_qty = 0
            weighted_price_sum = 0
            
            for trade in trades:
                # Try to get realized P&L from trade info
                # Kraken Futures includes this in the trade data
                info = trade.get('info', {})
                
                # Kraken Futures uses 'realized_pnl' in the raw response
                rpnl = None
                if 'realized_pnl' in info:
                    rpnl = float(info['realized_pnl'])
                elif 'realizedPnl' in info:
                    rpnl = float(info['realizedPnl'])
                elif 'pnl' in trade:
                    rpnl = float(trade['pnl'])
                
                if rpnl is not None:
                    total_pnl += rpnl
                
                # Also track quantity and price for weighted average
                qty = float(trade.get('amount', 0))
                price = float(trade.get('price', 0))
                total_qty += qty
                weighted_price_sum += qty * price
            
            avg_exit_price = weighted_price_sum / total_qty if total_qty > 0 else 0
            
            self.logger.info(f"📊 Kraken realized P&L for {kraken_symbol}: ${total_pnl:+.2f} from {len(trades)} trades")
            
            return {
                'realized_pnl': total_pnl,
                'trade_count': len(trades),
                'avg_exit_price': avg_exit_price,
                'total_quantity': total_qty,
                'trades': trades
            }
            
        except Exception as e:
            self.logger.error(f"Error fetching Kraken realized P&L: {e}")
            return None

    async def check_position_closed(self, exchange: ccxt.krakenfutures, kraken_symbol: str, side: str, quantity: float, tp_order_id: str, sl_order_id: str, user_api_key: str = 'unknown') -> Dict[str, Any]:
        """
        Check if position is still open on Kraken.
        
        Returns:
            - {'closed': False} if position still exists
            - {'closed': True, 'exit_price': price, 'exit_type': 'TP'/'SL'} if closed
        """
        try:
            positions = exchange.fetch_positions()
            
            self.logger.info(f"🔍 Kraken positions API returned {len(positions)} items")
            
            if positions:
                for i, pos in enumerate(positions):
                    pos_symbol = pos.get('symbol', 'Unknown')
                    pos_contracts = pos.get('contracts') or pos.get('contractSize') or 0
                    pos_side = pos.get('side', 'Unknown')
                    
                    self.logger.info(f"   Position {i}: symbol={pos_symbol}, contracts={pos_contracts}, side={pos_side}")
                    
                    if _position_matches(exchange, pos, kraken_symbol):
                        contracts = abs(float(pos_contracts))
                        if contracts > 0:
                            self.logger.info(f"✅ Position found: {pos_symbol} {pos_side} ({contracts} contracts)")
                            return {'closed': False, 'current_size': contracts}
            
            # T1LIVE-7: NO any-symbol fallback. An ADA close must be recorded while a BNB hold is open (and vice
            # versa); a position on another symbol proves nothing about this one.
            self.logger.info(f"📭 No open position for {kraken_symbol} in the Kraken API response")
            
            # No position found - check which order filled
            exit_type = 'UNKNOWN'
            try:
                open_orders = exchange.fetch_open_orders(kraken_symbol)
                tp_exists = any(o['id'] == tp_order_id for o in open_orders)
                sl_exists = any(o['id'] == sl_order_id for o in open_orders)
                
                if tp_exists and sl_exists:
                    self.logger.warning(f"⚠️ No position but both TP/SL orders exist for {kraken_symbol}")
                    return {'closed': False, 'anomaly': True}
                
                if not tp_exists and sl_exists:
                    exit_type = 'TP'
                elif tp_exists and not sl_exists:
                    exit_type = 'SL'
                else:
                    # Both orders gone - could be TP filled (which also cancels SL)
                    # Don't assume manual close - check recent trades below
                    self.logger.info(f"📊 Both TP/SL orders completed for {kraken_symbol} - checking trades for exit price")
                    
            except Exception as e:
                self.logger.warning(f"Could not check open orders: {e}")
            
            # Get exit price from recent trades
            exit_price = None
            try:
                trades = exchange.fetch_my_trades(kraken_symbol, limit=20)
                if trades:
                    # Most recent trade is likely the exit
                    trades.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
                    exit_price = float(trades[0].get('price', 0))
            except Exception as e:
                self.logger.warning(f"Could not get exit price: {e}")
            
            return {
                'closed': True,
                'exit_price': exit_price,
                'exit_type': exit_type
            }
            
        except Exception as e:
            # Retry once after 2s for transient Kraken API failures
            self.logger.warning(f"Position check failed, retrying in 2s: {e}")
            await asyncio.sleep(2)
            try:
                positions = exchange.fetch_positions()
                self.logger.info(f"🔍 Retry succeeded: Kraken returned {len(positions)} positions")
                # Re-run the same position matching logic
                if positions:
                    for pos in positions:
                        if _position_matches(exchange, pos, kraken_symbol):
                            contracts = abs(float(pos.get('contracts') or pos.get('contractSize') or 0))
                            if contracts > 0:
                                return {'closed': False, 'current_size': contracts}
                # No positions found on retry — return closed:False to recheck next cycle
                # rather than marking closed on a potentially incomplete API response
                return {'closed': False, 'retry_no_positions': True}
            except Exception as retry_err:
                self.logger.error(f"Retry also failed: {retry_err}")
                await log_error_to_db(
                    self.db_pool, user_api_key, "POSITION_CHECK_ERROR",
                    str(retry_err), {"symbol": kraken_symbol, "function": "check_position_closed", "retry": True}
                )
                return {'closed': False, 'error': str(retry_err)}
    
    async def record_trade_close(self, position: dict, exit_price: float, exit_type: str, closed_at: datetime, kraken_pnl: float = None):
        """
        Record a closed position as ONE trade with actual P&L.
        
        IMPORTANT: Only records trades that match a Nike Rocket signal.
        Manual trades are skipped to avoid charging fees on user's own trades.
        
        v3.0 UPDATE: Uses Kraken's realized P&L when available (source of truth).
        Falls back to calculated P&L if Kraken P&L not available.
        """
        try:
            # Use aggregated entry if available, otherwise fall back to single entry
            entry_price = position.get('avg_entry_price') or position.get('entry_fill_price')
            position_size = position.get('filled_quantity') or position.get('quantity')
            fill_count = position.get('fill_count') or 1
            leverage = position.get('leverage', 1)
            side = position.get('side')
            # Normalize side to LONG/SHORT (may come as BUY/SELL or long/short from sources)
            if side and side.upper() in ('BUY', 'LONG'):
                side = 'LONG'
            elif side and side.upper() in ('SELL', 'SHORT'):
                side = 'SHORT'
            symbol = position['symbol']
            
            if not entry_price or not position_size:
                self.logger.error("Missing entry price or position size")
                return False
            
            # ==================== SAFETY CHECK: Entry != Exit ====================
            # If entry_price equals exit_price, something is wrong (fills corrupted)
            if abs(entry_price - exit_price) < 0.00001:
                self.logger.error(
                    f"⚠️ BUG DETECTED: entry_price ({entry_price}) equals exit_price ({exit_price})! "
                    f"This likely means exit fill was included in entry aggregation. "
                    f"Using entry_fill_price as fallback."
                )
                # Fall back to original entry_fill_price from order
                entry_price = position.get('entry_fill_price')
                if not entry_price or abs(entry_price - exit_price) < 0.00001:
                    self.logger.error("   ❌ entry_fill_price also invalid - skipping trade recording")
                    return False
            
            # ==================== SIGNAL MATCHING CHECK ====================
            # Check if this trade matches a Nike Rocket signal
            # If the position already has a signal_id (from open_positions), use it
            # Otherwise, try to find a matching signal in the signals table
            
            signal_id = position.get('signal_id')
            
            if not signal_id:
                # Position doesn't have signal_id - check signals table
                matching_signal = await self.find_matching_signal(symbol, side)
                
                if not matching_signal:
                    # No matching signal - this is a MANUAL TRADE
                    self.logger.info(f"⏭️ SKIPPING manual trade: {symbol} {side}")
                    self.logger.info(f"   (No Nike Rocket signal found - user's own trade)")
                    self.logger.info(f"   Entry: ${entry_price:.4f}, Exit: ${exit_price:.4f}")
                    
                    # Calculate P&L for logging only (not recorded/charged)
                    if side == 'LONG':
                        manual_pnl = (exit_price - entry_price) * position_size
                    else:
                        manual_pnl = (entry_price - exit_price) * position_size
                    self.logger.info(f"   P&L (not tracked): ${manual_pnl:+.2f}")
                    
                    # Still mark fills and position as processed to avoid reprocessing
                    async with self.db_pool.acquire() as conn:
                        if position.get('id'):
                            # Use base symbol matching (handles ADA/USD:USD vs ADA/USDT format differences)
                            base_symbol = self.get_base_symbol(symbol)
                            
                            # Only assign fills from THIS position's time window
                            # Use opened_at as lower bound to avoid old orphaned fills
                            opened_at = position.get('opened_at')
                            # Validate opened_at is a proper datetime (not interval/timedelta)
                            if opened_at and isinstance(opened_at, datetime) and not isinstance(opened_at, timedelta):
                                await conn.execute("""
                                    UPDATE position_fills
                                    SET position_id = $1
                                    WHERE user_id = $2
                                    AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $3
                                    AND position_id IS NULL
                                    AND fill_timestamp >= $4::timestamp
                                """, position['id'], position['user_id'], base_symbol, opened_at)
                            else:
                                # Fallback if no valid opened_at
                                if opened_at and not isinstance(opened_at, datetime):
                                    self.logger.warning(f"Invalid opened_at type {type(opened_at).__name__} for position {position.get('id')} - skipping time filter")
                                await conn.execute("""
                                    UPDATE position_fills
                                    SET position_id = $1
                                    WHERE user_id = $2
                                    AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $3
                                    AND position_id IS NULL
                                """, position['id'], position['user_id'], base_symbol)

                            await conn.execute("""
                                UPDATE open_positions
                                SET status = 'closed_manual', last_fill_at = NOW()
                                WHERE id = $1
                            """, position['id'])
                    
                    return False  # Not recorded (manual trade)
                
                signal_id = matching_signal.get('signal_id') or matching_signal.get('id')
            
            # ==================== PROCEED WITH RECORDING ====================
            # This is a Nike Rocket signal trade - record it (NO FEE - 30-day billing)
            
            # ==================== P&L CALCULATION ====================
            # PREFER Kraken's realized P&L (source of truth) when available
            # Fall back to calculated P&L if Kraken P&L not available OR is zero
            # Note: Kraken's fetch_my_trades() doesn't always include realized_pnl
            
            calculated_pnl = None
            if side == 'LONG':
                calculated_pnl = (exit_price - entry_price) * position_size
            else:  # SHORT
                calculated_pnl = (entry_price - exit_price) * position_size
            
            # Use Kraken P&L only if it's non-zero (CCXT often returns 0 when data not available)
            if kraken_pnl is not None and abs(kraken_pnl) > 0.01:
                profit_usd = kraken_pnl
                pnl_source = "kraken"
                
                # Log if there's a significant difference between calculated and Kraken P&L
                if calculated_pnl is not None:
                    diff = abs(profit_usd - calculated_pnl)
                    if diff > 1.0:  # More than $1 difference
                        self.logger.info(
                            f"   ℹ️ P&L difference: Kraken=${profit_usd:+.2f}, Calculated=${calculated_pnl:+.2f}, "
                            f"Diff=${diff:.2f} (Kraken includes fees/funding)"
                        )
            else:
                profit_usd = calculated_pnl
                pnl_source = "calculated"
                if kraken_pnl is not None and abs(kraken_pnl) < 0.01:
                    self.logger.info(f"   Using calculated P&L: ${profit_usd:+.2f} (Kraken returned $0 - API limitation)")
                else:
                    self.logger.info(f"   Using calculated P&L: ${profit_usd:+.2f} (Kraken P&L not available)")
            
            # Calculate profit percent with division by zero protection
            if entry_price > 0:
                profit_percent = ((exit_price - entry_price) / entry_price) * 100
                if side == 'SHORT':
                    profit_percent = -profit_percent
            else:
                profit_percent = 0
                self.logger.error(f"Invalid entry_price of {entry_price} for position {position.get('id')}")
            
            # 30-DAY BILLING: No per-trade fee calculation
            # Fee is calculated at end of 30-day cycle by billing_service_30day.py
            fee_charged = 0  # Always 0 - fees handled by billing service
            
            # Generate trade ID
            trade_id = f"trade_{secrets.token_urlsafe(12)}"
            
            # Round profit to 2 decimal places to prevent float drift between
            # incremental addition (current_cycle_profit += x) and SUM(profit_usd)
            profit_usd = round(profit_usd, 2)

            async with self.db_pool.acquire() as conn:
                # Explicit transaction: trade INSERT, profit UPDATE, and position
                # status must all succeed or all roll back together
                async with conn.transaction():
                    # Record the trade (fee_charged = 0)
                    await conn.execute("""
                        INSERT INTO trades
                        (user_id, signal_id, trade_id, kraken_order_id, opened_at, closed_at,
                         symbol, side, entry_price, exit_price, position_size, leverage,
                         profit_usd, profit_percent, exit_type, fee_charged, notes)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
                    """,
                        position['user_id'],
                        str(signal_id) if signal_id else None,
                        trade_id,
                        position.get('entry_order_id'),
                        position.get('opened_at') or position.get('first_fill_at'),
                        closed_at,
                        symbol,
                        side,
                        entry_price,
                        exit_price,
                        position_size,
                        leverage,
                        profit_usd,
                        profit_percent,
                        exit_type,
                        fee_charged,  # Always 0 for 30-day billing
                        f"Signal trade. {fill_count} fills. Entry: ${entry_price:.4f}. P&L source: {pnl_source}"
                    )

                    # Update user stats - accumulate profit for 30-day billing
                    # Note: total_fees NOT updated here - handled by billing service at cycle end
                    await conn.execute("""
                        UPDATE follower_users SET
                            total_trades = COALESCE(total_trades, 0) + 1,
                            total_profit = COALESCE(total_profit, 0) + $1,
                            current_cycle_profit = COALESCE(current_cycle_profit, 0) + $1,
                            current_cycle_trades = COALESCE(current_cycle_trades, 0) + 1
                        WHERE id = $2
                    """, profit_usd, position['user_id'])

                    # Start billing cycle if not started (FALLBACK - primary trigger is on position OPEN)
                    # Use position's opened_at to ensure the trade is included in the cycle
                    position_opened_at = position.get('opened_at') or position.get('first_fill_at')
                    if position_opened_at:
                        await conn.execute("""
                            UPDATE follower_users SET
                                billing_cycle_start = $2
                            WHERE id = $1 AND billing_cycle_start IS NULL
                        """, position['user_id'], position_opened_at)
                    else:
                        # Ultimate fallback - shouldn't happen
                        await conn.execute("""
                            UPDATE follower_users SET
                                billing_cycle_start = CURRENT_TIMESTAMP
                            WHERE id = $1 AND billing_cycle_start IS NULL
                        """, position['user_id'])

                    # Mark fills as assigned to this position (audit trail)
                    if position.get('id'):
                        # Use base symbol matching (handles ADA/USD:USD vs ADA/USDT format differences)
                        base_symbol = self.get_base_symbol(symbol)

                        # Only assign fills from THIS position's time window
                        # Use opened_at as lower bound to avoid old orphaned fills
                        opened_at = position.get('opened_at')
                        # Validate opened_at is a proper datetime (not interval/timedelta)
                        if opened_at and isinstance(opened_at, datetime) and not isinstance(opened_at, timedelta):
                            await conn.execute("""
                                UPDATE position_fills
                                SET position_id = $1
                                WHERE user_id = $2
                                AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $3
                                AND position_id IS NULL
                                AND fill_timestamp >= $4::timestamp
                            """, position['id'], position['user_id'], base_symbol, opened_at)
                        else:
                            # Fallback if no valid opened_at
                            if opened_at and not isinstance(opened_at, datetime):
                                self.logger.warning(f"Invalid opened_at type {type(opened_at).__name__} for position {position.get('id')} - skipping time filter")
                            await conn.execute("""
                                UPDATE position_fills
                                SET position_id = $1
                                WHERE user_id = $2
                                AND SPLIT_PART(SPLIT_PART(symbol, '/', 1), ':', 1) = $3
                                AND position_id IS NULL
                            """, position['id'], position['user_id'], base_symbol)

                        # Mark position as closed and update last_fill_at
                        await conn.execute("""
                            UPDATE open_positions
                            SET status = 'closed', last_fill_at = NOW()
                            WHERE id = $1
                        """, position['id'])
            
            # Log result
            emoji = "🟢" if profit_usd >= 0 else "🔴"
            self.logger.info(f"{emoji} SIGNAL TRADE closed: {symbol} {side}")
            self.logger.info(f"   Entry: ${entry_price:.4f} (avg from {fill_count} fills)")
            self.logger.info(f"   Exit: ${exit_price:.4f} ({exit_type})")
            self.logger.info(f"   Size: {position_size:.2f} contracts")
            self.logger.info(f"   P&L: ${profit_usd:+.2f} ({profit_percent:+.2f}%)")
            self.logger.info(f"   📅 P&L added to 30-day billing cycle")
            
            return True
            
        except Exception as e:
            self.logger.error(f"Error recording trade close: {e}")
            import traceback
            traceback.print_exc()
            await log_error_to_db(
                self.db_pool, str(position.get('user_id', 'unknown')), "TRADE_CLOSE_RECORD_ERROR",
                str(e), {"position_id": position.get('id'), "symbol": position.get('symbol'), "traceback": traceback.format_exc()[:500]}
            )
            return False
    
    async def _hold_sitout(self, position: dict, reason: str):
        """Record that this follower sits out the hold's master_trade_id for good (stopped out / needs review).
        Never raises; a failed write is an error_logs alarm (the open_positions row of the trade still blocks a
        re-entry, so this is the second lock, not the only one)."""
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute(SQL_HOLD_SITOUT_INSERT, position['user_id'], position.get('signal_id'), reason)
        except Exception as e:
            self.logger.error(f"   ⚠️ hold sit-out not recorded for position {position.get('id')}: {e}")
            await log_error_to_db(self.db_pool, str(position.get('user_id', 'unknown')), "HOLD_SITOUT_FAILED",
                                  str(e)[:200], {"position_id": position.get('id')})

    async def _fresh_exit_fields(self, position: dict):
        """Re-read exit_hint / close_fill_qty (and whether a close job is busy) from the DB into `position`. Returns
        'DEFER' when the master close that wrote the hint has not recorded its fill yet and is still in flight (this
        process's in-flight token, or a pending / just-done close job); 'DEFER' also on a failed read (fail closed:
        the next cycle looks again). A missing row leaves `position` as it was."""
        try:
            async with self.db_pool.acquire() as conn:
                row = await conn.fetchrow(SQL_EXIT_LABEL, position['id'])
        except Exception as e:
            self.logger.warning(f"⚠️ exit_hint read failed for position {position.get('id')}: {e}")
            return 'DEFER'
        if not row:
            return None
        position['exit_hint'], position['close_fill_qty'] = row['exit_hint'], row['close_fill_qty']
        try:
            filled = float(row['close_fill_qty'] or 0)
        except (TypeError, ValueError):
            filled = 0.0
        if row['exit_hint'] in ('TIME', 'LEADER') and filled <= 0 and (
                follower_guard.is_inflight(position.get('user_id')) or row.get('job_busy')):
            return 'DEFER'
        return None

    async def _hold_flat_confirmed(self, exchange, kraken_symbol, side, qty, tp_oid, sl_oid, user_api_key) -> bool:
        """A second symbol-scoped read VERIFY_FLAT_GAP_S later must also say closed. Any error or a live position
        is 'not confirmed' (the row then stays open and the next monitor cycle looks again)."""
        await asyncio.sleep(HOLD_FLAT_CONFIRM_GAP_S)
        try:
            again = await self.check_position_closed(exchange, kraken_symbol, side, qty, tp_oid, sl_oid, user_api_key)
        except Exception as e:
            self.logger.warning(f"   ⚠️ hold flat confirmation read failed: {e}")
            return False
        return again.get('closed') is True and not again.get('anomaly')

    async def check_position(self, position: dict):
        """Check a single position - is it still open on Kraken?"""
        user_short = position['user_api_key'][:15] + "..."
        
        try:
            kraken_key, kraken_secret = self.decrypt_credentials(
                position['kraken_api_key_encrypted'],
                position['kraken_api_secret_encrypted']
            )
            
            if not kraken_key:
                self.logger.error(f"❌ {user_short}: Cannot decrypt credentials")
                return
            
            exchange = self.get_exchange(position['user_api_key'], kraken_key, kraken_secret)
            if not exchange:
                return
            
            # NOTE: DO NOT scan fills here before checking if position closed!
            # Scanning fills before recording trade close will pick up the EXIT fill
            # and corrupt avg_entry_price (making entry = exit, P&L = 0)
            # Fill scanning happens AFTER trade close is recorded (see end of function)
            
            kraken_symbol = position['kraken_symbol']
            
            # Store user_info for later fill scanning (after trade recorded)
            user_info = {
                'id': position['user_id'],
                'api_key': position['user_api_key'],
                'kraken_api_key_encrypted': position['kraken_api_key_encrypted'],
                'kraken_api_secret_encrypted': position['kraken_api_secret_encrypted'],
            }
            
            # Check if position is still open
            result = await self.check_position_closed(
                exchange, 
                kraken_symbol, 
                position['side'], 
                position.get('filled_quantity') or position['quantity'],
                position['tp_order_id'],
                position['sl_order_id'],
                position['user_api_key']
            )
            
            if not result.get('closed'):
                if result.get('anomaly'):
                    self.logger.warning(f"⚠️ {user_short}: Anomaly detected - continuing to monitor")
                if result.get('manual_close'):
                    async with self.db_pool.acquire() as conn:
                        await conn.execute(
                            "UPDATE open_positions SET status = 'needs_review' WHERE id = $1",
                            position['id']
                        )
                    self.logger.warning(f"⚠️ {user_short}: Manual close detected - marked for review")
                return
            
            # T1LIVE-7 (review H1): ONE empty positions read is never proof that a hold is flat. Before ANY status
            # change, trade record or leg cancel on a hold row, the flat must be confirmed by a second read.
            if _is_hold(position) and not await self._hold_flat_confirmed(
                    exchange, kraken_symbol, position['side'], position.get('filled_quantity') or position['quantity'],
                    position.get('tp_order_id'), position.get('sl_order_id'), position['user_api_key']):
                self.logger.warning(f"⚠️ {user_short}: hold {kraken_symbol} read flat once but is not confirmed - "
                                    f"row stays open, SL untouched")
                return

            # T1LIVE-7 (audit 2): the row this cycle started with may be minutes old. A leader-exit / time-exit close
            # writes exit_hint and close_fill_qty AFTER we loaded it, so read both again now that the position is
            # flat; while that close is still running (hint set, no fill yet, user in flight or its job busy) the
            # label is not final: defer to the next cycle instead of mislabelling (hold -> needs_review).
            fresh = await self._fresh_exit_fields(position)
            if fresh == 'DEFER':
                self.logger.info(f"⏳ {user_short}: a master close of {kraken_symbol} is still running - label deferred")
                return

            # Position closed
            exit_price = result.get('exit_price')
            exit_type = result.get('exit_type', 'UNKNOWN')
            
            if exit_price is None:
                self.logger.warning(f"⚠️ {user_short}: Could not get exit price - marked for review")
                async with self.db_pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE open_positions SET status = 'needs_review' WHERE id = $1",
                        position['id']
                    )
                return
            
            hold = _is_hold(position)
            if hold:
                # T1LIVE-7: a hold has no TP (target_tp is NULL and never read). Its exit is LEADER (the leader_exit
                # close filled), SL (at/below the stop) or unknown -> needs_review, no trade recorded.
                exit_type = hold_exit_type(position, exit_price)
                if exit_type is None:
                    self.logger.warning(f"⚠️ {user_short}: HOLD exit on {position['symbol']} @ ${exit_price} is neither "
                                        f"the leader exit nor the stop - marked for review")
                    async with self.db_pool.acquire() as conn:
                        await conn.execute(
                            "UPDATE open_positions SET status = 'needs_review' WHERE id = $1",
                            position['id']
                        )
                    await self._hold_sitout(position, 'NEEDS_REVIEW')
                    # the hold's SL is NOT cancelled on an unknown exit (review H1): a leftover reduce-only stop is
                    # the lesser risk and the guardian / an admin decides
                    return
                self.logger.info(f"🐗 {user_short}: HOLD exit {exit_type} on {position['symbol']} @ ${exit_price:.4f}")
            else:
                entry = position.get('avg_entry_price') or position['entry_fill_price']
                tp = position['target_tp']
                sl = position['target_sl']
                dist_to_tp = abs(exit_price - tp)
                dist_to_sl = abs(exit_price - sl)
            
            if hold:
                pass
            elif _time_exit_hint(position):
                # T08 master CLOSE: execute_close wrote exit_hint='TIME' before its reduce-only close and recorded
                # a non-zero close fill, so this exit was the 168 h time exit, not the SL/TP
                exit_type = 'TIME'
                self.logger.info(f"⏱️ {user_short}: TIME EXIT (master CLOSE) on {position['symbol']} @ ${exit_price:.4f}")
            elif _leader_exit_hint(position):
                # T1LIVE-7: the leader (Binance) exited and execute_close followed it (exit_hint 'LEADER' + a fill)
                exit_type = 'LEADER'
                self.logger.info(f"🧭 {user_short}: LEADER EXIT (master CLOSE) on {position['symbol']} @ ${exit_price:.4f}")
            elif dist_to_tp < dist_to_sl:
                exit_type = 'TP'
                self.logger.info(f"🎯 {user_short}: TP HIT on {position['symbol']} @ ${exit_price:.4f}")
            else:
                exit_type = 'SL'
                self.logger.info(f"🛑 {user_short}: SL HIT on {position['symbol']} @ ${exit_price:.4f}")
            
            # ==================== FETCH KRAKEN REALIZED P&L ====================
            # Use Kraken's P&L as source of truth instead of calculating ourselves
            # This accounts for actual fill prices, partial fills, slippage, etc.
            kraken_pnl_data = await self.get_kraken_realized_pnl(
                exchange, 
                kraken_symbol, 
                since_timestamp=position.get('opened_at')
            )
            
            kraken_pnl = None
            if kraken_pnl_data and kraken_pnl_data.get('realized_pnl') is not None:
                kraken_pnl = kraken_pnl_data['realized_pnl']
                self.logger.info(f"   💰 Kraken realized P&L: ${kraken_pnl:+.2f}")
            else:
                self.logger.warning(f"   ⚠️ Could not fetch Kraken P&L, will calculate from prices")
            
            # Record the trade closure
            await self.record_trade_close(position, exit_price, exit_type, datetime.utcnow(), kraken_pnl=kraken_pnl)
            if hold and exit_type == 'SL':
                await self._hold_sitout(position, 'STOPPED_OUT')    # never re-entered on this master_trade_id
            
            # Cancel remaining order(s): a TIME exit cancels both recorded legs; OrderNotFound counts as done
            if hold:
                remaining = [('SL', position.get('sl_order_id'))] if exit_type == 'LEADER' else []
            elif exit_type in ('TIME', 'LEADER'):
                remaining = [('SL', position.get('sl_order_id')), ('TP', position.get('tp_order_id'))]
            elif exit_type == 'TP':
                remaining = [('SL', position['sl_order_id'])]
            else:
                remaining = [('TP', position['tp_order_id'])]
            for leg_name, remaining_order in remaining:
                if not remaining_order:
                    continue
                try:
                    exchange.cancel_order(remaining_order, kraken_symbol)
                    self.logger.info(f"   ✅ Cancelled remaining {leg_name} order")
                except ccxt.OrderNotFound:
                    self.logger.info(f"   ✅ Remaining {leg_name} order already gone")
                except Exception as e:
                    self.logger.debug(f"   Could not cancel order: {e}")
            
            # NOW scan fills (after trade is recorded with correct entry price)
            # This ensures the exit fill is recorded for audit trail
            await self.scan_exchange_fills(user_info)
                
        except Exception as e:
            self.logger.error(f"❌ Error checking position {position['id']}: {e}")
            import traceback
            traceback.print_exc()
            await log_error_to_db(
                self.db_pool, position.get('user_api_key', 'unknown'), "POSITION_MONITOR_ERROR",
                str(e), {"position_id": position['id'], "symbol": position.get('symbol'), "traceback": traceback.format_exc()[:500]}
            )
    
    async def check_all_positions(self):
        """
        Check all open positions and scan for new fills
        
        SCALED FOR 5000+ USERS:
        - Random shuffle for complete fairness
        - Parallel batch execution (50 positions/users per batch)
        - 100ms delay between batches to stay within rate limits
        - 5000 users completes in ~15-30 seconds per cycle
        """
        # BATCH SETTINGS
        BATCH_SIZE = 50  # Position checks are lighter (~1 token each)
        BATCH_DELAY = 0.1  # 100ms between batches
        
        positions = await self.get_open_positions()
        
        if positions:
            # FAIRNESS: Randomize check order
            positions_list = list(positions)
            random.shuffle(positions_list)
            
            self.logger.debug(f"📊 Checking {len(positions_list)} open positions...")
            
            # PARALLEL BATCH EXECUTION for position checks
            for i in range(0, len(positions_list), BATCH_SIZE):
                batch = positions_list[i:i + BATCH_SIZE]
                
                # Execute batch in parallel
                await asyncio.gather(*[
                    self.check_position(position) for position in batch
                ], return_exceptions=True)
                
                # Rate limit delay between batches
                if i + BATCH_SIZE < len(positions_list):
                    await asyncio.sleep(BATCH_DELAY)
        
        # Scan fills for ALL active users (not just those without positions)
        # This ensures ENTRY fills are captured while position is open
        # v2.8 FIX: Previously only scanned users WITHOUT positions, 
        # which meant entry fills were never captured → NULL avg_entry_price on close
        users = await self.get_active_users()
        
        # FAIRNESS: Randomize scan order
        users_to_scan = list(users)
        random.shuffle(users_to_scan)
        
        # PARALLEL BATCH EXECUTION for fill scans
        for i in range(0, len(users_to_scan), BATCH_SIZE):
            batch = users_to_scan[i:i + BATCH_SIZE]
            
            # Execute batch in parallel
            await asyncio.gather(*[
                self.scan_exchange_fills(user) for user in batch
            ], return_exceptions=True)
            
            # Rate limit delay between batches
            if i + BATCH_SIZE < len(users_to_scan):
                await asyncio.sleep(BATCH_DELAY)
    
    async def run(self):
        """Main loop - checks positions every 60 seconds"""
        self.logger.info("=" * 60)
        self.logger.info("📊 POSITION MONITOR v3.0 STARTED")
        self.logger.info("=" * 60)
        self.logger.info(f"🔄 Check interval: {CHECK_INTERVAL_SECONDS} seconds")
        self.logger.info(f"💰 Fee tiers: {get_tier_display('team')}, {get_tier_display('vip')}, {get_tier_display('standard')}")
        self.logger.info(f"📅 30-Day Rolling Billing: Fees charged at cycle end, not per-trade")
        self.logger.info(f"📝 Position-based tracking: Aggregates fills → 1 trade per position")
        self.logger.info("=" * 60)
        
        check_count = 0
        last_status_log = datetime.now()
        
        while True:
            try:
                check_count += 1
                
                await self.check_all_positions()
                
                # Log status every 5 minutes
                if (datetime.now() - last_status_log).total_seconds() >= 300:
                    positions = await self.get_open_positions()
                    users = await self.get_active_users()
                    self.logger.info(
                        f"💓 Monitor alive - Check #{check_count}, "
                        f"{len(positions)} positions, {len(users)} users"
                    )
                    last_status_log = datetime.now()
                
                await asyncio.sleep(CHECK_INTERVAL_SECONDS)
                
            except asyncio.CancelledError:
                self.logger.info("🛑 Position monitor cancelled")
                break
                
            except Exception as e:
                self.logger.error(f"❌ Error in position monitor: {e}")
                import traceback
                traceback.print_exc()
                await log_error_to_db(
                    self.db_pool, "system", "POSITION_MONITOR_LOOP_ERROR",
                    str(e), {"check_count": check_count, "traceback": traceback.format_exc()[:500]}
                )
                await asyncio.sleep(10)


async def start_position_monitor(db_pool):
    """Start the position monitor (call from main.py startup)"""
    await asyncio.sleep(40)
    
    logger.info("🚀 Starting position monitor v3...")
    
    monitor = PositionMonitor(db_pool)
    await monitor.run()
