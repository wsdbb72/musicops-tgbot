import base64
import importlib
import io
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
INTEGRATIONS = ROOT / 'integrations'
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


def test_h4_artist_once_search_includes_valid_identity(monkeypatch):
    import musicops_bridge as mb

    captured = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        captured.append((path, payload))
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)

    res = mb.process_artist('6452', subscribe=False, display_name='周杰伦')
    assert res['subscribed'] is False
    assert len(captured) == 1
    path, payload = captured[0]
    assert path == '/v1/search'
    ident = payload.get('identity')
    assert isinstance(ident, dict)
    assert ident.get('evidence_id')
    assert ident.get('kind') == 'catalog'
    assert ident.get('source') == 'netease'
    assert ident.get('subject_id') == '6452'


def test_h5_admin_id_parsing_consistent_and_delete_guard(tmp_path, monkeypatch):
    import account_extras as ae
    import bot_accounts as ba
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', '111111 222222;333333')
    monkeypatch.setattr(mb, 'ADMIN_TG_ID', 0)

    class DummySvc:
        config = {}

        def status(self, tg, validate=False):
            return {'navi': {'bound': True}}

    # 三处解析实现完全一致
    for uid in (111111, 222222, 333333):
        assert mb.is_admin_tg(uid) is True
        assert uid in ae._admin_ids(DummySvc())
        ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: None, 'bot', '', state=ba.State(filename=str(tmp_path / 'b.sqlite')), client=object())
        assert ui._is_admin(uid) is True

    assert mb.is_admin_tg(444444) is False
    assert 444444 not in ae._admin_ids(DummySvc())
    ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: None, 'bot', '', state=ba.State(filename=str(tmp_path / 'b2.sqlite')), client=object())
    assert ui._is_admin(444444) is False

    # account_extras 必须显式透传 is_admin 给 list / check / check_all / delete
    seen_is_admin = {}

    def fake_list(tg, config=None, is_admin=None):
        seen_is_admin['list'] = is_admin
        return []

    def fake_can(tg, pid, config=None, is_admin=None):
        seen_is_admin['can'] = is_admin
        return True

    def fake_check_all(tg, config=None, is_admin=None):
        seen_is_admin['check_all'] = is_admin
        return {'ok': True, 'count': 0}

    monkeypatch.setattr(mb, 'list_subscriptions_for_user', fake_list)
    monkeypatch.setattr(mb, 'can_manage_sub', fake_can)
    monkeypatch.setattr(mb, 'check_subscription', lambda pid: {'ok': True})
    monkeypatch.setattr(mb, 'check_all_subscriptions_for_user', fake_check_all)

    ae.dispatch(DummySvc(), 444444, 'musicops_sub', {'op': 'list'})
    ae.dispatch(DummySvc(), 444444, 'musicops_sub', {'op': 'check', 'playlist_id': 'pl-1'})
    ae.dispatch(DummySvc(), 444444, 'musicops_sub', {'op': 'check_all'})
    assert seen_is_admin == {'list': False, 'can': False, 'check_all': False}

    # delete_subscription 守卫：非管理员尝试删除无 owner 或他人订阅时禁止删远端
    owners_file = tmp_path / 'sub-owners.json'
    owners_file.write_text(json.dumps({'other-pl': [999]}), encoding='utf-8')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    remote_deleted = []
    monkeypatch.setattr(mb, '_v1', lambda path, payload=None, **kw: remote_deleted.append((path, payload)) or {'ok': True})

    with pytest.raises(mb.MusicOpsError):
        mb.delete_subscription('orphan-pl', tg_id=444444, is_admin=False)
    with pytest.raises(mb.MusicOpsError):
        mb.delete_subscription('other-pl', tg_id=444444, is_admin=False)
    assert remote_deleted == []


