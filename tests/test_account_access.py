"""
Account access rules (hyperliquid-nike-rocket-api docs/superpowers/specs/2026-12-23-account-billing-consensus.md: 3.1,
3.4, 3.5, 3.6, 3.8 and the /api/pay part of 3.2). Real endpoints through TestClient on SQLite; the Kraken account read
is stubbed, except in the section on the read itself, where real ccxt runs on stubbed HTTP.
"""
import asyncio
import base64
import binascii
import sys
import types
from datetime import datetime, timedelta

import ccxt
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import follower_endpoints as fe
import follower_guard
import follower_models as fm

UNPAID = 'Unpaid invoice - agent paused'
MONTHLY = 'Monthly fee overdue'
RETIRED = 'This endpoint is retired. Trading runs on our servers.'
START_UNPAID = ('Your invoice is overdue, so new trades are paused. They can start again once it is paid. Use the '
                'link in your invoice e-mail, or contact support.')
START_SUSPENDED = 'Your account is suspended. Please contact support.'
SETUP_UNPAID = 'Your key is saved. New trades can start again once your overdue invoice is paid.'
SETUP_SUSPENDED = 'Your key is saved, but your account is suspended. Please contact support.'
OWES = ('This Kraken account is already used by another Nike Rocket account with an unpaid bill, unbilled profit or '
        'an open trade. Log in to that account, or contact support.')
SUSPENDED = 'This Kraken account is linked to a suspended account. Please contact support.'

SHARED = 'fill-shared'          # an id the typed-in Kraken account shows and another record of ours holds too
OLD_KEY, OLD_SECRET = 'old-key-0123456789', 'old-secret-' + 'o' * 30
NEW_KEY, NEW_SECRET = 'new-key-0123456789', 'new-secret-' + 'n' * 30


@pytest.fixture
def app(monkeypatch):
    import fastapi
    from fastapi.testclient import TestClient

    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    fm.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    def read_account(key, secret):
        if client.during_check:
            client.during_check()
        if client.read_error:
            raise client.read_error
        return set(client.ids)

    with engine.begin() as c:                      # no model: the monitor writes it with plain SQL
        c.execute(text('CREATE TABLE position_fills (id INTEGER PRIMARY KEY, user_id INTEGER, fill_id TEXT, '
                       'kraken_order_id TEXT)'))
    monkeypatch.setattr(fm, 'cipher', Fernet(Fernet.generate_key()))
    monkeypatch.setattr(fe, '_read_kraken_account', read_account, raising=False)
    api = fastapi.FastAPI()
    api.include_router(fe.router)
    api.dependency_overrides[fe.get_db] = get_db
    client = TestClient(api)
    client.engine, client.Session, client.during_check = engine, Session, None
    client.ids, client.read_error = set(), None
    yield client
    engine.dispose()


def q(client, sql, **params):
    with client.engine.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), params)]


def run(client, sql, **params):
    with client.engine.begin() as c:
        c.execute(text(sql), params)


def add_fill(client, uid, fill_id, order_id=None):
    run(client, 'INSERT INTO position_fills (user_id, fill_id, kraken_order_id) VALUES (:u, :f, :o)',
        u=uid, f=fill_id, o=order_id)


def add_user(client, uid=1, key=None, fill=None, **kw):
    """key: a stored Kraken key (with its secret). fill: a fill id the monitor recorded for this user."""
    with client.Session() as s:
        user = fm.User(id=uid, api_key='nk_%d' % uid, email='u%d@example.com' % uid, **kw)
        if key:
            user.set_kraken_credentials(key, OLD_SECRET)
        s.add(user)
        s.commit()
    if fill:
        add_fill(client, uid, fill)


def add_row(client, uid=1, status='open', **ids):
    ids.setdefault('entry_order_id', 'e%d' % uid)
    with client.Session() as s:
        s.add(fm.OpenPosition(user_id=uid, symbol='ADA/USDT', kraken_symbol='PF_ADAUSD', side='BUY', quantity=10,
                              target_sl=0.4, status=status, **ids))
        s.commit()


def head(uid=1):
    return {'X-API-Key': 'nk_%d' % uid}


