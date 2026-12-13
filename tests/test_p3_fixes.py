"""回归测试：覆盖 Issue #1（11 条）与 Issue #2（8 条）的全部 P3 修复。"""
import io
import json
import sqlite3
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


# ── Issue #1 P3（11 条）───────────────────────────────────────────────────────


def test_p3_1_apple_music_song_with_i_param_detected_as_track(monkeypatch):
    import musicops_bridge as mb

    url = 'https://music.apple.com/cn/album/1989/1440935467?i=1440935812'
    assert mb.detect_url_kind(url) == 'track'
    assert mb.detect_url_kind('https://music.apple.com/cn/album/1989/1440935467') == 'album'

    called_urls = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(mb, '_is_safe_public_url', lambda *a, **kw: True)
    monkeypatch.setattr(
        mb.urllib.request,
        'urlopen',
        lambda req, timeout=12: (
            called_urls.append(req.full_url),
            FakeResp(json.dumps({'results': [{'artistName': 'Taylor Swift', 'trackName': 'Style', 'collectionName': '1989', 'releaseDate': '2014-10-27'}]}).encode()),
        )[1],
    )
    artist, title, year = mb._resolve_album_or_track_url(url, 'track', 'applemusic')
    assert (artist, title, year) == ('Taylor Swift', 'Style', '2014')
    assert called_urls and 'id=1440935812' in called_urls[0]


def test_p3_2_async_sync_user_sub_playlists_dedup_and_cap(tmp_path):
    import bot_accounts as ba

    started = threading.Event()
    release = threading.Event()
    calls = []

    class SlowClient:
        def call(self, uid, action, **data):
            calls.append((uid, data.get('playlist_id')))
            started.set()
            release.wait(timeout=3)
            return {'ok': True, 'total_added': 0}

    ui = ba.AccountUI(
        send=lambda *a, **kw: {'ok': True},
        tg=None,
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=SlowClient(),
    )
    assert ui._async_sync_user_sub_playlists(1001, playlist_id='pl-1') is True
    assert started.wait(timeout=2)
    # 同一 (uid, playlist_id) 正在执行时去重拦截
    assert ui._async_sync_user_sub_playlists(1001, playlist_id='pl-1') is False
    release.set()
    time.sleep(0.1)
    assert len(calls) == 1


def test_p3_3_parse_album_query_preserves_year_as_album_title(tmp_path):
    import bot_accounts as ba

    ui = ba.AccountUI(
        send=lambda *a, **kw: {'ok': True},
        tg=None,
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=None,
    )
    assert ui._parse_album_query('Taylor Swift - 1989') == ('Taylor Swift', '1989', '')
    assert ui._parse_album_query('Taylor Swift - 1989 2014') == ('Taylor Swift', '1989', '2014')
    assert ui._parse_album_query('Adele - 2021') == ('Adele', '2021', '')
    assert ui._parse_album_query('1989') == ('', '1989', '')
    assert ui._parse_album_query('1989 (2014)') == ('', '1989', '2014')


def test_p3_4_esc_renders_zero_and_false():
    import bot_accounts as ba

    assert ba.AccountUI.esc(0) == '0'
    assert ba.AccountUI.esc(False) == 'False'
    assert ba.AccountUI.esc(None) == ''
    assert ba.AccountUI.esc('<a>') == '&lt;a&gt;'


def test_p3_5_long_user_input_echo_is_truncated(tmp_path):
    import bot_accounts as ba

    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            return {'ok': True, 'candidates': []}

    ui = ba.AccountUI(
        send=lambda uid, text, **kw: sent.append(text) or {'ok': True},
        tg=None,
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=DummyClient(),
    )
    huge = '<script>' * 700
    ui.do_sub_artist_flow(42, huge, subscribe=True)
    assert sent
    for msg in sent:
        assert len(msg) < 4096
        assert '…' in msg


def test_p3_6_search_failure_reports_error_instead_of_empty_candidates(tmp_path):
    import bot_accounts as ba

    sent = []

    class FailingClient:
        def call(self, uid, action, **data):
            return {'ok': False, 'code': 'temporary', 'message': '账号服务超时'}

    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append((text, keyboard)) or {'ok': True},
        tg=None,
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=FailingClient(),
    )
    ui.do_sub_album_flow(42, 'Artist - Album', subscribe=True)
    # 第二条消息应为错误提示，不应包含“按原词直接”提交按钮
    assert any('账号服务超时' in text for text, _ in sent)
    assert all(not (kb and any('按原词直接' in b.get('text', '') for row in kb for b in row)) for _, kb in sent)

    sent.clear()
    ui.do_sub_artist_flow(42, 'Some Artist', subscribe=True)
    assert any('账号服务超时' in text for text, _ in sent)


