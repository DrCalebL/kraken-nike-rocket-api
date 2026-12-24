"""
The dashboard says when an overdue invoice or a suspension is why no new trade is placed (display only).

GET /api/agent-status carries `start_blocked`: None, 'unpaid' or 'suspended'. It is what Start would answer
(`User.refresh_access`), read without writing: `User.start_block`. The page's two status renderers paint the same banner
from it through one helper; an answer without the field paints exactly what it painted before.
"""
import itertools
import json
import subprocess
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import follower_endpoints as fe
import follower_models as fm
from tests.test_dashboard_key import render, _inline_scripts, _node      # noqa: F401 (render is a fixture)

REASONS = (None, 'Unpaid invoice - agent paused', 'Monthly fee overdue', 'Suspended by admin')
INVOICES = ('none', 'due later', 'overdue', 'no due date')
WRITTEN = ('access_granted', 'suspended_at', 'suspension_reason', 'pending_invoice_id', 'invoice_due_date',
           'agent_active', 'credentials_set')


def make_user(reason, invoice, access, **kw):
    user = fm.User(id=1, api_key='nk_1', email='u1@example.com', access_granted=access, suspension_reason=reason,
                   suspended_at=None if access else datetime(2026, 1, 1), **kw)
    if invoice != 'none':
        user.pending_invoice_id = 'inv-1'
        user.pending_invoice_amount = 5.0
        user.invoice_due_date = {'due later': datetime.utcnow() + timedelta(days=3),
                                 'overdue': datetime.utcnow() - timedelta(days=3), 'no due date': None}[invoice]
    return user


@pytest.fixture
def Session():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    fm.Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


MATRIX = list(itertools.product(REASONS, INVOICES, (True, False)))


# ================================================================ the model
def test_the_billing_reasons_in_the_matrix_are_the_models():
    assert set(fm.BILLING_REASONS) < set(REASONS)


@pytest.mark.parametrize('reason,invoice,access', MATRIX)
def test_start_block_is_what_refresh_access_decides_and_writes_nothing(Session, reason, invoice, access):
    with Session() as s:
        s.add(make_user(reason, invoice, access))
        s.commit()
        user = s.get(fm.User, 1)
        before = {k: getattr(user, k) for k in WRITTEN}
        got = user.start_block()
        assert {k: getattr(user, k) for k in WRITTEN} == before
        assert not s.dirty and not s.is_modified(user)
        assert got == user.refresh_access()
        assert got in (None, 'unpaid', 'suspended')


@pytest.mark.parametrize('reason,invoice,access,want', [
    (None, 'none', True, None),
    (None, 'overdue', True, 'unpaid'),
    ('Unpaid invoice - agent paused', 'overdue', False, 'unpaid'),
    ('Suspended by admin', 'overdue', False, 'unpaid'),
    ('Monthly fee overdue', 'none', False, None),            # Start lifts a billing suspension once nothing is overdue
    ('Suspended by admin', 'none', False, 'suspended'),
    (None, 'none', False, 'suspended'),
    (None, 'due later', True, None),
])
def test_start_block_named_cases(reason, invoice, access, want):
    assert make_user(reason, invoice, access).start_block() == want


# ================================================================ the answer
@pytest.fixture
def app(Session):
    import fastapi
    from fastapi.testclient import TestClient

    def get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    api = fastapi.FastAPI()
    api.include_router(fe.router)
    api.dependency_overrides[fe.get_db] = get_db
    client = TestClient(api)
    client.Session = Session
    return client


def status_of(app, user):
    with app.Session() as s:
        s.add(user)
        s.commit()
    before = _row(app)
    r = app.get('/api/agent-status', headers={'X-API-Key': 'nk_1'})
    assert r.status_code == 200
    assert _row(app) == before                    # the read wrote nothing
    return r.json()


def _row(app):
    with app.Session() as s:
        user = s.get(fm.User, 1)
        return {k: getattr(user, k) for k in WRITTEN}


