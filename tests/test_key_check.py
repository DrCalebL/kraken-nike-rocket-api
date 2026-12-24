"""
Setup refuses a Kraken key that cannot send orders (ships dark: env KRAKEN_KEY_CHECK=1 switches it on).

Kraken Futures answers GET /api/auth/v1/api-keys/v3/check with the key's account and its access
(permissions.general: NO_ACCESS | READ_ONLY | FULL_ACCESS). Sending orders needs FULL_ACCESS. ccxt 4.5.20 has no call
for it, so `_check_kraken_key` signs and sends it with `requests`. It only ever tightens setup: no answer (flag off,
error, timeout, 401, odd shape) leaves setup as it was, plus one KEY_CHECK_UNAVAILABLE row when the flag is on.

Real endpoint through TestClient on SQLite; `requests` is faked, the network is blocked anyway (conftest).
"""
import base64
import hashlib
import hmac
import sys
import types

import ccxt
import pytest
import requests

import follower_endpoints as fe
from tests.fakes.fake_krakenfutures import FakeKrakenFutures
from tests.test_account_access import app, add_user, add_row, head, stored, row, q      # noqa: F401 (app is a fixture)

REAL_READ = fe._read_kraken_account
URL = 'https://futures.kraken.com/api/auth/v1/api-keys/v3/check'
SIGN_PATH = '/api/auth/v1/api-keys/v3/check'
KEY = 'kraken-public-key-0123456789'
SECRET = base64.b64encode(bytes(range(64))).decode()
# base64(HMAC-SHA512(base64decode(SECRET), SHA256('' + '' + SIGN_PATH))), worked out once outside the code under test
AUTHENT = 'XktKERmT6fuCL2+acgqHqaGXaoCb/BT72AL9+XY1a+NUoQ/mJieLIvhIpHmG2518+bXowdWhIXWQEFRCcX2/xw=='
UID = '7a641ff0-c2a1-4f8d-8a1f-0c3d4e5f6a7b'
CANNOT_TRADE = ('This Kraken key cannot place orders, so we cannot trade with it. In Kraken, create a Futures API key '
                'with General API set to Full access, then enter it here. Nothing was changed.')


def answer(general='FULL_ACCESS', transfer='NO_ACCESS'):
    return {'apiKey': KEY, 'accountUid': UID, 'iiban': None, 'createdAt': '2026-12-01T00:00:00Z',
            'permissions': {'general': general, 'transfer': transfer}, 'allowedCidrBlock': None,
            'allowedCidrBlocks': []}


class Reply:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture
def kraken(monkeypatch):
    """requests.get faked: `kraken.reply` is a Reply or an exception to raise; `kraken.calls` is what was sent."""
    state = types.SimpleNamespace(calls=[], reply=Reply(200, answer()), logged=[])

    def get(url, **kw):
        state.calls.append((url, kw))
        if isinstance(state.reply, BaseException):
            raise state.reply
        return state.reply

    def refuse(*a, **kw):
        raise AssertionError('only requests.get may be used')
    monkeypatch.setattr(requests, 'get', get)
    for name in ('post', 'put', 'delete', 'patch', 'request'):
        monkeypatch.setattr(requests, name, refuse)
    monkeypatch.setitem(sys.modules, 'admin_dashboard', types.SimpleNamespace(
        log_error=lambda api_key, error_type, error_message, context=None:
            state.logged.append((api_key, error_type, error_message, context))))
    return state


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv('KRAKEN_KEY_CHECK', '1')


def setup(client, uid=1):
    return client.post('/api/setup-agent', headers=head(uid),
                       json={'kraken_api_key': KEY, 'kraken_api_secret': SECRET})


# ================================================================ the signature
def test_the_fixed_vector_is_the_documented_recipe():
    step2 = hashlib.sha256(('' + '' + SIGN_PATH).encode('utf-8')).digest()
    step4 = hmac.new(base64.b64decode(SECRET), step2, hashlib.sha512).digest()
    assert base64.b64encode(step4).decode() == AUTHENT


def test_the_request_is_signed_as_the_futures_guide_says(kraken, on):
    assert fe._check_kraken_key(KEY, SECRET) == {'uid': UID, 'general': 'FULL_ACCESS'}
    [(url, kw)] = kraken.calls
    assert url == URL
    assert kw['headers']['APIKey'] == KEY and kw['headers']['Authent'] == AUTHENT
    assert kw['timeout'] == 10
    assert kw.get('allow_redirects') is False          # the key is never sent on to another address
    assert not kw.get('params') and not kw.get('data') and not kw.get('json')
    assert SECRET not in repr(kraken.calls)


