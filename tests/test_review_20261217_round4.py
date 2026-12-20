"""2026-12-17 第四轮最终 P2/P3 边界回归测试。"""
import hashlib
import inspect
import json
import sqlite3
import sys
import threading
import time
import types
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


# ── 1. daily nav_db 缺失返回 [] 而非 OperationalError ────────────────────────
def test_round4_1_daily_missing_nav_db_returns_empty(tmp_path):
    import daily as daily_mod

    missing = tmp_path / 'missing.db'
    assert daily_mod._media_db_signature(missing) is None
    assert daily_mod._all_media_songs({'nav_db': str(missing)}) == []


# ── 2. Activity telegram.env 健壮解析与编码异常 ──────────────────────────────
def test_round4_2_activity_telegram_env_parsing_and_non_utf8(tmp_path, monkeypatch):
    from integrations.activity import Activity

    monkeypatch.delenv('ADMIN_TG_ID', raising=False)

    env_export = tmp_path / 'export.env'
    env_export.write_text('export ADMIN_TG_ID = "-100123456" # prod group\n', encoding='utf-8')
    act = Activity({'state_dir': str(tmp_path / 'a'), 'admin_env_file': str(env_export)})
    assert act.admin_chat() == -100123456

    env_comment = tmp_path / 'comment.env'
    env_comment.write_text("ADMIN_TG_ID=5097154800 # personal\n", encoding='utf-8')
    act2 = Activity({'state_dir': str(tmp_path / 'b'), 'admin_env_file': str(env_comment)})
    assert act2.admin_chat() == 5097154800

    # 非 UTF-8 文件不能中断 alert/recovered
    env_bad = tmp_path / 'bad.env'
    env_bad.write_bytes(b'ADMIN_TG_ID=5097154800\n\xff\xfe\x00bad\n')
    act3 = Activity({'state_dir': str(tmp_path / 'c'), 'admin_env_file': str(env_bad)})
    assert act3.admin_chat() == 5097154800
    act3.alert('non-utf8-alert', 'boom')
    act3.recovered('non-utf8-alert', 'boom', notify=False)
    with act3.db() as db:
        assert db.execute("SELECT COUNT(*) FROM deliveries WHERE id LIKE 'alert:non-utf8-alert:%'").fetchone()[0] == 1

    # 完全非法字节且无 ADMIN_TG_ID 时安全返回 0
    env_garbage = tmp_path / 'garbage.env'
    env_garbage.write_bytes(b'\xff\xfe\xff')
    act4 = Activity({'state_dir': str(tmp_path / 'd'), 'admin_env_file': str(env_garbage)})
    assert act4.admin_chat() == 0


# ── 3. /download auto_single claim TTL 330 与稳定 sha1 回退键 ────────────────
def test_round4_3_download_auto_single_ttl_and_stable_fallback_key(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    ttls = {}
    orig_claim = state.claim_once

    def spy_claim(key, ttl=86400):
        ttls[key] = ttl
        return orig_claim(key, ttl=ttl)

    state.claim_once = spy_claim

    class DummyClient:
        def call(self, uid, action, **data):
            if data.get('op') == 'qobuz_search':
                return {'ok': True, 'items': [{'id': '', 'title': 'NoId', 'artist': 'Art'}]}
            if data.get('op') == 'qobuz_dl':
                return {'ok': True, 'queued': True}
            return {'ok': True}

    ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    raw = 'Art NoId'
    assert ui.handle_message({'text': '/download ' + raw, 'from': {'id': 7701}, 'chat': {'id': 7701, 'type': 'private'}}) is True
    expected_suffix = hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]
    auto_key = 'qdl-auto:7701:' + expected_suffix
    assert auto_key in ttls
    assert ttls[auto_key] == 330 > 300