CONFIGURED = {'agent_configured', 'agent_active', 'agent_started_at', 'agent_last_poll', 'access_granted', 'email',
              'start_blocked'}
NOT_CONFIGURED = {'agent_configured', 'agent_active', 'message', 'setup_url', 'start_blocked'}


@pytest.mark.parametrize('reason,invoice,access,want', [
    (None, 'none', True, None),
    (None, 'overdue', True, 'unpaid'),
    ('Unpaid invoice - agent paused', 'overdue', False, 'unpaid'),
    ('Monthly fee overdue', 'none', False, None),
    ('Suspended by admin', 'none', False, 'suspended'),
])
@pytest.mark.parametrize('configured', [True, False])
def test_both_answers_carry_start_blocked(app, reason, invoice, access, want, configured):
    body = status_of(app, make_user(reason, invoice, access, credentials_set=configured, agent_active=configured))
    assert body['start_blocked'] == want
    assert set(body) == (CONFIGURED if configured else NOT_CONFIGURED)
    assert body['agent_configured'] is configured


def test_the_rest_of_the_answer_is_as_before(app):
    body = status_of(app, make_user(None, 'overdue', True, credentials_set=True, agent_active=True))
    assert body == {'agent_configured': True, 'agent_active': True, 'agent_started_at': None, 'agent_last_poll': None,
                    'access_granted': True, 'email': 'u1@example.com', 'start_blocked': 'unpaid'}


def test_an_unknown_key_is_still_refused(app):
    assert app.get('/api/agent-status', headers={'X-API-Key': 'nk_none'}).status_code == 401


# ================================================================ the page
RUN_STATUS = r'''
const c = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const made = {};
const el = id => made[id] || (made[id] = {innerHTML: '', textContent: '', className: '', style: {}, disabled: false});
const document = {getElementById: el};
const fetch = async () => {
  if (c.fail) throw new Error('offline');
  return {ok: true, status: 200, json: async () => c.reply};
};
console.error = () => {};
const run = new Function('document', 'fetch', 'currentApiKey', 'setTimeout', 'setInterval', 'clearInterval', 'window',
  c.src + '\nreturn ' + c.call + ';');
(async () => {
  await run(document, fetch, 'nk_k', () => 0, () => 0, () => {}, {location: {}})();
  for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done));
  const of = id => made[id] || {style: {}};
  console.log(JSON.stringify({banner: of('agent-status-display').innerHTML, cls: of('agent-status-display').className,
    badge: of('agent-status-badge').innerHTML, details: of('agent-details').innerHTML || of('agent-details').textContent,
    start: of('start-agent-btn').style.display, stop: of('stop-agent-btn').style.display}));
})();
'''
RENDERERS = ('displayAgentStatus', 'checkAgentStatus')
GREEN = ('🟢 <strong>Agent Active</strong> - Following signals', 'agent-status status-active')
READY = ('🟡 <strong>Ready</strong> - Agent configured but stopped', 'agent-status status-ready')
NOT_SET = ('🔴 <strong>Not Configured</strong> - <a href="/setup" style="color: #dc2626;">Complete setup</a>',
           'agent-status status-error')
READY_UNPAID = ('🟡 <strong>Ready</strong> - your invoice is overdue, so new trades are paused until it is paid',
                'agent-status status-ready')
STARTED_UNPAID = ('🟡 <strong>Started</strong> - your invoice is overdue, so no new trades until it is paid', 'agent-status status-ready')
SUSPENDED = ('🔴 <strong>Account suspended</strong> - contact support', 'agent-status status-error')

