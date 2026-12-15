"""Issue #6 回归：tgbot 历史残余与同步边界修复。"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


def test_r1_netease_artist_url_normalizes_subject_id(monkeypatch):
    import musicops_bridge as mb

    captured = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        captured.append((path, payload))
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)

    for url in (
        'https://music.163.com/#/artist?id=6452',
        'https://music.163.com/artist?id=6452',
        'https://music.163.com/artist/6452',
    ):
        captured.clear()
        res = mb.process_artist(url, subscribe=False)
        assert res['subscribed'] is False
        assert res['artist_id'] == '6452'
        path, payload = captured[0]
        assert path == '/v1/search'
        ident = payload.get('identity') or {}
        assert ident.get('source') == 'netease'
        assert ident.get('subject_id') == '6452'
        assert '://' not in ident.get('subject_id', '')


def _make_nav_db(path: Path):
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER);
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, duration REAL DEFAULT 0);
            CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
            CREATE TABLE library (id INTEGER PRIMARY KEY);
            CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, public INTEGER DEFAULT 0, owner_id TEXT, rules TEXT DEFAULT '');
            CREATE TABLE playlist_tracks (id INTEGER, playlist_id TEXT, media_file_id TEXT);
            INSERT INTO user VALUES ('u1', 'alice', 1);
            INSERT INTO library VALUES (1);
            INSERT INTO media_file (id, title, artist, album, missing, library_id, duration) VALUES ('s1', 'Track 1', 'Artist 1', 'Album 1', 0, 1, 0);
            """
        )


def _run_daily(tmp_path, monkeypatch, existing_playlists, playlist_entries):
    import daily as daily_mod

    tmp_path.mkdir(parents=True, exist_ok=True)
    nav_db = tmp_path / 'nav.db'
    _make_nav_db(nav_db)
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir), 'nav_url': 'http://127.0.0.1:4533'}
    create_calls = []

    class FakeClient:
        def __init__(self, url, username, password):
            pass

        def call(self, endpoint, **kw):
            if endpoint == 'getPlaylists':
                return {'playlists': {'playlist': existing_playlists}}
            if endpoint == 'getPlaylist':
                return {'playlist': {'id': kw['id'], 'public': False, 'owner': 'alice', 'entry': playlist_entries}}
            if endpoint == 'createPlaylist':
                create_calls.append(kw)
                return {'playlist': {'id': kw.get('playlistId', 'pl-brand-new')}}
            return {}

    class FakeLastFM:
        def __init__(self, *a, **kw):
            pass

        def similar(self, seed):
            return []

        def artist_recommendations(self, seed):
            return []

        def cold_start(self, uid, day):
            return [{'id': 's1', 'artist': 'Artist 1', 'title': 'Track 1', 'album': 'Album 1'}]

    monkeypatch.setattr(daily_mod, 'accounts', lambda c: [('u1', 'alice', 'pw')])
    monkeypatch.setattr(daily_mod, 'Client', FakeClient)
    monkeypatch.setattr(daily_mod, 'LastFM', FakeLastFM)
    monkeypatch.setattr(daily_mod, 'seeds_for', lambda *a, **kw: ([], {}, False))
    daily_mod.run(cfg)
    return create_calls


def test_r2_daily_never_adopts_uncommented_same_name_playlist(tmp_path, monkeypatch):
    # 空歌单与高重合歌单都属于用户自建，没有 [MusicOps Daily] 注释不能认领覆盖。
    existing = [{'id': 'user-empty', 'name': '每日推荐 · alice', 'owner': 'alice', 'comment': '', 'public': False}]
    calls = _run_daily(tmp_path / 'empty', monkeypatch, existing, [])
    assert len(calls) == 1 and 'playlistId' not in calls[0] and calls[0].get('name') == '每日推荐 · alice'

    existing = [{'id': 'user-overlap', 'name': '每日推荐 · alice', 'owner': 'alice', 'comment': '', 'public': False}]
    calls = _run_daily(tmp_path / 'overlap', monkeypatch, existing, [{'id': 's1'}, {'id': 'other'}])
    assert len(calls) == 1 and 'playlistId' not in calls[0]


def test_r3_itunes_pagination_not_capped_at_five_pages(monkeypatch):
    import musicops_bridge as mb

    offsets = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=6):
        url = req.full_url if hasattr(req, 'full_url') else str(req)
        import urllib.parse as up
        qs = up.parse_qs(up.urlparse(url).query)
        offset = int((qs.get('offset') or ['0'])[0])
        offsets.append(offset)
        if offset < 1200:
            results = [{'wrapperType': 'collection', 'artistName': 'BigArtist', 'collectionName': f'Album {offset + i}', 'collectionId': offset + i, 'releaseDate': '2020-01-01'} for i in range(200)]
        else:
            results = []
        return FakeResp({'results': results})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    report = mb._fetch_itunes_artist_releases(artist_name='BigArtist', max_pages=10, return_meta=True)
    assert 1000 in offsets, offsets
    assert len(report['releases']) == 1200
    assert report['truncated'] is False
    assert report['complete'] is True

    # 达到页数上限时明确标记不完整并给出原因。
    offsets.clear()
    truncated = mb._fetch_itunes_artist_releases(artist_name='BigArtist', max_pages=2, return_meta=True)
    assert truncated['truncated'] is True
    assert truncated['reason']