def setup(client, uid=1):
    return client.post('/api/setup-agent', headers=head(uid),
                       json={'kraken_api_key': NEW_KEY, 'kraken_api_secret': NEW_SECRET})


def stored(client, uid=1):
    with client.Session() as s:
        return s.get(fm.User, uid).get_kraken_credentials()


def row(client, uid=1):
    [r] = q(client, 'SELECT * FROM follower_users WHERE id = :i', i=uid)
    return r


# ================================================================ 3.1 retired endpoints
REPORT = {'trade_id': 't1', 'opened_at': '2026-01-01T00:00:00', 'closed_at': '2026-01-02T00:00:00',
          'symbol': 'ADA/USDT', 'side': 'BUY', 'entry_price': 1.0, 'exit_price': 2.0, 'position_size': 10,
          'leverage': 1, 'profit_usd': -99999}
RETIRED_ROUTES = (('post', '/api/report-pnl', {'json': REPORT}),
                  ('get', '/api/latest-signal', {}),
                  ('post', '/api/mark-signal-failed?delivery_id=1&failure_reason=x', {}))


@pytest.mark.parametrize('method, path, extra', RETIRED_ROUTES)
@pytest.mark.parametrize('headers', [head(), {}], ids=['good key', 'no key'])
def test_a_retired_route_is_410_and_changes_nothing(app, method, path, extra, headers):
    add_user(app, current_cycle_profit=50.0, total_profit=70.0, total_trades=3)
    with app.Session() as s:
        s.add(fm.Signal(id=1, signal_id='s', action='BUY', symbol='ADA/USDT', entry_price=1, stop_loss=0.9,
                        take_profit=1.2))
        s.add(fm.SignalDelivery(id=1, signal_id=1, user_id=1))
        s.commit()
    before = row(app)
    r = getattr(app, method)(path, headers=headers, **extra)
    assert r.status_code == 410 and r.json()['detail'] == RETIRED, r.text
    assert row(app) == before
    assert q(app, 'SELECT COUNT(*) AS n FROM trades') == [{'n': 0}]
    assert q(app, 'SELECT acknowledged, failed FROM signal_deliveries') == [{'acknowledged': 0, 'failed': 0}]


# ================================================================ 3.4 suspension rules
REASONS = (UNPAID, MONTHLY, 'Suspended by admin', None)
DUE = ('overdue', 'later', 'nothing')


def seed_state(client, reason, due):
    """The states of the spec's table. A paused (unpaid) account keeps access; other reasons have it off."""
    kw = dict(suspension_reason=reason, access_granted=reason in (None, UNPAID), agent_active=False,
              suspended_at=None if reason is None else datetime(2026, 1, 1))
    if due != 'nothing':
        kw.update(pending_invoice_id='ch_1', pending_invoice_amount=40.0,
                  invoice_due_date=datetime.utcnow() + timedelta(days=-2 if due == 'overdue' else 3))
    client.ids = {'own-fill'}                      # the typed-in account is the seeded user's own
    add_user(client, key=OLD_KEY, fill='own-fill', **kw)


def expected_block(reason, due):
    if due == 'overdue':
        return 'unpaid'
    return 'suspended' if reason == 'Suspended by admin' else None


@pytest.mark.parametrize('due', DUE)
@pytest.mark.parametrize('reason', REASONS)
def test_setup_matrix(app, reason, due):
    seed_state(app, reason, due)
    before = row(app)
    r = setup(app)
    assert r.status_code == 200, r.text
    assert stored(app) == (NEW_KEY, NEW_SECRET)
    after, block = row(app), expected_block(reason, due)
    if block is None:
        assert r.json()['agent_status'] == 'starting' and 'warning' not in r.json()
        assert after['suspension_reason'] is None and after['suspended_at'] is None and after['access_granted'] == 1
    else:
        note = SETUP_UNPAID if block == 'unpaid' else SETUP_SUSPENDED
        assert r.json()['agent_status'] == 'paused' and r.json()['note'] == note and r.json()['warning'] == note
        for col in ('access_granted', 'suspension_reason', 'suspended_at'):
            assert after[col] == before[col], col
    assert after['agent_active'] == before['agent_active']