def test_p3_7_qobuz_missing_by_artist_name_uses_unknown(monkeypatch):
    import musicops_bridge as mb

    html_doc = '''<html><head><title>My List | Qobuz</title></head><body>
    <script type="application/ld+json">
    {"@type":"MusicPlaylist","name":"My List","track":[
      {"name":"Track A","byArtist":{"@type":"MusicGroup"}},
      {"name":"Track B","byArtist":[{"@type":"MusicGroup","name":null}]}
    ]}
    </script></body></html>'''

    class FakeResp:
        def read(self):
            return html_doc.encode('utf-8')

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(mb, '_safe_urlopen', lambda *a, **kw: FakeResp())
    res = mb._fetch_qobuz_playlist('https://open.qobuz.com/playlist/12345')
    assert res['lines'] == ['Unknown - Track A', 'Unknown - Track B']


def test_p3_8_qobuz_parse_failure_does_not_submit_id_as_title(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_is_safe_public_url', lambda *a, **kw: True)
    monkeypatch.setattr(mb, '_fetch_html_meta', lambda url: ('Open Qobuz', ''))
    with pytest.raises(mb.MusicOpsError):
        mb._resolve_album_or_track_url('https://open.qobuz.com/album/0060253726925', 'album', 'qobuz')


def test_p3_9_mb_artist_discography_paginates_beyond_100(monkeypatch):
    import musicops_bridge as mb

    offsets = []

    def fake_mb_get(path, params):
        off = int(params.get('offset', 0))
        offsets.append(off)
        if off == 0:
            return {
                'release-group-count': 105,
                'release-groups': [
                    {'id': f'rg-{i}', 'title': f'Album {i}', 'first-release-date': '2020-01-01', 'primary-type': 'Album', 'secondary-types': []}
                    for i in range(100)
                ],
            }
        return {
            'release-group-count': 105,
            'release-groups': [
                {'id': f'rg-{i}', 'title': f'Album {i}', 'first-release-date': '2021-01-01', 'primary-type': 'Album', 'secondary-types': []}
                for i in range(100, 105)
            ],
        }

    monkeypatch.setattr(mb, '_mb_get', fake_mb_get)
    res = mb.fetch_mb_artist_discography('mbid-123', 'Prolific Artist')
    assert offsets == [0, 100]
    assert len(res) == 105


def test_p3_10_check_all_subscriptions_reentrancy_guard(monkeypatch):
    import musicops_bridge as mb

    started = threading.Event()
    release = threading.Event()
    checked = []

    monkeypatch.setattr(mb, 'list_subscriptions_for_user', lambda *a, **kw: [{'playlist_id': 'sub-1'}])

    def fake_check(pid):
        checked.append(pid)
        started.set()
        release.wait(timeout=3)

    monkeypatch.setattr(mb, 'check_subscription', fake_check)
    with mb._CHECK_ALL_LOCK:
        mb._CHECK_ALL_RUNNING.clear()

    r1 = mb.check_all_subscriptions_for_user(999, is_admin=False)
    assert r1['ok'] and r1['count'] == 1
    assert started.wait(timeout=2)

    r2 = mb.check_all_subscriptions_for_user(999, is_admin=False)
    assert r2.get('already_running') is True
    assert r2['count'] == 0

    release.set()
    time.sleep(0.1)
    assert checked == ['sub-1']


def test_p3_11_dns_safety_check_caches_and_times_out(monkeypatch):
    import musicops_bridge as mb

    mb._clear_dns_safety_cache()
    calls = []

    def fake_getaddrinfo(host, port, type=0):
        calls.append((host, port))
        return [(2, 1, 6, '', ('93.184.216.34', port))]

    monkeypatch.setattr(mb.socket, 'getaddrinfo', fake_getaddrinfo)
    assert mb._is_safe_public_url('https://music.163.com/playlist?id=1', allowed_hosts=mb.ALLOWED_MUSIC_HOSTS) is True
    assert mb._is_safe_public_url('https://music.163.com/playlist?id=2', allowed_hosts=mb.ALLOWED_MUSIC_HOSTS) is True
    # 同一主机名应命中 TTL 缓存，仅解析一次
    assert len(calls) == 1

    # 超时应返回 False 而不是无限阻塞
    mb._clear_dns_safety_cache()
    monkeypatch.setattr(mb, '_DNS_LOOKUP_TIMEOUT', 0.05)

    def slow_getaddrinfo(host, port, type=0):
        time.sleep(0.4)
        return [(2, 1, 6, '', ('93.184.216.34', port))]

    monkeypatch.setattr(mb.socket, 'getaddrinfo', slow_getaddrinfo)
    assert mb._is_safe_public_url('https://music.163.com/playlist?id=3', allowed_hosts=mb.ALLOWED_MUSIC_HOSTS) is False


# ── Issue #2 P3（8 条）────────────────────────────────────────────────────────


def test_p3_12_qq_fetch_marks_incomplete_and_truncated_at_max_tracks(monkeypatch):
    import playlist_import as pi

    monkeypatch.setattr(pi, 'MAX_TRACKS', 4)
    monkeypatch.setattr(pi, 'QQ_PAGE_SIZE', 2)

    def fake_http_json(url, data=None, headers=None, timeout=15):
        req = json.loads(data.decode('utf-8'))
        begin = req['req_0']['param']['song_begin']
        return {
            'req_0': {
                'data': {
                    'code': 0,
                    'dirinfo': {'songnum': 10, 'title': 'Big QQ List'},
                    'songlist': [
                        {'name': f'Song {begin + i}', 'singer': [{'name': 'Singer'}], 'album': {'name': 'Alb'}}
                        for i in range(2)
                    ],
                }
            }
        }

    monkeypatch.setattr(pi, 'http_json', fake_http_json)
    res = pi.fetch_qq('https://y.qq.com/n/ryqq/playlist/123456')
    assert len(res['tracks']) == 4
    assert res['incomplete'] is True
    assert res['complete'] is False
    assert res['truncated'] is True


def test_p3_13_lastfm_now_playing_requires_admin_credential(tmp_path, monkeypatch):
    import lastfm_bridge as lb

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER)')
        db.execute("INSERT INTO user VALUES ('u1', 'normal_user', 0)")
        db.execute("INSERT INTO user VALUES ('u2', 'real_admin', 1)")

    cfg = {
        'nav_db': str(nav_db),
        'lastfm_db': str(tmp_path / 'lfm.db'),
        'state_dir': str(tmp_path),
        'lastfm_api_key': 'k',
        'lastfm_api_secret': 's',
        'plex_preferences': str(tmp_path / 'missing.xml'),
    }
    bridge = lb.Bridge(cfg)
    with bridge.db() as db:
        db.execute("INSERT INTO users(uid,name,session,since) VALUES ('u1','lfm_u1','enc',1.0)")

    called_users = []

    class FakeClient:
        def __init__(self, url, username, password):
            called_users.append(username)

        def call(self, endpoint, **kw):
            return {'nowPlaying': {'entry': []}}

    monkeypatch.setattr(lb, 'Client', FakeClient)

    # 1. 仅有普通用户凭据时，绝不退化为普通用户调 getNowPlaying
    monkeypatch.setattr(lb, 'accounts', lambda config: [('u1', 'normal_user', 'pw1')])
    bridge.now_playing()
    assert called_users == []

    # 2. 有管理员凭据时（非硬编码 wsdbb72），自动选中 is_admin=1 的管理员
    monkeypatch.setattr(lb, 'accounts', lambda config: [('u1', 'normal_user', 'pw1'), ('u2', 'real_admin', 'pw2')])
    bridge.now_playing()
    assert called_users == ['real_admin']


