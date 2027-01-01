"""Issues #12, #13 (musicops-tgbot) & #33 (MusicOps): Plex artwork fallback, perf & /me/sync."""
import hashlib
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as FakeHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for part in ('', 'integrations'):
    p = str(ROOT / part)
    if p not in sys.path:
        sys.path.insert(0, p)

import itertools
import pytest
from account_service import AccountService
from listening_api import ListeningHTTPServer, ListeningStore


@pytest.fixture(autouse=True)
def _fake_musicops_token(monkeypatch):
    seq = itertools.count(1)
    def _issue(self, user_id, username, display_name, scopes, rotate=False):
        return 'mops_test_' + str(next(seq)).zfill(40)
    monkeypatch.setattr(AccountService, '_musicops_issue_token', _issue)
    monkeypatch.setattr(AccountService, '_musicops_revoke_token', lambda self, *a, **kw: True)


def _make_dbs(tmp_path):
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
    with sqlite3.connect(nav) as db:
        db.executescript('CREATE TABLE media_file(id TEXT, title TEXT, artist TEXT, album TEXT, duration REAL, album_id TEXT, has_cover_art INT, missing INT, library_id TEXT);')
    return account, activity, nav


def _http_get(base, path, bearer):
    req = urllib.request.Request(base + path)
    if bearer is not None:
        req.add_header('Authorization', 'Bearer ' + str(bearer))
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.headers.get('Content-Type', ''), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get('Content-Type', ''), exc.read()


