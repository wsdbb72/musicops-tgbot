"""2026-12-17 第二轮复核问题回归测试（H1-H3 / M1-M5 / L1-L7）。"""
import json
import sqlite3
import sys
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


def _account_ui(tmp_path, client=None):
    import bot_accounts as ba

    sent, tg_calls = [], []
    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))

    class DummyClient:
        def call(self, uid, action, **data):
            return {'ok': True}

    ui = ba.AccountUI(
        lambda *a, **k: sent.append(a),
        lambda *a, **k: tg_calls.append((a, k)),
        'bot', '', state=state, client=client or DummyClient(),
    )
    return ui, state, sent, tg_calls


# ── H1: 覆盖歌单 owner 用用户名比对 + nav_db 校验 ───────────────────────────
def _nav_db_with_user_and_playlist(path, *, owner_name='alice', playlist_owner='u1', public=0, rules=''):
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER DEFAULT 0);
            CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, public INTEGER DEFAULT 0, owner_id TEXT, rules TEXT DEFAULT '');
            """
        )
        db.execute("INSERT INTO user VALUES ('u1', ?, 0)", (owner_name,))
        db.execute("INSERT INTO playlist VALUES ('old-pl', 'Old', ?, ?, ?)", (public, playlist_owner, rules))


def _prepare_overwrite_store(pi, svc, key='k1'):
    path = pi.store_path(svc, uid='u1')
    path.parent.mkdir(parents=True, exist_ok=True)
    skey = pi.session_key('u1', key)
    path.write_text(json.dumps({
        'u1': {key: {'nav_id': 'old-pl', 'name': 'Old'}},
        '_pending': {skey: {'name': 'New', 'matched': ['s1', 's2'], 'at': 1}},
    }), encoding='utf-8')


def test_h1_apply_stage_compares_subsanic_owner_username(tmp_path, monkeypatch):
    import playlist_import as pi

    nav_db = tmp_path / 'nav.db'
    _nav_db_with_user_and_playlist(nav_db)
    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)

    calls = []

    class FakeClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                if kw['id'] == 'old-pl':
                    return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'alice',
                                         'public': False, 'songCount': 1, 'entry': [{'id': 'orig-1'}]}}
                return {'playlist': {'id': kw['id'], 'name': 'New', 'owner': 'alice',
                                     'public': False, 'entry': [{'id': 's1'}, {'id': 's2'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': kw.get('playlistId') or 'new-pl'}}
            return {'ok': True}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: FakeClient())
    _prepare_overwrite_store(pi, svc, 'k1')
    res = pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert res['mode'] == 'overwrite'
    assert any(ep == 'createPlaylist' and kw.get('playlistId') == 'old-pl' for ep, kw in calls)

    # 反例：owner 是别人的用户名
    _prepare_overwrite_store(pi, svc, 'k2')

    class OtherOwnerClient(FakeClient):
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist' and kw['id'] == 'old-pl':
                return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'bob',
                                     'public': False, 'entry': []}}
            return super().call(ep, **kw)

    calls.clear()
    monkeypatch.setattr(pi, 'client_for', lambda s, uid: OtherOwnerClient())
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc, 'u1', 'k2', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'forbidden'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)


# ── H2: daily 先算最终 allowed_ids 再过滤 seeds；LastFM 缺失 seed 安全返回 ──
def test_h2_daily_plex_intersection_filters_seeds_and_lastfm_safe_missing(tmp_path, monkeypatch):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER DEFAULT 0);
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, bit_rate REAL DEFAULT 0);
            CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
            CREATE TABLE annotation (user_id TEXT, item_id TEXT, item_type TEXT, starred INTEGER DEFAULT 0, play_count INTEGER DEFAULT 0, play_date INTEGER DEFAULT 0);
            INSERT INTO user VALUES ('u2', 'bob', 0);
            INSERT INTO user_library VALUES ('u2', 1);
            INSERT INTO media_file (id, title, artist, album, missing, library_id) VALUES ('s1', 'Track 1', 'Artist 1', 'Album 1', 0, 1);
            """
        )
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    # catalog-map 映射里没有 s1，绑定 Plex 后 allowed_ids 变为空集
    (state_dir / 'catalog-map.json').write_text(json.dumps({
        'nav_tracks': {'other-song': 'p1'}, 'items': {'p1': {'title': 'Other', 'artist': 'X'}},
    }), encoding='utf-8')
    (state_dir / 'plex-bindings.json').write_text(json.dumps(['u2']), encoding='utf-8')
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir), 'nav_url': 'http://127.0.0.1:4533',
           'lastfm_api_key': 'k', 'trigger_daily': False}

    lf = daily_mod.LastFM(cfg, 'bob', 'pw', allowed_ids=set())
    assert lf.similar('missing-seed') == []
    assert lf.artist_recommendations('missing-seed') == []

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

    orig = (daily_mod.accounts, daily_mod.Client, daily_mod.seeds_for, daily_mod.LastFM.fetch)
    daily_mod.accounts = lambda c: [('u2', 'bob', 'pw')]
    daily_mod.Client = FakeClient
    daily_mod.seeds_for = lambda *a, **kw: (['s1'], {}, False)
    daily_mod.LastFM.fetch = lambda self, method, **parameters: {}
    try:
        report = daily_mod.run(cfg)
    finally:
        daily_mod.accounts, daily_mod.Client, daily_mod.seeds_for, daily_mod.LastFM.fetch = orig
    result = next(r for r in report['results'] if r['user_id'] == 'u2')
    assert result['status'] != 'failed'
    assert not create_calls


