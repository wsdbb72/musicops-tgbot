"""2026-12-20 第五轮审阅残留修复回归测试。"""
import io
import json
import logging
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for p in (str(ROOT), str(INTEGRATIONS)):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None)


def _prepare_overwrite_store(pi, svc, uid='u1', key='k1', matched=None):
    path = pi.store_path(svc, uid=uid)
    path.parent.mkdir(parents=True, exist_ok=True)
    skey = pi.session_key(uid, key)
    path.write_text(json.dumps({
        uid: {key: {'nav_id': 'old-pl', 'name': 'Old'}},
        '_pending': {skey: {'name': 'New', 'matched': matched or ['s1'], 'at': 1}},
    }), encoding='utf-8')


def _make_rematch_nav_db(path):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER DEFAULT 0);
        CREATE TABLE library (id TEXT PRIMARY KEY);
        CREATE TABLE user_library (user_id TEXT, library_id TEXT);
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, album_artist TEXT,
            compilation INTEGER DEFAULT 0, duration REAL, missing INTEGER DEFAULT 0, library_id TEXT
        );
        INSERT INTO user VALUES ('u-admin', 'admin', 1);
        INSERT INTO user VALUES ('u-full', 'full', 0);
        INSERT INTO library VALUES ('l1');
        INSERT INTO user_library VALUES ('u-full', 'l1');
        INSERT INTO media_file VALUES
            ('nav-comp', 'Song', 'T.R.Y.', '合辑', '群星', 1, 200, 0, 'l1'),
            ('nav-orig', 'Song', 'T.R.Y.', '原专辑', 'T.R.Y.', 0, 200, 0, 'l1');
        """
    )
    con.commit()
    con.close()


@pytest.mark.parametrize('uid', ['u-admin', 'u-full'])
def test_rematch_falls_back_to_nav_db_when_catalog_map_incomplete(tmp_path, monkeypatch, uid):
    import playlist_import as pi

    nav_db = tmp_path / 'nav.db'
    _make_rematch_nav_db(nav_db)
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'catalog-map.json').write_text(json.dumps({
        'nav_tracks': {'nav-comp': 'p1'},
        'items': {'p1': {'title': 'Song', 'artist': 'T.R.Y.', 'album': '合辑', 'duration': 200}},
    }), encoding='utf-8')
    pi._NAV_DB_INDEX_CACHE.clear()
    pi._CATALOG_MAP_CACHE.clear()

    svc = types.SimpleNamespace(config={'state_dir': str(state_dir), 'nav_db': str(nav_db)})
    monkeypatch.setattr(
        pi, '_fetch_remote_playlist',
        lambda url: ('netease', 'mock', {
            'name': 'Sub',
            'tracks': [{'title': 'Song', 'artist': 'T.R.Y.', 'album': '原专辑', 'duration': 200}],
        }),
    )
    monkeypatch.setattr(
        pi, '_load_nav_playlist_via_db',
        lambda service, uid_arg, nav_pl_id='', name='': {
            'found': True,
            'playlist': {
                'id': 'pl-1', 'name': 'Sub', 'public': False,
                'entry': [{'id': 'nav-comp', 'title': 'Song', 'artist': 'T.R.Y.', 'album': '合辑', 'duration': 200}],
            },
        },
    )
    calls = []

    class FakeClient:
        """有状态替身：重写后的回读校验需要 getPlaylist 反映 createPlaylist 的实际效果。"""

        def __init__(self):
            self.state = []

        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'createPlaylist':
                self.state = list(kw.get('songId') or [])
                return {'playlist': {'id': kw.get('playlistId', 'pl-1')}}
            if ep == 'getPlaylist':
                return {'playlist': {'id': kw.get('id'), 'entry': [{'id': sid} for sid in self.state]}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid_arg: FakeClient())
    res = pi._sync_single_subscription(svc, {
        'nav_uid': uid, 'url': 'https://music.163.com/playlist?id=1',
        'nav_pl_id': 'pl-1', 'name': 'Sub',
    })
    assert res['status'] == 'ok'
    rewrite = [kw for ep, kw in calls if ep == 'createPlaylist']
    assert rewrite and rewrite[0].get('playlistId') == 'pl-1'
    assert rewrite[0].get('songId') == ['nav-orig']


def test_overwrite_aborts_when_songcount_positive_but_entry_missing(tmp_path, monkeypatch):
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    _prepare_overwrite_store(pi, svc)
    calls = []

    class MissingEntryClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'u1', 'songCount': 2}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: MissingEntryClient())
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'temporary'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)


def test_overwrite_allows_truly_empty_playlist_without_entry(tmp_path, monkeypatch):
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    _prepare_overwrite_store(pi, svc)
    calls = []

    class EmptyClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                if kw.get('id') == 'old-pl':
                    return {'playlist': {'id': 'old-pl', 'name': 'Old', 'owner': 'u1', 'songCount': 0}}
                return {'playlist': {'id': 'old-pl', 'name': 'New', 'entry': [{'id': 's1'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': kw.get('playlistId', 'old-pl'), 'name': kw.get('name')}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: EmptyClient())
    res = pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert res['mode'] == 'overwrite'
    assert any(ep == 'createPlaylist' and kw.get('playlistId') == 'old-pl' for ep, kw in calls)


def test_lastfm_rate_limit_shared_across_processes_via_sqlite(tmp_path, monkeypatch):
    import lastfm_bridge as lb

    monkeypatch.setattr(lb.urllib.request, 'urlopen', lambda req, timeout=20: io.BytesIO(b'{"ok":1}'))
    cfg = {'state_dir': str(tmp_path), 'lastfm_api_key': 'k', 'lastfm_shared_secret': 's'}
    b1 = lb.Bridge(cfg)
    b2 = lb.Bridge(cfg)
    lb._API_LAST_REQUEST = 0.0
    assert b1.api('user.getInfo') == {'ok': 1}
    # 模拟另一个进程：进程内全局状态被重置，但 shared lastfm.sqlite 中仍有上次请求时间。
    lb._API_LAST_REQUEST = 0.0
    began = time.monotonic()
    assert b2.api('user.getInfo') == {'ok': 1}
    assert time.monotonic() - began >= 0.3


def test_state_normal_path_auto_cleanup_expired_flow_rows(tmp_path, monkeypatch):
    import bot_accounts as ba

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    now = time.time()
    with state.db() as db:
        db.execute('INSERT INTO kv VALUES(?,?,?)', (
            'flow:expired', json.dumps({'step': 'sub_playlist', 'until': now - 7200}), now - 7200))
        db.execute('INSERT INTO kv VALUES(?,?,?)', (
            'flow:tombstone', json.dumps({'step': 'closed', 'prev_step': 'login_password', 'until': now - 30}), now - 30))
        db.execute('INSERT INTO kv VALUES(?,?,?)', (
            'flow:active', json.dumps({'step': 'direct_dl', 'until': now + 900}), now + 900))
    state._last_cleanup_mono = time.monotonic() - state.CLEANUP_INTERVAL - 1
    assert state.get('not-exist') is None
    with state.db() as db:
        keys = {r[0] for r in db.execute("SELECT key FROM kv WHERE key LIKE 'flow:%'")}
    assert 'flow:expired' not in keys
    assert {'flow:tombstone', 'flow:active'} <= keys

    # 自动清理异常不能影响主操作
    def boom():
        raise RuntimeError('cleanup failed')

    monkeypatch.setattr(state, 'cleanup', boom)
    state._last_cleanup_mono = time.monotonic() - state.CLEANUP_INTERVAL - 1
    state.put('ok-key', 'ok')
    assert state.get('ok-key') == 'ok'


def test_account_service_fallback_lock_singleton_and_concurrent_mutex(tmp_path, monkeypatch):
    import account_service as ac

    monkeypatch.setitem(sys.modules, 'playlist_import', None)
    cfg = {'state_dir': str(tmp_path), 'account_db': str(tmp_path / 'accounts.sqlite')}
    svc1 = ac.AccountService(cfg, gateway=object())
    svc2 = ac.AccountService(cfg, gateway=object())
    assert svc1._integration_fallback_lock is svc2._integration_fallback_lock

    barrier = threading.Barrier(4)
    results = []

    def worker():
        barrier.wait()
        with svc1.integration_lock() as got:
            results.append(got)
            if got:
                time.sleep(0.1)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1
    assert results.count(False) == 3

def test_overwrite_aborts_when_entry_truncated_against_songcount(tmp_path, monkeypatch):
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    _prepare_overwrite_store(pi, svc)
    calls = []

    class TruncatedClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                return {'playlist': {
                    'id': 'old-pl', 'name': 'Old', 'owner': 'u1', 'songCount': 2,
                    'entry': [{'id': 'orig-1'}],
                }}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: TruncatedClient())
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'temporary'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)


def _make_playlist_backup_nav_db(path):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE playlist (
            id TEXT PRIMARY KEY, name TEXT, public INTEGER DEFAULT 0,
            owner_id TEXT, rules TEXT DEFAULT ''
        );
        CREATE TABLE playlist_tracks (id INTEGER, playlist_id TEXT, media_file_id TEXT);
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT,
            duration REAL, missing INTEGER DEFAULT 0
        );
        INSERT INTO playlist VALUES ('old-pl', 'Old', 0, 'u1', '');
        INSERT INTO playlist_tracks VALUES (1, 'old-pl', 'orig-1');
        INSERT INTO playlist_tracks VALUES (2, 'old-pl', 'orig-2');
        INSERT INTO media_file VALUES ('orig-1', 'Song 1', 'Art 1', 'Alb 1', 200, 0);
        INSERT INTO media_file VALUES ('orig-2', 'Song 2', 'Art 2', 'Alb 2', 200, 0);
        """
    )
    con.commit()
    con.close()