def test_p3_14_account_service_events_backoff_and_eviction(tmp_path):
    import account_service as svc_mod

    cfg = {
        'account_db': str(tmp_path / 'acct.db'),
        'state_dir': str(tmp_path),
        'account_api_secret': 'secret-123456',
    }
    service = svc_mod.AccountService(cfg)
    with service.db() as db:
        for i in range(1, 25):
            db.execute("INSERT INTO events(tg_id, kind, delivered) VALUES (?, 'binding_complete', 0)", (i,))

    # 第一次拉取前 20 条，且不 ack（模拟投递失败）
    r1 = service.action(1, 'events', {})
    ids1 = [e['tg_id'] for e in r1['events']]
    assert len(ids1) == 20
    assert ids1 == list(range(1, 21))

    # 立即再次拉取：前 20 条已进入退避窗口，队列应继续放出第 21-24 条，不被队头阻塞！
    r2 = service.action(1, 'events', {})
    ids2 = [e['tg_id'] for e in r2['events']]
    assert ids2 == [21, 22, 23, 24]

    # 达到最大重试次数的事件自动淘汰
    with service.db() as db:
        db.execute('UPDATE events SET attempts=?, next_at=0 WHERE tg_id=1', (svc_mod.MAX_EVENT_ATTEMPTS,))
    r3 = service.action(1, 'events', {})
    assert all(e['tg_id'] != 1 for e in r3['events'])
    with service.db() as db:
        row = db.execute('SELECT delivered FROM events WHERE tg_id=1').fetchone()
    assert row['delivered'] == -1


