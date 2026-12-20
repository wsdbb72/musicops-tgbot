"""2026-12-17 tgbot 审阅问题回归测试（Issue1 #1-#8 + Issue2 #1-#5 + 补充 #14）。"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None)


def _account_ui(tmp_path):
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
    return ui, state, sent, tg_calls


# Issue1 #1: 兜底保存 ASCII 唯一名 + 汽水远端订阅参数
def test_issue1_1_fallback_save_ascii_name_and_qishui_remote_subscription(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    payloads = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        payloads.append((path, dict(payload or {})))
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-1', 'name': payload.get('name')}}
        return {'ok': True, 'report': {'created': ['a']}}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb._save_and_enqueue_lines(
        '华语精选', ['A - B'], 'qishui', True, 6, tg_id=42,
        remote_id='751234', subscribe_remote=True,
    )
    save_payload = next(p for path, p in payloads if path == '/v1/playlists')
    assert '华语精选' in save_payload['name']
    suffix = save_payload['name'][save_payload['name'].rfind('[') + 1:save_payload['name'].rfind(']')]
    assert suffix.isascii() and all(ch.isalnum() or ch in '-_' for ch in suffix)
    sub_payload = next(p for path, p in payloads if path == '/v1/subscriptions')
    assert sub_payload['platform'] == 'qishui'
    assert sub_payload['remote_id'] == '751234'
    assert res['playlist_id'] == 'pl-1'

    # 不同远端 ID 的同名歌单必须得到不同保存名，Deezer/Qobuz 静态订阅不传远端平台参数
    payloads.clear()
    mb._save_and_enqueue_lines(
        '同名歌单', ['A - B'], 'deezer', True, 6, tg_id=43,
        remote_id='deezer-1',
    )
    mb._save_and_enqueue_lines(
        '同名歌单', ['A - B'], 'deezer', True, 6, tg_id=43,
        remote_id='deezer-2',
    )
    save_names = [p['name'] for path, p in payloads if path == '/v1/playlists']
    assert len(set(save_names)) == 2 and all('同名歌单' in n for n in save_names)
    assert all(n[n.rfind('[') + 1:n.rfind(']')].isascii() for n in save_names)
    sub_payloads = [p for path, p in payloads if path == '/v1/subscriptions']
    assert len(sub_payloads) == 2
    assert all('platform' not in p and 'remote_id' not in p for p in sub_payloads)


# Issue1 #2: 每日推荐按 user_library 过滤
def _make_daily_nav_db(path):
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER);
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, bit_rate REAL DEFAULT 0);
            CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
            CREATE TABLE annotation (user_id TEXT, item_id TEXT, item_type TEXT, starred INTEGER DEFAULT 0, play_count INTEGER DEFAULT 0, play_date INTEGER DEFAULT 0);
            INSERT INTO user VALUES ('admin', 'admin', 1);
            INSERT INTO user VALUES ('u2', 'bob', 0);
            INSERT INTO user_library VALUES ('u2', 1);
            INSERT INTO media_file (id, title, artist, album, missing, library_id) VALUES ('s1', 'Track 1', 'Artist 1', 'Album 1', 0, 1);
            INSERT INTO media_file (id, title, artist, album, missing, library_id) VALUES ('s2', 'Track 2', 'Artist 2', 'Album 2', 0, 2);
            """
        )