# ── H3: Activity 不硬编码个人 chat_id，支持负数群组 ID ──────────────────────
def test_h3_activity_admin_chat_no_hardcoded_default_and_negative_group(tmp_path, monkeypatch):
    from integrations.activity import Activity

    monkeypatch.delenv('ADMIN_TG_ID', raising=False)
    act = Activity({'state_dir': str(tmp_path)})
    assert act.admin_chat() == 0
    assert '5097154800' not in (ROOT / 'integrations' / 'activity.py').read_text(encoding='utf-8')
    act.alert('no-admin', 'boom')
    act.recovered('no-admin', 'boom', notify=False)
    with act.db() as db:
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0

    # 负数群组 chat_id 合法
    act2 = Activity({'state_dir': str(tmp_path / 'g'), 'admin_tg_ids': '-1001234567'})
    assert act2.admin_chat() == -1001234567
    act2.alert('group-alert', 'boom')
    with act2.db() as db:
        chat = db.execute("SELECT chat FROM deliveries WHERE id LIKE 'alert:group-alert:%'").fetchone()[0]
    assert chat == -1001234567

    # 生产通过 env ADMIN_TG_ID 提供个人 chat_id 时正常工作
    monkeypatch.setenv('ADMIN_TG_ID', '5097154800')
    act3 = Activity({'state_dir': str(tmp_path / 'env')})
    assert act3.admin_chat() == 5097154800
    act3.alert('env-alert', 'boom')
    with act3.db() as db:
        chat = db.execute("SELECT chat FROM deliveries WHERE id LIKE 'alert:env-alert:%'").fetchone()[0]
    assert chat == 5097154800


