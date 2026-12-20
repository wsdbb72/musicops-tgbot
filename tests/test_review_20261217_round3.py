"""2026-12-17 第三轮复核问题回归测试。"""
import json
import os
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


# ── 1. M3 兜底歌单名截断冲突与 MusicOps slug 边界 ────────────────────────────
def test_round3_1_save_name_slug_budget_long_ascii_and_long_remote(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    long_ascii = 'A' * 120
    rid_a = 'deezer-' + ('x' * 100) + 'A'
    rid_b = 'deezer-' + ('x' * 100) + 'B'
    name_a = mb._friendly_save_name('deezer', rid_a, long_ascii)
    name_b = mb._friendly_save_name('deezer', rid_b, long_ascii)
    assert name_a != name_b
    slug_a = mb._musicops_playlist_slug(name_a)
    slug_b = mb._musicops_playlist_slug(name_b)
    assert len(slug_a) == len(name_a) <= 80
    assert len(slug_b) <= 80 and slug_a != slug_b
    assert name_a.endswith(']') and 'deezer-' in name_a
    # 展示名被截短但后缀完整保留，不会因 python 截断撞名
    assert mb._musicops_playlist_slug(mb._friendly_save_name('qobuz', '12345', 'B' * 80)) != mb._musicops_playlist_slug(mb._friendly_save_name('qobuz', '67890', 'B' * 80))
    # 无 remote_id 时固定哈希兜底且稳定
    n1 = mb._friendly_save_name('qishui', '', '同名歌单')
    n2 = mb._friendly_save_name('qishui', '', '同名歌单')
    assert n1 == n2 and len(mb._musicops_playlist_slug(n1)) <= 80
    assert not hasattr(mb, '_ascii_save_name')

    payloads = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        payloads.append((path, dict(payload or {})))
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-1', 'name': payload.get('name')}}
        return {'ok': True, 'report': {'created': ['a']}}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    mb._save_and_enqueue_lines(long_ascii, ['A - B'], 'deezer', False, 6, remote_id=rid_a)
    mb._save_and_enqueue_lines(long_ascii, ['A - B'], 'deezer', False, 6, remote_id=rid_b)
    saved = [p['name'] for path, p in payloads if path == '/v1/playlists']
    assert len(set(saved)) == 2
    assert all(len(mb._musicops_playlist_slug(n)) <= 80 for n in saved)


# ── 2. L1 _mb_get 缓存命中不阻塞 + 同 key 单请求 ──────────────────────────────
def test_round3_2_mb_get_cache_hit_not_blocked_by_slow_request(monkeypatch):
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
        url = getattr(req, 'full_url', req)
        calls.append(url)
        if 'slow' in url:
            time.sleep(1.0)
        return Resp({'releases': [{'id': url}]})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    # 预热缓存
    cached = mb._mb_get('release/', {'query': 'fast'})
    assert cached and len(calls) == 1

    slow_result = []
    slow_thread = threading.Thread(target=lambda: slow_result.append(mb._mb_get('release/', {'query': 'slow'})))
    slow_thread.start()
    time.sleep(0.15)  # 让 slow 请求进入网络阶段
    began = time.monotonic()
    hit = mb._mb_get('release/', {'query': 'fast'})
    elapsed = time.monotonic() - began
    slow_thread.join()
    assert hit == cached
    assert elapsed < 0.4  # 缓存命中不能等待 slow 的 1s 请求
    assert len(slow_result) == 1
    # 同 key 并发只发一次请求
    calls.clear()
    results = []
    threads = [threading.Thread(target=lambda: results.append(mb._mb_get('release/', {'query': 'same'}))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(results) == 4


# ── 3. daily WAL 写入后缓存失效 + 只保留最新一份 ─────────────────────────────
def test_round3_3_daily_media_cache_invalidates_on_wal_write(tmp_path):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    conn = sqlite3.connect(nav_db)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute('CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, bit_rate REAL DEFAULT 0)')
        conn.execute("INSERT INTO media_file VALUES ('s1', 'T1', 'A1', 'Al1', 0, 1, 0)")
        conn.commit()
        daily_mod._MEDIA_CACHE.clear()
        cfg = {'nav_db': str(nav_db)}
        assert [s['id'] for s in daily_mod._all_media_songs(cfg)] == ['s1']
        assert Path(str(nav_db) + '-wal').exists()
        # 同连接再写入一行，仅更新 WAL 而不 checkpoint 主库
        conn.execute("INSERT INTO media_file VALUES ('s2', 'T2', 'A2', 'Al2', 0, 1, 0)")
        conn.commit()
        ids = [s['id'] for s in daily_mod._all_media_songs(cfg)]
        assert set(ids) == {'s1', 's2'}
        assert len(daily_mod._MEDIA_CACHE) == 1
    finally:
        conn.close()


# ── 4. /download 防抖 TTL 与释放冷却 + auto_single 曲目 claim ────────────────
def test_round3_4_download_debounce_claim_ttl_release_and_auto_single(tmp_path):
    import bot_accounts as ba

    calls = []
    ttls = {}
    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    orig_claim = state.claim_once

    def spy_claim(key, ttl=86400):
        ttls[key] = ttl
        return orig_claim(key, ttl=ttl)

    state.claim_once = spy_claim
    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append((action, dict(data)))
            if data.get('op') == 'qobuz_search':
                if data.get('query') == 'single':
                    return {'ok': True, 'items': [{'id': 't1', 'title': 'Song', 'artist': 'Art'}]}
                return {'ok': True, 'items': []}
            if data.get('op') == 'qobuz_dl':
                return {'ok': False, 'message': 'busy'}
            return {'ok': True}

    ui = ba.AccountUI(lambda *a, **k: sent.append(a), lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    msg = lambda uid, text: {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}
    assert ui.handle_message(msg(7301, '/download Art Missing')) is True
    inflight_key = 'qdl-inflight:7301'
    assert ttls[inflight_key] > 300
    assert state.get(inflight_key, allow_expired=True) is None
    assert state.get('qdl-cooldown:7301') is not None
    # 冷却期内再次检索被拦截
    assert ui.handle_message(msg(7301, '/download Art Missing')) is True
    assert len([c for c in calls if c[1].get('op') == 'qobuz_search']) == 1
    # 清理冷却后允许重新检索
    state.remove('qdl-cooldown:7301')
    assert ui.handle_message(msg(7301, '/download Art Missing')) is True
    assert len([c for c in calls if c[1].get('op') == 'qobuz_search']) == 2

    # auto_single 直下增加 uid+track_id 短 TTL claim，失败释放
    state.remove('qdl-cooldown:7301')
    assert ui.handle_message(msg(7301, '/download single')) is True
    auto_keys = [k for k in ttls if k.startswith('qdl-auto:7301:')]
    assert auto_keys and ttls[auto_keys[0]] > 300
    dl_calls = [c for c in calls if c[1].get('op') == 'qobuz_dl']
    assert len(dl_calls) == 1
    assert state.get(auto_keys[0], allow_expired=True) is None  # 失败后释放


# ── 5. pl| key 纳入 message_id，新消息可重新导入 ─────────────────────────────
def test_round3_5_pl_callback_message_ids_allow_new_message(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    calls = []

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append((action, dict(data)))
            if data.get('stage') == 'apply':
                return {'ok': True, 'name': 'N', 'count': 1, 'mode': 'new'}
            return {'ok': True}

    ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    cq = lambda cid, mid: {'id': cid, 'data': 'acct:pl|new|keyM', 'from': {'id': 7401},
                           'message': {'chat': {'id': 7401, 'type': 'private'}, 'message_id': mid}}
    assert ui.handle_callback(cq('cb1', 10)) is True
    assert len([c for c in calls if c[1].get('stage') == 'apply']) == 1
    assert ui.handle_callback(cq('cb2', 10)) is True
    assert len([c for c in calls if c[1].get('stage') == 'apply']) == 1
    # 新消息（新 message_id）允许再次导入同一歌单
    assert ui.handle_callback(cq('cb3', 11)) is True
    assert len([c for c in calls if c[1].get('stage') == 'apply']) == 2


# ── 6. Activity admin_chat config=0 回退 env 与 telegram.env 文件 ────────────
def test_round3_6_activity_admin_chat_fallback_sources(tmp_path, monkeypatch):
    from integrations.activity import Activity

    monkeypatch.setenv('ADMIN_TG_ID', '5097154800')
    act = Activity({'state_dir': str(tmp_path / 'a'), 'admin_tg_id': 0, 'admin_tg_ids': '0'})
    assert act.admin_chat() == 5097154800

    monkeypatch.delenv('ADMIN_TG_ID', raising=False)
    env_file = tmp_path / 'telegram.env'
    env_file.write_text("MUSIC_TELEGRAM_TOKEN=x\nADMIN_TG_ID='-100777888'\n", encoding='utf-8')
    act2 = Activity({'state_dir': str(tmp_path / 'b'), 'admin_tg_id': 0, 'admin_env_file': str(env_file)})
    assert act2.admin_chat() == -100777888
    act2.alert('file-alert', 'boom')
    with act2.db() as db:
        chat = db.execute("SELECT chat FROM deliveries WHERE id LIKE 'alert:file-alert:%'").fetchone()[0]
    assert chat == -100777888

    # 所有来源均未配置/为 0 且文件不存在时返回 0
    act3 = Activity({'state_dir': str(tmp_path / 'c'), 'admin_tg_id': 0, 'admin_env_file': str(tmp_path / 'missing.env')})
    assert act3.admin_chat() == 0


# ── 7. H1 残留：sync 订阅 owner 用户名 + nav_db 不可用兜底 ───────────────────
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


def test_round3_7_owner_username_fallback_and_sync_lookup(tmp_path, monkeypatch):
    import playlist_import as pi

    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    calls = []

    class OwnerClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                if kw['id'] == 'old-pl':
                    return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'alice', 'public': False, 'songCount': 1, 'entry': [{'id': 'orig-1'}]}}
                if kw['id'] == 'pl-1':
                    return {'playlist': {'id': 'pl-1', 'name': 'Sub', 'owner': 'alice', 'public': False,
                                         'entry': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A'}]}}
                return {'playlist': {'id': kw['id'], 'name': 'New', 'owner': 'alice', 'public': False, 'entry': [{'id': 's1'}, {'id': 's2'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': kw.get('playlistId') or 'new-pl'}}
            if ep == 'getPlaylists':
                return {'playlists': {'playlist': [{'id': 'pl-1', 'name': 'Sub', 'owner': 'alice', 'public': False}]}}
            return {'ok': True}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: OwnerClient())

    # nav_db 不可用，但账户库有 nav_username 回退
    account_db = tmp_path / 'accounts.sqlite'
    with sqlite3.connect(account_db) as db:
        db.execute('CREATE TABLE accounts (tg_id INTEGER PRIMARY KEY, nav_id TEXT UNIQUE, nav_username TEXT)')
        db.execute("INSERT INTO accounts VALUES (1, 'u1', 'alice')")
    svc_account = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(tmp_path / 'missing.db'), 'account_db': str(account_db)})
    _prepare_overwrite_store(pi, svc_account, 'k1')
    res = pi.apply_stage(svc_account, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert res['mode'] == 'overwrite'

    # nav_db 与账户库都不可用、无法解析用户名时仍按拒绝处理（避免误覆盖他人歌单）
    svc_nodb = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(tmp_path / 'missing2.db')})
    _prepare_overwrite_store(pi, svc_nodb, 'k2')
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc_nodb, 'u1', 'k2', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'forbidden'

    # _sync_single_subscription 按名称认领时 owner 用户名也能匹配
    nav_db = tmp_path / 'nav.db'
    _nav_db_with_user_and_playlist(nav_db, owner_name='alice')
    svc_sync = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: ('netease', 'mock', {'name': 'Sub', 'tracks': [{'title': 'Song A', 'artist': 'Artist A'}]}))
    monkeypatch.setattr(pi, '_load_nav_db_index', lambda service, uid: {'songa': [{'id': 's1', 'title': 'Song A', 'artist': 'Artist A', 'album': ''}]})
    # 让 nav_db 中查不到同名歌单，走 HTTP getPlaylists 分支验证 owner 用户名比对
    monkeypatch.setattr(pi, '_load_nav_playlist_via_db', lambda *a, **k: {'found': False, 'playlist': None, 'reason': 'missing'})
    sync_res = pi._sync_single_subscription(
        svc_sync,
        {'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=1', 'name': 'Sub', 'nav_claim_by_name': True},
    )
    assert sync_res['status'] == 'ok' and sync_res['nav_pl_id'] == 'pl-1'


# ── 8. 静态订阅/汽水 skip 原因用户可见 ──────────────────────────────────────
def test_round3_8_static_subscription_and_skip_reason_visible(tmp_path, monkeypatch):
    import bot_accounts as ba

    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            if action == 'musicops_sub' and data.get('op') == 'add_playlist':
                return {'ok': True, 'added': {
                    'playlist_id': 'pl-1', 'name': '汽水', 'platform': 'qishui', 'media_kind': 'playlist',
                    'track_count': 1, 'queued': 1, 'subscribed': True,
                    'static_subscription': True,
                    'remote_subscribe_skipped': '远端歌单 ID 不合法（需 4–80 位字母/数字/_/-），已按静态订阅处理：\'ab\'',
                }}
            if action == 'musicops_sub' and data.get('op') == 'list':
                return {'ok': True, 'subscriptions': [
                    {'playlist_id': 'pl-1', 'name': '汽水', 'platform': '', 'interval_hours': 6,
                     'static_subscription': True, 'static_subscription_reason': '静态原因'},
                ], 'is_admin': False}
            return {'ok': True}

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    ui = ba.AccountUI(lambda uid, text, **kw: sent.append((uid, text)), lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    ui.do_sub_add(7501, 'playlist', 'https://qishui.douyin.com/s/xxx', subscribe=True)
    assert any('静态订阅（不追新）' in text and '不合法' in text for _, text in sent)
    ui.render_sub_manage(7501)
    assert any('静态订阅（不追新）' in text and '静态原因' in text for _, text in sent)


# ── 9. qdl_pick 无 reply_markup 时不清空候选键盘 ─────────────────────────────
def test_round3_9_qdl_pick_without_reply_markup_keeps_multi_candidates(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    calls, tg_calls = [], []

    class DummyClient:
        def call(self, uid, action, **data):
            calls.append((action, dict(data)))
            return {'ok': True, 'queued': True}

    ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: tg_calls.append((a, k)), 'bot', '', state=state, client=DummyClient())
    state.put('qdl-cands:7601:b2', [
        {'id': 't1', 'title': 'S1', 'artist': 'A1'},
        {'id': 't2', 'title': 'S2', 'artist': 'A2'},
    ], ttl=3600)
    cq = {'id': 'cb1', 'data': 'acct:sub:qdl_pick:0:b2', 'from': {'id': 7601},
          'message': {'chat': {'id': 7601, 'type': 'private'}, 'message_id': 99}}
    assert ui.handle_callback(cq) is True
    assert len([c for c in calls if c[1].get('op') == 'qobuz_dl']) == 1
    assert not [c for c in tg_calls if c[0] and c[0][0] == 'editMessageReplyMarkup']

    # 有 reply_markup 但找不到目标按钮时也跳过编辑
    tg_calls.clear()
    cq2 = {'id': 'cb2', 'data': 'acct:sub:qdl_pick:1:b2', 'from': {'id': 7601},
           'message': {'chat': {'id': 7601, 'type': 'private'}, 'message_id': 99,
                       'reply_markup': {'inline_keyboard': [[{'text': 'other', 'callback_data': 'acct:x'}]]}}}
    state.remove('qdl-pick:7601:b2:1')
    assert ui.handle_callback(cq2) is True
    assert not [c for c in tg_calls if c[0] and c[0][0] == 'editMessageReplyMarkup']


# ── 10. State.cleanup 不因脏 until 删除仍有效的活动 flow ─────────────────────
def test_round3_10_cleanup_keeps_active_flow_with_dirty_until(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    now = time.time()
    with state.db() as db:
        db.execute('INSERT INTO kv VALUES(?,?,?)', ('flow:active', json.dumps({'step': 'direct_dl', 'until': 'corrupt'}), now + 500))
        db.execute('INSERT INTO kv VALUES(?,?,?)', ('flow:expired', json.dumps({'step': 'direct_dl', 'until': 'corrupt'}), now - 500))
        db.execute('INSERT INTO kv VALUES(?,?,?)', ('flow:zt', json.dumps({'step': 'login_password', 'until': 'corrupt'}), 0))
    state.cleanup()
    assert state.get('flow:active') is not None
    assert state.get('flow:expired', allow_expired=True) is None
    assert state.get('flow:zt', allow_expired=True) is None


# ── 12. catalog-map 浅拷贝/删除清理 ─────────────────────────────────────────
def test_round3_12_catalog_map_delete_clears_cache_and_returns_shallow_copy(tmp_path):
    import playlist_import as pi

    path = tmp_path / 'catalog-map.json'
    path.write_text(json.dumps({'nav_tracks': {'s1': 'p1'}, 'items': {'p1': {'guid': 'g1'}}}), encoding='utf-8')
    d1 = pi.load_catalog_map_cached(str(tmp_path))
    d2 = pi.load_catalog_map_cached(str(tmp_path))
    assert d1 == d2 and d1 is not d2
    d1['extra'] = 1
    assert 'extra' not in pi.load_catalog_map_cached(str(tmp_path))
    path.unlink()
    assert pi.load_catalog_map_cached(str(tmp_path)) == {}
    assert str(path.resolve()) not in pi._CATALOG_MAP_CACHE