def test_p3_15_work_pending_does_not_hold_user_lock_during_plex_network_calls(tmp_path):
    import account_service as svc_mod

    lock_was_free = []

    class DummyGateway:
        def pin_poll(self, client, pin_id, code):
            # 确认调用网络期间，该用户桶锁没有被阻塞（用另一线程尝试 non-blocking acquire）
            result_holder = []

            def probe():
                got = service.locks[42 % len(service.locks)].acquire(blocking=False)
                if got:
                    service.locks[42 % len(service.locks)].release()
                result_holder.append(got)

            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=2)
            lock_was_free.append(result_holder[0])
            return {'authToken': None}

    cfg = {
        'account_db': str(tmp_path / 'acct.db'),
        'state_dir': str(tmp_path),
        'account_api_secret': 'secret-123456',
        'trigger_daily': False,
    }
    service = svc_mod.AccountService(cfg, gateway=DummyGateway())
    with service.db() as db:
        db.execute(
            "INSERT INTO pins(tg_id,email,client,pin_id,code,expires,checked_at) VALUES (42,'a@b.com','c','p1','code',?,0)",
            (time.time() + 600,),
        )
    service.work_pending()
    assert lock_was_free == [True]


def test_p3_16_playlist_import_prune_caps_sessions_and_defers_fsync(tmp_path, monkeypatch):
    import playlist_import as pi

    # 1. prune() 限制 _sessions 条数上限
    now = time.time()
    data = {
        '_sessions': {f'1:k{i}': {'at': now - (10 - i), 'tracks': []} for i in range(10)},
        '_pending': {},
    }
    pi.prune(data)
    assert len(data['_sessions']) == pi.MAX_SESSIONS
    assert '1:k9' in data['_sessions']
    assert '1:k0' not in data['_sessions']

    # 2. match_stage 中间批次不 fsync，最后一批才 fsync
    class DummyService:
        config = {'state_dir': str(tmp_path), 'nav_db': str(tmp_path / 'missing.db')}

    store_p = pi.store_path(DummyService(), uid=1)
    skey = pi.session_key(1, 'k1')
    pi._write_store_atomic_unlocked(
        store_p,
        {
            '_sessions': {
                skey: {
                    'name': 'Test',
                    'platform': 'netease',
                    'tracks': [{'title': f'T{i}', 'artist': 'A'} for i in range(4)],
                    'matched': [],
                    'missing_targets': [],
                    'missing_all': [],
                    'cursor': 0,
                    'at': now,
                }
            }
        },
    )

    fsync_calls = []
    monkeypatch.setattr(pi.os, 'fsync', lambda fd: fsync_calls.append(fd))
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda *a, **kw: {})
    monkeypatch.setattr(pi, '_search_in_index', lambda idx, t: None)

    pi.match_stage(DummyService(), 1, 'k1', batch=2)
    assert len(fsync_calls) == 0  # 中间批次不触发 fsync

    pi.match_stage(DummyService(), 1, 'k1', batch=2)
    assert len(fsync_calls) == 1  # 最后一批触发 fsync


def test_p3_17_lastfm_favorites_respects_loved_pagination_budget(tmp_path, monkeypatch):
    import lastfm_bridge as lb

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER)')
        db.execute('CREATE TABLE annotation (user_id TEXT, item_id TEXT, item_type TEXT, starred INTEGER)')
        db.execute('CREATE TABLE media_file (id TEXT, artist TEXT, title TEXT, missing INTEGER, library_id INTEGER)')
        db.execute("INSERT INTO user VALUES ('u1', 'alice', 1)")
        db.execute("INSERT INTO media_file VALUES ('m1', 'Artist', 'Song', 0, 1)")

    cfg = {
        'nav_db': str(nav_db),
        'lastfm_db': str(tmp_path / 'lfm.db'),
        'state_dir': str(tmp_path),
        'lastfm_api_key': 'k',
        'lastfm_api_secret': 's',
        'lastfm_loved_fetch_budget_sec': 0.05,
    }
    bridge = lb.Bridge(cfg)
    with bridge.db() as db:
        db.execute("INSERT INTO users(uid,name,session,since) VALUES ('u1','lfm_u1','enc',1.0)")

    def slow_api(method, **kw):
        time.sleep(0.04)
        return {'lovedtracks': {'@attr': {'totalPages': '50'}, 'track': []}}

    monkeypatch.setattr(bridge, 'api', slow_api)
    with pytest.raises(TimeoutError):
        bridge.favorites('u1')


