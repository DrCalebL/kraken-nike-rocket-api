"""
A renewed Kraken key is used at once (spec 2026-12-23 account-billing consensus 3.7): the trading loop, position
monitor and guardian rebuild a user's cached ccxt client when the key changes, never for the same key.
"""
import asyncio
import threading

import ccxt
import pytest
from cryptography.fernet import Fernet

import position_guardian as pg
import position_monitor as pm
from hosted_trading_loop import HostedTradingLoop
from tests.fakes.fake_pool import FakePool

U = 'nk_renewed_key_user'
OLD, NEW = ('old-key', 'old-secret'), ('new-key', 'new-secret')


class Client:
    built, fail_build, fail_markets, gate = [], False, False, None

    def __init__(self, config):
        if Client.fail_build:
            raise ccxt.NetworkError('build failed')
        self.apiKey, self.secret, self.loads = config['apiKey'], config['secret'], 0
        Client.built.append(self)

    def load_markets(self):
        self.loads += 1
        if Client.gate and self.apiKey == OLD[0]:
            Client.gate[0].set()
            Client.gate[1].wait(5)
        if Client.fail_markets:
            raise ccxt.NetworkError('markets failed')
        return {}


class Sut:
    """One of the three classes behind one call: get(row) -> client or None."""

    def __init__(self, kind, cipher):
        self.kind, self.cipher = kind, cipher
        self.obj = {'loop': HostedTradingLoop, 'monitor': pm.PositionMonitor,
                    'guardian': pg.PositionGuardian}[kind](FakePool())

    def row(self, pair):
        enc = [self.cipher.encrypt(v.encode()).decode() for v in pair] if pair else [None, None]
        return {'id': 1, 'api_key': U, 'kraken_api_key_encrypted': enc[0], 'kraken_api_secret_encrypted': enc[1]}

    def get(self, row):
        if self.kind == 'loop':
            try:
                return self.obj.get_or_create_exchange(row)
            except Exception as e:
                assert not any(v in str(e) for v in OLD + NEW)
                return None
        if self.kind == 'monitor':          # its callers decrypt first and pass the plain pair
            plain = self.obj.decrypt_credentials(row['kraken_api_key_encrypted'] or '',
                                                 row['kraken_api_secret_encrypted'] or '')
            if row['kraken_api_key_encrypted'] and not plain[0]:
                return None                 # both callers stop here on a bad decrypt
            return self.obj.get_exchange(U, *plain)
        return asyncio.run(self.obj._exchange_for(row))


@pytest.fixture(params=['loop', 'monitor', 'guardian'])
def sut(request, monkeypatch):
    key = Fernet.generate_key()
    cipher = Fernet(key)
    monkeypatch.setenv('CREDENTIALS_ENCRYPTION_KEY', key.decode())
    monkeypatch.setattr(pm, 'cipher', cipher)
    monkeypatch.setattr(pg, '_cipher', cipher)
    monkeypatch.setattr(ccxt, 'krakenfutures', Client)
    monkeypatch.setattr(Client, 'built', [])
    for name in ('fail_build', 'fail_markets', 'gate'):
        monkeypatch.setattr(Client, name, None)
    return Sut(request.param, cipher)


def test_changed_key_builds_a_new_client_and_leaves_the_old_one_usable(sut):
    old = sut.get(sut.row(OLD))
    new = sut.get(sut.row(NEW))
    assert (old.apiKey, old.secret) == OLD and (new.apiKey, new.secret) == NEW
    assert new is not old and sut.obj.active_exchanges[U] is new
    assert new.loads == (0 if sut.kind == 'monitor' else 1)


def test_changed_secret_alone_rebuilds(sut):
    sut.get(sut.row(OLD))
    assert sut.get(sut.row((OLD[0], 'other'))).secret == 'other'


def test_same_key_never_rebuilds_even_when_saved_again(sut):
    first = sut.get(sut.row(OLD))
    assert sut.get(sut.row(OLD)) is first and sut.get(sut.row(OLD)) is first    # each row() is new ciphertext
    assert Client.built == [first] and first.loads <= 1


def test_hand_placed_client_is_kept(sut):
    hand = Client({'apiKey': 'x', 'secret': 'y'})
    sut.obj.active_exchanges[U] = hand
    assert sut.get(sut.row(NEW)) is hand and Client.built == [hand]


def test_missing_credentials_keep_the_cached_client(sut):
    first = sut.get(sut.row(OLD))
    assert sut.get(sut.row(None)) is first and Client.built == [first]


def test_bad_decrypt_gives_no_client(sut):
    sut.get(sut.row(OLD))
    bad = dict(sut.row(NEW), kraken_api_key_encrypted='not-a-token')
    assert sut.get(bad) is None
    assert sut.get(sut.row(NEW)).apiKey == NEW[0]


@pytest.mark.parametrize('failure', ['fail_build', 'fail_markets'])
def test_failed_build_never_falls_back_to_the_old_key(sut, monkeypatch, failure):
    if failure == 'fail_markets' and sut.kind == 'monitor':
        return                                          # the monitor loads no markets when it builds
    sut.get(sut.row(OLD))
    monkeypatch.setattr(Client, failure, True)
    assert sut.get(sut.row(NEW)) is None
    assert getattr(sut.obj.active_exchanges.get(U), 'apiKey', None) != OLD[0]
    monkeypatch.setattr(Client, failure, False)
    new = sut.get(sut.row(NEW))
    assert new.apiKey == NEW[0] and new.loads == (0 if sut.kind == 'monitor' else new.loads or 1)


def test_two_threads_same_user(sut):
    sut.get(sut.row(OLD))
    row, out = sut.row(NEW), []
    threads = [threading.Thread(target=lambda: out.append(sut.get(row))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(out) == 2 and all(c.apiKey == NEW[0] for c in out)
    assert sut.get(row) is sut.obj.active_exchanges[U] and sut.obj.active_exchanges[U].apiKey == NEW[0]


@pytest.mark.parametrize('sut', ['guardian'], indirect=True)
def test_guardian_slow_old_load_does_not_mark_the_new_client_loaded(sut, monkeypatch):
    started, release = threading.Event(), threading.Event()
    monkeypatch.setattr(Client, 'gate', (started, release))
    t = threading.Thread(target=sut.get, args=(sut.row(OLD),))
    t.start()
    assert started.wait(5)
    monkeypatch.setattr(Client, 'fail_markets', True)
    assert sut.get(sut.row(NEW)) is None                  # the new client's load fails while the old one still runs
    monkeypatch.setattr(Client, 'fail_markets', False)
    release.set()
    t.join(10)
    new = sut.get(sut.row(NEW))
    assert new.apiKey == NEW[0] and new.loads == 2        # loaded again, not taken as already loaded
