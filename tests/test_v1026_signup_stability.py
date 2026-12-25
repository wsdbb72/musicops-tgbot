"""v1.0.26 注册链路稳定性回归：瞬时超时重试、SQLite 锁重试、注册交互续试。"""
import json
import logging
import sqlite3
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for part in ('', 'integrations'):
    path = str(ROOT / part)
    if path not in sys.path:
        sys.path.insert(0, path)


def _service(tmp_path, gateway=None):
    import account_service as ac
    cfg = {
        'account_db': str(tmp_path / 'accounts.db'),
        'state_dir': str(tmp_path),
        'trigger_daily': False,
        'account_api_secret': 'secret-123456',
    }
    return ac, ac.AccountService(cfg, gateway=gateway)


def test_request_json_retry_retries_timeout_but_not_http_401(monkeypatch):
    import account_service as ac

    calls, sleeps = [], []
    monkeypatch.setattr(ac.time, 'sleep', lambda seconds: sleeps.append(seconds))

    def flaky_request_json(url, method='GET', data=None, headers=None, form=False):
        calls.append((url, method, data))
        if len(calls) == 1:
            raise TimeoutError('timed out')
        return {'token': 'login-ok'}

    monkeypatch.setattr(ac, 'request_json', flaky_request_json)
    result = ac.request_json_retry('http://127.0.0.1:4533/auth/login', 'POST', {'username': 'u', 'password': 'p'})
    assert result == {'token': 'login-ok'}
    assert len(calls) == 2 and sleeps == [0.5]

    calls.clear()
    sleeps.clear()

    def unauthorized(url, method='GET', data=None, headers=None, form=False):
        calls.append(url)
        raise urllib.error.HTTPError(url, 401, 'Unauthorized', {}, None)

    monkeypatch.setattr(ac, 'request_json', unauthorized)
    with pytest.raises(urllib.error.HTTPError):
        ac.request_json_retry('http://127.0.0.1:4533/api/user', 'GET')
    assert len(calls) == 1 and sleeps == []


def test_gateway_admin_token_and_login_retry_transient_timeout(tmp_path, monkeypatch):
    import account_service as ac

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER, token_epoch INTEGER DEFAULT 0)')
        db.execute('CREATE TABLE user_library (user_id TEXT, library_id INTEGER)')
        db.execute("INSERT INTO user VALUES ('admin-1', 'boss', 1, 0)")
        db.execute("INSERT INTO user VALUES ('u-1', 'alice', 0, 0)")
        db.execute("INSERT INTO user_library VALUES ('u-1', 1)")
    monkeypatch.setattr(ac, 'nav_credentials', lambda cfg: [('admin-1', 'boss', 'pw')])
    monkeypatch.setattr(ac.time, 'sleep', lambda seconds: None)
    calls = []

    def flaky(url, method='GET', data=None, headers=None, form=False):
        calls.append((url, data))
        if url.endswith('/auth/login'):
            username = (data or {}).get('username')
            previous = [c for c in calls if c[0].endswith('/auth/login') and (c[1] or {}).get('username') == username]
            if len(previous) == 1:
                raise TimeoutError('timed out')
            return {'token': 'admin-token' if username == 'boss' else 'user-token',
                    'id': 'u-1' if username == 'alice' else 'admin-1'}
        raise AssertionError(url)

    monkeypatch.setattr(ac, 'request_json', flaky)
    gateway = ac.Gateway({'nav_db': str(nav_db), 'nav_url': 'http://127.0.0.1:4533', 'admin_username': 'boss'})
    assert gateway.admin_token() == 'admin-token'
    assert gateway.admin_token() == 'admin-token'
    assert len(calls) == 2  # 首次超时重试成功；第二次命中缓存
    user = gateway.native_login('alice', 'pw')
    assert user['id'] == 'u-1' and len(calls) == 4