def test_m5_sync_nav_id_updates_per_user_import_store(tmp_path):
    import playlist_import as pi

    class DummySvc:
        def __init__(self, state_dir):
            self.config = {'state_dir': str(state_dir)}

    svc = DummySvc(tmp_path)
    user_path = pi.store_path(svc, uid='nav-u1')
    agg_path = pi.store_path(svc)
    user_path.write_text(json.dumps({
        'nav-u1': {'netease:100': {'nav_id': 'old-id', 'name': 'MyList'}}
    }), encoding='utf-8')

    pi._sync_nav_id_to_import_store(svc, 'nav-u1', old_nav_id='old-id', new_nav_id='new-id', new_name='MyList New')
    updated = json.loads(user_path.read_text(encoding='utf-8'))
    assert updated['nav-u1']['netease:100']['nav_id'] == 'new-id'
    assert updated['nav-u1']['netease:100']['name'] == 'MyList New'
    assert not agg_path.exists()


def test_m11_reconcile_claims_url_only_placeholder_and_backfills_pid(tmp_path, monkeypatch):
    import musicops_bridge as mb

    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    monkeypatch.setattr(mb, '_last_sub_reconcile', 0.0)

    # 1. 仅带 url（无 playlist_id）的占位可按 url / source_id 对账认领
    url = 'https://music.163.com/playlist?id=987654'
    mb._record_pending_sub_claim(url, 777)
    monkeypatch.setattr(
        mb,
        'list_subscriptions',
        lambda: [{'playlist_id': 'netease-987654', 'url': url, 'platform': 'netease'}],
    )
    rep = mb.reconcile_sub_owners(force=True)
    assert rep['claimed'] == 1
    data = json.loads(owners_file.read_text(encoding='utf-8'))
    assert 777 in data.get('netease-987654', [])
    assert mb.PENDING_CLAIM_KEY not in data

    # 2. process_playlist 在调用 /v1/subscriptions 之前已把拿到的 playlist_id 回填进占位
    seen_pending_pid = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        if path == '/v1/playlists/fetch':
            return {'id': 'pl-abc', 'job_id': 'j1', 'track_count': 2, 'name': 'Demo'}
        if path == '/v1/subscriptions':
            snap = json.loads(owners_file.read_text(encoding='utf-8'))
            pending = snap.get(mb.PENDING_CLAIM_KEY) or {}
            seen_pending_pid.extend(v.get('playlist_id') for v in pending.values())
            return {'ok': True}
        if path == '/v1/playlists/enqueue':
            return {'ok': True, 'report': {'created': ['t1']}}
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    monkeypatch.setattr(mb, 'expand_short_url', lambda u: u)
    mb.process_playlist(url, subscribe=True, tg_id=888)
    assert 'pl-abc' in seen_pending_pid


def test_m12_pending_preserves_url_and_syncs_nav_id_without_old_id(tmp_path, monkeypatch):
    import playlist_import as pi

    class DummySvc:
        def __init__(self, state_dir):
            self.config = {'state_dir': str(state_dir)}

    svc = DummySvc(tmp_path)
    url = 'https://music.163.com/playlist?id=555666'
    sync_path = pi.sub_sync_store_path(svc)
    sync_path.write_text(json.dumps({
        'items': {
            '1001:pl-1': {'tg_id': 1001, 'nav_uid': 'u1', 'url': url, 'nav_pl_id': 'drifted-old-id', 'name': 'Old'},
            # 另一位用户的 tg_id 恰好等于 'u1' 字符串形式也不应被误改（当其 nav_uid 不同）
            'other:pl-2': {'tg_id': 'u1', 'nav_uid': 'u2', 'url': url, 'nav_pl_id': 'other-nav-id', 'name': 'Other'},
        }
    }), encoding='utf-8')

    monkeypatch.setattr(
        pi,
        '_fetch_remote_playlist',
        lambda u, error_holder=None: (
            'netease',
            'local',
            {'name': 'Fresh', 'source_id': '555666', 'tracks': [{'title': 'S1', 'artist': 'A1'}]},
        ),
    )
    monkeypatch.setattr(pi, 'match_stage', lambda s, uid, key: {'matched': 1, 'missing': []})
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda *a, **k: None)

    # 先走 parse_stage -> finalize_stage 验证 _pending 保存了 url
    res = pi.parse_stage(svc, 'u1', url)
    key = res['key']
    p_path = pi.store_path(svc, uid='u1')
    store = json.loads(p_path.read_text(encoding='utf-8'))
    skey = pi.session_key('u1', key)
    assert store['_pending'][skey]['url'] == url

    # 手动填入 matched 供 apply_stage(mode='new') 写入并触发同步
    store['_pending'][skey]['matched'] = ['song-1']
    p_path.write_text(json.dumps(store), encoding='utf-8')

    class FakeClient:
        def call(self, ep, **kw):
            if ep == 'createPlaylist':
                return {'playlist': {'id': 'brand-new-nav-id', 'name': 'Fresh'}}
            if ep == 'getPlaylist':
                return {'playlist': {'id': 'brand-new-nav-id', 'name': 'Fresh', 'entry': [{'id': 'song-1'}]}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: FakeClient())
    pi.apply_stage(svc, 'u1', key, mode='new', skip_auto_fill=True)

    synced = json.loads(sync_path.read_text(encoding='utf-8'))
    assert synced['items']['1001:pl-1']['nav_pl_id'] == 'brand-new-nav-id'
    assert synced['items']['other:pl-2']['nav_pl_id'] == 'other-nav-id'