# ── M1: 任意斜杠命令清 tombstone；tombstone 内链接启动导入也清 ─────────────
def test_m1_slash_command_clears_tombstone_before_whitelist(tmp_path):
    ui, state, sent, tg_calls = _account_ui(tmp_path)
    uid = 910
    msg = lambda text: {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}
    ui.flow(uid, 'login_password', username='alice')
    assert ui.handle_message(msg('/cancel')) is True
    assert state.get('flow:' + str(uid))['step'] == 'closed'
    assert ui.handle_message(msg('/status')) is True
    assert state.get('flow:' + str(uid)) is None
    assert ui.handle_message(msg('歌手,歌名')) is False

    # tombstone 内发送歌单链接启动导入后也清理 tombstone
    ui.flow(uid, 'login_password', username='alice')
    assert ui.handle_message(msg('/cancel')) is True
    started = []
    ui.start_import = lambda u, url: started.append((u, url))
    assert ui.handle_message(msg('https://music.163.com/playlist?id=12345')) is True
    assert started and state.get('flow:' + str(uid)) is None


# ── M2: State.cleanup 处理 expires=0/NULL 与脏 until ────────────────────────
def test_m2_state_cleanup_legacy_flow_rows_and_dirty_until(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    now = time.time()
    with state.db() as db:
        rows = [
            ('flow:1', json.dumps({'step': 'direct_dl', 'until': now - 10}), 0),
            ('flow:2', json.dumps({'step': 'sub_playlist', 'until': now + 900}), None),
            ('flow:3', json.dumps({'step': 'closed', 'prev_step': 'login_password', 'until': now - 30}), 0),
            ('flow:4', json.dumps({'step': 'closed', 'prev_step': 'login_password', 'until': now - 7200}), 0),
            ('flow:5', json.dumps({'step': 'login_password', 'until': 'bad-value'}), now + 100),
            ('flow:6', 'not-json', 0),
        ]
        for key, raw, exp in rows:
            db.execute('INSERT INTO kv VALUES(?,?,?)', (key, raw, exp))
    state.cleanup()
    keys = []
    with state.db() as db:
        keys = [r[0] for r in db.execute("SELECT key FROM kv WHERE key LIKE 'flow:%' ORDER BY key")]
    assert keys == ['flow:2', 'flow:3', 'flow:5']


# ── M3: 保存名展示友好 + ASCII 唯一后缀 ────────────────────────────────────
def test_m3_save_name_friendly_display_and_unique_ascii_suffix(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    payloads = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        payloads.append((path, dict(payload or {})))
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-1', 'name': payload.get('name')}}
        return {'ok': True, 'report': {'created': ['a']}}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res1 = mb._save_and_enqueue_lines('华语精选', ['A - B'], 'deezer', False, 6, remote_id='deezer-12345')
    res2 = mb._save_and_enqueue_lines('华语精选', ['A - B'], 'deezer', False, 6, remote_id='deezer-67890')
    names = [p['name'] for path, p in payloads if path == '/v1/playlists']
    assert names[0].startswith('华语精选 [') and 'deezer-12345' in names[0]
    assert names[1].startswith('华语精选 [') and 'deezer-67890' in names[1]
    assert names[0] != names[1]
    for n in names:
        suffix = n[n.rfind('[') + 1:n.rfind(']')]
        assert suffix.isascii() and all(ch.isalnum() or ch in '-_' for ch in suffix)
    assert '华语精选' in res1['name'] and '华语精选' in res2['name']


# ── M4: 仅 code=70 视为不存在；nav_db 校验智能歌单 ──────────────────────────
def test_m4_404_not_found_aborts_but_code70_creates_and_smart_rejected(tmp_path, monkeypatch):
    import playlist_import as pi

    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})

    # 代理 404/502 的 "not found" 不能误判为歌单不存在
    _prepare_overwrite_store(pi, svc, 'k404')
    calls = []

    class Proxy404Client:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                raise RuntimeError('HTTP 404 Not Found from proxy')
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: Proxy404Client())
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc, 'u1', 'k404', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'temporary'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)

    # Subsonic 明确 code=70 才按新建处理
    _prepare_overwrite_store(pi, svc, 'k70')
    calls.clear()

    class Code70Client:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                if kw['id'] == 'old-pl':
                    raise RuntimeError('Subsonic operation failed: getPlaylist (code=70 歌单不存在)')
                return {'playlist': {'id': kw['id'], 'name': 'New', 'entry': [{'id': 's1'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': 'new-pl'}}
            return {'ok': True}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: Code70Client())
    res = pi.apply_stage(svc, 'u1', 'k70', mode='overwrite', skip_auto_fill=True)
    assert res['nav_id'] == 'new-pl'
    create_kw = next(kw for ep, kw in calls if ep == 'createPlaylist')
    assert 'playlistId' not in create_kw

    # nav_db 标记为智能歌单，即使 Subsonic 响应未返回 rules/isSmart 也必须拒绝
    nav_db = tmp_path / 'nav.db'
    _nav_db_with_user_and_playlist(nav_db, rules='genre = "rock"')
    svc2 = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    _prepare_overwrite_store(pi, svc2, 'ksmart')
    calls.clear()

    class SmartClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'alice',
                                     'public': False, 'entry': []}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: SmartClient())
    with pytest.raises(pi.AccountError) as exc2:
        pi.apply_stage(svc2, 'u1', 'ksmart', mode='overwrite', skip_auto_fill=True)
    assert exc2.value.code == 'forbidden'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)