def test_issue1_2_daily_permissions_filter(tmp_path):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    _make_daily_nav_db(nav_db)
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir), 'nav_url': 'http://127.0.0.1:4533'}

    assert daily_mod._allowed_media_ids(cfg, 'admin') is None
    assert daily_mod._allowed_media_ids(cfg, 'u2') == {'s1'}

    seeds_u2, _history, _personalized = daily_mod.seeds_for(cfg, 'u2', '2026-12-17')
    assert seeds_u2 == ['s1']
    seeds_admin, _history, _personalized = daily_mod.seeds_for(cfg, 'admin', '2026-12-17')
    assert set(seeds_admin) == {'s1', 's2'}

    # LastFM 初始化按 allowed_ids 过滤索引
    lf = daily_mod.LastFM({**cfg, 'lastfm_api_key': 'k'}, 'bob', 'pw', allowed_ids={'s1'})
    assert set(lf.by_id) == {'s1'}
    assert all(song['id'] == 's1' for songs in lf.by_name.values() for song in songs)
    assert lf.resolve([{'name': 'Track 2', 'artist': {'name': 'Artist 2'}}]) == []

    # run() 候选与冷启动结果同样按权限过滤
    create_calls = []

    class FakeClient:
        def __init__(self, url, username, password):
            pass

        def call(self, endpoint, **kw):
            if endpoint == 'getPlaylists':
                return {'playlists': {'playlist': []}}
            if endpoint == 'createPlaylist':
                create_calls.append(kw)
                return {'playlist': {'id': 'pl-new'}}
            if endpoint == 'getPlaylist':
                return {'playlist': {'id': kw['id'], 'public': False, 'owner': 'bob', 'entry': []}}
            return {}

    class FakeLastFM:
        def __init__(self, *a, **kw):
            pass

        def similar(self, seed):
            return []

        def artist_recommendations(self, seed):
            return []

        def cold_start(self, uid, day):
            return [
                {'id': 's1', 'title': 'Track 1', 'artist': 'Artist 1', 'album': 'Album 1'},
                {'id': 's2', 'title': 'Track 2', 'artist': 'Artist 2', 'album': 'Album 2'},
            ]

    monkeypatch_accounts = [('u2', 'bob', 'pw')]
    import daily as dm
    orig_accounts, orig_client, orig_lastfm, orig_seeds = dm.accounts, dm.Client, dm.LastFM, dm.seeds_for
    dm.accounts = lambda c: monkeypatch_accounts
    dm.Client = FakeClient
    dm.LastFM = FakeLastFM
    dm.seeds_for = lambda *a, **kw: ([], {}, False)
    try:
        dm.run(cfg)
    finally:
        dm.accounts, dm.Client, dm.LastFM, dm.seeds_for = orig_accounts, orig_client, orig_lastfm, orig_seeds
    assert create_calls and create_calls[0]['songId'] == ['s1']


# Issue1 #3: tombstone 遇斜杠命令清理，后续正常文本不被吞
def test_issue1_3_tombstone_slash_command_clears_tombstone(tmp_path):
    ui, state, sent, tg_calls = _account_ui(tmp_path)
    uid = 881
    ui.flow(uid, 'login_password', username='alice')
    msg = lambda text: {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}
    assert ui.handle_message(msg('/cancel')) is True
    assert state.get('flow:' + str(uid))['step'] == 'closed'
    assert ui.handle_message(msg('/song alice,bob')) is False
    assert state.get('flow:' + str(uid)) is None
    assert ui.handle_message(msg('歌手,歌名')) is False


# Issue1 #4: 覆盖歌单 getPlaylist 失败中止 + 权限/公开/智能校验
def _prepare_overwrite_store(pi, svc, key='k1'):
    path = pi.store_path(svc, uid='u1')
    path.parent.mkdir(parents=True, exist_ok=True)
    skey = pi.session_key('u1', key)
    path.write_text(json.dumps({
        'u1': {key: {'nav_id': 'old-pl', 'name': 'Old'}},
        '_pending': {skey: {'name': 'New', 'matched': ['s1', 's2'], 'at': 1}},
    }), encoding='utf-8')