def test_r3_itunes_lookup_uses_artist_name_for_pagination(monkeypatch):
    import musicops_bridge as mb

    lookups = []
    search_offsets = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=6):
        import urllib.parse as up
        url = req.full_url if hasattr(req, 'full_url') else str(req)
        qs = up.parse_qs(up.urlparse(url).query)
        if 'lookup' in url:
            lookups.append(url)
            return FakeResp({'results': [{'wrapperType': 'artist', 'artistName': 'Lookup Artist'}] + [
                {'wrapperType': 'collection', 'artistName': 'Lookup Artist', 'collectionName': f'L{i}', 'collectionId': i, 'releaseDate': '2020-01-01'} for i in range(199)
            ]})
        offset = int((qs.get('offset') or ['0'])[0])
        search_offsets.append(offset)
        if offset == 0:
            return FakeResp({'results': [{'wrapperType': 'collection', 'artistName': 'Lookup Artist', 'collectionName': f'S{i}', 'collectionId': 1000 + i, 'releaseDate': '2021-01-01'} for i in range(200)]})
        return FakeResp({'results': []})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    releases = mb._fetch_itunes_artist_releases(itunes_artist_id='123', max_pages=3)
    assert lookups and search_offsets, (lookups, search_offsets)
    assert any(r['title'].startswith('S') for r in releases)


def test_n1_incomplete_catalog_map_falls_back_to_search3(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    pi._NAV_DB_INDEX_CACHE.clear()
    nav_db = tmp_path / 'navidrome.db'
    _make_nav_db(nav_db)
    with sqlite3.connect(nav_db) as db:
        db.execute("INSERT INTO media_file (id, title, artist, album, missing, library_id, duration) VALUES ('sql-1', 'Hidden Song', 'Hidden Artist', 'Hidden Album', 0, 1, 0)")
    (tmp_path / 'catalog-map.json').write_text(json.dumps({
        'nav_tracks': {'cat-1': 'p1'},
        'items': {'p1': {'title': 'Catalog Song', 'artist': 'Cat Artist', 'album': 'Cat Album'}},
    }), encoding='utf-8')

    remote_tracks = [
        {'title': 'Catalog Song', 'artist': 'Cat Artist'},
        {'title': 'Hidden Song', 'artist': 'Hidden Artist'},
    ]
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: ('netease', 'mock', {'name': 'Sub', 'tracks': remote_tracks}))
    fallback_calls = []

    def fake_search_one(client, track):
        fallback_calls.append(track['title'])
        if track['title'] == 'Hidden Song':
            return {'id': 'sql-1', 'title': 'Hidden Song', 'artist': 'Hidden Artist', 'album': 'Hidden Album'}
        return None

    monkeypatch.setattr(pi, 'search_one', fake_search_one)
    monkeypatch.setattr(pi, 'dedupe_by_plex', lambda config, ids: (ids, []))

    create_calls = []

    class FakeClient:
        def call(self, op, **kwargs):
            if op == 'getPlaylists':
                return {'playlists': {'playlist': []}}
            if op == 'createPlaylist':
                create_calls.append(kwargs)
                return {'playlist': {'id': 'pl-new'}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())

    class DummyService:
        config = {'state_dir': str(tmp_path), 'nav_db': str(nav_db)}

    res = pi._sync_single_subscription(DummyService(), {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=3', 'name': 'Sub'})
    assert res['status'] == 'ok'
    assert 'Hidden Song' in fallback_calls
    assert create_calls and create_calls[0]['songId'] == ['cat-1', 'sql-1']


def test_n2_nav_db_miss_falls_back_to_http_playlist_lookup(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    pi._NAV_DB_INDEX_CACHE.clear()
    nav_db = tmp_path / 'navidrome.db'
    _make_nav_db(nav_db)

    remote_tracks = [{'title': 'Track 1', 'artist': 'Artist 1'}, {'title': 'Track 2', 'artist': 'Artist 2'}]
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: ('netease', 'mock', {'name': 'DB Sub', 'tracks': remote_tracks}))
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda service, uid: None)
    monkeypatch.setattr(pi, 'dedupe_by_plex', lambda config, ids: (ids, []))
    monkeypatch.setattr(pi, 'search_one', lambda client, track: {'id': 's2', 'title': 'Track 2', 'artist': 'Artist 2', 'album': 'Album 2'} if track['title'] == 'Track 2' else None)

    calls = []

    class FakeClient:
        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op == 'getPlaylist':
                return {'playlist': {'id': 'pl-http', 'name': 'DB Sub', 'public': False, 'entry': [{'id': 's1', 'title': 'Track 1', 'artist': 'Artist 1', 'album': 'Album 1'}]}}
            if op == 'getPlaylists':
                return {'playlists': {'playlist': [{'id': 'pl-http', 'name': 'DB Sub', 'public': False}]}}
            if op == 'createPlaylist':
                return {'playlist': {'id': kwargs.get('playlistId', 'pl-http')}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())

    class DummyService:
        config = {'state_dir': str(tmp_path), 'nav_db': str(nav_db)}

    res = pi._sync_single_subscription(DummyService(), {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=3', 'nav_pl_id': 'pl-http', 'name': 'DB Sub'})
    assert res['status'] == 'ok'
    assert any(op == 'getPlaylist' and kw.get('id') == 'pl-http' for op, kw in calls)
    assert res['nav_pl_id'] == 'pl-http'
    assert res['added'] == 1
    assert res['reordered'] is False
    assert any(op == 'updatePlaylist' and kw.get('playlistId') == 'pl-http' for op, kw in calls)
    assert not any(op == 'createPlaylist' for op, _ in calls)