@pytest.mark.parametrize('due', DUE)
@pytest.mark.parametrize('reason', REASONS)
def test_start_matrix(app, reason, due):
    seed_state(app, reason, due)
    before = row(app)
    r = app.post('/api/start-agent', headers=head())
    assert r.status_code == 200, r.text
    after, block = row(app), expected_block(reason, due)
    if block is None:
        assert r.json()['status'] == 'success' and after['agent_active'] == 1
        assert after['access_granted'] == 1 and after['suspension_reason'] is None and after['suspended_at'] is None
    else:
        message = START_UNPAID if block == 'unpaid' else START_SUSPENDED
        assert r.json() == {'status': 'error', 'message': message, 'agent_active': False, 'agent_configured': True}
        for col in ('agent_active', 'access_granted', 'suspension_reason', 'suspended_at'):
            assert after[col] == before[col], col


@pytest.mark.parametrize('due', DUE)
@pytest.mark.parametrize('reason', REASONS)
def test_verify_matrix_never_writes(app, reason, due):
    seed_state(app, reason, due)
    before = row(app)
    r = app.get('/api/users/verify', headers=head())
    assert r.status_code == 200, r.text
    access = reason in (None, UNPAID) and due != 'overdue'
    shown = None if access else (reason or (MONTHLY if due == 'overdue' else None))
    assert r.json()['access_granted'] is access
    assert r.json()['suspension_reason'] == shown
    assert row(app) == before


def test_a_hand_suspension_with_no_reason_is_not_lifted(app):
    add_user(app, key=OLD_KEY, access_granted=False, agent_active=False)
    r = setup(app)
    assert r.status_code == 200 and r.json()['warning'] == SETUP_SUSPENDED
    assert app.post('/api/start-agent', headers=head()).json()['message'] == START_SUSPENDED
    assert row(app)['access_granted'] == 0 and row(app)['agent_active'] == 0


def test_a_suspension_set_during_the_key_check_is_not_lifted(app):
    seed_state(app, MONTHLY, 'nothing')              # on its own, Setup would lift this one
    app.during_check = lambda: run(app, "UPDATE follower_users SET suspension_reason = 'Suspended by admin'")
    r = setup(app)
    assert r.status_code == 200 and r.json()['agent_status'] == 'paused', r.text
    assert stored(app) == (NEW_KEY, NEW_SECRET)
    assert row(app)['access_granted'] == 0 and row(app)['suspension_reason'] == 'Suspended by admin'


def test_start_without_a_key_points_to_setup_without_the_key_in_the_address(app):
    add_user(app)
    assert app.post('/api/start-agent', headers=head()).json()['redirect'] == '/setup'


# ================================================================ 3.5 a second account on the same Kraken account
OTHERS = {
    'pending invoice': (dict(pending_invoice_id='ch_9'), None, OWES),
    'unbilled profit': (dict(current_cycle_profit=12.0), None, OWES),
    'open trade': (dict(), 'open', OWES),
    'trade needing recovery': (dict(), 'needs_recovery', OWES),
    'suspended by hand': (dict(access_granted=False, suspension_reason='Suspended by admin'), None, SUSPENDED),
    'paid or waived': (dict(total_fees_paid=40.0), 'closed', None),
    'in loss': (dict(current_cycle_profit=-12.0), None, None),
    'team with profit': (dict(fee_tier='team', current_cycle_profit=500.0), None, None),
    'billing reason, nothing pending': (dict(access_granted=False, suspension_reason=MONTHLY), None, None),
}


@pytest.mark.parametrize('case', OTHERS)
def test_another_account_on_the_kraken_account(app, case):
    kw, row_status, refusal = OTHERS[case]
    app.ids = {SHARED}
    add_user(app, uid=2, fill=SHARED, **kw)
    if row_status:
        add_row(app, uid=2, status=row_status)
    add_user(app)
    r = setup(app)
    if refusal is None:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 403 and r.json()['detail'] == refusal, r.text
        assert '@' not in r.text and '$' not in r.text
        assert stored(app) == (None, None)