def test_p3_18_daily_reclaims_uncommented_interrupted_playlist(tmp_path, monkeypatch):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER)')
        db.execute('CREATE TABLE media_file (id TEXT, title TEXT, artist TEXT, album TEXT, missing INTEGER, library_id INTEGER)')
        db.execute('CREATE TABLE user_library (user_id TEXT, library_id INTEGER)')
        db.execute("INSERT INTO user VALUES ('u1', 'alice', 1)")
        db.execute("INSERT INTO media_file VALUES ('s1', 'Track 1', 'Artist 1', 'Album 1', 0, 1)")

    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    cfg = {
        'nav_db': str(nav_db),
        'state_dir': str(state_dir),
        'nav_url': 'http://127.0.0.1:4533',
    }

    create_calls = []

    class FakeClient:
        def __init__(self, url, username, password):
            pass

        def call(self, endpoint, **kw):
            if endpoint == 'getPlaylists':
                # 模拟上次首次 createPlaylist 成功后、尚未 save_state/updatePlaylist 写入 comment 即崩溃
                return {
                    'playlists': {
                        'playlist': [
                            {'id': 'pl-half-done', 'name': '每日推荐 · alice', 'owner': 'alice', 'comment': ''},
                        ]
                    }
                }
            if endpoint == 'createPlaylist':
                create_calls.append(kw)
                return {'playlist': {'id': kw.get('playlistId', 'pl-new')}}
            if endpoint == 'updatePlaylist':
                return {}
            if endpoint == 'getPlaylist':
                return {'playlist': {'id': kw['id'], 'public': False, 'owner': 'alice'}}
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
    assert len(create_calls) == 1
    assert create_calls[0].get('playlistId') == 'pl-half-done'
    assert 'name' not in create_calls[0]


def test_p3_19_auto_bind_reports_share_lookup_failure_not_unauthorized(tmp_path, monkeypatch):
    import types
    import bindings as bind_mod

    fake_service = types.ModuleType('service')
    fake_service.norm = lambda s: (s or '').strip().casefold()
    monkeypatch.setitem(sys.modules, 'service', fake_service)

    prefs = tmp_path / 'Preferences.xml'
    prefs.write_text('<Preferences PlexOnlineToken="owner-tok"/>', encoding='utf-8')
    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, name TEXT)')
        db.execute("INSERT INTO user VALUES ('u1', 'bob', 'Bob')")

    cfg = {
        'plex_preferences': str(prefs),
        'nav_db': str(nav_db),
        'state_dir': str(tmp_path),
        'plex_url': 'http://127.0.0.1:32400',
    }

    def fake_plex_xml(url, token, method='GET'):
        if url.endswith('/identity'):
            return ET.fromstring('<MediaContainer machineIdentifier="m1"/>')
        if url.endswith('/api/v2/user'):
            return ET.fromstring('<user id="1" username="owner" title="Owner"/>')
        if url.endswith('/api/users'):
            return ET.fromstring('<MediaContainer><User id="2" username="bob" title="Bob"/></MediaContainer>')
        if 'shared_servers' in url:
            raise TimeoutError('plex.tv timed out')
        if url.endswith('/api/home/users'):
            return ET.fromstring('<MediaContainer/>')
        raise AssertionError(f'unexpected url: {url}')

    monkeypatch.setattr(bind_mod, 'plex_xml', fake_plex_xml)
    monkeypatch.setattr(bind_mod, 'bot_managed_accounts', lambda c: (set(), set()))
    monkeypatch.setattr(bind_mod, 'load', lambda c: {})

    report = bind_mod.auto_bind(cfg)
    assert len(report) == 1
    assert report[0]['username'] == 'bob'
    assert report[0]['status'] == 'plex_share_lookup_failed'
    assert report[0]['error'] == 'TimeoutError'