def test_the_signature_follows_ccxt_for_a_private_call():
    """Same recipe ccxt 4.5.20 uses for the endpoints it knows (no nonce): only the path differs."""
    client = ccxt.krakenfutures({'apiKey': KEY, 'secret': SECRET})
    signed = client.sign('accounts', 'private', 'GET')
    assert signed['headers']['Authent'] == fe._kraken_authent(SECRET, '', '', '/api/v3/accounts')


# ================================================================ the check itself
def test_flag_off_makes_no_call(kraken, monkeypatch):
    for value in (None, '', '0', 'true', 'yes', ' 1', '1 ', 'on'):
        if value is None:
            monkeypatch.delenv('KRAKEN_KEY_CHECK', raising=False)
        else:
            monkeypatch.setenv('KRAKEN_KEY_CHECK', value)
        assert fe._check_kraken_key(KEY, SECRET) is None
    assert kraken.calls == []


@pytest.mark.parametrize('general', ['FULL_ACCESS', 'READ_ONLY', 'NO_ACCESS'])
def test_a_good_answer_gives_the_uid_and_the_access(kraken, on, general):
    kraken.reply = Reply(200, answer(general, transfer='FULL_ACCESS'))
    assert fe._check_kraken_key(KEY, SECRET) == {'uid': UID, 'general': general}


BAD_REPLIES = {
    'timeout': requests.Timeout('SECRETTEXT'),
    'connection': requests.ConnectionError('SECRETTEXT'),
    'any error': RuntimeError('SECRETTEXT'),
    '401': Reply(401, {'error': 'authenticationError', 'message': 'no', 'suberror': None}),
    '500': Reply(500, answer()),
    '302': Reply(302, answer()),
    'not json': Reply(200, ValueError('SECRETTEXT')),
    'a list': Reply(200, [answer()]),
    'null': Reply(200, None),
    'no permissions': Reply(200, {'accountUid': UID}),
    'permissions a string': Reply(200, {'accountUid': UID, 'permissions': 'FULL_ACCESS'}),
    'no general': Reply(200, {'accountUid': UID, 'permissions': {'transfer': 'FULL_ACCESS'}}),
    'unknown access': Reply(200, answer('SOME_ACCESS')),
    'lower case': Reply(200, answer('full_access')),
    'access not a string': Reply(200, answer(True)),
    'no uid': Reply(200, {'permissions': {'general': 'FULL_ACCESS', 'transfer': 'NO_ACCESS'}}),
    'empty uid': Reply(200, dict(answer(), accountUid='')),
    'uid not a string': Reply(200, dict(answer(), accountUid=7)),
}


@pytest.mark.parametrize('name', BAD_REPLIES)
def test_anything_else_is_no_answer(kraken, on, name, caplog):
    kraken.reply = BAD_REPLIES[name]
    caplog.set_level('DEBUG')
    assert fe._check_kraken_key(KEY, SECRET) is None
    assert len(kraken.calls) == 1                       # asked once, never retried
    for secret in (SECRET, KEY, 'SECRETTEXT'):
        assert secret not in caplog.text


@pytest.mark.parametrize('secret', ['x' * 21, 'new-secret-' + 'n' * 30])
def test_a_secret_that_is_not_base64_is_no_answer_and_no_call(kraken, on, secret, caplog):
    caplog.set_level('DEBUG')
    assert fe._check_kraken_key(KEY, secret) is None
    assert kraken.calls == []
    assert secret not in caplog.text


# ================================================================ setup
def before_and_after(app):
    return row(app), stored(app)


def test_flag_off_setup_is_as_today_and_asks_nothing(app, kraken, monkeypatch):
    monkeypatch.delenv('KRAKEN_KEY_CHECK', raising=False)
    add_user(app)
    kraken.reply = Reply(200, answer('NO_ACCESS'))
    r = setup(app)
    assert r.status_code == 200 and r.json()['agent_status'] == 'starting'
    assert stored(app) == (KEY, SECRET)
    assert kraken.calls == [] and kraken.logged == []


def test_a_key_with_full_access_is_stored(app, kraken, on):
    add_user(app)
    r = setup(app)
    assert r.status_code == 200 and r.json()['agent_status'] == 'starting'
    assert stored(app) == (KEY, SECRET)
    assert len(kraken.calls) == 1 and kraken.logged == []
    assert UID not in str(row(app))                     # the account uid is not stored (a later item)


