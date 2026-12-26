"""回归测试：v1.0.28 直接代码审阅与线上漂移修复。"""
import json
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest


def test_submitting_step_deletes_user_password_message(tmp_path):
    import bot_accounts as ba

    deleted = []
    sent = []

    class FakeClient:
        def call(self, uid, action, **data):
            return {'ok': True}

    def fake_tg(method, **params):
        if method == 'deleteMessage':
            deleted.append((params.get('chat_id'), params.get('message_id')))
        elif method == 'sendMessage':
            sent.append(params.get('text', ''))
        return {'ok': True}

    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append(text),
        fake_tg,
        lambda text: str(text),
        lambda *a, **kw: '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=FakeClient(),
    )
    for idx, step in enumerate(('signup_submitting', 'login_submitting'), start=101):
        ui.state.put('flow:42', {'step': step, 'username': 'alice', 'until': time.time() + 600}, ttl=600)
        handled = ui.handle_message({'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}, 'message_id': idx, 'text': 'MySecretPass123'})
        assert handled is True
    assert deleted == [(42, 101), (42, 102)]
    assert len(sent) == 2


def test_signup_409_taken_by_other_user_releases_placeholder(tmp_path):
    from integrations import account_service as svc_mod

    class RaceGateway:
        def __init__(self):
            self.created_by_other = False

        def native_user(self, username=None, user_id=None):
            if self.created_by_other and username and username.lower() == 'bob':
                return {'id': 'u-other', 'user_name': 'bob', 'is_admin': 0, 'token_epoch': 0, 'library_access': True}
            return None

        def native_create(self, username, password):
            # 模拟并发：另一个用户抢先创建了同名账号，Navidrome 返回 409
            self.created_by_other = True
            raise urllib.error.HTTPError('http://127.0.0.1:4533/api/user', 409, 'Conflict', {}, None)

        def native_login(self, username, password):
            raise svc_mod.AccountError('nav_credentials', 'Navidrome 用户名或密码不正确，请重新输入。')

    cfg = {
        'state_dir': str(tmp_path),
        'account_db': str(tmp_path / 'accounts.sqlite'),
        'account_api_secret': 'test-secret-123456',
        'nav_url': 'http://127.0.0.1:4533',
        'nav_db': str(tmp_path / 'nav.db'),
    }
    svc = svc_mod.AccountService(cfg, gateway=RaceGateway())
    with pytest.raises(svc_mod.AccountError) as exc_info:
        svc.signup(777, 'bob', 'Password123!')
    assert exc_info.value.code == 'name_taken'
    with svc.db() as db:
        row = db.execute('SELECT * FROM registrations WHERE tg_id=777').fetchone()
    assert row is None, '409 抢注失败后必须释放 registrations 占位，避免锁死用户更换用户名'


def test_activity_alert_exponential_backoff_and_am_keyboard(tmp_path, monkeypatch):
    from integrations.activity import Activity

    now = [1_800_000_000.0]
    monkeypatch.setattr('integrations.activity.time.time', lambda: now[0])
    act = Activity({'state_dir': str(tmp_path), 'admin_tg_id': 99999})

    # 首次 Apple Music Cookie 失效告警：立即入队并附带 2FA 刷新按钮
    act.alert('am-cookie', 'Apple Music Cookie 已失效，请重新授权')
    with act.db() as db:
        rows = db.execute('SELECT id, text, keyboard FROM deliveries ORDER BY created').fetchall()
    assert len(rows) == 1
    kb = json.loads(rows[0]['keyboard'])
    assert kb[0][0]['callback_data'] == 'acct:amauth:refresh'

    # 6 小时后：仍受 12 小时退避（2^1 * 6h）限制，不重复刷屏
    now[0] += 6 * 3600 + 10
    act.alert('am-cookie', 'Apple Music Cookie 已失效，请重新授权')
    with act.db() as db:
        assert db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0] == 1

    # 再过 6 小时（累计 12 小时+）：触发第二次退避提醒
    now[0] += 6 * 3600 + 10
    act.alert('am-cookie', 'Apple Music Cookie 已失效，请重新授权')
    with act.db() as db:
        assert db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0] == 2

    # 恢复后重置 repeat 计数
    act.recovered('am-cookie', 'Apple Music Cookie 已恢复')
    with act.db() as db:
        rep = db.execute("SELECT value FROM journal WHERE id='alert-repeat:am-cookie'").fetchone()
    assert rep is None


def test_daily_client_retries_read_methods_but_not_writes(monkeypatch):
    from integrations import daily

    monkeypatch.setattr(daily.time, 'sleep', lambda _s: None)
    calls = []

    class DummyResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps({'subsonic-response': {'status': 'ok', 'playlists': {}}}).encode()

    def fake_urlopen(req, timeout=45):
        calls.append((req.full_url, timeout))
        if 'getPlaylists' in req.full_url and len(calls) < 3:
            raise TimeoutError('read timeout')
        if 'createPlaylist' in req.full_url:
            raise TimeoutError('write timeout')
        return DummyResp()

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    cli = daily.Client('http://127.0.0.1:4533', 'u', 'p')
    assert cli.timeout == 90
    res = cli.call('getPlaylists')
    assert res['status'] == 'ok'
    assert len(calls) == 3

    calls.clear()
    with pytest.raises(TimeoutError):
        cli.call('createPlaylist', name='test')
    assert len(calls) == 1, '写操作绝不能自动重试'


def test_lastfm_favorites_catalog_incremental_cache(tmp_path):
    from integrations.lastfm_bridge import Bridge

    nav_db = tmp_path / 'nav.db'
    con = sqlite3.connect(nav_db)
    con.executescript('''
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY, artist TEXT, title TEXT,
            library_id INT, missing INT DEFAULT 0, updated_at TEXT
        );
        INSERT INTO media_file VALUES ('1', 'Artist A', 'Song 1', 1, 0, '2026-12-25 10:00:00');
        INSERT INTO media_file VALUES ('2', 'Artist B', 'Song 2', 1, 0, '2026-12-25 10:01:00');
    ''')
    con.commit()

    bridge = Bridge({'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    entries1 = bridge._favorites_catalog(con)
    assert set(entries1.keys()) == {'1', '2'}
    cache_file = tmp_path / 'lastfm-catalog-cache.json'
    assert cache_file.exists()

    # 增量新增一条 + 将 id=1 标记为 missing=1
    con.execute("UPDATE media_file SET missing=1, updated_at='2026-12-25 10:05:00' WHERE id='1'")
    con.execute("INSERT INTO media_file VALUES ('3', 'Artist C', 'Song 3', 1, 0, '2026-12-25 10:06:00')")
    con.commit()

    entries2 = bridge._favorites_catalog(con)
    assert set(entries2.keys()) == {'2', '3'}
    assert entries2['3'][1] == 'Artist C'
    con.close()