def test_issue1_4_overwrite_aborts_when_getplaylist_fails_or_unsafe(tmp_path, monkeypatch):
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)

    # getPlaylist 临时失败：中止覆盖，不调用 createPlaylist
    _prepare_overwrite_store(pi, svc, 'k1')
    calls = []

    class FailClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                raise RuntimeError('timeout')
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: FailClient())
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'temporary'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)

    # 公开/智能/他人歌单禁止覆盖
    for pl_extra in (
        {'public': True},
        {'isSmart': True},
        {'rules': 'foo'},
        {'owner': 'other-user'},
    ):
        key = 'k_' + str(abs(hash(str(pl_extra))))
        _prepare_overwrite_store(pi, svc, key)
        bad_calls = []

        class BadClient:
            def call(self, ep, **kw):
                bad_calls.append((ep, kw))
                if ep == 'getPlaylist':
                    return {'playlist': {'id': 'old-pl', 'name': 'Old', 'entry': [], **pl_extra}}
                return {}

        monkeypatch.setattr(pi, 'client_for', lambda s, uid: BadClient())
        with pytest.raises(pi.AccountError) as exc2:
            pi.apply_stage(svc, 'u1', key, mode='overwrite', skip_auto_fill=True)
        assert exc2.value.code == 'forbidden'
        assert not any(ep == 'createPlaylist' for ep, _ in bad_calls)


# Issue1 #5: account_service.integration_lock 无 fcntl（Windows）兜底
def test_issue1_5_account_service_integration_lock_windows_fallback(tmp_path, monkeypatch):
    import account_service as ac
    import playlist_import as pi

    monkeypatch.setattr(pi, 'fcntl', None)
    monkeypatch.setitem(sys.modules, 'job_lock', None)
    dummy = types.SimpleNamespace(config={'state_dir': str(tmp_path)})

    with ac.AccountService.integration_lock(dummy) as acquired:
        assert acquired is True
        results = []

        def _try():
            with ac.AccountService.integration_lock(dummy) as got:
                results.append(got)

        worker = threading.Thread(target=_try)
        worker.start()
        worker.join()
        assert results == [False]
    with ac.AccountService.integration_lock(dummy) as acquired2:
        assert acquired2 is True


# Issue1 #6: 管理员用户名与域名硬编码
def test_issue1_6_no_hardcoded_admin_and_public_urls(tmp_path, monkeypatch):
    import account_service as ac
    import account_extras as ae

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER)')
        db.execute("INSERT INTO user VALUES ('id1', 'boss', 1)")
        db.execute("INSERT INTO user VALUES ('id2', 'other', 1)")
        db.execute("INSERT INTO user VALUES ('id3', 'normal', 0)")
    captured = []
    monkeypatch.setattr(ac, 'nav_credentials', lambda cfg: [('id2', 'other', 'pw2'), ('id1', 'boss', 'pw1'), ('id3', 'normal', 'pw3')])

    def fake_request_json(url, method='GET', data=None, headers=None, form=False):
        captured.append(data)
        return {'token': 'tok'}

    monkeypatch.setattr(ac, 'request_json', fake_request_json)
    cfg = {'nav_db': str(nav_db), 'nav_url': 'http://127.0.0.1:4533', 'admin_username': 'boss'}
    gw = ac.Gateway(cfg)
    assert gw.admin_token() == 'tok'
    assert captured[-1]['username'] == 'boss' and captured[-1]['password'] == 'pw1'
    assert 'wsdbb72' not in (ROOT / 'integrations' / 'account_service.py').read_text(encoding='utf-8')

    # account_extras /find 链接从 config 读取，缺省按 nav_url/plex_url 推导
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'catalog-map.json').write_text(json.dumps({
        'nav_tracks': {'s1': 'p1'}, 'items': {'p1': {'guid': 'g1'}},
    }), encoding='utf-8')
    monkeypatch.setattr(ae, 'account_for', lambda cfg, uid: (uid, 'bob', 'pw'))

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def call(self, ep, **kw):
            return {'searchResult3': {'song': [{'id': 's1', 'title': 'T', 'artist': 'A', 'album': 'Al', 'albumId': 'al1'}]}}

    monkeypatch.setattr(ae, 'Client', FakeClient)
    svc = types.SimpleNamespace(
        config={
            'state_dir': str(state_dir),
            'nav_url': 'http://nav.local:4533',
            'plex_url': 'http://plex.local:32400',
        },
        status=lambda tg, validate=False: {'ok': True, 'navi': {'bound': True}},
        row=lambda tg: {'nav_id': 'u1'},
        gateway=types.SimpleNamespace(machine=lambda: 'machine-1'),
    )
    out = ae.dispatch(svc, 1, 'find', {'query': 'x'})
    links = out['songs'][0]['links']
    assert links['navi'] == 'http://nav.local:4533/app/#/album/al1/show'
    assert links['plex'].startswith('http://plex.local:32400/web/index.html#!/server/machine-1/')
    svc.config.update(nav_public_url='https://music.example.com/', plex_public_url='https://plex.example.com/')
    out2 = ae.dispatch(svc, 1, 'find', {'query': 'x'})
    links2 = out2['songs'][0]['links']
    assert links2['navi'].startswith('https://music.example.com/app/#/album/')
    assert links2['plex'].startswith('https://plex.example.com/web/index.html')
    assert 'julao.de' not in (ROOT / 'account_extras.py').read_text(encoding='utf-8')