def test_m13_daily_does_not_overwrite_user_created_same_name_playlist(tmp_path, monkeypatch):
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
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir), 'nav_url': 'http://127.0.0.1:4533'}

    create_calls = []

    class FakeClient:
        def __init__(self, url, username, password):
            pass

        def call(self, endpoint, **kw):
            if endpoint == 'getPlaylists':
                return {
                    'playlists': {
                        'playlist': [
                            # 用户自建同名无注释歌单（包含用户自己的歌曲）
                            {'id': 'user-custom-pl', 'name': '每日推荐 · alice', 'owner': 'alice', 'comment': '', 'public': False},
                        ]
                    }
                }
            if endpoint == 'getPlaylist':
                if kw['id'] == 'user-custom-pl':
                    return {
                        'playlist': {
                            'id': 'user-custom-pl',
                            'public': False,
                            'owner': 'alice',
                            'entry': [{'id': 'user-fav-1'}, {'id': 'user-fav-2'}],
                        }
                    }
                return {'playlist': {'id': kw['id'], 'public': False, 'owner': 'alice'}}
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
    assert len(create_calls) == 1
    assert 'playlistId' not in create_calls[0]
    assert create_calls[0].get('name') == '每日推荐 · alice'


def test_m14_bot_sync_subscribed_waits_for_lock_and_notifies_on_busy(tmp_path, monkeypatch):
    import bot_accounts as ba
    import playlist_import as pi

    # 1. handle(stage='sync_subscribed') 默认传非零 lock_wait_seconds
    waits = []
    monkeypatch.setattr(
        pi,
        'sync_subscribed_playlists',
        lambda svc, only_tg_id=None, only_playlist_id=None, lock_wait_seconds=0.0: waits.append(lock_wait_seconds) or {'ok': True},
    )

    class DummySvc:
        config = {'state_dir': str(tmp_path)}

        def row(self, tg):
            return {'nav_id': 'u1'}

    pi.handle(DummySvc(), 123, {'stage': 'sync_subscribed'})
    assert len(waits) == 1 and waits[0] > 0

    # 2. Bot 侧收到 skipped/busy 时发可见提示，不静默吞掉
    sent = []
    done = threading.Event()

    class BusyClient:
        def call(self, uid, action, **data):
            return {'ok': True, 'skipped': True, 'reason': 'busy', 'total_added': 0}

    def fake_send(uid, text, **kw):
        sent.append((uid, text))
        done.set()

    ui = ba.AccountUI(fake_send, lambda *a, **k: None, 'bot', '', state=ba.State(filename=str(tmp_path / 'b.sqlite')), client=BusyClient())
    ui._async_sync_user_sub_playlists(1001)
    assert done.wait(timeout=3.0)
    assert any('正在运行中' in t for _, t in sent)


def test_m15_checkall_already_running_shows_in_progress_notice(tmp_path):
    import bot_accounts as ba

    sent = []

    class RunningClient:
        def call(self, uid, action, **data):
            return {'ok': True, 'count': 0, 'already_running': True}

    ui = ba.AccountUI(
        lambda uid, text, **kw: sent.append((uid, text)),
        lambda *a, **k: None,
        'bot',
        '',
        state=ba.State(filename=str(tmp_path / 'b.sqlite')),
        client=RunningClient(),
    )
    ui.handle_callback({'id': 'cb1', 'from': {'id': 1001}, 'data': 'acct:sub:checkall'})
    assert len(sent) == 1
    assert '进行中' in sent[0][1]
    assert '0 个订阅' not in sent[0][1]


