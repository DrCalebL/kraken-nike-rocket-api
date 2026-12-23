"""
Static checks of the admin surface (admin_dashboard.py, main.py): psycopg2/DB-free, so they run in the gate.

- QC regression-followers-4: info-severity guardian rows (GUARDIAN_YIELD_INFLIGHT, GUARDIAN_WOULD_*, ...)
  stay in error_logs (spec) but never count as errors on the dashboard tiles/stats.
"""
import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        return f.read()


def _count_queries(src):
    """Every SQL string constant (implicit concatenation merged by the parser) that counts error_logs rows."""
    out = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = ' '.join(node.value.split())
            if 'FROM error_logs' in sql and 'COUNT(*)' in sql:
                out.append(sql)
    return out


def test_dashboard_error_counters_exclude_info_severity_guardian_rows():
    src = _src('admin_dashboard.py')
    queries = _count_queries(src)
    assert len(queries) >= 6                      # per-user 24 h, 1 h tile, total, 24 h, 7 d, by type
    for sql in queries:
        assert "COALESCE(context->>'severity', '') <> 'info'" in sql, sql


# ---------------- SEC-3 (QC security-2): admin password - no default, constant-time, never printed ----------------

def _tree(name):
    return ast.parse(_src(name))


def test_sec3_admin_password_has_no_default():
    assign = next(n for n in _tree('admin_dashboard.py').body if isinstance(n, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == 'ADMIN_PASSWORD' for t in n.targets))
    assert ast.unparse(assign.value) == "os.getenv('ADMIN_PASSWORD')"


def test_sec3_every_admin_check_is_constant_time_and_nothing_prints_the_password():
    tree = _tree('main.py')
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            assert 'ADMIN_PASSWORD' not in names, ast.unparse(node)          # no ==/!= on the password
        if isinstance(node, ast.Call) and ast.unparse(node.func) == 'print':
            assert 'ADMIN_PASSWORD' not in ast.unparse(node) and 'x_admin_key' not in ast.unparse(node)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'admin_password_ok')
    assert 'hmac.compare_digest' in [ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == 'admin_password_ok']
    assert len(uses) >= 21


def test_sec3_admin_password_ok_answers_503_while_unset_and_compares_exactly():
    tree = _tree('main.py')
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'admin_password_ok')

    class HTTPException(Exception):
        def __init__(self, status_code, detail=None):
            self.status_code = status_code

    import hmac
    from typing import Optional
    ns = {'hmac': hmac, 'HTTPException': HTTPException, 'Optional': Optional, 'ADMIN_PASSWORD': None}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'main.py', 'exec'), ns)
    try:
        ns['admin_password_ok']('anything')
        raise AssertionError('no 503 while ADMIN_PASSWORD is unset')
    except HTTPException as e:
        assert e.status_code == 503
    ns['ADMIN_PASSWORD'] = 's3cret-value'
    assert ns['admin_password_ok']('s3cret-value') is True
    for bad in ('', None, 's3cret-valu', 's3cret-value ', 'changeme123'):
        assert ns['admin_password_ok'](bad) is False


def test_sec3_root_listing_no_longer_advertises_admin_routes():
    fn = next(n for n in _tree('main.py').body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'root')
    text = ast.unparse(fn)
    assert 'reset-database' not in text and 'password=' not in text


# ---------------- Admin page: nothing a caller can influence reaches the page as HTML (owner 2026-12-23) ----------------
# POST /api/log-error needs no login, and the page holds the admin password, so a raw value there gives it away.

EVIL = '<script>x</script>"onx='


def _render(text):
    """generate_admin_html with `text` in every field that comes from the database."""
    import importlib
    import sys
    import types
    from datetime import datetime
    saved = {k: sys.modules.get(k) for k in ('psycopg2', 'admin_dashboard')}
    try:
        sys.modules.pop('admin_dashboard', None)
        if saved['psycopg2'] is None:
            sys.modules['psycopg2'] = types.ModuleType('psycopg2')
        page = importlib.import_module('admin_dashboard').generate_admin_html
        user = {'id': 1, 'email': text, 'api_key': text, 'agent_status': 'active', 'status_emoji': '', 'status_text': 'ok',
                'total_profit': 1.0, 'total_trades': 1, 'capital': 1.0, 'roi': 1.0, 'recent_errors': 0,
                'kraken_id_display': text, 'kraken_account_id': text}
        error = {'error_type': text, 'error_message': text, 'api_key': text, 'email': text,
                 'timestamp': datetime(2026, 12, 23), 'context': None}
        pos = {'id': 1, 'email': text, 'side': text, 'symbol': text, 'quantity': 1.0, 'leverage': 10, 'entry': 1.0, 'tp': None,
               'sl': 1.0, 'opened_at': None, 'reason': text}
        return page([user], [error], {}, [pos], {'team': [user], 'vip': [user], 'standard': [user]})
    finally:
        for name, mod in saved.items():
            sys.modules.pop(name, None)
            if mod is not None:
                sys.modules[name] = mod


def test_admin_page_escapes_every_database_value():
    clean, evil = _render('plain'), _render(EVIL)
    assert evil.count('<script') == clean.count('<script')
    assert '"onx=' not in evil
    assert '&lt;script&gt;' in evil


def test_admin_page_survives_missing_error_fields():
    import re
    src = _src('admin_dashboard.py')
    assert "(error.get('api_key') or 'N/A')" in src
    assert not re.search(r"\{(user|pos|u)\['(email|side|symbol|reason)'\]\}", src)
