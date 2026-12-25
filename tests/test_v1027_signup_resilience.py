"""v1.0.27 回归：并发管理员登录单飞、建号超时自愈、占位保留、回调及时应答与状态机防卡死。"""
import json
import sqlite3
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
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


class _CreatedGateway:
    def __init__(self):
        self.created = False
        self.libraries = []

    def native_user(self, username=None, user_id=None):
        if not self.created:
            return None
        return {'id': 'nav-1', 'user_name': username or 'newuser', 'is_admin': 0,
                'token_epoch': 0, 'library_access': True}

    def native_create(self, username, password):
        self.created = True
        raise TimeoutError('timed out after create')

    def native_login(self, username, password):
        return self.native_user(username=username)

    def native_libraries(self, user_id):
        self.libraries.append(user_id)


def test_signup_recovers_when_create_times_out_after_account_created(tmp_path):
    gateway = _CreatedGateway()
    ac, service = _service(tmp_path, gateway=gateway)
    status = service.action(10, 'signup', {'username': 'newuser', 'password': 'password-123'})
    assert status['navi']['bound'] is True and status['navi']['username'] == 'newuser'
    assert gateway.libraries == ['nav-1']
    with service.db() as db:
        assert db.execute('SELECT completed FROM registrations WHERE tg_id=10').fetchone()[0] == 1
        assert db.execute('SELECT * FROM failures WHERE tg_id=10').fetchone() is None


class _AmbiguousGateway:
    def __init__(self):
        self.create_attempted = False
        self.lookup_failures = 3
        self.created = False

    def native_user(self, username=None, user_id=None):
        if not self.create_attempted:
            return None
        if self.lookup_failures > 0:
            self.lookup_failures -= 1
            raise TimeoutError('lookup timed out')
        if self.created:
            return {'id': 'nav-2', 'user_name': 'newuser', 'is_admin': 0,
                    'token_epoch': 0, 'library_access': True}
        return None

    def native_create(self, username, password):
        self.create_attempted = True
        self.created = True
        raise TimeoutError('create response timed out')

    def native_login(self, username, password):
        return {'id': 'nav-2', 'user_name': 'newuser', 'is_admin': 0,
                'token_epoch': 0, 'library_access': True}

    def native_libraries(self, user_id):
        pass


def test_signup_keeps_registration_journal_on_ambiguous_timeout_and_retries(tmp_path, monkeypatch):
    import account_service as ac
    monkeypatch.setattr(ac.time, 'sleep', lambda seconds: None)
    gateway = _AmbiguousGateway()
    ac_mod, service = _service(tmp_path, gateway=gateway)
    with pytest.raises(ac.AccountError) as exc:
        service.action(11, 'signup', {'username': 'newuser', 'password': 'password-123'})
    assert exc.value.code == 'registration_pending'
    with service.db() as db:
        row = db.execute('SELECT username,completed FROM registrations WHERE tg_id=11').fetchone()
        assert row['username'] == 'newuser' and row['completed'] == 0
        assert db.execute('SELECT * FROM failures WHERE tg_id=11').fetchone() is None
    status = service.action(11, 'signup', {'username': 'newuser', 'password': 'password-123'})
    assert status['navi']['bound'] is True
    with service.db() as db:
        assert db.execute('SELECT completed FROM registrations WHERE tg_id=11').fetchone()[0] == 1


def test_admin_login_is_single_flight_under_concurrency(tmp_path, monkeypatch):
    import account_service as ac
    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER, token_epoch INTEGER DEFAULT 0)')
        db.execute("INSERT INTO user VALUES ('admin-1', 'boss', 1, 0)")
    monkeypatch.setattr(ac, 'nav_credentials', lambda cfg: [('admin-1', 'boss', 'pw')])
    calls, gate = [], threading.Event()

    def fake(url, method='GET', data=None, headers=None, form=False):
        calls.append(url)
        gate.wait(2)
        return {'token': 'admin-token'}

    monkeypatch.setattr(ac, 'request_json', fake)
    gateway = ac.Gateway({'nav_db': str(nav_db), 'nav_url': 'http://127.0.0.1:4533'})
    results = []
    threads = [threading.Thread(target=lambda: results.append(gateway.admin_token())) for _ in range(6)]
    for t in threads:
        t.start()
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    gate.set()
    for t in threads:
        t.join(2)
    assert results == ['admin-token'] * 6
    assert len(calls) == 1