def test_m16_env_vars_musicops_url_token_state_dir_take_effect(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setenv('MUSICOPS_URL', 'http://10.0.0.5:9090/')
    monkeypatch.setenv('MUSICOPS_TOKEN', 'env-secret-pw')
    monkeypatch.setattr(mb, 'BASE', mb._DEFAULT_BASE)
    assert mb._resolve_base_url() == 'http://10.0.0.5:9090'
    expected_auth = 'Basic ' + base64.b64encode(b'musicops:env-secret-pw').decode('ascii')
    assert mb._auth() == expected_auth

    # 验证 .env.example 与 README.md 默认端口一致为 8080
    env_example = (ROOT / '.env.example').read_text(encoding='utf-8')
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    assert 'http://127.0.0.1:8080' in env_example
    assert 'http://127.0.0.1:8080' in readme


def test_m17_login_required_error_reported_accurately(tmp_path, monkeypatch):
    import playlist_import as pi

    class DummySvc:
        config = {'state_dir': str(tmp_path)}

    monkeypatch.setattr(pi, 'fetch_netease', lambda u: (_ for _ in ()).throw(RuntimeError('HTTP 403 login required')))
    monkeypatch.setattr(pi, 'parse_via_musicops', lambda u, p, error_holder=None: (error_holder.append('MusicOps 返回错误：需要登录 Cookie') if isinstance(error_holder, list) else None) or None)

    with pytest.raises(pi.AccountError) as exc_info:
        pi.parse_stage(DummySvc(), 'u1', 'https://music.163.com/playlist?id=123456')
    assert exc_info.value.code == 'login_required'
    assert 'Cookie' in exc_info.value.message or '登录' in exc_info.value.message


def test_l11_artist_and_album_subs_write_placeholder_claim_and_reconcile(tmp_path, monkeypatch):
    import musicops_bridge as mb

    owners_file = tmp_path / 'sub-owners.json'
    album_subs = tmp_path / 'album-subscriptions.json'
    artist_subs = tmp_path / 'artist-mb-subscriptions.json'
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    monkeypatch.setattr(mb, 'ALBUM_SUBS_FILE', album_subs)
    monkeypatch.setattr(mb, 'ARTIST_MB_SUBS_FILE', artist_subs)
    monkeypatch.setattr(mb, '_last_sub_reconcile', 0.0)
    monkeypatch.setattr(mb, '_v1', lambda path, payload=None, **kw: {'ok': True, 'subscription': {'playlist_id': 'art-sub-1', 'artist_id': '6452', 'name': 'Jay'}})

    # 1. process_album 先占位再落盘再登记 owner
    res_alb = mb.process_album('ArtistX', 'AlbumY', '2025', 'mbid-1', subscribe=True, tg_id=501)
    owners = json.loads(owners_file.read_text(encoding='utf-8'))
    assert 501 in owners.get(res_alb['playlist_id'], [])
    assert mb.PENDING_CLAIM_KEY not in owners

    # 2. process_artist（远端分支）带 tg_id 原子登记 owner
    res_art = mb.process_artist('6452', subscribe=True, display_name='Jay', tg_id=502)
    owners = json.loads(owners_file.read_text(encoding='utf-8'))
    assert 502 in owners.get(res_art['playlist_id'], [])

    # 3. reconcile_sub_owners 不再跳过 album- / mbartist- 前缀
    mb._record_pending_sub_claim('mbartist:test', 503, pid='mbartist-abc123')
    monkeypatch.setattr(
        mb,
        'list_subscriptions',
        lambda: [
            {'playlist_id': 'mbartist-abc123', 'platform': 'musicbrainz'},
            {'playlist_id': 'album-orphan99', 'platform': 'album'},
        ],
    )
    rep = mb.reconcile_sub_owners(force=True)
    assert rep['claimed'] == 1
    assert rep['orphans'] == 1
    owners = json.loads(owners_file.read_text(encoding='utf-8'))
    assert 503 in owners.get('mbartist-abc123', [])


def test_l12_lastfm_collect_uses_is_admin_or_config_not_hardcoded_wsdbb72(tmp_path):
    import lastfm_bridge as lb

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER)')
        db.execute("INSERT INTO user VALUES ('admin-u1', 'custom_admin', 1)")
        db.execute('CREATE TABLE scrobbles (id INTEGER, user_id TEXT, media_file_id TEXT, submission_time INTEGER)')
        db.execute('CREATE TABLE media_file (id TEXT, title TEXT, artist TEXT, album TEXT, duration INTEGER)')
        db.execute("INSERT INTO media_file VALUES ('m1', 'Long Song', 'Band', 'Alb', 300)")
        db.execute("INSERT INTO scrobbles VALUES (1, 'admin-u1', 'm1', 1700000100)")

    roon_db = tmp_path / 'roon-sync.sqlite'
    with sqlite3.connect(roon_db) as db:
        db.execute('CREATE TABLE events (track TEXT, payload TEXT, state TEXT)')
        # 只听了 20 秒（< 300/2），应被过滤不进 outbox
        db.execute("INSERT INTO events VALUES ('m1', ?, 'sent')", (json.dumps({'duration': 300, 'listened': 20, 'at': 1700000100}),))

    bridge = lb.Bridge({
        'state_dir': str(tmp_path),
        'nav_db': str(nav_db),
        'lastfm_db': str(tmp_path / 'lastfm.sqlite'),
        'lastfm_api_key': 'k',
        'lastfm_api_secret': 's',
    })
    with bridge.db() as db:
        db.execute("INSERT INTO users(uid,name,session,since,cursor) VALUES ('admin-u1','lfm','enc',1700000000,0)")

    bridge.collect()
    with bridge.db() as db:
        cnt = db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]
    assert cnt == 0


