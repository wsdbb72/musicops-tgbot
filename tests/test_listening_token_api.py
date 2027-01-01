"""Issue #9/#31: personal read-only statistics token and /v1/open/listening/me* tests."""
import hashlib
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for part in ('', 'integrations'):
    p = str(ROOT / part)
    if p not in sys.path:
        sys.path.insert(0, p)

import bot_accounts as ba
from listening_api import ListeningHTTPServer, ListeningStore


def _make_db(tmp_path):
    account = tmp_path / 'account.sqlite'
    activity = tmp_path / 'activity.sqlite'
    nav = tmp_path / 'nav.sqlite'
    with sqlite3.connect(account) as db:
        db.executescript('''
          CREATE TABLE accounts (tg_id INTEGER PRIMARY KEY, nav_id TEXT, nav_username TEXT, nav_epoch INTEGER,
            plex_id TEXT, plex_username TEXT, plex_email TEXT, plex_auth_enc TEXT, server_token_enc TEXT,
            plex_verified_at REAL, pair_state TEXT, pair_error TEXT);
          CREATE TABLE api_tokens (tg_id INTEGER PRIMARY KEY, user_id TEXT UNIQUE, token_hash TEXT UNIQUE,
            token_prefix TEXT, created_at REAL, last_used_at REAL);
        ''')
        db.execute('INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                   (5097154800, 'nav-1', 'alice', None, 'plex-1', 'alice', None, None, None, None, None, None))
    with sqlite3.connect(activity) as db:
        db.executescript('CREATE TABLE events(id TEXT PRIMARY KEY,uid TEXT,source TEXT,kind TEXT,track TEXT,artist TEXT,seconds REAL,count INT,at REAL);')
        # 2026-12-22 21:00 +08:00 and 23:30 +08:00
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('play2', 'nav-1', 'plex', 'play', 'track-2', 'Y', 120, 1, 1797931800))
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('play1', 'nav-1', 'navidrome', 'play', 'track-1', 'X', 269, 1, 1797920400))
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('other', 'nav-2', 'plex', 'play', 'track-3', 'Z', 999, 1, 1797920400))
    with sqlite3.connect(nav) as db:
        db.executescript('CREATE TABLE media_file(id TEXT, title TEXT, artist TEXT, album TEXT, duration REAL, album_id TEXT, has_cover_art INT, missing INT, library_id TEXT);')
        db.execute('INSERT INTO media_file VALUES (?,?,?,?,?,?,?,?,?)', ('track-2', '晴天', '周杰伦', '叶惠美', 269, 'alb-1', 1, 0, 'lib-1'))
    return account, activity, nav


