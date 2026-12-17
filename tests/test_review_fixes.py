"""代码审阅发现的 tgbot 边界缺陷回归测试。"""
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


def _make_artist_db(path: Path):
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, public INTEGER DEFAULT 0, owner_id TEXT, rules TEXT DEFAULT '');
            CREATE TABLE playlist_tracks (id INTEGER, playlist_id TEXT, media_file_id TEXT);
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT);
            """
        )


class _DummyService:
    def __init__(self, config):
        self.config = config


def test_media_url_failed_subscribe_does_not_record_owner_and_passes_tg_id(monkeypatch):
    import musicops_bridge as mb

    owners = []
    monkeypatch.setattr(mb, 'expand_short_url', lambda u: u)
    monkeypatch.setattr(mb, 'detect_url_kind', lambda u: 'playlist')
    monkeypatch.setattr(mb, 'record_sub_owner', lambda pid, uid: owners.append((pid, uid)))
    monkeypatch.setattr(
        mb,
        'process_playlist',
        lambda *a, **k: {'playlist_id': 'pl-fail', 'subscribed': False, 'subscribe_error': '订阅失败'},
    )
    res = mb.process_media_url('https://music.163.com/playlist?id=1', subscribe=True, tg_id=101)
    assert res['subscribed'] is False
    assert res['subscribe_error'] == '订阅失败'
    assert owners == []

    seen_album_kwargs = {}

    def fake_process_album(*a, **k):
        seen_album_kwargs.update(k)
        return {'playlist_id': 'album-sub', 'subscribed': True}

    monkeypatch.setattr(mb, 'detect_url_kind', lambda u: 'album')
    monkeypatch.setattr(mb, '_resolve_album_or_track_url', lambda *a: ('Artist', 'Album', '2020'))
    monkeypatch.setattr(mb, 'process_album', fake_process_album)
    res2 = mb.process_media_url('https://music.163.com/album?id=2', subscribe=True, tg_id=202)
    assert seen_album_kwargs.get('tg_id') == 202
    assert owners == [('album-sub', 202)]
    assert res2['media_kind'] == 'album'


def test_artist_netease_url_without_scheme_and_short_link_normalized(monkeypatch):
    import musicops_bridge as mb

    captured = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        captured.append((path, payload))
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    monkeypatch.setattr(mb, 'expand_short_url', lambda u: 'https://music.163.com/artist?id=6452')

    for raw in (
        'music.163.com/artist?id=6452',
        'y.music.163.com/artist?id=6452',
        '163cn.tv/abc123',
    ):
        captured.clear()
        res = mb.process_artist(raw, subscribe=False)
        assert res['artist_id'] == '6452'
        path, payload = captured[0]
        assert path == '/v1/search'
        ident = payload.get('identity') or {}
        assert ident.get('subject_id') == '6452'
        assert ident.get('source') == 'netease'
        assert '://' not in str(payload.get('query') or '')
        assert '://' not in str(payload.get('expected_artist') or '')
        assert '://' not in str(payload.get('expected_title') or '')


def test_smart_public_and_other_owner_playlist_not_overwritten(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    nav_db = tmp_path / 'nav.db'
    _make_artist_db(nav_db)
    with sqlite3.connect(nav_db) as db:
        db.execute("INSERT INTO playlist VALUES ('pl-smart', 'Sub', 0, 'u1', '[{\"name\":\"r\"}]')")
        db.execute("INSERT INTO playlist VALUES ('pl-shared', 'Sub', 1, 'u1', '')")
        db.execute("INSERT INTO playlist VALUES ('pl-other', 'Sub', 0, 'u2', '')")

    svc = _DummyService({'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    assert pi._load_nav_playlist_via_db(svc, 'u1', nav_pl_id='pl-smart')['reason'] == 'smart'
    assert pi._load_nav_playlist_via_db(svc, 'u1', nav_pl_id='pl-shared')['reason'] == 'public'
    assert pi._load_nav_playlist_via_db(svc, 'u1', nav_pl_id='pl-other')['reason'] == 'not_owned'

    remote_tracks = [{'title': 'Song A', 'artist': 'Artist A'}]
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: ('netease', 'mock', {'name': 'Sub', 'tracks': remote_tracks}))
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda *a, **k: {'songa': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A', 'album': ''}]})

    calls = []

    class FakeClient:
        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op in ('getPlaylist', 'getPlaylists'):
                raise AssertionError(f'数据库已明确过滤 {op} 不应被调用')
            if op == 'createPlaylist':
                return {'playlist': {'id': kwargs.get('playlistId', 'pl-new')}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())

    for pid in ('pl-smart', 'pl-shared', 'pl-other'):
        calls.clear()
        res = pi._sync_single_subscription(svc, {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=1', 'nav_pl_id': pid, 'name': 'Sub'})
        assert res['status'] == 'ok'
        create_calls = [kw for op, kw in calls if op == 'createPlaylist']
        assert create_calls and 'playlistId' not in create_calls[0]
        assert res['nav_pl_id'] == 'pl-new'


def test_http_fallback_rejects_public_or_smart_playlist(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    remote_tracks = [{'title': 'Song A', 'artist': 'Artist A'}]
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: ('netease', 'mock', {'name': 'Sub', 'tracks': remote_tracks}))
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda *a, **k: {'songa': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A', 'album': ''}]})

    calls = []

    class FakeClient:
        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op == 'getPlaylist':
                return {'playlist': {'id': 'pl-shared', 'name': 'Sub', 'public': True, 'entry': []}}
            if op == 'getPlaylists':
                raise AssertionError('不应按名称回退枚举')
            if op == 'createPlaylist':
                return {'playlist': {'id': kwargs.get('playlistId', 'pl-new')}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())
    svc = _DummyService({'state_dir': str(tmp_path)})
    res = pi._sync_single_subscription(svc, {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=1', 'nav_pl_id': 'pl-shared', 'name': 'Sub'})
    assert res['status'] == 'ok'
    create_calls = [kw for op, kw in calls if op == 'createPlaylist']
    assert create_calls and 'playlistId' not in create_calls[0]
    assert res['nav_pl_id'] == 'pl-new'


def test_missing_bound_id_does_not_adopt_same_name_playlist(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    nav_db = tmp_path / 'nav.db'
    _make_artist_db(nav_db)
    with sqlite3.connect(nav_db) as db:
        db.execute("INSERT INTO playlist VALUES ('pl-user', 'Sub', 0, 'u1', '')")

    remote_tracks = [{'title': 'Song A', 'artist': 'Artist A'}]
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: ('netease', 'mock', {'name': 'Sub', 'tracks': remote_tracks}))
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda *a, **k: {'songa': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A', 'album': ''}]})

    calls = []

    class FakeClient:
        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op == 'getPlaylist':
                raise RuntimeError('Subsonic error code=70: Playlist not found')
            if op == 'getPlaylists':
                raise AssertionError('绑定 ID 失效后不应按同名认领用户歌单')
            if op == 'createPlaylist':
                return {'playlist': {'id': kwargs.get('playlistId', 'pl-new')}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())
    svc = _DummyService({'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    res = pi._sync_single_subscription(svc, {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=1', 'nav_pl_id': 'pl-gone', 'name': 'Sub'})
    assert res['status'] == 'ok'
    create_calls = [kw for op, kw in calls if op == 'createPlaylist']
    assert create_calls and 'playlistId' not in create_calls[0]


def test_pick_prefers_known_duration_candidate():
    import integrations.playlist_import as pi

    songs = [
        {'id': 'unknown', 'title': 'Song', 'artist': 'X', 'album': 'Alb'},
        {'id': 'known', 'title': 'Song', 'artist': 'X', 'album': 'Alb', 'duration': 201},
    ]
    assert pi.pick(songs, 'Song', 'X', album='Alb', duration=200)['id'] == 'known'


def test_artist_tokens_respect_word_boundaries():
    import integrations.playlist_import as pi

    assert pi._artist_tokens('Daft Punk') == ['daftpunk']
    assert pi._artist_tokens('Feather') == ['feather']
    toks = pi._artist_tokens('Artist A feat. Artist B')
    assert 'artista' in toks and 'artistb' in toks
    toks2 = pi._artist_tokens('Artist A ft Artist B')
    assert 'artista' in toks2 and 'artistb' in toks2


def test_itunes_pagination_errors_mark_truncated(monkeypatch):
    import musicops_bridge as mb

    def broken_urlopen(req, timeout=6):
        raise OSError('network down')

    monkeypatch.setattr(mb.urllib.request, 'urlopen', broken_urlopen)
    report = mb._fetch_itunes_artist_releases(artist_name='BigArtist', max_pages=2, return_meta=True)
    assert report['truncated'] is True
    assert report['complete'] is False
    assert '失败' in report['reason']

    report2 = mb._fetch_itunes_artist_releases(itunes_artist_id='123', max_pages=2, return_meta=True)
    assert report2['truncated'] is True
    assert report2['reason']


def test_itunes_artist_name_matching_is_strict(monkeypatch):
    import musicops_bridge as mb

    assert mb._itunes_artist_name_matches('Jay', 'Jason Mraz') is False
    assert mb._itunes_artist_name_matches('Jay', 'Jay') is True
    assert mb._itunes_artist_name_matches('周杰伦', '周杰倫') is True
    assert mb._itunes_artist_name_matches('Jay', 'Jay Chou') is True

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=6):
        return FakeResp({'results': [
            {'wrapperType': 'collection', 'artistName': 'Jason Mraz', 'collectionName': 'Mraz Album', 'collectionId': 1, 'releaseDate': '2020-01-01'},
            {'wrapperType': 'collection', 'artistName': 'Jay', 'collectionName': 'Jay Album', 'collectionId': 2, 'releaseDate': '2021-01-01'},
            {'wrapperType': 'collection', 'artistName': 'Jay Chou', 'collectionName': 'Jay Chou Album', 'collectionId': 3, 'releaseDate': '2022-01-01'},
        ]})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    releases = mb._fetch_itunes_artist_releases(artist_name='Jay', max_pages=2)
    titles = [r['title'] for r in releases]
    assert 'Mraz Album' not in titles
    assert 'Jay Album' in titles and 'Jay Chou Album' in titles


def test_mb_discography_error_marks_incomplete_and_is_exposed(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_mb_get', lambda *a, **k: (_ for _ in ()).throw(mb.MusicOpsError('mb down')))
    albums = mb.fetch_mb_artist_discography('mbid-x', artist_name='')
    assert albums.truncated is True
    assert albums.complete is False
    assert '失败' in albums.reason

    # check_subscription 将完整性写入 last_result 与返回值
    subs_file = []
    monkeypatch.setattr(mb, '_load_mb_artist_subs', lambda: [{
        'id': 'mbartist-test', 'mbid': 'mbid-x', 'name': 'Artist', 'seen_rgids': [],
    }])
    monkeypatch.setattr(mb, '_update_json_file', lambda path, typ, fn: subs_file.append(fn([{
        'id': 'mbartist-test', 'mbid': 'mbid-x', 'name': 'Artist', 'seen_rgids': [],
    }])))
    res = mb.check_subscription('mbartist-test')
    assert res['incomplete'] is True
    assert res['reason']
    assert '不完整' in subs_file[0][0]['last_result']


def test_process_artist_mb_incomplete_exposed(monkeypatch):
    import musicops_bridge as mb

    disc = mb._DiscographyList([{'rgid': 'rg1', 'title': 'Album 1', 'year': '2020'}])
    disc.truncated = True
    disc.reason = '达到分页上限'
    disc.complete = False
    monkeypatch.setattr(mb, 'fetch_mb_artist_discography', lambda *a, **k: disc)
    monkeypatch.setattr(mb, 'process_album', lambda *a, **k: {'playlist_id': 'p1'})
    res = mb.process_artist('11111111-1111-1111-1111-111111111111', subscribe=False, display_name='Artist')
    assert res['incomplete'] is True
    assert res['reason'] == '达到分页上限'


def test_pending_claim_keeps_other_user_placeholder(tmp_path, monkeypatch):
    import musicops_bridge as mb

    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    url = 'https://music.163.com/playlist?id=999'
    mb._record_pending_sub_claim(url, 11)
    mb._record_pending_sub_claim(url, 22)
    mb._claim_sub_owner(url, 'pl-1', 11)
    owners = mb._load_sub_owners()
    assert owners.get('pl-1') == [11]
    pending = owners.get(mb.PENDING_CLAIM_KEY) or {}
    entry = pending.get(mb._pending_claim_key(url))
    assert entry and entry.get('tg_ids') == [22]

    mb._claim_sub_owner(url, 'pl-1', 22)
    owners = mb._load_sub_owners()
    assert owners.get('pl-1') == [11, 22]
    assert mb.PENDING_CLAIM_KEY not in owners


def test_qq_short_page_declared_mismatch_marks_incomplete(monkeypatch):
    import integrations.playlist_import as pi

    monkeypatch.setattr(pi, 'QQ_PAGE_SIZE', 2)
    calls = {'n': 0}

    def fake_http_json(url, data=None, headers=None, timeout=15):
        calls['n'] += 1
        if calls['n'] == 1:
            return {
                'req_0': {
                    'data': {
                        'code': 0,
                        'dirinfo': {'songnum': 5, 'title': 'Short QQ'},
                        'songlist': [
                            {'name': 'Song 1', 'singer': [{'name': 'S'}], 'album': {'name': 'A'}},
                            {'name': 'Song 2', 'singer': [{'name': 'S'}], 'album': {'name': 'A'}},
                        ],
                    }
                }
            }
        return {'req_0': {'data': {'code': 0, 'dirinfo': {'songnum': 5}, 'songlist': []}}}

    monkeypatch.setattr(pi, 'http_json', fake_http_json)
    res = pi.fetch_qq('https://y.qq.com/n/ryqq/playlist/123456')
    assert len(res['tracks']) == 2
    assert res['complete'] is False
    assert res['incomplete'] is True
    assert res['truncated'] is False
    assert '声明' in res['reason']


def test_flow_tombstone_consumes_late_password(tmp_path):
    import bot_accounts as ba

    sent, tg_calls = [], []
    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))

    class DummyClient:
        def call(self, uid, action, **data):
            return {'ok': True}

    ui = ba.AccountUI(
        lambda *a, **k: sent.append(a),
        lambda *a, **k: tg_calls.append((a, k)),
        'bot', '', state=state, client=DummyClient(),
    )
    uid = 777
    ui.flow(uid, 'login_password', username='alice')
    assert ui.handle_message({'text': '/cancel', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}) is True
    flow = state.get('flow:' + str(uid))
    assert flow and flow['step'] == 'closed' and flow['prev_step'] == 'login_password'

    # 迟到的密码消息必须被消费并删除，不能作为普通点歌消息返回 False
    late = {'text': 'mypassword123', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}, 'message_id': 99}
    assert ui.handle_message(late) is True
    assert any(filter(lambda c: c[0] and c[0][0] == 'deleteMessage', tg_calls) for c in tg_calls)

    # tombstone 过期后恢复正常消息处理
    state.put('flow:' + str(uid), {'step': 'closed', 'prev_step': 'login_password', 'until': time.time() - 1}, ttl=120)
    assert ui.handle_message({'text': '歌手,歌名', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}) is False


def test_alert_cooldown_applies_after_recovery(tmp_path):
    from integrations.activity import Activity

    act = Activity({'state_dir': str(tmp_path), 'admin_tg_id': 12345})
    act.alert('custom-key', 'boom')
    with act.db() as db:
        first = db.execute("SELECT COUNT(*) FROM deliveries WHERE id LIKE 'alert:custom-key:%'").fetchone()[0]
    assert first == 1
    act.recovered('custom-key', 'boom', notify=False)
    act.alert('custom-key', 'boom again')
    with act.db() as db:
        second = db.execute("SELECT COUNT(*) FROM deliveries WHERE id LIKE 'alert:custom-key:%'").fetchone()[0]
        row = db.execute("SELECT * FROM alerts WHERE key='custom-key'").fetchone()
    assert second == 1
    assert row is not None


def test_match_stage_incomplete_index_all_hits_skips_client(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    class DummyService:
        config = {'state_dir': str(tmp_path)}

    svc = DummyService()
    store_p = pi.store_path(svc, uid=1)
    skey = pi.session_key(1, 'k1')
    pi._write_store_atomic_unlocked(
        store_p,
        {
            '_sessions': {
                skey: {
                    'name': 'Test', 'platform': 'netease',
                    'tracks': [{'title': 'Song', 'artist': 'Artist'}],
                    'matched': [], 'missing_targets': [], 'missing_all': [],
                    'cursor': 0, 'at': time.time(),
                }
            }
        },
    )
    idx = pi._NavIndex({'song': [{'id': 's1', 'title': 'Song', 'artist': 'Artist', 'album': ''}]}, complete=False, source='catalog-map')
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda *a, **k: idx)

    def boom(*a, **k):
        raise AssertionError('全部命中时不应提前构建 Subsonic client')

    monkeypatch.setattr(pi, 'client_for', boom)
    res = pi.match_stage(svc, 1, 'k1', batch=2)
    assert res['matched'] == 1
    assert res['cumulative_matched'] == 1
