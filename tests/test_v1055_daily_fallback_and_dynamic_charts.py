"""2027-01-02 专项修复测试：
1) daily 在 Last.fm API 要求 Pro（HTTP 403 / error 33）时熔断并走本地曲库推荐，避免整轮超时。
2) 5 大官方主榜按当日真实榜单与排名动态覆盖（掉榜移除），低命中/抓空时保留原榜。
"""
import io
import json
import sqlite3
import sys
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT, ROOT / 'integrations'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))


def _make_daily_nav_db(path, song_count=40):
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, password TEXT, is_admin INTEGER DEFAULT 0);
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT,
                                     missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, bit_rate REAL DEFAULT 0);
            CREATE TABLE annotation (user_id TEXT, item_id TEXT, item_type TEXT,
                                     starred INTEGER DEFAULT 0, play_count INTEGER DEFAULT 0, play_date INTEGER DEFAULT 0);
            """
        )
        for idx in range(song_count):
            db.execute(
                "INSERT INTO media_file (id,title,artist,album,missing,bit_rate) VALUES (?,?,?,?,0,320)",
                ('s%02d' % idx, 'Song %02d' % idx, 'Artist %d' % (idx % 12), 'Album %d' % (idx % 4)),
            )


def test_daily_lastfm_pro_required_circuit_breaks_and_falls_back_local(tmp_path, monkeypatch):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    _make_daily_nav_db(nav_db)
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir),
           'nav_url': 'http://127.0.0.1:4533', 'lastfm_api_key': 'test-key'}
    monkeypatch.setattr(daily_mod, '_LASTFM_API_DISABLED_UNTIL', 0.0)

    calls = []

    def fake_urlopen(req, timeout=25):
        calls.append(req.full_url)
        body = json.dumps({'error': 33, 'message': 'Pro Required'}).encode()
        raise urllib.error.HTTPError(req.full_url, 403, 'Forbidden', {}, io.BytesIO(body))

    monkeypatch.setattr(daily_mod.urllib.request, 'urlopen', fake_urlopen)
    lf = daily_mod.LastFM(cfg, 'alice', 'pw', allowed_ids=None)
    assert lf.fetch('track.getSimilar', artist='A', track='B') == {}
    assert lf.unavailable is True
    assert calls and len(list((state_dir / 'lastfm-cache').glob('*.json'))) == 0
    # 熔断后剩余请求不再触发外部 HTTP，也不再阻塞。
    assert lf.fetch('track.getSimilar', artist='A', track='C') == {}
    assert len(calls) == 1
    local = lf.local_recommendations([lf.by_id['s00']['id']], {}, 'u1', '2027-01-02')
    assert len(local) == 30
    assert all(song['id'] in lf.by_id for song in local)


def test_daily_run_generates_playlist_with_local_fallback(tmp_path, monkeypatch):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    _make_daily_nav_db(nav_db)
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir),
           'nav_url': 'http://127.0.0.1:4533', 'lastfm_api_key': 'test-key'}
    monkeypatch.setattr(daily_mod, '_LASTFM_API_DISABLED_UNTIL', 0.0)

    def fake_urlopen(req, timeout=25):
        body = json.dumps({'error': 33, 'message': 'Pro Required'}).encode()
        raise urllib.error.HTTPError(req.full_url, 403, 'Forbidden', {}, io.BytesIO(body))

    monkeypatch.setattr(daily_mod.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(daily_mod, 'accounts', lambda config: [('u1', 'alice', 'pw')])
    create_calls = []
    updated = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def call(self, endpoint, **params):
            if endpoint == 'getPlaylists':
                return {'playlists': {'playlist': []}}
            if endpoint == 'createPlaylist':
                create_calls.append(params)
                return {'playlist': {'id': 'pl-daily-1'}}
            if endpoint == 'updatePlaylist':
                updated.append(params)
                return {}
            if endpoint == 'getPlaylist':
                return {'playlist': {'id': params.get('id'), 'public': False,
                                     'owner': 'alice', 'entry': []}}
            return {}

    monkeypatch.setattr(daily_mod, 'Client', FakeClient)
    report = daily_mod.run(cfg)
    result = report['results'][0]
    assert result['status'] == 'updated' and result['count'] == 30
    assert len(create_calls[0]['songId']) == 30
    state = json.loads((state_dir / 'daily-playlists.json').read_text(encoding='utf-8'))
    assert state['u1']['date'] == report['date']
    assert len(state['u1']['song_ids']) == 30


def test_hot_chart_select_ids_strict_and_safety_threshold():
    import refresh_hot_playlist as rh

    assert rh.select_active_ids(['n1', 'n2', 'n3'], threshold=3) == ['n1', 'n2', 'n3']
    assert rh.select_active_ids(['n1', 'n2'], threshold=3) is None
    assert rh.select_active_ids([], threshold=1) is None


def test_hot_plex_mirror_drops_off_chart_tracks_strictly(monkeypatch):
    import refresh_hot_playlist as rh

    ops = []
    state = {'old': ['old', 'keep'], 'new': None}

    class FakePin:
        @staticmethod
        def load_plex_config(cfg):
            return ('tk', [('u1', 'tk')], '/tmp/plex.db')

        @staticmethod
        def plex_all_playlists(token):
            return [{'ratingKey': 'old-1', 'target': {'key': rh.CHART_KEY}}]

        @staticmethod
        def plex_item_ids(token, rid):
            if rid == 'old-1':
                return list(state['old'])
            return list(state['new'] or [])

        @staticmethod
        def plex_machine_identifier(token):
            return 'mach-1'

        @staticmethod
        def plex_create_playlist(token, machine, title, keys):
            state['new'] = list(keys)
            ops.append(('CREATE', title, list(keys)))
            return 'new-2'

        @staticmethod
        def plex_request(token, method, path, timeout=20):
            ops.append((method, path))
            return 200, b''

        @staticmethod
        def apply_presented_signature(text):
            return '- Presented by MusicOps'

    monkeypatch.setattr(rh, '_pin_module', lambda: FakePin)
    res = rh.mirror_hot_plex({}, {}, ['keep', 'fresh'], preserve=True, active_count=2)
    assert res['updated'] == 1 and not res['errors']
    create = next(op for op in ops if op[0] == 'CREATE')
    assert create[2] == ['keep', 'fresh']
    assert ('DELETE', '/playlists/old-1') in ops


def test_apple_chart_payload_safety_guards():
    import refresh_apple_charts as rac

    assert rac.chart_payload_safe({'error': 'timeout'})[0] is False
    assert rac.chart_payload_safe({'entries': 50, 'matched_entries': 2, 'nav_ids': ['n1']})[0] is False
    assert rac.chart_payload_safe({'entries': 50, 'matched_entries': 0, 'nav_ids': []})[0] is False
    assert rac.chart_payload_safe({'entries': 50, 'matched_entries': 30, 'nav_ids': ['n1']})[0] is True


def test_apple_plex_mirror_keeps_old_when_payload_empty(monkeypatch):
    import xml.etree.ElementTree as ET
    import refresh_apple_charts as rac

    ops = []

    def fake_xml(token, path, method='GET'):
        if path == '/playlists?playlistType=audio':
            return ET.fromstring(
                '<MediaContainer><Playlist ratingKey="old-us" title="Apple Music 美区热门专辑"/></MediaContainer>')
        if path == '/playlists/old-us/items':
            return ET.fromstring('<MediaContainer><Track ratingKey="1"/></MediaContainer>')
        return None

    def fake_req(token, method, path, timeout=25):
        ops.append((method, path))
        return 200, b''

    monkeypatch.setattr(rac, 'plex_xml', fake_xml)
    monkeypatch.setattr(rac, 'plex_request', fake_req)
    skip = {chart['key'] for chart in rac.CHARTS if chart['key'] != 'us_albums'}
    res = rac.mirror_plex_for_user(
        {}, 'tk', 'u1', 'mach-1', {'us_albums': []}, {}, {}, preserve={}, exact_order=True,
        skip_charts=skip)
    assert res['unchanged'] == 4 and not res['errors']
    assert not ops


def test_account_service_purges_legacy_readonly_tokens_and_keeps_personal_token(tmp_path):
    import hashlib
    import sqlite3
    import account_service

    account_db = tmp_path / 'accounts.sqlite'
    with sqlite3.connect(account_db) as db:
        db.executescript('''
          CREATE TABLE accounts (tg_id INTEGER PRIMARY KEY, nav_id TEXT, nav_username TEXT, nav_epoch INTEGER,
            plex_id TEXT, plex_username TEXT, plex_email TEXT, plex_auth_enc TEXT, server_token_enc TEXT,
            plex_verified_at REAL, pair_state TEXT, pair_error TEXT);
          CREATE TABLE api_tokens (
            tg_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'player',
            user_id TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
            token_prefix TEXT, scopes TEXT NOT NULL DEFAULT '["track_requests:read","track_requests:write"]',
            token_enc TEXT NOT NULL DEFAULT '', created_at REAL, last_used_at REAL,
            PRIMARY KEY (tg_id, kind));
        ''')
        db.execute('INSERT INTO accounts (tg_id,nav_id,nav_username) VALUES (1,\'nav-1\',\'alice\')')
        legacy = 'mops_' + 'l' * 43
        personal = 'mops_' + 'p' * 43
        db.execute(
            'INSERT INTO api_tokens(tg_id,kind,user_id,token_hash,token_prefix,scopes,created_at) VALUES (?,?,?,?,?,?,?)',
            (1, 'listening', 'nav-1', hashlib.sha256(legacy.encode()).hexdigest(),
             legacy[:10], '["listening:read"]', 1),
        )
        db.execute(
            'INSERT INTO api_tokens(tg_id,kind,user_id,token_hash,token_prefix,scopes,created_at) VALUES (?,?,?,?,?,?,?)',
            (1, 'player', 'nav-1', hashlib.sha256(personal.encode()).hexdigest(),
             personal[:10], '["track_requests:read","track_requests:write"]', 1),
        )
    svc = account_service.AccountService(
        {'account_db': str(account_db), 'state_dir': str(tmp_path), 'nav_db': ':memory:',
         'secret': 'x' * 24, 'image_signing_key': 'k' * 24}, require_secret=False)
    with sqlite3.connect(account_db) as db:
        rows = db.execute('SELECT kind FROM api_tokens').fetchall()
    assert rows == [('player',)]
    assert svc.authenticate_personal_token(legacy) is None
    auth = svc.authenticate_personal_token(personal)
    assert auth is not None and auth['user_id'] == 'nav-1' and auth['kind'] == 'player'