def test_l18_playlist_import_dns_safety_check_caches_and_times_out(monkeypatch):
    import playlist_import as pi

    pi._clear_dns_safety_cache()
    calls = []

    def fake_getaddrinfo(host, port, *a, **kw):
        calls.append((host, port))
        return [(2, 1, 6, '', ('93.184.216.34', port))]

    monkeypatch.setattr(pi.socket, 'getaddrinfo', fake_getaddrinfo)
    assert pi._is_safe_public_url('https://music.163.com/playlist?id=1') is True
    assert pi._is_safe_public_url('https://music.163.com/playlist?id=2') is True
    assert len(calls) == 1

    # 超时场景
    pi._clear_dns_safety_cache()
    monkeypatch.setattr(pi, '_DNS_LOOKUP_TIMEOUT', 0.05)

    def slow_getaddrinfo(host, port, *a, **kw):
        time.sleep(0.3)
        return [(2, 1, 6, '', ('93.184.216.34', port))]

    monkeypatch.setattr(pi.socket, 'getaddrinfo', slow_getaddrinfo)
    assert pi._is_safe_public_url('https://music.163.com/playlist?id=3') is False


def test_l19_lastfm_now_playing_missing_admin_recorded_in_status_errors(tmp_path, monkeypatch):
    import lastfm_bridge as lb

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER)')
        db.execute("INSERT INTO user VALUES ('u1', 'normal', 0)")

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

    monkeypatch.setattr(lb, 'accounts', lambda c: [('u1', 'normal', 'pw1')])
    monkeypatch.setattr(lb.Bridge, 'collect', lambda self: None)
    monkeypatch.setattr(lb.Bridge, 'deliver', lambda self: None)

    lb.run(cfg)
    status = json.loads((tmp_path / 'lastfm-status.json').read_text(encoding='utf-8'))
    assert status.get('errors', {}).get('now_playing') == 'missing_admin_credential'


def test_l20_evicted_event_can_be_requeued_on_rebind(tmp_path):
    import account_service as svc_mod

    cfg = {
        'account_db': str(tmp_path / 'acct.db'),
        'state_dir': str(tmp_path),
        'account_api_secret': 'secret-123456',
    }
    service = svc_mod.AccountService(cfg)
    with service.db() as db:
        db.execute("INSERT INTO events(tg_id, kind, delivered, attempts, next_at) VALUES (99, 'binding_complete', -1, 10, 9999999999)")

    # 重新入队应把 delivered=-1 重置为 0，并可再次被拉取
    with service.db() as db:
        service._enqueue_event(db, 99, 'binding_complete')

    res = service.action(99, 'events', {})
    assert any(e['tg_id'] == 99 and e['kind'] == 'binding_complete' for e in res['events'])