@pytest.mark.parametrize('general', ['READ_ONLY', 'NO_ACCESS'])
@pytest.mark.parametrize('had_key', [False, True])
def test_a_key_that_cannot_trade_is_refused_and_nothing_is_stored(app, kraken, on, general, had_key, caplog):
    add_user(app, key='old-key-0123456789' if had_key else None, credentials_set=had_key, agent_active=had_key)
    before = before_and_after(app)
    kraken.reply = Reply(200, answer(general))
    caplog.set_level('DEBUG')
    r = setup(app)
    assert r.status_code == 400 and r.json() == {'detail': CANNOT_TRADE}
    assert fe.MSG_KEY_CANNOT_TRADE == CANNOT_TRADE
    assert before_and_after(app) == before
    assert kraken.logged == []
    for secret in (SECRET, KEY, UID):
        assert secret not in caplog.text and secret not in r.text


@pytest.mark.parametrize('name', BAD_REPLIES)
def test_no_answer_leaves_setup_as_today_plus_one_row(app, kraken, on, name, caplog):
    add_user(app)
    kraken.reply = BAD_REPLIES[name]
    caplog.set_level('DEBUG')
    r = setup(app)
    assert r.status_code == 200 and r.json()['agent_status'] == 'starting'
    assert stored(app) == (KEY, SECRET)
    [(api_key, error_type, message, context)] = kraken.logged
    assert (api_key, error_type, context) == ('nk_1', 'KEY_CHECK_UNAVAILABLE', {'user_id': 1, 'severity': 'info'})
    for secret in (SECRET, KEY, 'SECRETTEXT'):
        assert secret not in caplog.text and secret not in r.text and secret not in message


def test_a_row_that_cannot_be_written_does_not_stop_setup(app, kraken, on, monkeypatch, caplog):
    def broken(*a, **kw):
        raise RuntimeError('SECRETTEXT')
    monkeypatch.setitem(sys.modules, 'admin_dashboard', types.SimpleNamespace(log_error=broken))
    add_user(app)
    kraken.reply = Reply(401, {})
    caplog.set_level('DEBUG')
    assert setup(app).status_code == 200 and stored(app) == (KEY, SECRET)
    assert 'SECRETTEXT' not in caplog.text


def test_the_check_and_its_row_leave_the_event_loop(app, kraken, on, monkeypatch):
    import asyncio
    on_loop = []

    def spy(real):
        def inner(*a, **kw):
            try:
                asyncio.get_running_loop()
                on_loop.append(True)
            except RuntimeError:
                on_loop.append(False)
            return real(*a, **kw)
        return inner
    monkeypatch.setattr(fe, '_check_kraken_key', spy(fe._check_kraken_key))
    monkeypatch.setattr(fe, '_log_key_check_unavailable', spy(fe._log_key_check_unavailable))
    add_user(app)
    kraken.reply = Reply(401, {})
    assert setup(app).status_code == 200 and on_loop == [False, False]


def test_a_refused_key_is_not_checked_at_all(app, kraken, on):
    add_user(app)
    app.read_error = ccxt.AuthenticationError('no')
    assert setup(app).status_code == 400 and kraken.calls == []


def test_the_other_setup_refusals_still_come_after_a_good_check(app, kraken, on):
    add_user(app, key='old-key-0123456789', credentials_set=True)
    add_row(app, entry_order_id='ours-1')
    app.ids = {'someone-elses-order'}
    before = before_and_after(app)
    r = setup(app)
    assert r.status_code == 409 and before_and_after(app) == before


@pytest.mark.parametrize('general', ['FULL_ACCESS', 'READ_ONLY', None])
def test_setup_sends_no_order_and_no_cancel(app, kraken, on, monkeypatch, general):
    """The real account read on the fake exchange: reads only, whatever the check says."""
    fake = FakeKrakenFutures()
    made = []

    def build(config):
        made.append(config)
        return fake
    monkeypatch.setattr(ccxt, 'krakenfutures', build)
    monkeypatch.setattr(fe, '_read_kraken_account', REAL_READ)
    add_user(app)
    kraken.reply = Reply(200, answer(general)) if general else requests.Timeout('late')
    r = setup(app)
    assert r.status_code == (400 if general == 'READ_ONLY' else 200)
    assert len(made) == 1
    assert {m for m, _ in fake.calls()} == {'fetch_balance', 'fetch_my_trades', 'fetch_open_orders'}
    assert [u for u, _ in kraken.calls] == [URL]


def test_the_account_read_keeps_its_signature():
    import inspect
    assert str(inspect.signature(fe._read_kraken_account)) == '(api_key: str, api_secret: str) -> set'