def test_the_debt_behind_a_clean_account_is_found(app):
    app.ids = {SHARED}
    add_user(app, uid=2, fill=SHARED)
    add_user(app, uid=3, fill=SHARED, pending_invoice_id='ch_9')
    add_user(app)
    assert setup(app).status_code == 403


def test_the_refusal_log_names_no_other_customer(app, caplog):
    app.ids = {SHARED}
    add_user(app, uid=2, fill=SHARED, pending_invoice_id='ch_9')
    add_user(app)
    caplog.set_level('INFO')
    assert setup(app).status_code == 403
    assert 'u2@example.com' not in caplog.text


# ================================================================ 3.6 which Kraken account is this?
OPEN_TRADE = ('You have an open trade. Wait until it closes before changing Kraken accounts. If this key is for the '
              'same account, contact support.')
PAY_FIRST = ('Please pay your open invoice before changing Kraken accounts. Renewing the key for the same account works '
             'while it still shows trades we recorded. If you cannot pay it, contact support.')
BAD_KEY = ('Kraken did not accept this key. Check the key and secret, and that it is a Futures key that can read and '
           'trade.')
UNREADABLE = 'Could not check your key with Kraken. Nothing was changed. Please try again in a minute.'
NOT_SAVED = 'Could not save your settings. Nothing was changed. Please try again.'
ROW_IDS = dict(entry_order_id='e-1', sl_order_id='sl-1', tp_order_id='tp-1')


def unchanged(app, before):
    assert stored(app) == (OLD_KEY, OLD_SECRET) and row(app) == before


def seed_user(app, **kw):
    add_user(app, key=OLD_KEY, **kw)
    return row(app)


@pytest.mark.parametrize('column', ['fill_id', 'kraken_order_id', 'entry_order_id', 'sl_order_id', 'tp_order_id'])
def test_every_recorded_id_finds_the_other_account(app, column):
    add_user(app, uid=2, pending_invoice_id='ch_9')
    if column == 'fill_id':
        add_fill(app, 2, SHARED)
    elif column == 'kraken_order_id':
        add_fill(app, 2, 'f-2', SHARED)
    else:
        add_row(app, uid=2, status='closed', **{column: SHARED})
    add_user(app)
    app.ids = {SHARED, 'other'}
    r = setup(app)
    assert r.status_code == 403 and r.json()['detail'] == OWES, r.text


def test_a_new_account_without_trades_is_normal(app):
    add_user(app, uid=2, fill='f-2', pending_invoice_id='ch_9')
    add_user(app)
    r = setup(app)
    assert r.status_code == 200 and r.json()['agent_status'] == 'starting', r.text
    assert row(app)['kraken_account_id'] is None


def test_the_kraken_read_leaves_the_event_loop(app, monkeypatch):
    add_user(app)
    on_loop = []

    def read(key, secret):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return set()
    monkeypatch.setattr(fe, '_read_kraken_account', read, raising=False)
    assert setup(app).status_code == 200 and on_loop == [False]


@pytest.mark.parametrize('error, code, message', [
    (ccxt.AuthenticationError('SECRETTEXT'), 400, BAD_KEY),
    (ccxt.PermissionDenied('SECRETTEXT'), 400, BAD_KEY),
    (binascii.Error('SECRETTEXT'), 400, BAD_KEY),
    (ccxt.RequestTimeout('SECRETTEXT'), 503, UNREADABLE),
    (ccxt.ExchangeError('SECRETTEXT'), 503, UNREADABLE),
    (KeyError('SECRETTEXT'), 503, UNREADABLE),
])
@pytest.mark.parametrize('open_trade', [False, True])
def test_a_failed_read_changes_nothing_and_says_so(app, caplog, error, code, message, open_trade):
    before = seed_user(app)
    if open_trade:
        add_row(app, **ROW_IDS)
    app.read_error = error
    caplog.set_level('DEBUG')
    r = setup(app)
    assert r.status_code == code and r.json()['detail'] == message, r.text
    unchanged(app, before)
    for secret in ('SECRETTEXT', NEW_KEY, NEW_SECRET):
        assert secret not in caplog.text and secret not in r.text