def test_l21_l22_truncated_playlist_sub_failure_does_not_claim_owner_or_fake_success(tmp_path, monkeypatch):
    import musicops_bridge as mb

    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    monkeypatch.setattr(mb, '_last_sub_reconcile', time.time())
    monkeypatch.setattr(mb, 'expand_short_url', lambda u: u)

    def fake_v1(path, payload=None, method=None, timeout=60):
        if path == '/v1/playlists/fetch':
            # 模拟即使响应里带了无关 subscribed 字段，但后续 /v1/subscriptions 失败（如截断歌单未保存）
            return {'id': 'truncated-pl', 'job_id': 'j-trunc', 'track_count': 10, 'name': 'Preview', 'subscribed': True}
        if path == '/v1/subscriptions':
            raise mb.MusicOpsError('PLAYLIST_NOT_FOUND')
        if path == '/v1/playlists/enqueue':
            return {'ok': True, 'report': {'created': []}}
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb.process_playlist('https://music.163.com/playlist?id=123', subscribe=True, tg_id=601)
    assert res['subscribed'] is False
    assert 'PLAYLIST_NOT_FOUND' in res['subscribe_error']
    owners = json.loads(owners_file.read_text(encoding='utf-8'))
    assert 'truncated-pl' not in owners


def test_l23_repo_has_requirements_ci_and_license():
    assert (ROOT / 'requirements.txt').exists()
    assert (ROOT / 'requirements-dev.txt').exists()
    assert (ROOT / '.github' / 'workflows' / 'ci.yml').exists()
    assert (ROOT / 'LICENSE').exists()


def test_1_r16_itunes_artist_releases_paginates_beyond_200(monkeypatch):
    import musicops_bridge as mb

    seen_offsets = []

    class FakeResp:
        def __init__(self, payload):
            self._raw = json.dumps(payload).encode('utf-8')

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=6):
        url = req.full_url if hasattr(req, 'full_url') else str(req)
        if 'country=US' not in url:
            return FakeResp({'results': []})
        if 'offset=0' in url:
            seen_offsets.append(0)
            return FakeResp({
                'results': [
                    {'wrapperType': 'collection', 'artistName': 'BigArtist', 'collectionName': f'Album {i}', 'collectionId': i, 'releaseDate': '2020-01-01'}
                    for i in range(200)
                ]
            })
        if 'offset=200' in url:
            seen_offsets.append(200)
            return FakeResp({
                'results': [
                    {'wrapperType': 'collection', 'artistName': 'BigArtist', 'collectionName': 'Album 201', 'collectionId': 201, 'releaseDate': '2021-01-01'}
                ]
            })
        return FakeResp({'results': []})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    releases = mb._fetch_itunes_artist_releases(artist_name='BigArtist', max_pages=3)
    assert 0 in seen_offsets and 200 in seen_offsets
    assert len(releases) == 201
    assert any(r['title'] == 'Album 201' for r in releases)