def test_transient_signup_failures_do_not_consume_throttle(tmp_path):
    class TimeoutGateway:
        def native_user(self, username=None, user_id=None):
            return None

        def native_create(self, username, password):
            raise TimeoutError('timed out')

    ac, service = _service(tmp_path, gateway=TimeoutGateway())
    for _ in range(7):
        with pytest.raises(TimeoutError):
            service.action(10, 'signup', {'username': 'newuser', 'password': 'password-123'})
    with service.db() as db:
        assert db.execute('SELECT * FROM failures WHERE tg_id=10').fetchone() is None
        assert db.execute('SELECT * FROM registrations WHERE tg_id=10').fetchone() is None
    service.action(10, 'status', {})


def test_events_action_retries_sqlite_locked_transaction(tmp_path, monkeypatch):
    ac, service = _service(tmp_path)
    original_db = service.db
    db_calls, sleeps = [], []
    monkeypatch.setattr(ac.time, 'sleep', lambda seconds: sleeps.append(seconds))

    def flaky_db():
        db_calls.append(1)
        if len(db_calls) == 1:
            raise sqlite3.OperationalError('database is locked')
        return original_db()

    monkeypatch.setattr(service, 'db', flaky_db)
    result = service.action(1, 'events', {})
    assert result['events'] == []
    assert len(db_calls) == 2 and sleeps == [0.2]


def test_http_handler_returns_friendly_503_without_traceback(caplog):
    import account_service as ac

    class TimeoutService:
        config = {'account_api_secret': 'secret-123456'}

        def action(self, tg_id, action, data):
            raise TimeoutError('timed out')

    previous = getattr(ac.Handler, 'service', None)
    ac.Handler.service = TimeoutService()
    server = ThreadingHTTPServer(('127.0.0.1', 0), ac.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f'http://127.0.0.1:{server.server_address[1]}/account',
            data=json.dumps({'tg_id': 10, 'action': 'signup'}).encode(),
            headers={'Authorization': 'Bearer secret-123456', 'Content-Type': 'application/json'},
            method='POST',
        )
        with caplog.at_level(logging.WARNING):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(request, timeout=5)
            assert exc.value.code == 503
            body = json.loads(exc.value.read())
        assert body['ok'] is False and body['code'] == 'temporary'
        assert '繁忙' in body['message'] and '重试' in body['message']
        assert 'Traceback' not in caplog.text
        assert 'Account operation temporarily deferred' in caplog.text
    finally:
        server.shutdown()
        server.server_close()
        if previous is not None:
            ac.Handler.service = previous


def test_bot_signup_transient_failure_keeps_confirmation_for_one_click_retry(tmp_path):
    import bot_accounts as ba

    sent, signup_calls = [], []

    class FlakySignupClient:
        def call(self, uid, action, **data):
            if action == 'status':
                return {
                    'ok': True, 'state': 'accounts',
                    'navi': {'bound': False, 'username': None, 'access_removed': False},
                    'plex': {'bound': False, 'username': None, 'email': None},
                    'ready': False, 'pair_pending': False, 'pair_error': None,
                }
            if action == 'signup':
                signup_calls.append(data)
                if len(signup_calls) == 1:
                    return {'ok': False, 'code': 'temporary',
                            'message': '音乐服务暂时繁忙（可能正在索引或同步音乐库），本次操作未完成；请稍等几秒后重试。'}
                return {
                    'ok': True, 'state': 'accounts',
                    'navi': {'bound': True, 'username': data['username'], 'access_removed': False},
                    'plex': {'bound': False, 'username': None, 'email': None},
                    'ready': False, 'pair_pending': False, 'pair_error': None,
                }
            return {'ok': True}

    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append((text, keyboard)) or {'ok': True},
        tg=lambda method, **kw: {'ok': True},
        bot_username='testbot', legacy_help='',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=FlakySignupClient(),
    )
    uid = 77

    def message(text):
        return {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}, 'message_id': 1}

    ui.handle_message(message('/signup'))
    ui.handle_message(message('newuser'))
    ui.handle_message(message('password-123'))
    ui.handle_message(message('password-123'))

    assert len(signup_calls) == 1
    flow = ui.state.get(f'flow:{uid}', allow_expired=True)
    assert flow['step'] == 'signup_confirm' and ui.passwords[uid] == 'password-123'
    assert any(
        any(btn.get('callback_data') == 'acct:signup_retry' for row in (kb or []) for btn in row)
        for _, kb in sent
    )

    ui.handle_callback({
        'id': 'cb-retry', 'from': {'id': uid}, 'data': 'acct:signup_retry',
        'message': {'chat': {'id': uid, 'type': 'private'}, 'message_id': 99},
    })
    assert len(signup_calls) == 2
    assert signup_calls[1]['username'] == 'newuser' and signup_calls[1]['password'] == 'password-123'
    assert uid not in ui.passwords
    assert ui.state.get(f'flow:{uid}', allow_expired=True) is None
    assert any('Navidrome：newuser' in text for text, _ in sent)