@pytest.mark.parametrize('match', ['entry_order_id', 'sl_order_id', 'tp_order_id'])
@pytest.mark.parametrize('status', ['open', 'needs_recovery'])
def test_an_open_trade_on_the_same_account_renews_even_if_another_account_owes(app, match, status):
    seed_user(app)
    add_row(app, status=status, **ROW_IDS)
    add_user(app, uid=2, fill=SHARED, pending_invoice_id='ch_9')
    app.ids = {SHARED, ROW_IDS[match]}
    r = setup(app)
    assert r.status_code == 200, r.text
    assert stored(app) == (NEW_KEY, NEW_SECRET)


@pytest.mark.parametrize('ids', [set(), {'somebody-else'}, {'old-entry'}], ids=['empty', 'other', 'own earlier account'])
def test_an_open_trade_refuses_another_account(app, ids):
    seed_user(app, fill='old-fill')
    add_row(app, status='closed', entry_order_id='old-entry')
    add_row(app, **ROW_IDS)
    before = row(app)
    app.ids = ids
    r = setup(app)
    assert r.status_code == 409 and r.json()['detail'] == OPEN_TRADE, r.text
    unchanged(app, before)


@pytest.mark.parametrize('placeholder', ['unknown', 'none', 'pending-hold-entry'])
def test_a_placeholder_order_id_is_no_match(app, placeholder):
    seed_user(app)
    add_row(app, entry_order_id=placeholder)
    app.ids = {'unknown', 'none'}
    assert setup(app).status_code == 409


def test_a_row_opened_during_the_read_is_seen(app):
    before = seed_user(app)
    app.during_check = lambda: add_row(app, entry_order_id='fresh')
    r = setup(app)
    assert r.status_code == 409 and r.json()['detail'] == OPEN_TRADE, r.text
    unchanged(app, before)


def test_a_row_that_appears_just_before_storing_is_seen(app, monkeypatch):
    before = seed_user(app)
    real = fe.check_kraken_account_abuse

    def check(*a):
        add_row(app, entry_order_id='fresh')
        return real(*a)
    monkeypatch.setattr(fe, 'check_kraken_account_abuse', check)
    r = setup(app)
    assert r.status_code == 409 and r.json()['detail'] == OPEN_TRADE, r.text
    unchanged(app, before)


OVERDUE = dict(pending_invoice_id='ch_1', pending_invoice_amount=40.0, access_granted=True,
               invoice_due_date=datetime(2020, 1, 1))
LATER = dict(OVERDUE, invoice_due_date=datetime(2999, 1, 1))


@pytest.mark.parametrize('invoice, ids, code', [
    (OVERDUE, {'own-fill'}, 200),
    (OVERDUE, {'own-order'}, 200),
    (OVERDUE, {'own-entry'}, 200),
    (OVERDUE, {'somebody-else'}, 403),
    (OVERDUE, set(), 403),
    (LATER, {'somebody-else'}, 200),
    (LATER, set(), 200),
    ({}, {'somebody-else'}, 200),
])
def test_an_overdue_customer_cannot_move_to_another_account(app, invoice, ids, code):
    seed_user(app, **invoice)
    add_fill(app, 1, 'own-fill', 'own-order')
    add_row(app, status='closed', entry_order_id='own-entry')
    before = row(app)
    app.ids = ids
    r = setup(app)
    assert r.status_code == code, r.text
    if code == 403:
        assert r.json()['detail'] == PAY_FIRST
        unchanged(app, before)
    else:
        assert stored(app) == (NEW_KEY, NEW_SECRET)


def test_an_overdue_customer_with_nothing_recorded_is_refused(app):
    before = seed_user(app, **OVERDUE)
    r = setup(app)
    assert r.status_code == 403 and r.json()['detail'] == PAY_FIRST, r.text
    unchanged(app, before)


def test_an_overdue_customer_renews_the_key_with_an_open_trade(app):
    seed_user(app, **OVERDUE)
    add_row(app, **ROW_IDS)
    app.ids = {'sl-1'}
    r = setup(app)
    assert r.status_code == 200 and r.json()['warning'] == SETUP_UNPAID, r.text
    assert stored(app) == (NEW_KEY, NEW_SECRET)