@pytest.mark.parametrize('song_count_present,song_count_value', [
    (False, None),
    (True, 'bad'),
    (True, -1),
    (True, True),
])
def test_overwrite_falls_back_to_nav_db_when_songcount_missing_or_invalid(
        tmp_path, monkeypatch, song_count_present, song_count_value):
    import playlist_import as pi

    nav_db = tmp_path / 'nav.db'
    _make_playlist_backup_nav_db(nav_db)
    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path), 'nav_db': str(nav_db)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    _prepare_overwrite_store(pi, svc)
    calls = []

    class FallbackClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                if kw.get('id') == 'old-pl':
                    pl = {'id': 'old-pl', 'name': 'Old', 'owner': 'u1'}
                    if song_count_present:
                        pl['songCount'] = song_count_value
                    return {'playlist': pl}
                return {'playlist': {'id': 'old-pl', 'name': 'New', 'entry': [{'id': 's1'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': kw.get('playlistId', 'old-pl'), 'name': kw.get('name')}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: FallbackClient())
    res = pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert res['mode'] == 'overwrite'
    assert any(ep == 'createPlaylist' and kw.get('playlistId') == 'old-pl' for ep, kw in calls)


@pytest.mark.parametrize('song_count_present,song_count_value', [
    (False, None),
    (True, 'bad'),
])
def test_overwrite_aborts_when_songcount_missing_or_invalid_without_nav_db(
        tmp_path, monkeypatch, song_count_present, song_count_value):
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    _prepare_overwrite_store(pi, svc)
    calls = []

    class NoBackupClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                pl = {'id': 'old-pl', 'name': 'Old', 'owner': 'u1', 'entry': [{'id': 'orig-1'}]}
                if song_count_present:
                    pl['songCount'] = song_count_value
                return {'playlist': pl}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: NoBackupClient())
    with pytest.raises(pi.AccountError) as exc:
        pi.apply_stage(svc, 'u1', 'k1', mode='overwrite', skip_auto_fill=True)
    assert exc.value.code == 'temporary'
    assert not any(ep == 'createPlaylist' for ep, _ in calls)


def test_lastfm_shared_rate_failure_warns_and_keeps_conservative_delay(
        tmp_path, monkeypatch, caplog):
    import lastfm_bridge as lb

    monkeypatch.setattr(lb.urllib.request, 'urlopen', lambda req, timeout=20: io.BytesIO(b'{"ok":1}'))
    cfg = {'state_dir': str(tmp_path), 'lastfm_api_key': 'k', 'lastfm_shared_secret': 's'}
    bridge = lb.Bridge(cfg)

    def locked(*a, **k):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(lb.sqlite3, 'connect', locked)
    lb._API_LAST_REQUEST = 0.0
    caplog.set_level(logging.WARNING, logger='lastfm-bridge')
    began = time.monotonic()
    assert bridge.api('user.getInfo') == {'ok': 1}
    assert time.monotonic() - began >= 0.3
    assert any(r.levelno == logging.WARNING and '限流' in r.getMessage() for r in caplog.records)


def test_account_service_fallback_lock_normalizes_equivalent_state_dirs(tmp_path, monkeypatch):
    import account_service as ac

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    lock_abs = ac._integration_fallback_lock({'state_dir': str(data_dir)})
    lock_slash = ac._integration_fallback_lock({'state_dir': str(data_dir) + '/'})
    lock_rel = ac._integration_fallback_lock({'state_dir': 'data'})
    assert lock_abs is lock_slash is lock_rel