# ── 4. 静态订阅判定与 MusicOps 真实响应结构 + 失败不误标静态 ────────────────
def test_round4_4_static_subscription_real_response_and_failure_semantics(tmp_path, monkeypatch):
    import account_extras as ae
    import musicops_bridge as mb

    # MusicOps /v1/subscriptions GET 真实字段结构（platform/remote_id omitempty）
    rows = [
        {'playlist_id': 'fb_dyn_1', 'name': 'Dyn', 'interval_hours': 6, 'include_existing': False,
         'paused': False, 'seen': [], 'platform': 'qishui', 'remote_id': '751234',
         'last_checked': '', 'next_check': '', 'last_result': '已订阅，尚未检查'},
        {'playlist_id': 'fb_deezer_1', 'name': 'Static', 'interval_hours': 6, 'include_existing': False,
         'paused': False, 'seen': [], 'last_result': '已订阅，尚未检查'},
        {'playlist_id': 'album-1', 'name': 'A - B', 'album_sub': True, 'platform': 'album',
         'interval_hours': 24, 'paused': False},
        {'playlist_id': 'mbartist-1', 'name': 'Artist', 'artist_id': 'mbid-1', 'platform': 'musicbrainz',
         'interval_hours': 24, 'paused': False},
    ]
    monkeypatch.setattr(mb, 'list_subscriptions_for_user', lambda *a, **kw: rows)
    svc = types.SimpleNamespace(
        config={},
        status=lambda tg, validate=False: {'navi': {'bound': True}},
    )
    out = ae.dispatch(svc, 999999, 'musicops_sub', {'op': 'list'})
    by_id = {it['playlist_id']: it for it in out['subscriptions']}
    assert by_id['fb_dyn_1']['static_subscription'] is False
    assert by_id['fb_deezer_1']['static_subscription'] is True
    assert by_id['album-1']['static_subscription'] is False
    assert by_id['mbartist-1']['static_subscription'] is False

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    payloads = []
    fail_sub = {'flag': False}

    def fake_v1(path, payload=None, method=None, timeout=60):
        payloads.append((path, dict(payload or {})))
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-1', 'name': payload.get('name')}}
        if path == '/v1/subscriptions' and fail_sub['flag']:
            raise mb.MusicOpsError('sub create failed')
        if path == '/v1/subscriptions':
            return {'ok': True, 'subscription': {
                'playlist_id': 'pl-1', 'name': payload.get('name', ''), 'interval_hours': 6,
                'include_existing': False, 'paused': False, 'seen': [],
                'platform': payload.get('platform', ''), 'remote_id': payload.get('remote_id', ''),
            }}
        return {'ok': True, 'report': {'created': ['a']}}

    monkeypatch.setattr(mb, '_v1', fake_v1)

    static_ok = mb._save_and_enqueue_lines('歌单', ['A - B'], 'deezer', True, 6, tg_id=1, remote_id='deezer-1')
    assert static_ok['subscribed'] is True and static_ok['static_subscription'] is True
    assert '静态' in static_ok['static_subscription_reason']

    qishui_bad = mb._save_and_enqueue_lines('汽水', ['A - B'], 'qishui', True, 6, tg_id=1, remote_id='ab', subscribe_remote=True)
    assert qishui_bad['subscribed'] is True and qishui_bad['static_subscription'] is True

    qishui_ok = mb._save_and_enqueue_lines('汽水', ['A - B'], 'qishui', True, 6, tg_id=1, remote_id='abc123', subscribe_remote=True)
    assert qishui_ok['subscribed'] is True and not qishui_ok.get('static_subscription')

    # 订阅创建失败：只报 subscribe_error，不标记 static_subscription
    fail_sub['flag'] = True
    failed = mb._save_and_enqueue_lines('歌单', ['A - B'], 'deezer', True, 6, tg_id=1, remote_id='deezer-2')
    assert failed['subscribed'] is False
    assert 'sub create failed' in failed.get('subscribe_error', '')
    assert not failed.get('static_subscription')


# ── 5. 后缀稳定短哈希区分清洗/大小写撞名 ────────────────────────────────────
def test_round4_5_suffix_hash_disambiguates_sanitized_collisions():
    import musicops_bridge as mb

    pairs = [
        ('ABC', 'abc'),
        ('a.b.c', 'abc'),
        ('---', '...'),
    ]
    for a, b in pairs:
        na = mb._friendly_save_name('deezer', a, 'PL')
        nb = mb._friendly_save_name('deezer', b, 'PL')
        assert na != nb, (a, b, na, nb)
        assert mb._musicops_playlist_slug(na) != mb._musicops_playlist_slug(nb)
        assert len(mb._musicops_playlist_slug(na)) <= 80
    # 同一输入稳定
    assert mb._friendly_save_name('deezer', 'a.b.c', 'PL') == mb._friendly_save_name('deezer', 'a.b.c', 'PL')