# Issue1 #7: 扫码/Cookie 死链路清理并降级为网页端登录提示
def test_issue1_7_dead_qr_login_degrades_to_web_login(tmp_path, monkeypatch):
    import bot_accounts as ba
    import playlist_import as pi

    # 旧客户端调用 qr_* / save_cookie stage 得到明确不可用错误
    svc = types.SimpleNamespace(row=lambda tg: {'nav_id': 'u1'})
    for stage in ('qr_create', 'qr_poll', 'save_cookie'):
        with pytest.raises(pi.AccountError) as exc:
            pi.handle(svc, 1, {'stage': stage, 'platform': 'netease'})
        assert exc.value.code == 'unsupported' and '网页端' in exc.value.message

    # 解析私有歌单只返回 login_required，不再出现 need_login 死码
    def fake_fetch(url, error_holder=None):
        if isinstance(error_holder, list):
            error_holder.append('401 unauthorized 请登录')
        return 'netease', url, None

    monkeypatch.setattr(pi, '_fetch_remote_playlist', fake_fetch)
    with pytest.raises(pi.AccountError) as exc2:
        pi.parse_stage(svc, 'u1', 'https://music.163.com/playlist?id=1')
    assert exc2.value.code == 'login_required' and '网页端' in exc2.value.message

    # Bot 收到 need_login 降级码时仍只提示网页端登录
    sent, calls = [], []

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append(data)
            if data.get('stage') == 'parse':
                return {'ok': False, 'code': 'need_login:netease', 'message': '需要登录'}
            return {'ok': True}

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    ui = ba.AccountUI(lambda uid, text, **kw: sent.append(text), lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    ui.start_import(1001, 'https://music.163.com/playlist?id=1')
    assert any('网页端' in text for text in sent)
    assert not any(d.get('stage') in ('qr_create', 'qr_poll', 'save_cookie') for d in calls)


# Issue1 #8: pl| 按钮防重 + 成功后清键盘
def test_issue1_8_playlist_import_callback_dedupe_and_keyboard_clear(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    sent, tg_calls, calls = [], [], []

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append((action, dict(data)))
            if data.get('stage') == 'apply':
                return {'ok': True, 'name': 'N', 'count': 2, 'mode': 'new'}
            return {'ok': True}

    ui = ba.AccountUI(lambda *a, **k: sent.append(a), lambda *a, **k: tg_calls.append((a, k)), 'bot', '', state=state, client=DummyClient())
    cq = lambda cid: {'id': cid, 'data': 'acct:pl|new|keyA', 'from': {'id': 6001},
                      'message': {'chat': {'id': 6001, 'type': 'private'}, 'message_id': 77}}
    assert ui.handle_callback(cq('cb1')) is True
    assert len([c for c in calls if c[1].get('stage') == 'apply']) == 1
    assert any(a and a[0] == 'editMessageReplyMarkup' and k.get('message_id') == 77 for a, k in tg_calls)
    assert ui.handle_callback(cq('cb2')) is True
    assert len([c for c in calls if c[1].get('stage') == 'apply']) == 1
    assert any('请勿重复点击' in str(a[1]) for a in sent)


# Issue2 #1: catalog-map 共享缓存按 mtime_ns/size 失效
def test_issue2_1_catalog_map_cached_shared_and_invalidated(tmp_path):
    import playlist_import as pi

    pi._CATALOG_MAP_CACHE.pop(str((tmp_path / 'catalog-map.json').resolve()), None)
    path = tmp_path / 'catalog-map.json'
    path.write_text(json.dumps({'nav_tracks': {'s1': 'p1'}, 'items': {'p1': {'guid': 'g1'}}}), encoding='utf-8')
    d1 = pi.load_catalog_map_cached(str(tmp_path))
    d2 = pi.load_catalog_map_cached(str(tmp_path))
    assert d1 == d2 and d1['nav_tracks']['s1'] == 'p1'
    # 返回浅拷贝，调用方修改顶层字段不污染缓存
    d1['injected'] = True
    assert 'injected' not in pi.load_catalog_map_cached(str(tmp_path))

    st = path.stat()
    path.write_text(json.dumps({'nav_tracks': {'s1': 'p2'}, 'items': {'p2': {'guid': 'g2'}}}), encoding='utf-8')
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    d3 = pi.load_catalog_map_cached(str(tmp_path))
    assert d3 != d2 and d3['nav_tracks']['s1'] == 'p2'

    out, removed = pi.dedupe_by_plex({'state_dir': str(tmp_path)}, ['s1', 's2'])
    assert out == ['s1', 's2'] and removed == 0


# Issue2 #2 + #14: Qobuz 直下流式落盘、统一 _resolve_base_url、并发信号量、Telegram 上传流式
def test_issue2_2_qobuz_streaming_base_url_fallback_and_semaphore(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setenv('MUSICOPS_URL', 'http://qdl.local:9999')
    monkeypatch.setenv('MUSICOPS_TOKEN', 'tok')
    monkeypatch.setattr(mb, '_read_tg_bot_token', lambda: 'tok')
    monkeypatch.setattr(mb, '_send_tg_text', lambda chat_id, text: True)
    sent_files = []

    def fake_send(chat_id, path, title, performer, caption=''):
        sent_files.append((Path(path).read_bytes(), caption, title, performer))
        return True

    real_send_audio = mb._send_tg_audio_file
    monkeypatch.setattr(mb, '_send_tg_audio_file', fake_send)

    class FakeHeaders(dict):
        def get(self, key, default=None):
            for k, v in self.items():
                if str(k).lower() == str(key).lower():
                    return v
            return default

    class Resp:
        def __init__(self, headers, chunks):
            self.headers = FakeHeaders(headers)
            self._chunks = list(chunks)

        def read(self, n=-1):
            if not self._chunks:
                return b''
            if n and n > 0:
                return self._chunks.pop(0)
            out = b''.join(self._chunks)
            self._chunks = []
            return out

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    requested = []

    def fake_urlopen(req, timeout=120):
        url = getattr(req, 'full_url', req)
        requested.append(url)
        if 'format_id=27' in url:
            return Resp({'Content-Type': 'audio/flac', 'Content-Length': str(60 * 1024 * 1024)}, [])
        return Resp({'Content-Type': 'audio/flac', 'Content-Length': '8', 'X-MusicOps-Bit-Depth': '16'}, [b'FLAC', b'DATA'])

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)

    class SyncThread:
        def __init__(self, target=None, daemon=True):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr(mb.threading, 'Thread', SyncThread)
    res = mb.qobuz_direct_send_async(99, 'tid', 'Title', 'Artist')
    assert res.get('queued') is True
    assert requested and requested[0].startswith('http://qdl.local:9999/v1/qobuz/direct-download?')
    assert any('format_id=27' in u for u in requested) and any('format_id=6' in u for u in requested)
    assert sent_files and sent_files[0][0] == b'FLACDATA'
    assert '16bit' in sent_files[0][1]

    # 并发信号量满时快速失败
    sem = threading.BoundedSemaphore(1)
    sem.acquire()
    monkeypatch.setattr(mb, '_QDL_SEM', sem)
    try:
        with pytest.raises(mb.MusicOpsError) as exc:
            mb.qobuz_direct_send_async(99, 'tid2', 'T', 'A')
        assert '任务较多' in str(exc.value)
    finally:
        sem.release()

    # _send_tg_audio_file 使用磁盘临时文件流式上传，不再整文件驻留内存
    audio = tmp_path / 'a.flac'
    audio.write_bytes(b'FLACDATA')
    body_seen = []

    def fake_tg_urlopen(req, timeout=120):
        body_seen.append((req.data.read(), req.get_header('Content-length')))
        return Resp({}, [json.dumps({'ok': True}).encode()])

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_tg_urlopen)
    assert real_send_audio(1, str(audio), 'T', 'A') is True
    body, clen = body_seen[0]
    assert b'FLACDATA' in body and int(clen) == len(body) and len(body) > 8


# Issue2 #3: Deezer 详情并发 + _mb_get 节流/缓存/失败退避
def test_issue2_3_deezer_parallel_and_mb_throttle_cache_backoff(tmp_path, monkeypatch):
    import musicops_bridge as mb

    class Resp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=15):
        url = getattr(req, 'full_url', req)
        if 'itunes.apple.com' in url:
            return Resp({'results': []})
        if 'api.deezer.com/search/album' in url:
            return Resp({'data': [
                {'id': str(i), 'title': f'Album {i}', 'artist': {'name': 'Art'}, 'nb_tracks': 10}
                for i in range(4)
            ]})
        if 'api.deezer.com/album/' in url:
            time.sleep(0.2)
            return Resp({'release_date': '2020-01-01'})
        if 'musicbrainz.org' in url:
            return Resp({'releases': []})
        raise AssertionError(url)

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    began = time.monotonic()
    albums = mb.search_albums('Art', 'Album', limit=6)
    elapsed = time.monotonic() - began
    assert len([a for a in albums if a.get('mbid', '').startswith('deezer-')]) == 4
    assert any(a.get('year') == '2020' for a in albums)
    assert elapsed < 0.6  # 串行 4×0.2s 会超过 0.8s

    # 缓存命中：同一查询只请求一次
    calls = []

    def cache_urlopen(req, timeout=15):
        calls.append(getattr(req, 'full_url', req))
        return Resp({'releases': [{'id': 'r1'}]})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', cache_urlopen)
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    out1 = mb._mb_get('release/', {'query': 'x'})
    out2 = mb._mb_get('release/', {'query': 'x'})
    assert out1 == out2 and len(calls) == 1

    # 节流：紧跟上一次请求需要等待最小间隔
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.05)
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', time.monotonic())
    began2 = time.monotonic()
    mb._mb_get('release/', {'query': 'y'})
    assert time.monotonic() - began2 >= 0.03

    # 失败退避：首次失败后立即第二次不再真正发请求
    fail_calls = []

    def fail_urlopen(req, timeout=15):
        fail_calls.append(1)
        raise urllib.error.URLError('down')

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fail_urlopen)
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_RETRY_DELAYS', (0.0, 0.0, 0.0))
    with pytest.raises(mb.MusicOpsError):
        mb._mb_get('release/', {'query': 'z'})
    with pytest.raises(mb.MusicOpsError):
        mb._mb_get('release/', {'query': 'z'})
    assert len(fail_calls) == 4