# ── M5: pl|/qdl_pick claim TTL > 300s；失败释放；局部移除按钮 ────────────────
def test_m5_claim_ttl_failure_release_and_partial_keyboard_removal(tmp_path):
    import bot_accounts as ba

    calls = []
    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append((action, dict(data)))
            if data.get('stage') == 'apply':
                return {'ok': True, 'name': 'N', 'count': 1, 'mode': 'new'}
            if data.get('op') == 'qobuz_dl':
                return {'ok': False, 'message': 'busy'} if len([c for c in calls if c[1].get('op') == 'qobuz_dl']) == 1 else {'ok': True, 'queued': True}
            return {'ok': True}

    ttls = {}
    orig_claim = state.claim_once

    def spy_claim(key, ttl=86400):
        ttls[key] = ttl
        return orig_claim(key, ttl=ttl)

    state.claim_once = spy_claim
    sent, tg_calls = [], []
    ui = ba.AccountUI(lambda *a, **k: sent.append(a), lambda *a, **k: tg_calls.append((a, k)), 'bot', '', state=state, client=DummyClient())

    # pl| TTL > 300
    cq_pl = {'id': 'cb1', 'data': 'acct:pl|new|keyT', 'from': {'id': 7201},
             'message': {'chat': {'id': 7201, 'type': 'private'}, 'message_id': 1}}
    assert ui.handle_callback(cq_pl) is True
    pl_key = next(k for k in ttls if k.startswith('pl-used:'))
    assert ttls[pl_key] > 300

    # qdl_pick TTL > 300，首次同步失败释放 claim 后允许重试
    state.put('qdl-cands:7202:b1', [
        {'id': 't1', 'title': 'Song', 'artist': 'Art', 'album': 'Al', 'bit_depth': 24, 'sample_rate': 96},
    ], ttl=3600)
    cq_qdl = lambda cid: {
        'id': cid, 'data': 'acct:sub:qdl_pick:0:b1', 'from': {'id': 7202},
        'message': {
            'chat': {'id': 7202, 'type': 'private'}, 'message_id': 88,
            'reply_markup': {'inline_keyboard': [
                [{'text': 'btn0', 'callback_data': 'acct:sub:qdl_pick:0:b1'},
                 {'text': 'btn1', 'callback_data': 'acct:sub:qdl_pick:1:b1'}],
            ]},
        },
    }
    assert ui.handle_callback(cq_qdl('cb2')) is True
    assert state.get('qdl-pick:7202:b1:0') is None  # 失败已释放
    dl_calls = [c for c in calls if c[1].get('op') == 'qobuz_dl']
    assert len(dl_calls) == 1
    # 再次点击成功并只移除当前按钮，保留另一个候选
    assert ui.handle_callback(cq_qdl('cb3')) is True
    assert len([c for c in calls if c[1].get('op') == 'qobuz_dl']) == 2
    assert ttls.get('qdl-pick:7202:b1:0', 0) > 300
    markup_calls = [k for a, k in tg_calls if a and a[0] == 'editMessageReplyMarkup']
    assert markup_calls and markup_calls[-1]['reply_markup']['inline_keyboard'] == [
        [{'text': 'btn1', 'callback_data': 'acct:sub:qdl_pick:1:b1'}]
    ]