def test_native_admin_retries_idempotent_get_but_not_create_post(monkeypatch):
    import account_service as ac
    sleeps = []
    monkeypatch.setattr(ac.time, 'sleep', lambda s: sleeps.append(s))
    gateway = ac.Gateway({'nav_url': 'http://127.0.0.1:4533'})
    monkeypatch.setattr(gateway, 'admin_token', lambda: 'tok')
    calls = []

    def flaky(url, method='GET', data=None, headers=None, form=False):
        calls.append(method)
        if len(calls) == 1:
            raise TimeoutError('timed out')
        return {'ok': True}

    monkeypatch.setattr(ac, 'request_json', flaky)
    assert gateway.native_admin('user', 'GET') == {'ok': True}
    assert calls == ['GET', 'GET'] and sleeps == [0.5]

    calls.clear()

    def fail_post(url, method='GET', data=None, headers=None, form=False):
        calls.append(method)
        raise TimeoutError('timed out')

    monkeypatch.setattr(ac, 'request_json', fail_post)
    with pytest.raises(TimeoutError):
        gateway.native_admin('user', 'POST', {'userName': 'x'})
    assert calls == ['POST']


def test_state_sqlite_sets_busy_timeout(tmp_path):
    import bot_accounts as ba
    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    with state.db() as db:
        assert db.execute('PRAGMA busy_timeout').fetchone()[0] == 15000


def test_bot_signup_inflight_duplicate_is_rejected_without_losing_state(tmp_path):
    import bot_accounts as ba
    sent, calls = [], []

    class Client:
        def call(self, uid, action, **data):
            calls.append((action, data))
            return {'ok': True}

    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append(text) or {'ok': True},
        tg=lambda method, **kw: {'ok': True},
        bot_username='testbot', legacy_help='',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=Client(),
    )
    uid = 31
    ui.flow(uid, 'signup_confirm', username='newuser')
    ui.passwords[uid] = 'password-123'
    assert ui.state.claim_once(f'signup-submit:{uid}', ttl=180)
    ui.handle_message({'text': 'password-123', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}, 'message_id': 1})
    assert calls == []
    assert ui.passwords[uid] == 'password-123'
    flow = ui.state.get(f'flow:{uid}', allow_expired=True)
    assert flow['step'] == 'signup_confirm'
    assert any('请勿重复提交' in text for text in sent)


def test_bot_login_transient_failure_keeps_username_for_password_retry(tmp_path):
    import bot_accounts as ba
    sent, login_calls = [], []

    class Client:
        def call(self, uid, action, **data):
            if action == 'status':
                return {'ok': True, 'state': 'accounts',
                        'navi': {'bound': False, 'username': None, 'access_removed': False},
                        'plex': {'bound': False, 'username': None, 'email': None},
                        'ready': False, 'pair_pending': False, 'pair_error': None}
            if action == 'login':
                login_calls.append(data)
                if len(login_calls) == 1:
                    return {'ok': False, 'code': 'temporary', 'message': '音乐服务暂时繁忙，请稍后重试。'}
                return {'ok': True, 'state': 'accounts',
                        'navi': {'bound': True, 'username': data['username'], 'access_removed': False},
                        'plex': {'bound': False, 'username': None, 'email': None},
                        'ready': False, 'pair_pending': False, 'pair_error': None}
            return {'ok': True}

    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append(text) or {'ok': True},
        tg=lambda method, **kw: {'ok': True},
        bot_username='testbot', legacy_help='',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=Client(),
    )
    uid = 41

    def msg(text):
        return {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}, 'message_id': 1}

    ui.handle_message(msg('/login navi'))
    ui.handle_message(msg('alice'))
    ui.handle_message(msg('password-123'))
    flow = ui.state.get(f'flow:{uid}', allow_expired=True)
    assert flow['step'] == 'login_password' and flow['username'] == 'alice'
    assert any('重新发送密码' in text for text in sent)
    ui.handle_message(msg('password-123'))
    assert len(login_calls) == 2 and login_calls[1]['username'] == 'alice'
    assert ui.state.get(f'flow:{uid}', allow_expired=True) is None
    assert any('Navidrome：alice' in text for text in sent)


def test_callback_answer_uses_short_timeout(monkeypatch):
    import bot_accounts as ba
    seen = []

    def fake_post(url, json=None, timeout=None):
        seen.append(timeout)
        return types.SimpleNamespace(status_code=200, headers={}, json=lambda: {'ok': True, 'result': True})

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    ba.tg_api('answerCallbackQuery', token='1:secretTOKEN', callback_query_id='cb1')
    assert seen == [5.0]