# ── 6. _mb_get BaseException 传播与 sleep 后复检退避 ─────────────────────────
def test_round4_6_mb_get_base_exception_and_sleep_backoff_recheck(monkeypatch):
    import musicops_bridge as mb

    class Boom(BaseException):
        pass

    entered = threading.Event()
    release = threading.Event()

    def boom_urlopen(req, timeout=15):
        entered.set()
        release.wait(2)
        raise Boom('owner boom')

    monkeypatch.setattr(mb.urllib.request, 'urlopen', boom_urlopen)
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    errors = []

    def owner():
        try:
            mb._mb_get('release/', {'query': 'boom'})
        except BaseException as err:
            errors.append(('owner', type(err), str(err)))

    t1 = threading.Thread(target=owner)
    t1.start()
    assert entered.wait(1)
    waiter_err = []

    def waiter():
        try:
            mb._mb_get('release/', {'query': 'boom'})
        except BaseException as err:
            waiter_err.append((type(err), str(err)))

    t2 = threading.Thread(target=waiter)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join()
    t2.join()
    assert errors and errors[0][1] is Boom
    assert waiter_err == [(Boom, 'owner boom')]

    # sleep 期间被写入退避：醒来后复检并抛错，不发请求
    urlopen_calls = []
    monkeypatch.setattr(mb.urllib.request, 'urlopen', lambda req, timeout=15: urlopen_calls.append(1))
    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', time.monotonic())
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.05)
    real_sleep = time.sleep

    def fake_sleep(delay):
        mb._MB_BACKOFF_UNTIL = time.monotonic() + 5
        real_sleep(delay)

    monkeypatch.setattr(mb.time, 'sleep', fake_sleep)
    with pytest.raises(mb.MusicOpsError):
        mb._mb_get('release/', {'query': 'during-sleep'})
    assert not urlopen_calls
    monkeypatch.setattr(mb.time, 'sleep', real_sleep)


# ── 7. State.cleanup 清理未来 expires 的损坏 JSON 行 ─────────────────────────
def test_round4_7_cleanup_removes_corrupt_json_even_with_future_expires(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    now = time.time()
    with state.db() as db:
        db.execute('INSERT INTO kv VALUES(?,?,?)', ('flow:bad_future', 'not-json', now + 500))
        db.execute('INSERT INTO kv VALUES(?,?,?)', ('flow:list_future', '[1,2,3]', now + 500))
        db.execute('INSERT INTO kv VALUES(?,?,?)', ('flow:active', json.dumps({'step': 'direct_dl', 'until': 'corrupt'}), now + 500))
    state.cleanup()
    assert state.get('flow:bad_future', allow_expired=True) is None
    assert state.get('flow:list_future', allow_expired=True) is None
    assert state.get('flow:active') is not None


# ── 8. _owner_matches 删除死参数 + _nav_username 空用户名回退账户库 ──────────
def test_round4_8_owner_matches_signature_and_empty_username_fallback(tmp_path, monkeypatch):
    import playlist_import as pi

    assert 'allow_unknown' not in inspect.signature(pi._owner_matches).parameters
    with pytest.raises(TypeError):
        pi._owner_matches('alice', 'u1', None, allow_unknown=True)

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT)')
        db.execute("INSERT INTO user VALUES ('u1', '')")
    account_db = tmp_path / 'accounts.sqlite'
    with sqlite3.connect(account_db) as db:
        db.execute('CREATE TABLE accounts (tg_id INTEGER PRIMARY KEY, nav_id TEXT UNIQUE, nav_username TEXT)')
        db.execute("INSERT INTO accounts VALUES (1, 'u1', 'alice')")
    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(nav_db), 'account_db': str(account_db)})
    assert pi._nav_username(svc, 'u1') == 'alice'

    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    _prepare = pi.store_path(svc, uid='u1')
    _prepare.parent.mkdir(parents=True, exist_ok=True)
    skey = pi.session_key('u1', 'k1')
    _prepare.write_text(json.dumps({
        'u1': {'k1': {'nav_id': 'old-pl', 'name': 'Old'}},
        '_pending': {skey: {'name': 'New', 'matched': ['s1'], 'at': 1}},
    }), encoding='utf-8')

    class FakeClient:
        def call(self, ep, **kw):
            if ep == 'getPlaylist':
                if kw['id'] == 'old-pl':
                    return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'alice', 'public': False, 'songCount': 0, 'entry': []}}
                return {'playlist': {'id': kw['id'], 'name': 'New', 'entry': [{'id': 's1'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': kw.get('playlistId') or 'new-pl'}}
            return {'ok': True}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: FakeClient())
    res = pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert res['mode'] == 'overwrite'