# ── L1: _mb_get 并发同 miss 只请求一次，缓存返回副本 ────────────────────────
def test_l1_mb_get_concurrent_single_request_and_copy(monkeypatch):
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

    calls = []

    def fake_urlopen(req, timeout=15):
        calls.append(1)
        time.sleep(0.15)
        return Resp({'releases': [{'id': 'r1'}]})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    results = []

    def worker():
        results.append(mb._mb_get('release/', {'query': 'same'}))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert all(r == {'releases': [{'id': 'r1'}]} for r in results)
    # 返回副本：修改结果不影响缓存
    results[0]['releases'][0]['id'] = 'mutated'
    assert mb._mb_get('release/', {'query': 'same'})['releases'][0]['id'] == 'r1'


# ── L2: daily 复用 catalog-map 缓存与全量 media 索引 ────────────────────────
def test_l2_daily_reuses_catalog_map_and_media_cache(tmp_path, monkeypatch):
    import daily as daily_mod
    import playlist_import as pi

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.executescript(
            """
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, bit_rate REAL DEFAULT 0);
            INSERT INTO media_file (id, title, artist, album, missing, library_id) VALUES ('s1', 'T1', 'A1', 'Al1', 0, 1);
            """
        )
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'catalog-map.json').write_text(json.dumps({
        'nav_tracks': {'s1': 'p1'}, 'items': {'p1': {'title': 'T1', 'artist': 'A1'}},
    }), encoding='utf-8')
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir), 'lastfm_api_key': 'k'}

    calls = []
    orig = pi.load_catalog_map_cached

    def spy(sd):
        calls.append(sd)
        return orig(sd)

    monkeypatch.setattr(pi, 'load_catalog_map_cached', spy)
    daily_mod._MEDIA_CACHE.clear()
    lf1 = daily_mod.LastFM(cfg, 'alice', 'pw', allowed_ids={'s1'})
    lf2 = daily_mod.LastFM(cfg, 'bob', 'pw', allowed_ids={'s1'})
    assert len(calls) == 2
    # 共享缓存的基础曲目字典不能被某个 LastFM 实例的 seed_title 污染
    base = daily_mod._all_media_songs(cfg)
    assert base is daily_mod._all_media_songs(cfg)
    assert all('seed_title' not in s for s in base)
    assert lf1.by_id['s1'] is not lf2.by_id['s1']


# ── L3: lastfm native 状态标签与大批量 native 更新分批 ──────────────────────
def test_l3_lastfm_native_label_and_batched_update(tmp_path):
    import lastfm_bridge as lb

    b = object.__new__(lb.Bridge)
    b.config = {'state_dir': str(tmp_path)}
    b.user = lambda uid: {'name': 'u'}
    b.status = lambda uid: {'deliveries': {'native': 2}}
    b.native_linked = lambda uid: False
    text = b.dashboard('u1', 'status')
    assert '原生' in text

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user_props (user_id TEXT, key TEXT, value TEXT)')
        for i in range(1005):
            db.execute("INSERT INTO user_props VALUES (?, 'LastFMSessionKey', 'sess')", (f'u{i}',))
    cfg = {'nav_db': str(nav_db), 'state_dir': str(tmp_path / 'state')}
    bridge = lb.Bridge(cfg)
    with bridge.db() as db:
        recent = int(time.time())
        for i in range(1005):
            db.execute(
                "INSERT OR IGNORE INTO outbox(id,uid,track,stamp,state,attempts,next) VALUES(?,?,?,?,'pending',0,0)",
                (f'row-{i}', f'u{i}', json.dumps({'artist': 'A', 'track': 'T'}), recent),
            )
    bridge.deliver()  # 超过 SQLite 999 变量上限也不应报错
    with bridge.db() as db:
        native_count = db.execute("SELECT COUNT(*) FROM outbox WHERE state='native'").fetchone()[0]
    assert native_count == 1005