ON = dict(agent_configured=True, agent_active=True)
OFF = dict(agent_configured=True, agent_active=False)
NONE = dict(agent_configured=False, agent_active=False)
BUTTONS = {'on': ('none', 'block'), 'off': ('block', 'none'), 'none': ('none', 'none')}
AGENTS = {'on': ON, 'off': OFF, 'none': NONE}
TODAY = {'on': GREEN, 'off': READY, 'none': NOT_SET}
BADGE = {'on': '🟢 Running', 'off': '🟡 Ready', 'none': '🔴 Not Configured'}
# start_blocked values that must read exactly as an answer without the field
OLD = [('missing',), None, False, True, '', 'UNPAID', 'paid', 0, 1, ['unpaid'], {'unpaid': 1}]


@pytest.fixture(scope='module')
def page(render):
    return render()


@pytest.fixture(scope='module')
def status(page):
    def cut(first, after):
        return page[page.index(first):page.index(after)]
    src = (cut('function billingBanner', 'let agentStatusInterval') +
           cut('async function checkAgentStatus()', 'async function startAgent()'))

    def go(call, fail=False, **reply):
        done = subprocess.run([_node(), '-e', RUN_STATUS],
                              input=json.dumps({'src': src, 'call': call, 'reply': reply, 'fail': fail}),
                              capture_output=True, text=True, encoding='utf-8')
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)
    go.src = src
    return go


def _reply(agent, blocked):
    reply = dict(AGENTS[agent])
    if blocked != ('missing',):
        reply['start_blocked'] = blocked
    return reply


def test_the_page_renders_with_nothing_left_to_interpolate(page):
    helper = page[page.index('function billingBanner'):page.index('async function checkAgentStatusAPI')]
    assert '{{' not in helper and '}}' not in helper
    assert helper.count('{') == helper.count('}') > 0
    for banner, _ in (READY_UNPAID, STARTED_UNPAID, SUSPENDED):
        assert page.count(banner) == 1                  # the wording lives in the one helper
    assert page.count('billingBanner(') == 3            # the helper and one call in each renderer


def test_the_inline_scripts_still_parse(page, tmp_path):
    for i, script in enumerate(_inline_scripts(page)):
        path = tmp_path / ('inline%d.js' % i)
        path.write_text(script, encoding='utf-8')
        done = subprocess.run([_node(), '--check', str(path)], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr


@pytest.mark.parametrize('call', RENDERERS)
@pytest.mark.parametrize('agent', AGENTS)
@pytest.mark.parametrize('blocked', OLD, ids=repr)
def test_an_answer_without_a_block_reads_as_today(status, call, agent, blocked):
    out = status(call, **_reply(agent, blocked))
    assert (out['banner'], out['cls']) == TODAY[agent]
    if call == 'checkAgentStatus':
        assert (out['start'], out['stop']) == BUTTONS[agent] and out['badge'] == BADGE[agent]


ROWS = [('unpaid', 'off', READY_UNPAID), ('unpaid', 'on', STARTED_UNPAID), ('unpaid', 'none', NOT_SET),
        ('suspended', 'off', SUSPENDED), ('suspended', 'on', SUSPENDED), ('suspended', 'none', SUSPENDED)]


@pytest.mark.parametrize('blocked,agent,want', ROWS)
def test_both_renderers_paint_the_same_banner_and_leave_the_buttons(status, blocked, agent, want):
    idle, full = (status(call, **_reply(agent, blocked)) for call in RENDERERS)
    assert (idle['banner'], idle['cls']) == (full['banner'], full['cls']) == want
    plain = status('checkAgentStatus', **AGENTS[agent])
    assert {k: full[k] for k in ('badge', 'details', 'start', 'stop')} == \
           {k: plain[k] for k in ('badge', 'details', 'start', 'stop')}
    assert (full['start'], full['stop']) == BUTTONS[agent]


def test_a_failed_status_read_is_shown_as_before(status):
    out = status('checkAgentStatus', fail=True)
    assert out['banner'] == '❌ <strong>Error</strong> - Could not check status'
    assert status('displayAgentStatus', fail=True)['banner'] == NOT_SET[0]