# Issue2 #4: Last.fm 限流跨实例共享
def test_issue2_4_lastfm_api_rate_limit_shared_across_instances(monkeypatch):
    import lastfm_bridge as lb

    monkeypatch.setattr(lb.urllib.request, 'urlopen', lambda req, timeout=20: io.BytesIO(b'{"ok":1}'))
    monkeypatch.setattr(lb, '_API_LAST_REQUEST', 0.0)
    b1 = object.__new__(lb.Bridge)
    b1.config = {'lastfm_api_key': 'k', 'lastfm_shared_secret': 's'}
    b2 = object.__new__(lb.Bridge)
    b2.config = {'lastfm_api_key': 'k', 'lastfm_shared_secret': 's'}
    assert b1.api('user.getInfo') == {'ok': 1}
    lb._API_LAST_REQUEST = time.monotonic()
    began = time.monotonic()
    assert b2.api('user.getInfo') == {'ok': 1}
    assert time.monotonic() - began >= 0.3


# Issue2 #5: State.cleanup 清理过期 flow:% 但保留最近 1 小时 closed tombstone
def test_issue2_5_state_cleanup_flow_tombstones(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    now = time.time()
    state.put('temp:expired', 'x', ttl=-7200)
    state.put('flow:1', {'step': 'login_password', 'until': now + 900}, ttl=900)
    state.put('flow:2', {'step': 'sub_playlist', 'until': now - 7200}, ttl=-7200)
    state.put('flow:3', {'step': 'closed', 'prev_step': 'login_password', 'until': now - 30}, ttl=-30)
    state.put('flow:4', {'step': 'closed', 'prev_step': 'login_password', 'until': now - 7200}, ttl=-7200)
    state.cleanup()
    assert state.get('temp:expired', allow_expired=True) is None
    assert state.get('flow:1') is not None
    assert state.get('flow:2', allow_expired=True) is None
    assert state.get('flow:3', allow_expired=True) is not None
    assert state.get('flow:4', allow_expired=True) is None


# Issue1 #14: /download 去抖 + sub:qdl_pick 防重与清键盘
def test_issue1_14_download_debounce_and_qdl_pick_dedupe(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    sent, tg_calls, calls = [], [], []

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append((action, dict(data)))
            if action == 'musicops_sub' and data.get('op') == 'qobuz_search':
                return {'ok': True, 'items': [
                    {'id': 't1', 'title': 'Song', 'artist': 'Art', 'album': 'Al', 'bit_depth': 24, 'sample_rate': 96},
                ]}
            return {'ok': True}

    ui = ba.AccountUI(lambda *a, **k: sent.append(a), lambda *a, **k: tg_calls.append((a, k)), 'bot', '', state=state, client=DummyClient())
    msg = lambda uid, text: {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}
    assert ui.handle_message(msg(7001, '/download Art Song')) is True
    assert ui.handle_message(msg(7001, '/download Art Song')) is True
    searches = [c for c in calls if c[1].get('op') == 'qobuz_search']
    assert len(searches) == 1
    assert any('还在处理中' in str(a[1]) for a in sent)

    # 多次点击同一直下候选按钮只提交一次并清空键盘
    base_dl = len([c for c in calls if c[1].get('op') == 'qobuz_dl'])
    state.put('qdl-cands:7002:b1', [
        {'id': 't1', 'title': 'Song', 'artist': 'Art', 'album': 'Al', 'bit_depth': 24, 'sample_rate': 96},
    ], ttl=3600)
    cq = lambda cid: {'id': cid, 'data': 'acct:sub:qdl_pick:0:b1', 'from': {'id': 7002},
                      'message': {'chat': {'id': 7002, 'type': 'private'}, 'message_id': 88,
                                  'reply_markup': {'inline_keyboard': [[{'text': '直下', 'callback_data': 'acct:sub:qdl_pick:0:b1'}]]}}}
    assert ui.handle_callback(cq('cb1')) is True
    assert len([c for c in calls if c[1].get('op') == 'qobuz_dl']) == base_dl + 1
    assert any(a and a[0] == 'editMessageReplyMarkup' and k.get('message_id') == 88 for a, k in tg_calls)
    assert ui.handle_callback(cq('cb2')) is True
    assert len([c for c in calls if c[1].get('op') == 'qobuz_dl']) == base_dl + 1
    assert any('请勿重复点击' in str(a[1]) for a in sent)