class _FakeClient:
    def __init__(self, account):
        self.account = account
        self.rows = []

    def call(self, uid, action, **data):
        self.rows.append((uid, action))
        from account_service import AccountService
        svc = AccountService({'account_db': str(self.account), 'state_dir': str(self.account.parent),
                              'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
        if action == 'status':
            return {'navi': {'bound': True}, 'plex': {'bound': True}, 'ready': True}
        return svc.action(uid, action, data)


def test_account_service_token_hash_rotate_and_unbind_revoke(tmp_path):
    account, _, _ = _make_db(tmp_path)
    from account_service import AccountService
    svc = AccountService({'account_db': str(account), 'state_dir': str(tmp_path),
                          'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
    issued = svc.action(5097154800, 'token_issue', {})
    token = issued['token']
    assert token.startswith('mops_') and len(token) > 40
    with sqlite3.connect(account) as db:
        stored = db.execute('SELECT token_hash,token_prefix FROM api_tokens').fetchone()
    assert stored[0] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(stored)
    auth = svc.authenticate_personal_token(token)
    assert auth['user_id'] == 'nav-1' and auth['tg_id'] == 5097154800
    assert svc.action(5097154800, 'token_info', {})['configured'] is True
    rotated = svc.action(5097154800, 'token_rotate', {})
    assert rotated['token'] != token and svc.authenticate_personal_token(token) is None
    assert svc.action(5097154800, 'token_revoke', {})['revoked'] is True
    assert svc.authenticate_personal_token(rotated['token']) is None
    # /unbind all revokes token
    fresh = svc.action(5097154800, 'token_issue', {})['token']
    svc.unbind(5097154800, 'all')
    assert svc.authenticate_personal_token(fresh) is None


def test_listening_http_contract(tmp_path):
    account, activity, nav = _make_db(tmp_path)
    from account_service import AccountService
    svc = AccountService({'account_db': str(account), 'state_dir': str(tmp_path),
                          'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
    token = svc.action(5097154800, 'token_issue', {})['token']
    store = ListeningStore(account, activity, nav, now=lambda: 1797974400.0)  # 2026-12-23 00:00 +08:00
    server = ListeningHTTPServer(('127.0.0.1', 0), store)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'

    def get(path, bearer=token):
        req = urllib.request.Request(base + path)
        if bearer is not None:
            req.add_header('Authorization', 'Bearer ' + str(bearer))
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        status, body = get('/v1/open/listening/me')
        assert status == 200 and body['profile']['user_id'] == 'nav-1'
        assert body['profile']['timezone'] == 'Asia/Shanghai'
        status, body = get('/v1/open/listening/me', bearer='')
        assert status == 401 and body['code'] == 'AUTH_REQUIRED'
        status, body = get('/v1/open/listening/me/days?from=2026-12-22&to=2026-12-23')
        assert status == 200 and len(body['days']) == 2
        assert body['days'][0]['duration_seconds'] == 389 and body['days'][0]['finalized'] is True
        assert body['days'][1]['duration_seconds'] == 0 and body['days'][1]['finalized'] is False
        status, body = get('/v1/open/listening/me/days?from=2026-12-23&to=2026-12-22')
        assert status == 400 and body['code'] == 'INVALID_REQUEST'
        status, body = get('/v1/open/listening/me/days?from=2026-01-01&to=2027-01-02')
        assert status == 400 and body['code'] == 'INVALID_REQUEST'
        status, body = get('/v1/open/listening/me/history?limit=1')
        assert status == 200 and len(body['items']) == 1
        assert body['items'][0]['play_id'] == 'play2'
        assert body['items'][0]['title'] == '晴天' and body['items'][0]['artist'] == '周杰伦'
        assert body['items'][0]['artwork_url'].startswith('/v1/media/artwork/')
        assert 'X-Plex-Token' not in json.dumps(body)
        assert body['pagination']['has_more'] is True
        cursor = body['pagination']['next_cursor']
        status, body2 = get('/v1/open/listening/me/history?limit=1&cursor=' + cursor)
        assert status == 200 and body2['items'][0]['play_id'] == 'play1'
        assert body2['pagination']['has_more'] is False
        status, body = get('/v1/open/listening/me/history?limit=201')
        assert status == 400 and body['field'] == 'limit'
        # from/to are independently optional on history; strict YYYY-MM-DD only
        status, body = get('/v1/open/listening/me/history?to=2026-12-22')
        assert status == 200 and [i['play_id'] for i in body['items']] == ['play2', 'play1']
        status, body = get('/v1/open/listening/me/history?from=2026-12-23')
        assert status == 200 and body['items'] == []
        status, body = get('/v1/open/listening/me/history?to=2026-12-21')
        assert status == 200 and body['items'] == []
        for bad in ('2026-W51-1', '2026-13-40', '20261222'):
            status, body = get('/v1/open/listening/me/days?from=' + bad + '&to=2026-12-23')
            assert status == 400 and body['code'] == 'INVALID_REQUEST'
            status, body = get('/v1/open/listening/me/history?from=' + bad)
            assert status == 400 and body['code'] == 'INVALID_REQUEST'
        for _ in range(60):
            get('/v1/open/listening/me')
        status, body = get('/v1/open/listening/me')
        assert status == 429 and body['code'] == 'RATE_LIMITED'
    finally:
        server.shutdown()
        server.server_close()


def test_artwork_requires_own_token_and_streams_image(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as FakeHTTPServer

    class FakeCover(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith('/rest/getCoverArt.view'):
                data = b'\xff\xd8\xff\xe0FAKEJPEG'
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, fmt, *args):
            return

    account, activity, nav = _make_db(tmp_path)
    from account_service import AccountService
    svc = AccountService({'account_db': str(account), 'state_dir': str(tmp_path),
                          'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
    token = svc.action(5097154800, 'token_issue', {})['token']

    nav_srv = FakeHTTPServer(('127.0.0.1', 0), FakeCover)
    threading.Thread(target=nav_srv.serve_forever, daemon=True).start()
    try:
        store = ListeningStore(account, activity, nav, now=lambda: 1797974400.0,
                               config={'nav_url': f'http://127.0.0.1:{nav_srv.server_port}'})
        store._nav_credentials = lambda: ('tester', 'pw')
        server = ListeningHTTPServer(('127.0.0.1', 0), store)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'

        def get(path, bearer=token):
            req = urllib.request.Request(base + path)
            if bearer is not None:
                req.add_header('Authorization', 'Bearer ' + str(bearer))
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.headers.get('Content-Type'), resp.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.headers.get('Content-Type'), exc.read()

        owned = hashlib.sha256(b'track-2').hexdigest()
        status, ctype, data = get(f'/v1/media/artwork/{owned}.jpg')
        assert status == 200 and ctype == 'image/jpeg' and data.startswith(b'\xff\xd8')
        # 未携带令牌 / 他人曲目 / 未知 key / 吊销后的旧令牌均不可读取封面
        assert get(f'/v1/media/artwork/{owned}.jpg', bearer=None)[0] == 401
        other = hashlib.sha256(b'track-3').hexdigest()
        assert get(f'/v1/media/artwork/{other}.jpg')[0] == 404
        assert get('/v1/media/artwork/' + '0' * 64 + '.jpg')[0] == 404
        svc.action(5097154800, 'token_revoke', {})
        assert get(f'/v1/media/artwork/{owned}.jpg')[0] == 401
    finally:
        nav_srv.shutdown()
        nav_srv.server_close()
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


def _copy_buttons(keyboard):
    return [b for row in (keyboard or []) for b in row if isinstance(b, dict) and b.get('copy_text')]


def _issued_token(text):
    import html
    import re
    found = re.findall(r'<code>(mops_[^<]+)</code>', text)
    assert len(found) == 1
    token = html.unescape(found[0])
    assert len(token) == 48 and not any(ch.isspace() for ch in token)
    return token


def test_token_private_only_and_buttons(tmp_path, monkeypatch):
    """统一 /token 入口：只保留个人订阅令牌（不再提供只读令牌入口）。"""
    account, _, _ = _make_db(tmp_path)
    sent = []
    from account_service import AccountService
    monkeypatch.setattr(
        AccountService, '_musicops_issue_token',
        lambda self, user_id, username, display_name, scopes, rotate=False: ('mops_' + ('c' * 43)) if rotate else ('mops_' + ('b' * 43)),
    )
    monkeypatch.setattr(AccountService, '_musicops_revoke_token', lambda self, user_id, slot='', enqueue_on_failure=True: True)
    ui = ba.AccountUI(lambda chat, text, **kw: sent.append((chat, text, kw)),
                      lambda *a, **kw: {}, 'test_bot', '',
                      state=ba.State(str(tmp_path / 'state.sqlite')),
                      client=_FakeClient(account))
    ui.handle_message({'text': '/token', 'from': {'id': 5097154800},
                       'chat': {'id': -100, 'type': 'group'}})
    assert sent and '私聊' in sent[0][1] and 'mops_' not in sent[0][1]
    assert not _copy_buttons(sent[0][2].get('keyboard'))
    sent.clear()
    ui.handle_message({'text': '/apikey', 'from': {'id': 5097154800},
                       'chat': {'id': 5097154800, 'type': 'private'}})
    # 首次进入统一令牌页：展示个人订阅令牌说明与确认签发按钮（不含明文、无只读令牌入口）
    assert sent and '个人订阅令牌' in sent[0][1] and 'mops_' not in sent[0][1]
    assert '只读' not in sent[0][1]
    kb_texts = [b.get('text', '') for row in sent[0][2].get('keyboard', []) for b in row]
    assert any('确认签发个人订阅令牌' in t for t in kb_texts)
    assert not any('只读' in t for t in kb_texts)
    callbacks = [b.get('callback_data') for row in sent[0][2].get('keyboard', []) for b in row]
    assert 'acct:token:issue' in callbacks
    # 确认签发 -> 明文仅显示一次 + 复制按钮 + 门户地址提示
    sent.clear()
    assert ui.handle_token_callback(5097154800, 'acct:token:issue') is True
    assert sent and 'mops_' in sent[0][1] and '仅本次显示明文' in sent[0][1]
    assert 'https://mop.julao.de/user' in sent[0][1] and 'https://mop.julao.de/report' not in sent[0][1]
    issued = _issued_token(sent[0][1])
    copied = _copy_buttons(sent[0][2].get('keyboard'))
    assert len(copied) == 1
    assert copied[0]['text'] == '📋 复制令牌'
    assert copied[0]['copy_text'] == {'text': issued}
    # 重新生成：新消息同样带复制按钮，内容是新的 48 位无空白令牌
    sent.clear()
    assert ui.handle_token_callback(5097154800, 'acct:token:rotate') is True
    assert len(sent) == 1
    rotated = _issued_token(sent[0][1])
    assert rotated != issued
    copied = _copy_buttons(sent[0][2].get('keyboard'))
    assert len(copied) == 1 and copied[0]['copy_text'] == {'text': rotated}
    # 状态查看（不含明文）不得出现复制按钮，也不再出现只读令牌入口
    sent.clear()
    ui.render_token(5097154800)
    assert len(sent) == 1
    assert rotated not in sent[0][1]
    assert not _copy_buttons(sent[0][2].get('keyboard'))
    texts = [b.get('text', '') for row in sent[0][2].get('keyboard', []) for b in row]
    assert not any('只读' in t for t in texts)
    buttons = ui.buttons({'navi': {'bound': True}, 'plex': {'bound': False}, 'ready': False})
    assert any(b.get('callback_data') == 'acct:token' for row in buttons for b in row)
