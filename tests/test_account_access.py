"""
Account access rules (hyperliquid-nike-rocket-api docs/superpowers/specs/2026-12-23-account-billing-consensus.md: 3.1,
3.4, 3.5 in its Kraken part 1 form, 3.8 and the /api/pay part of 3.2). Real endpoints through TestClient on SQLite; the
Kraken account read is stubbed.
"""
import sys
import types
from datetime import datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import follower_endpoints as fe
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

UID = 'acct-1'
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

    async def kraken_uid(key, secret):
        if client.during_check:
            client.during_check()
        return UID, None

    monkeypatch.setattr(fm, 'cipher', Fernet(Fernet.generate_key()))
    monkeypatch.setattr(fe, 'fetch_kraken_account_uid', kraken_uid)
    api = fastapi.FastAPI()
    api.include_router(fe.router)
    api.dependency_overrides[fe.get_db] = get_db
    client = TestClient(api)
    client.engine, client.Session, client.during_check = engine, Session, None
    yield client
    engine.dispose()


def q(client, sql, **params):
    with client.engine.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), params)]


def run(client, sql, **params):
    with client.engine.begin() as c:
        c.execute(text(sql), params)


def add_user(client, uid=1, key=None, account=None, **kw):
    """key: a stored Kraken key (with its secret). account: the stored Kraken account id."""
    with client.Session() as s:
        user = fm.User(id=uid, api_key='nk_%d' % uid, email='u%d@example.com' % uid, kraken_account_id=account, **kw)
        if key:
            user.set_kraken_credentials(key, OLD_SECRET)
        s.add(user)
        s.commit()


def add_row(client, uid=1, status='open'):
    with client.Session() as s:
        s.add(fm.OpenPosition(user_id=uid, entry_order_id='e%d' % uid, symbol='ADA/USDT', kraken_symbol='PF_ADAUSD',
                              side='BUY', quantity=10, target_sl=0.4, status=status))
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
    add_user(client, key=OLD_KEY, account=UID, **kw)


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
    add_user(app, key=OLD_KEY, account=UID, access_granted=False, agent_active=False)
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
    add_user(app, uid=2, account=UID, **kw)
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
    add_user(app, uid=2, account=UID)
    add_user(app, uid=3, account=UID, pending_invoice_id='ch_9')
    add_user(app)
    assert setup(app).status_code == 403


def test_the_refusal_log_names_no_other_customer(app, caplog):
    add_user(app, uid=2, account=UID, pending_invoice_id='ch_9')
    add_user(app)
    caplog.set_level('INFO')
    assert setup(app).status_code == 403
    assert 'u2@example.com' not in caplog.text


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
