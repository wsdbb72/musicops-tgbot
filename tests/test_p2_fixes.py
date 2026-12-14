"""回归测试：覆盖 Issue #1 与 Issue #2 的全部 P2 修复。"""
import contextlib
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


# ── Issue #1 P2 测试 ──────────────────────────────────────────────────────────


def test_p2_1_sanitize_log_value_strips_newlines():
    import musicops_bridge as mb

    raw = '12345\n2026-01-01 ERROR fake log\r\ninjection\x00tail'
    cleaned = mb._sanitize_log_value(raw, 200)
    assert '\n' not in cleaned
    assert '\r' not in cleaned
    assert '\x00' not in cleaned
    assert cleaned.startswith('12345')


def test_p2_2_qr_poll_claim_token_and_semaphore(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            if data.get('stage') == 'qr_create':
                return {'ok': True, 'session_id': 's1', 'image': '', 'url': ''}
            return {'ok': True, 'status': 'expired'}

    ui = ba.AccountUI(lambda uid, text, **kw: sent.append((uid, text)), lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    # 占满全部信号量后应直接拒绝并提示繁忙
    sem = threading.BoundedSemaphore(1)
    sem.acquire()
    ui._qr_poll_sem = sem
    ui.offer_login(1001, 'https://music.163.com/playlist?id=1', 'netease')
    assert any('请求较多' in t for _, t in sent)
    # 被拒绝后 claim 应已释放
    assert state.get('qr-poll:1001:netease') is None


def test_p2_3_empty_rgid_uses_stable_cursor_key(tmp_path, monkeypatch):
    import musicops_bridge as mb

    subs_file = tmp_path / 'artist-mb-subscriptions.json'
    monkeypatch.setattr(mb, 'ARTIST_MB_SUBS_FILE', subs_file)

    k1 = mb._album_cursor_key({'rgid': '', 'title': 'Demo Single', 'year': '2025'})
    k2 = mb._album_cursor_key({'rgid': '', 'title': 'demo single', 'year': '2025'})
    assert k1.startswith('title:')
    assert k1 == k2

    # 模拟 check_subscription 对空 rgid 曲目首次入队后，二次检查不再重复入队
    subs_file.write_text(json.dumps([{
        'id': 'mbartist-test',
        'mbid': '11111111-1111-1111-1111-111111111111',
        'name': 'Tester',
        'seen_rgids': [],
    }]), encoding='utf-8')
    monkeypatch.setattr(
        mb, 'fetch_mb_artist_discography',
        lambda mbid, artist_name='': [{'rgid': '', 'title': 'NoRgid EP', 'year': '2024'}],
    )
    called = []
    monkeypatch.setattr(mb, 'process_album', lambda *a, **k: called.append(a) or {'playlist_id': 'p1'})

    res1 = mb.check_subscription('mbartist-test')
    assert res1['queued'] == 1
    assert len(called) == 1

    res2 = mb.check_subscription('mbartist-test')
    assert res2['queued'] == 0
    assert len(called) == 1


def test_p2_4_candidate_lists_isolated_by_batch_id(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    picked = []

    class DummyClient:
        def call(self, uid, action, **data):
            if data.get('op') == 'add_track':
                picked.append(data['title'])
                return {'ok': True}
            return {'ok': True}

    ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    state.put('sub-tracks:42:batchA', [{'artist': 'A', 'title': 'OldSong', 'album': 'Alb1', 'year': '2020'}], ttl=3600)
    state.put('sub-tracks:42:batchB', [{'artist': 'B', 'title': 'NewSong', 'album': 'Alb2', 'year': '2024'}], ttl=3600)

    ui.handle_callback({'from': {'id': 42}, 'data': 'acct:sub:pick_track:single:0:batchA', 'id': 'cb1'})
    assert picked == ['OldSong']


def test_p2_5_delete_sub_reports_unregister_sync_failure(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            if action == 'musicops_sub' and data.get('op') == 'delete':
                return {'ok': True}
            if action == 'musicops_sub' and data.get('op') == 'list':
                return {'ok': True, 'subscriptions': []}
            if action == 'playlist_import' and data.get('stage') == 'unregister_sync':
                return {'ok': False, 'message': '同步库写入失败'}
            return {'ok': True}

    ui = ba.AccountUI(lambda uid, text, **kw: sent.append(text), lambda *a, **k: None, 'bot', '', state=state, client=DummyClient())
    ui.handle_callback({'from': {'id': 7}, 'data': 'acct:sub:del:pl-123', 'id': 'cb2'})
    assert any('解除个人歌单自动同步失败' in msg and '同步库写入失败' in msg for msg in sent)


def test_p2_6_save_and_enqueue_reports_subscribed_false_on_sub_error(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')

    def fake_v1(path, payload=None, timeout=60):
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-1', 'name': 'TestPL'}}
        if path == '/v1/subscriptions':
            raise mb.MusicOpsError('sub create failed')
        if path == '/v1/playlists/enqueue':
            return {'ok': True, 'queued': 1, 'report': {'created': ['a']}}
        return {}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb._save_and_enqueue_lines('TestPL', ['Artist - Song'], 'netease', True, 6, tg_id=100)
    assert res['subscribed'] is False
    assert 'sub create failed' in res.get('subscribe_error', '')


# ── Issue #2 P2 测试 ──────────────────────────────────────────────────────────


def test_p2_8_netease_short_fetch_marks_incomplete(monkeypatch):
    import playlist_import as pi

    def fake_json_get(url, headers=None, timeout=25):
        return {
            'code': 200,
            'playlist': {
                'name': 'Big List',
                'trackCount': 100,
                'tracks': [{'id': i, 'name': f'Song {i}', 'ar': [{'name': 'Art'}], 'al': {'name': 'Alb'}} for i in range(1, 11)],
                'trackIds': [],
            },
        }

    monkeypatch.setattr(pi, 'http_json', fake_json_get)
    res = pi.fetch_netease('https://music.163.com/playlist?id=99999')
    assert res['incomplete'] is True
    assert res['complete'] is False
    assert '100' in res['reason'] and '10' in res['reason']


def test_p2_5_nav_db_index_shared_by_scope(tmp_path):
    import playlist_import as pi

    db_path = tmp_path / 'nav.db'
    with contextlib.closing(sqlite3.connect(db_path)) as db:
        db.execute('CREATE TABLE user(id TEXT, is_admin INTEGER)')
        db.execute('CREATE TABLE user_library(user_id TEXT, library_id INTEGER)')
        db.execute('CREATE TABLE media_file(id TEXT, title TEXT, artist TEXT, album TEXT, missing INTEGER, library_id INTEGER)')
        db.execute("INSERT INTO user VALUES('u1', 1), ('u2', 1)")
        db.execute("INSERT INTO media_file VALUES('s1', 'Hello', 'Adele', '25', 0, 1)")
        db.commit()

    pi._NAV_DB_INDEX_CACHE.clear()
    class DummySvc:
        config = {'nav_db': str(db_path)}
    idx1 = pi._load_nav_db_index(DummySvc(), 'u1')
    idx2 = pi._load_nav_db_index(DummySvc(), 'u2')
    assert idx1 is not None
    assert idx1 is idx2
    assert len(pi._NAV_DB_INDEX_CACHE) == 1


def test_p2_1_nav_id_synced_between_import_and_sync_stores(tmp_path):
    import playlist_import as pi

    class DummyService:
        def __init__(self, state_dir):
            self.config = {'state_dir': str(state_dir)}

    svc = DummyService(tmp_path)
    sync_path = pi.sub_sync_store_path(svc)
    sync_path.write_text(json.dumps({
        'items': {
            'k1': {'tg_id': 1, 'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=123', 'nav_pl_id': 'old-nav-id', 'name': 'Old'}
        }
    }), encoding='utf-8')
    pi._sync_nav_id_to_sync_store(svc, 'u1', old_nav_id='old-nav-id', new_nav_id='new-nav-id', new_name='New')
    updated_sync = json.loads(sync_path.read_text(encoding='utf-8'))
    assert updated_sync['items']['k1']['nav_pl_id'] == 'new-nav-id'

    import_path = pi.store_path(svc, uid='u1')
    import_path.write_text(json.dumps({
        'u1': {'netease:123': {'nav_id': 'new-nav-id', 'name': 'New'}}
    }), encoding='utf-8')
    pi._sync_nav_id_to_import_store(svc, 'u1', old_nav_id='new-nav-id', new_nav_id='rebuilt-nav-id', new_name='Rebuilt')
    updated_import = json.loads(import_path.read_text(encoding='utf-8'))
    assert updated_import['u1']['netease:123']['nav_id'] == 'rebuilt-nav-id'


def test_p2_3_bindings_candidates_ignores_display_name(monkeypatch):
    import types
    import bindings

    dummy_svc = types.ModuleType('service')
    dummy_svc.norm = lambda s: (s or '').strip().casefold()
    monkeypatch.setitem(sys.modules, 'service', dummy_svc)

    nav_users = [{'id': 'n1', 'username': 'alice_nav', 'name': 'bob'}]
    plex_users = [{'id': 'p1', 'username': 'bob', 'name': 'Bob'}]
    assert bindings.candidates(nav_users, plex_users) == {}

    nav_users_exact = [{'id': 'n2', 'username': 'Bob', 'name': 'Anything'}]
    assert bindings.candidates(nav_users_exact, plex_users) == {'n2': 'p1'}


def test_p2_4_normalize_playlist_import_url(tmp_path):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    ui = ba.AccountUI(lambda *a, **k: None, lambda *a, **k: None, 'bot', '', state=state, client=object())
    assert ui._normalize_playlist_import_url('12345678') == 'https://music.163.com/playlist?id=12345678'
    assert ui._normalize_playlist_import_url('87654321', platform='qq') == 'https://y.qq.com/n/ryqq/playlist/87654321'
    assert ui._normalize_playlist_import_url('https://y.qq.com/n/ryqq/playlist/999') == 'https://y.qq.com/n/ryqq/playlist/999'


def test_p2_2_6_9_unbind_clears_registrations_and_syncs_after_db_commit(tmp_path, monkeypatch):
    import account_service as acct_svc
    import playlist_import as pi

    cfg = {
        'state_dir': str(tmp_path),
        'account_db': str(tmp_path / 'accounts.sqlite'),
        'image_signing_key': 'test-key-1234567890',
    }

    class DummyGateway:
        def native_user(self, username=None, user_id=None):
            return None

    svc = acct_svc.AccountService(cfg, gateway=DummyGateway())
    @contextlib.contextmanager
    def fake_lock():
        yield True
    monkeypatch.setattr(svc, 'integration_lock', fake_lock)
    with svc.db() as db:
        db.execute(
            "INSERT INTO accounts(tg_id, nav_id, nav_username, nav_epoch) VALUES(100, 'nav-1', 'u1', 1)"
        )
        db.execute(
            "INSERT INTO registrations(tg_id, username, created_at, completed) VALUES(100, 'u1', ?, 1)",
            (time.time(),),
        )
    (tmp_path / 'plex-bindings.json').write_text(json.dumps({'nav-1': {'plex_id': 'p1'}}), encoding='utf-8')
    (tmp_path / 'sub-playlist-sync.json').write_text(
        json.dumps({'items': {'k1': {'tg_id': 100, 'playlist_id': 'pl1'}, 'k2': {'tg_id': 200, 'playlist_id': 'pl2'}}}),
        encoding='utf-8',
    )

    res = svc.unbind(100, 'navi')
    assert 'Navidrome' in res['message']
    with svc.db() as db:
        assert db.execute('SELECT * FROM registrations WHERE tg_id=100').fetchone() is None
    bindings_after = json.loads((tmp_path / 'plex-bindings.json').read_text(encoding='utf-8'))
    assert 'nav-1' not in bindings_after
    syncs_after = json.loads((tmp_path / 'sub-playlist-sync.json').read_text(encoding='utf-8'))
    assert 'k1' not in syncs_after['items']
    assert 'k2' in syncs_after['items']


def test_p2_7_activity_alert_concurrent_dedupe(tmp_path):
    import activity

    cfg = {
        'state_dir': str(tmp_path),
    }
    store = activity.Activity(cfg)

    barrier = threading.Barrier(4)
    errors = []

    def worker():
        try:
            barrier.wait()
            store.alert('job:test-concurrent', 'boom')
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    with store.db() as db:
        rows = db.execute("SELECT id FROM deliveries WHERE id LIKE 'alert:job:test-concurrent:%'").fetchall()
    assert len(rows) == 1