def test_issue12_plex_artwork_fallback_and_fast_404(tmp_path):
    account, activity, nav = _make_dbs(tmp_path)
    with sqlite3.connect(activity) as db:
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p1', 'nav-1', 'plex', 'play', 'plex-track-1', 'ArtistA', 200, 1, 1797931800))
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p2', 'nav-1', 'plex', 'play', 'no-cover-track', 'ArtistB', 180, 1, 1797931900))
    with sqlite3.connect(nav) as db:
        db.execute('INSERT INTO media_file VALUES (?,?,?,?,?,?,?,?,?)', ('no-cover-track', 'NoCover', 'ArtistB', 'AlbB', 180, '', 0, 0, 'lib-1'))
    (tmp_path / 'catalog-map.json').write_text(json.dumps({
        'nav_tracks': {'plex-track-1': '99001'},
        'items': {'99001': {'thumb': '/library/metadata/99001/thumb/12345'}},
    }), encoding='utf-8')

    class FakePlex(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith('/photo/:/transcode') and self.headers.get('X-Plex-Token') == 'plex-secret':
                data = b'\xff\xd8\xff\xe0PLEXJPEG'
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

    plex_srv = FakeHTTPServer(('127.0.0.1', 0), FakePlex)
    threading.Thread(target=plex_srv.serve_forever, daemon=True).start()
    svc = AccountService({'account_db': str(account), 'state_dir': str(tmp_path), 'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
    token = svc.action(5097154800, 'token_issue', {})['token']

    store = ListeningStore(account, activity, nav, now=lambda: 1797974400.0, config={
        'state_dir': str(tmp_path),
        'plex_url': f'http://127.0.0.1:{plex_srv.server_port}',
        'plex_token': 'plex-secret',
    })
    server = ListeningHTTPServer(('127.0.0.1', 0), store)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        # Plex 来源曲目通过 Plex transcode 拿到 200 JPEG
        key1 = hashlib.sha256(b'plex-track-1').hexdigest()
        st, ctype, raw = _http_get(base, f'/v1/media/artwork/{key1}.jpg', token)
        assert st == 200 and ctype == 'image/jpeg' and raw.startswith(b'\xff\xd8')

        # 确定无封面的曲目在 history 中 artwork_url 直接为 None，且直连返回 404 ARTWORK_NOT_FOUND
        st, _, raw = _http_get(base, '/v1/open/listening/me/history?limit=10', token)
        assert st == 200
        items = {i['play_id']: i for i in json.loads(raw)['items']}
        assert items['p1']['artwork_url'] == f'/v1/media/artwork/{key1}.jpg'
        assert items['p2']['artwork_url'] is None

        key2 = hashlib.sha256(b'no-cover-track').hexdigest()
        st, _, raw = _http_get(base, f'/v1/media/artwork/{key2}.jpg', token)
        assert st == 404 and json.loads(raw)['code'] == 'ARTWORK_NOT_FOUND'
    finally:
        server.shutdown()
        server.server_close()
        plex_srv.shutdown()
        plex_srv.server_close()


def test_issue13_index_sql_pushdown_and_auth_write_throttle(tmp_path):
    account, activity, nav = _make_dbs(tmp_path)
    base_ts = 1767225600.0  # 2026-01-01 08:00 +08:00
    rows = [
        (f'play-{i:04d}', 'nav-1', 'plex' if i % 2 else 'navi', 'play', f'tr-{i % 200}', f'Art-{i % 50}', 180.0, 1, base_ts + i * 10000)
        for i in range(3000)
    ]
    with sqlite3.connect(activity) as db:
        db.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', rows)

    svc = AccountService({'account_db': str(account), 'state_dir': str(tmp_path), 'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
    token = svc.action(5097154800, 'token_issue', {})['token']

    clock = [base_ts + 31000000]
    store = ListeningStore(account, activity, nav, now=lambda: clock[0])

    # 确认索引已自动创建
    with sqlite3.connect(activity) as db:
        indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert 'idx_events_uid_kind_at' in indexes

    # 验证 last_used_at 节流（5 分钟内第二次鉴权不写库）
    auth1 = store.authenticate(token)
    assert auth1 is not None
    with sqlite3.connect(account) as db:
        lu1 = db.execute('SELECT last_used_at FROM api_tokens WHERE tg_id=?', (5097154800,)).fetchone()[0]
    clock[0] += 60
    assert store.authenticate(token) is not None
    with sqlite3.connect(account) as db:
        lu2 = db.execute('SELECT last_used_at FROM api_tokens WHERE tg_id=?', (5097154800,)).fetchone()[0]
    assert lu2 == lu1

    # 性能基准：3000 条（约 1 年）记录下 /me、/me/days(366天)、/me/history(50) 均远快于 1 秒
    t0 = time.monotonic()
    prof = store.profile(auth1)
    assert prof['first_date'] == '2026-01-01'
    d7 = store.days(auth1, '2026-01-01', '2026-01-07', 'Asia/Shanghai')
    d366 = store.days(auth1, '2026-01-01', '2026-12-31', 'Asia/Shanghai')
    hist = store.history(auth1, '', '', 'Asia/Shanghai', '50', '')
    elapsed = time.monotonic() - t0
    assert d7['total_play_count'] > 0 and d366['total_play_count'] == 3000 and len(hist['items']) == 50
    assert elapsed < 1.0, f'expected < 1s, got {elapsed:.3f}s'


def test_issue33_incremental_sync_full_upsert_delete_late_and_expired_cursor(tmp_path):
    account, activity, nav = _make_dbs(tmp_path)
    # 初始 3 条播放（2026-12-20, 2026-12-21, 2026-12-22）
    with sqlite3.connect(activity) as db:
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p1', 'nav-1', 'navi', 'play', 't1', 'A', 200, 1, 1797747600))
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p2', 'nav-1', 'plex', 'play', 't2', 'B', 180, 1, 1797834000))
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p3', 'nav-1', 'navi', 'play', 't3', 'C', 240, 1, 1797920400))

    svc = AccountService({'account_db': str(account), 'state_dir': str(tmp_path), 'nav_db': ':memory:', 'secret': 'x' * 24}, require_secret=False)
    token = svc.action(5097154800, 'token_issue', {})['token']

    store = ListeningStore(account, activity, nav, now=lambda: 1797974400.0)
    server = ListeningHTTPServer(('127.0.0.1', 0), store)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        # 1) 首次全量分页导出（limit=2）
        st, _, raw = _http_get(base, '/v1/open/listening/me/sync?limit=2', token)
        assert st == 200
        page1 = json.loads(raw)
        assert page1['ok'] is True and page1['has_more'] is True and len(page1['items']) == 2
        assert [i['play_id'] for i in page1['items']] == ['p1', 'p2']
        assert all(i['op'] == 'upsert' for i in page1['items'])

        st, _, raw = _http_get(base, f"/v1/open/listening/me/sync?limit=2&cursor={page1['next_cursor']}", token)
        assert st == 200
        page2 = json.loads(raw)
        assert page2['has_more'] is False and [i['play_id'] for i in page2['items']] == ['p3']
        cursor = page2['next_cursor']

        # 无新变化时返回空
        st, _, raw = _http_get(base, f'/v1/open/listening/me/sync?cursor={cursor}', token)
        assert st == 200 and json.loads(raw)['items'] == []

        # 2) 增量：新增 + 修改时长 + 删除 + 3 天前迟到写入
        with sqlite3.connect(activity) as db:
            db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p4', 'nav-1', 'plex', 'play', 't4', 'D', 300, 1, 1797970000))
            db.execute('UPDATE events SET seconds=250 WHERE id=?', ('p2',))
            db.execute('DELETE FROM events WHERE id=?', ('p1',))
            # 迟到写入：played_at 在 3 天前（2026-12-19）
            db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)', ('p-late', 'nav-1', 'navi', 'play', 't5', 'E', 150, 1, 1797661200))

        st, _, raw = _http_get(base, f'/v1/open/listening/me/sync?cursor={cursor}', token)
        assert st == 200
        delta = json.loads(raw)
        ops = [(i['play_id'], i['op'], i['played_seconds']) for i in delta['items']]
        assert ('p4', 'upsert', 300) in ops
        assert ('p2', 'upsert', 250) in ops
        assert ('p1', 'delete', 200) in ops
        assert ('p-late', 'upsert', 150) in ops
        assert '2026-12-19' in delta['affected_dates']

        # 3) 游标失效（模拟库重建 epoch 变化）返回 410 CURSOR_EXPIRED
        with sqlite3.connect(activity) as db:
            db.execute("UPDATE journal SET value='rebuilt-epoch' WHERE id='sync_epoch'")
        st, _, raw = _http_get(base, f'/v1/open/listening/me/sync?cursor={cursor}', token)
        assert st == 410 and json.loads(raw)['code'] == 'CURSOR_EXPIRED'

        # 4) 令牌吊销后旧令牌请求 sync 立即返回 401
        svc.action(5097154800, 'token_revoke', {})
        st, _, _ = _http_get(base, '/v1/open/listening/me/sync', token)
        assert st == 401
    finally:
        server.shutdown()
        server.server_close()