# ── L4: Qobuz fmt 27 HTTP 失败回退 6；删除无调用方 multipart 构造 ───────────
def test_l4_qobuz_fmt27_http_error_fallbacks_to_fmt6_and_multipart_removed(tmp_path, monkeypatch):
    import musicops_bridge as mb

    assert not hasattr(mb, '_build_multipart_form_data')
    monkeypatch.setenv('MUSICOPS_URL', 'http://qdl.local:9999')
    monkeypatch.setenv('MUSICOPS_TOKEN', 'tok')
    monkeypatch.setattr(mb, '_read_tg_bot_token', lambda: 'tok')
    monkeypatch.setattr(mb, '_send_tg_text', lambda chat_id, text: True)
    sent = []
    monkeypatch.setattr(mb, '_send_tg_audio_file', lambda chat_id, path, title, performer, caption='': sent.append(caption) or True)

    class Resp:
        def __init__(self, data):
            self._data = data
            self.headers = {'Content-Type': 'audio/flac', 'Content-Length': str(len(data)), 'X-MusicOps-Bit-Depth': '16'}

        def read(self, n=-1):
            out, self._data = self._data, b''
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
            raise urllib.error.HTTPError(url, 502, 'Bad Gateway', {}, None)
        return Resp(b'FLAC16')

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)

    class SyncThread:
        def __init__(self, target=None, daemon=True):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr(mb.threading, 'Thread', SyncThread)
    res = mb.qobuz_direct_send_async(1, 'tid', 'T', 'A')
    assert res['queued'] is True
    assert any('format_id=27' in u for u in requested) and any('format_id=6' in u for u in requested)
    assert sent and '16bit' in sent[0]


# ── L7: 汽水 remote_id 合法性校验 ───────────────────────────────────────────
def test_l7_qishui_remote_id_validation(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    payloads = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        payloads.append((path, dict(payload or {})))
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-1', 'name': payload.get('name')}}
        return {'ok': True, 'report': {'created': ['a']}}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    bad = mb._save_and_enqueue_lines(
        '汽水', ['A - B'], 'qishui', True, 6, tg_id=1, remote_id='ab', subscribe_remote=True,
    )
    sub_payload = next(p for path, p in payloads if path == '/v1/subscriptions')
    assert 'platform' not in sub_payload and 'remote_id' not in sub_payload
    assert bad['subscribed'] is True
    assert '不合法' in bad.get('remote_subscribe_skipped', '')

    payloads.clear()
    empty = mb._save_and_enqueue_lines(
        '汽水', ['A - B'], 'qishui', True, 6, tg_id=1, remote_id='', subscribe_remote=True,
    )
    sub_payload_empty = next(p for path, p in payloads if path == '/v1/subscriptions')
    assert 'platform' not in sub_payload_empty and 'remote_id' not in sub_payload_empty
    assert '不合法' in empty.get('remote_subscribe_skipped', '')

    payloads.clear()
    good = mb._save_and_enqueue_lines(
        '汽水', ['A - B'], 'qishui', True, 6, tg_id=1, remote_id='abc_123-xyz', subscribe_remote=True,
    )
    sub_payload2 = next(p for path, p in payloads if path == '/v1/subscriptions')
    assert sub_payload2['platform'] == 'qishui' and sub_payload2['remote_id'] == 'abc_123-xyz'
    assert 'remote_subscribe_skipped' not in good