def test_sync_single_subscription_preserves_remote_order_and_user_extras(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    remote_tracks = [
        {'title': 'Song A', 'artist': 'Artist A'},
        {'title': 'Song B', 'artist': 'Artist B'},
        {'title': 'Song C', 'artist': 'Artist C'},
    ]
    monkeypatch.setattr(
        pi,
        '_fetch_remote_playlist',
        lambda url: ('netease', 'mock', {'name': 'My Sub', 'tracks': remote_tracks}),
    )
    # 模拟 Song B 刚入库：本地索引中有 s1, s2, s3；但旧歌单只含 [s3, s1, manual-extra]（乱序且缺 s2）。
    monkeypatch.setattr(
        pi,
        '_load_nav_db_index',
        lambda service, uid: {
            'songa': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A', 'album': ''}],
            'songb': [{'id': 's2', 'title': 'Song B', 'artist': 'Artist B', 'album': ''}],
            'songc': [{'id': 's3', 'title': 'Song C', 'artist': 'Artist C', 'album': ''}],
        },
    )

    calls = []

    class FakeClient:
        def __init__(self):
            self.state = ['s3', 's1', 'manual-9']

        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op == 'getPlaylist':
                return {
                    'playlist': {
                        'id': 'pl-1',
                        'name': 'My Sub',
                        'public': False,
                        'entry': [{'id': sid} for sid in self.state],
                    }
                }
            if op == 'createPlaylist':
                self.state = list(kwargs.get('songId') or [])
                return {'playlist': {'id': kwargs.get('playlistId', 'pl-1')}}
            if op == 'updatePlaylist' and kwargs.get('songIdToAdd'):
                self.state = self.state + list(kwargs['songIdToAdd'])
                return {'status': 'ok'}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())

    class DummyService:
        config = {'state_dir': str(tmp_path)}

    res = pi._sync_single_subscription(
        DummyService(),
        {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=1', 'nav_pl_id': 'pl-1', 'name': 'My Sub'},
    )
    assert res['status'] == 'ok'
    assert res['added'] == 1
    assert res['reordered'] is True
    assert res['nav_count'] == 4

    create_calls = [kw for op, kw in calls if op == 'createPlaylist']
    assert len(create_calls) == 1
    assert create_calls[0]['playlistId'] == 'pl-1'
    # 严格按原歌单顺序 s1 -> s2 -> s3 排列，用户额外添加的 manual-9 保留在末尾。
    assert create_calls[0]['songId'] == ['s1', 's2', 's3', 'manual-9']


def test_sync_single_subscription_pure_tail_append_uses_update_playlist(tmp_path, monkeypatch):
    import integrations.playlist_import as pi

    remote_tracks = [
        {'title': 'Song A', 'artist': 'Artist A'},
        {'title': 'Song B', 'artist': 'Artist B'},
    ]
    monkeypatch.setattr(
        pi,
        '_fetch_remote_playlist',
        lambda url: ('netease', 'mock', {'name': 'My Sub', 'tracks': remote_tracks}),
    )
    monkeypatch.setattr(
        pi,
        '_load_nav_db_index',
        lambda service, uid: {
            'songa': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A', 'album': ''}],
            'songb': [{'id': 's2', 'title': 'Song B', 'artist': 'Artist B', 'album': ''}],
        },
    )

    calls = []

    class FakeClient:
        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op == 'getPlaylist':
                return {
                    'playlist': {
                        'id': 'pl-2',
                        'name': 'My Sub',
                        'public': False,
                        'entry': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A'}],
                    }
                }
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())

    class DummyService:
        config = {'state_dir': str(tmp_path)}

    res = pi._sync_single_subscription(
        DummyService(),
        {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=2', 'nav_pl_id': 'pl-2', 'name': 'My Sub'},
    )
    assert res['status'] == 'ok'
    assert res['added'] == 1
    assert res['reordered'] is False
    assert [op for op, _ in calls] == ['getPlaylist', 'updatePlaylist']
    assert calls[1][1]['songIdToAdd'] == ['s2']


def test_sync_single_subscription_reads_existing_playlist_via_nav_db_without_http(tmp_path, monkeypatch):
    import sqlite3
    import integrations.playlist_import as pi

    db_path = tmp_path / 'navidrome.db'
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE user (id TEXT PRIMARY KEY, is_admin INTEGER DEFAULT 0);
        CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
        CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, duration REAL DEFAULT 0, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1);
        CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, public INTEGER DEFAULT 0, owner_id TEXT, rules TEXT DEFAULT '');
        CREATE TABLE playlist_tracks (id INTEGER, playlist_id TEXT, media_file_id TEXT);
        INSERT INTO user (id, is_admin) VALUES ('u1', 1);
        INSERT INTO media_file (id, title, artist, album, missing, library_id) VALUES
            ('s1', 'Song A', 'Artist A', 'Alb A', 0, 1),
            ('s2', 'Song B', 'Artist B', 'Alb B', 0, 1);
        INSERT INTO playlist (id, name, public, owner_id, rules) VALUES ('pl-db', 'DB Sub', 0, 'u1', '');
        INSERT INTO playlist_tracks (id, playlist_id, media_file_id) VALUES (1, 'pl-db', 's2');
        """
    )
    con.commit()
    con.close()

    remote_tracks = [
        {'title': 'Song A', 'artist': 'Artist A'},
        {'title': 'Song B', 'artist': 'Artist B'},
    ]
    monkeypatch.setattr(
        pi,
        '_fetch_remote_playlist',
        lambda url: ('netease', 'mock', {'name': 'DB Sub', 'tracks': remote_tracks}),
    )

    calls = []

    class FakeClient:
        def __init__(self):
            self.state = []

        def call(self, op, **kwargs):
            calls.append((op, kwargs))
            if op == 'getPlaylists':
                raise AssertionError(f'nav_db 可直读时不应调用 HTTP {op}')
            if op == 'getPlaylist':
                # 仅用于重写后的写后校验回读，非歌单查找回退
                return {'playlist': {'id': kwargs.get('id'), 'entry': [{'id': sid} for sid in self.state]}}
            if op == 'createPlaylist':
                self.state = list(kwargs.get('songId') or [])
                return {'playlist': {'id': kwargs.get('playlistId', 'pl-db')}}
            if op == 'updatePlaylist' and kwargs.get('songIdToAdd'):
                self.state = self.state + list(kwargs['songIdToAdd'])
                return {'status': 'ok'}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: FakeClient())

    class DummyService:
        config = {'state_dir': str(tmp_path), 'nav_db': str(db_path)}

    res = pi._sync_single_subscription(
        DummyService(),
        {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=3', 'nav_pl_id': 'pl-db', 'name': 'DB Sub'},
    )
    assert res['status'] == 'ok'
    assert res['added'] == 1
    assert res['reordered'] is True
    assert res['nav_count'] == 2
    assert calls[0][0] == 'createPlaylist'
    assert calls[0][1]['songId'] == ['s1', 's2']


def test_load_nav_db_index_prefers_catalog_map_only_for_full_library_users(tmp_path):
    import json
    import sqlite3
    import integrations.playlist_import as pi

    pi._NAV_DB_INDEX_CACHE.clear()
    db_path = tmp_path / 'navidrome.db'
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE user (id TEXT PRIMARY KEY, is_admin INTEGER DEFAULT 0);
        CREATE TABLE library (id INTEGER PRIMARY KEY);
        CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
        CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, duration REAL DEFAULT 0, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1);
        INSERT INTO library (id) VALUES (1), (2);
        INSERT INTO user (id, is_admin) VALUES ('u-admin', 1), ('u-full', 0), ('u-part', 0);
        INSERT INTO user_library (user_id, library_id) VALUES ('u-full', 1), ('u-full', 2), ('u-part', 1);
        INSERT INTO media_file (id, title, artist, album, missing, library_id) VALUES
            ('sql-1', 'SQL Lib1 Song', 'Art1', 'Alb1', 0, 1),
            ('sql-2', 'SQL Lib2 Song', 'Art2', 'Alb2', 0, 2);
        """
    )
    con.commit()
    con.close()

    (tmp_path / 'catalog-map.json').write_text(
        json.dumps(
            {
                'nav_tracks': {'cat-1': 'p1'},
                'items': {'p1': {'guid': 'local://p1', 'title': 'Catalog Fast Song', 'artist': 'Fast Artist'}},
            }
        ),
        encoding='utf-8',
    )

    class DummyService:
        config = {'state_dir': str(tmp_path), 'nav_db': str(db_path)}

    idx_admin = pi._load_nav_db_index(DummyService(), 'u-admin')
    assert 'catalogfastsong' in idx_admin
    assert 'sqllib1song' not in idx_admin

    idx_full = pi._load_nav_db_index(DummyService(), 'u-full')
    assert 'catalogfastsong' in idx_full

    # 仅拥有部分曲库权限的用户不得越权读取 catalog-map，必须回退 SQLite 按 library_id 过滤。
    idx_part = pi._load_nav_db_index(DummyService(), 'u-part')
    assert 'sqllib1song' in idx_part
    assert 'sqllib2song' not in idx_part
    assert 'catalogfastsong' not in idx_part