def test_bot_signup_retry_treats_already_bound_as_success(tmp_path):
    import bot_accounts as ba

    sent = []

    class BoundClient:
        def call(self, uid, action, **data):
            if action == 'status':
                return {
                    'ok': True, 'state': 'accounts',
                    'navi': {'bound': True, 'username': 'newuser', 'access_removed': False},
                    'plex': {'bound': False, 'username': None, 'email': None},
                    'ready': False, 'pair_pending': False, 'pair_error': None,
                }
            if action == 'signup':
                return {'ok': False, 'code': 'already_bound', 'message': '已经绑定 Navidrome，无需重复注册；/status 查看。'}
            return {'ok': True}

    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append((text, keyboard)) or {'ok': True},
        tg=lambda method, **kw: {'ok': True},
        bot_username='testbot', legacy_help='',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=BoundClient(),
    )
    ui.state.put('flow:88', {'step': 'signup_confirm', 'username': 'newuser', 'until': time.time() + 900}, ttl=900)
    ui.passwords[88] = 'password-123'
    ui.handle_callback({
        'id': 'cb-bound', 'from': {'id': 88}, 'data': 'acct:signup_retry',
        'message': {'chat': {'id': 88, 'type': 'private'}, 'message_id': 5},
    })
    assert 88 not in ui.passwords
    assert ui.state.get('flow:88', allow_expired=True) is None
    assert any('Navidrome：newuser' in text for text, _ in sent)


def test_bot_signup_retry_expired_flow_requires_restart(tmp_path):
    import bot_accounts as ba

    sent = []
    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append((text, keyboard)) or {'ok': True},
        tg=lambda method, **kw: {'ok': True},
        bot_username='testbot', legacy_help='',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=types.SimpleNamespace(call=lambda *a, **k: {'ok': True}),
    )
    ui.state.put('flow:99', {'step': 'signup_confirm', 'username': 'old', 'until': time.time() - 1}, ttl=1)
    ui.passwords[99] = 'password-123'
    ui.handle_callback({
        'id': 'cb-expired', 'from': {'id': 99}, 'data': 'acct:signup_retry',
        'message': {'chat': {'id': 99, 'type': 'private'}, 'message_id': 5},
    })
    assert 99 not in ui.passwords
    assert any('/signup 重新开始' in text for text, _ in sent)


def test_bot_client_extends_signup_and_login_timeout_without_auto_retry(monkeypatch):
    import bot_accounts as ba

    seen = []

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.append(timeout)
        return types.SimpleNamespace(json=lambda: {'ok': True})

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    client = ba.Client()
    assert client.call(1, 'signup', username='newuser', password='password-123')['ok'] is True
    client.call(1, 'login', username='newuser', password='password-123')
    client.call(1, 'status')
    assert seen == [150, 150, 45]