def test_an_invoice_that_falls_due_during_the_read_counts(app):
    seed_user(app, **LATER)
    app.ids = {'somebody-else'}
    add_fill(app, 1, 'own-fill')
    app.during_check = lambda: run(app, "UPDATE follower_users SET invoice_due_date = '2020-01-01 00:00:00.000000'")
    r = setup(app)
    assert r.status_code == 403 and r.json()['detail'] == PAY_FIRST, r.text
    assert stored(app) == (OLD_KEY, OLD_SECRET)


def test_a_database_failure_leaks_nothing(app, caplog, monkeypatch):
    before = seed_user(app)

    def broken(self, key, secret):
        raise RuntimeError('SECRETTEXT ' + key)
    monkeypatch.setattr(fm.User, 'set_kraken_credentials', broken)
    caplog.set_level('DEBUG')
    r = setup(app)
    assert r.status_code == 500 and r.json()['detail'] == NOT_SAVED, r.text
    assert 'SECRETTEXT' not in caplog.text and NEW_KEY not in caplog.text and 'SECRETTEXT' not in r.text
    assert row(app) == before


# ---------------------------------------------------------------- the read itself: real ccxt, stubbed HTTP
FILL = {'fillTime': '2026-12-01T00:00:00.000Z', 'order_id': 'c18f0c17-9971-40e6-8e5b-10df05d422f0',
        'fill_id': '522d4e08-96e7-4b44-9694-bfaea8fe215e', 'cliOrdId': 'client-id', 'symbol': 'PF_ADAUSD',
        'side': 'buy', 'size': 10, 'price': 0.5, 'fillType': 'taker'}
ORDER = {'order_id': '2ce038ae-c144-4de7-a0f1-82f7f4fca864', 'symbol': 'PF_ADAUSD', 'side': 'sell',
         'orderType': 'stop', 'stopPrice': 0.4, 'unfilledSize': 10, 'receivedTime': '2026-12-01T00:00:00.000Z',
         'status': 'untouched', 'filledSize': 0, 'reduceOnly': True, 'lastUpdateTime': '2026-12-01T00:00:00.000Z'}
SECRET = base64.b64encode(b's' * 64).decode()


def http(monkeypatch, fills=(), orders=()):
    calls = []

    def fetch(self, url, method='GET', headers=None, body=None):
        calls.append((url.split('/v3/')[-1].split('?')[0], self.timeout))
        if 'instruments' in url:
            return {'result': 'success', 'instruments': []}
        if 'fills' in url:
            return {'result': 'success', 'fills': list(fills)}
        if 'openorders' in url:
            return {'result': 'success', 'openOrders': list(orders)}
        return {'result': 'success', 'accounts': {'flex': {'currencies': {}}}, 'serverTime': '2026-12-01T00:00:00.000Z'}
    monkeypatch.setattr(ccxt.krakenfutures, 'fetch', fetch)
    return calls


def test_the_read_returns_ids_in_the_form_the_monitor_stores(monkeypatch):
    calls = http(monkeypatch, [FILL], [ORDER])
    ids = fe._read_kraken_account('key-0123456789', SECRET)
    assert ids == {FILL['fill_id'], FILL['order_id'], ORDER['order_id']}
    # ccxt 4.5.20 (production) reads the public market list again while it is empty; only the private reads count
    assert [name for name, _ in calls if name != 'instruments'] == ['accounts', 'fills', 'openorders']
    assert {timeout for _, timeout in calls} == {10000}
    client = ccxt.krakenfutures({'apiKey': 'key-0123456789', 'secret': SECRET})
    [trade] = client.fetch_my_trades(limit=100)                  # position_monitor: id and order, as they come
    assert {trade['id'], trade['order']} <= ids


def test_the_read_of_an_account_without_trades_is_empty(monkeypatch):
    http(monkeypatch)
    assert fe._read_kraken_account('key-0123456789', SECRET) == set()


