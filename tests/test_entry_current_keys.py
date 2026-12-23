"""
An entry is built from the Kraken keys stored NOW, not from the row read at the start of the cycle: a customer can
change them in between (setup-agent refuses only while the in-flight token is held). The open_positions row is written
after the entry and its legs, so a trade on the old account read through the new one would look flat.
"""
import asyncio
import re

import pytest

import follower_guard
import hosted_trading_loop as htl
from tests.fakes import fast_sleep, notify_log  # noqa: F401  (pytest fixtures)
from tests.fakes.fake_krakenfutures import FakeKrakenFutures
from tests.test_bracket_sl_first import _setup
from tests.test_hold_entry import _env

SQL_KEYS = 'SELECT kraken_api_key_encrypted, kraken_api_secret_encrypted FROM follower_users WHERE id = $1'
KINDS = ('ada', 'hold')


class Case:
    """One pending delivery of one user, as the cycle read it; `enter()` runs the real entry method."""

    def __init__(self, monkeypatch, kind, locked=False):
        if kind == 'ada':
            self.loop, self.db, self.pool, self.ex, self.user, self.item = _setup(monkeypatch)
            run, body = self.loop.execute_trade, self.loop._execute_trade_locked
        else:
            e = _env(monkeypatch)
            self.loop, self.db, self.pool, self.ex, self.user = e.loop, e.db, e.pool, e.ex, e.user
            row = e.hold.add_delivery(e.user)
            self.item = {k: row[k] for k in ('delivery_id', 'offer_ms', 'signal_db_id', 'signal_id', 'master_trade_id',
                                             'symbol', 'stop_loss')}
            self.item.update(ref_entry=row['entry_price'], r_b=row['hold_r_b'], n2=row['hold_n2'])
            run, body = self.loop.execute_hold_entry, self.loop._execute_hold_locked
        if locked:                                    # the entry as it was: the body under the token, no re-read
            async def run(user, item):
                token = follower_guard.mark(user['id'])
                try:
                    return await body(user, item)
                finally:
                    follower_guard.clear(user['id'], token)
        self._run = run

    async def enter(self):
        return await self._run(dict(self.user), dict(self.item))

    def acks(self):
        return self.pool.sql('SET acknowledged = true')


def _switch_keys(monkeypatch, case):
    """The stored pair changes after the cycle read it. Returns (the cycle's stale row, the new account's client)."""
    key = case.user['api_key']
    stale = dict(case.user, kraken_api_key_encrypted='old-key', kraken_api_secret_encrypted='old-secret')
    case.loop._exchange_creds[key] = ('old-key', 'old-secret')
    case.user['kraken_api_key_encrypted'], case.user['kraken_api_secret_encrypted'] = 'new-key', 'new-secret'
    case.db.users = [case.user]
    new = FakeKrakenFutures(name=key)
    built = []

    def client(config):
        built.append((config['apiKey'], config['secret']))
        return new
    monkeypatch.setattr(htl.ccxt, 'krakenfutures', client)
    case.loop.decrypt_credentials = lambda k, s: (k, s)
    case.user = stale
    return built, new


@pytest.mark.parametrize('kind', KINDS)
async def test_the_entry_goes_to_the_keys_stored_now(monkeypatch, fast_sleep, notify_log, kind):
    case = Case(monkeypatch, kind)
    built, new = _switch_keys(monkeypatch, case)
    assert await case.enter() is True
    assert built == [('new-key', 'new-secret')]
    assert new.calls('create_market_order') and case.ex.calls() == []


def _broken_read(monkeypatch, case, how):
    """Returns a function that mends the read again."""
    if how == 'error':
        case.pool.fail_on(SQL_KEYS, RuntimeError('db down'))
        return case.pool._fail.clear
    if how == 'hang':
        monkeypatch.setattr(htl, 'ENTRY_KEY_READ_TIMEOUT_S', 0.05, raising=False)
        real = case.pool._dispatch

        async def slow(method, sql, args):
            if ' '.join(sql.split()) == SQL_KEYS:
                await asyncio.Event().wait()
            return await real(method, sql, args)
        monkeypatch.setattr(case.pool, '_dispatch', slow)
        return lambda: monkeypatch.setattr(case.pool, '_dispatch', real)
    row = None if how == 'gone' else {'kraken_api_key_encrypted': None, 'kraken_api_secret_encrypted': None}
    case.pool.on(SQL_KEYS, lambda m, s, a: row)
    return lambda: case.pool._handlers.pop(0)


@pytest.mark.parametrize('how', ['error', 'hang', 'gone', 'empty'])
@pytest.mark.parametrize('kind', KINDS)
async def test_no_current_keys_no_entry_and_the_delivery_stays_open(monkeypatch, fast_sleep, notify_log, kind, how):
    case = Case(monkeypatch, kind)
    mend = _broken_read(monkeypatch, case, how)
    assert await asyncio.wait_for(case.enter(), 2) is False
    assert case.ex.calls() == [] and case.acks() == []
    assert follower_guard.is_inflight(case.user['id']) is False
    mend()
    assert await case.enter() is True                  # the next cycle


@pytest.mark.parametrize('kind', KINDS)
async def test_the_keys_are_read_under_the_in_flight_token(monkeypatch, fast_sleep, notify_log, kind):
    case = Case(monkeypatch, kind)
    held = []

    def read(method, sql, args):
        held.append(follower_guard.is_inflight(args[0]))
        return dict(case.user)
    case.pool.on(SQL_KEYS, read)
    assert await case.enter() is True
    assert held == [True]


def _trace(case):
    """Exchange calls and database statements, without what differs between two environments."""
    def clean(value):
        text = repr(value).replace(case.user['api_key'], 'KEY').replace(case.user['email'], 'EMAIL')
        text = re.sub(r'ord-\d+', 'ord', text.replace(str(case.user['id']), 'UID'))
        text = re.sub(r'datetime\.datetime\([^)]*\)', 'T', text)
        return re.sub(r'\b1[6-9]\d{11}\b', 'MS', text)
    return ([clean(c) for c in case.ex.calls()],
            [clean((method, sql)) for method, sql, _ in case.pool.calls if sql != SQL_KEYS])


@pytest.mark.parametrize('kind', KINDS)
async def test_with_unchanged_keys_the_entry_is_call_for_call_as_before(monkeypatch, fast_sleep, notify_log, kind):
    before, now = Case(monkeypatch, kind, locked=True), None
    first = await before.enter()
    then = _trace(before)
    now = Case(monkeypatch, kind)
    assert await now.enter() == first is True
    assert _trace(now) == then
    assert len(now.pool.sql(SQL_KEYS)) == 1 and before.pool.sql(SQL_KEYS) == []