def test_a_secret_kraken_could_not_have_issued_raises_binascii_error(monkeypatch):
    http(monkeypatch)
    with pytest.raises(binascii.Error):
        fe._read_kraken_account('key-0123456789', 'x' * 21)


# ---------------------------------------------------------------- an entry in flight
BUSY = 'A trade is being placed on your account right now. Please try again in a minute.'


@pytest.mark.parametrize('open_trade', [False, True])
def test_no_key_change_while_a_trade_is_being_placed(app, open_trade):
    seed_user(app)
    if open_trade:
        add_row(app, **ROW_IDS)
    before = row(app)
    app.ids = {'e-1'}
    token = follower_guard.mark(1)
    try:
        r = setup(app)
        assert r.status_code == 409 and r.json()['detail'] == BUSY, r.text
        unchanged(app, before)
    finally:
        follower_guard.clear(1, token)
    assert setup(app).status_code == 200                  # simply trying again works


def test_an_entry_that_starts_during_the_kraken_read_blocks_the_change(app):
    before = seed_user(app)
    tokens = []
    app.during_check = lambda: tokens.append(follower_guard.mark(1))
    try:
        r = setup(app)
    finally:
        follower_guard.clear(1, tokens[0])
    assert r.status_code == 409 and r.json()['detail'] == BUSY, r.text
    unchanged(app, before)


def test_another_users_trade_blocks_nobody(app):
    seed_user(app)
    token = follower_guard.mark(2)
    try:
        assert setup(app).status_code == 200
    finally:
        follower_guard.clear(2, token)


# ---------------------------------------------------------------- the user's own Kraken account
@pytest.mark.parametrize('other', [dict(current_cycle_profit=25.0), dict(pending_invoice_id='ch_9'),
                                   dict(access_granted=False, suspension_reason='Suspended by admin')],
                         ids=['in profit', 'owes', 'suspended'])
def test_renewing_your_own_account_does_not_ask_who_else_was_on_it(app, other):
    add_user(app, uid=2, fill='K-old', **other)           # used this Kraken account once, is elsewhere now
    seed_user(app, fill='K-own')
    app.ids = {'K-old', 'K-own'}
    r = setup(app)
    assert r.status_code == 200, r.text
    assert stored(app) == (NEW_KEY, NEW_SECRET)


def test_two_users_who_both_belong_to_one_account_can_both_renew(app):
    add_user(app, uid=2, fill=SHARED, current_cycle_profit=5.0)
    seed_user(app, fill=SHARED, current_cycle_profit=5.0)
    app.ids = {SHARED}
    assert setup(app).status_code == 200 and setup(app, 2).status_code == 200


# ================================================================ 3.8 error and log reads
class Db:
    def __init__(self):
        self.connects, self.params = 0, []

    def module(self):
        db = self

        class Cursor:
            def execute(self, sql, params):
                db.params.append(params)

            def fetchall(self):
                return []

            def close(self):
                pass

        def connect(url):
            db.connects += 1
            return types.SimpleNamespace(cursor=Cursor, close=lambda: None)

        return types.SimpleNamespace(connect=connect)


@pytest.mark.parametrize('path', ['/api/my-errors', '/api/agent-logs'])
def test_error_and_log_reads_check_the_key(app, monkeypatch, path):
    add_user(app)
    db = Db()
    monkeypatch.setitem(sys.modules, 'psycopg2', db.module())
    for key in ('system', '7', 'unknown'):
        assert app.get(path, headers={'X-API-Key': key}).status_code == 404, key
    assert db.connects == 0
    assert app.get(path, headers=head()).json()['status'] == 'success'
    assert db.connects == 1 and db.params[0][0] == 'nk_1'


# ================================================================ 3.2 /api/pay makes no charge
def test_pay_creates_no_charge(app, monkeypatch):
    import requests
    sent = []
    monkeypatch.setattr(requests, 'post', lambda *a, **k: sent.append((a, k)))
    add_user(app, pending_invoice_amount=40.0)
    r = app.get('/api/pay/nk_1')
    assert r.status_code == 200, r.text
    assert r.json() == {'message': 'Your invoice is not ready yet. Please contact support.', 'amount': 40.0}
    assert sent == []
