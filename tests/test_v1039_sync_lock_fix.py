"""v1.0.39：daily.py 锁外计算/短时写锁 + 订阅同步 CLI 锁忙退出码回归测试。"""
import json
import sqlite3
import sys
import types
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / 'integrations')):
    if p not in sys.path:
        sys.path.insert(0, p)

if 'requests' not in sys.modules:
    from unittest import mock
    sys.modules['requests'] = types.SimpleNamespace(post=mock.MagicMock())


def test_daily_lastfm_and_matching_run_outside_integration_lock(tmp_path, monkeypatch):
    import daily as daily_mod

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT, is_admin INTEGER);
            CREATE TABLE media_file (id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT,
                                     missing INTEGER DEFAULT 0, library_id INTEGER DEFAULT 1, bit_rate REAL DEFAULT 0);
            CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
            CREATE TABLE annotation (user_id TEXT, item_id TEXT, item_type TEXT,
                                     starred INTEGER DEFAULT 0, play_count INTEGER DEFAULT 0, play_date INTEGER DEFAULT 0);
            INSERT INTO user VALUES ('u1', 'alice', 1);
            INSERT INTO media_file (id, title, artist, album, missing, library_id, bit_rate)
                VALUES ('s1', 'Track 1', 'Artist 1', 'Album 1', 0, 1, 320);
            """
        )
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    cfg = {'nav_db': str(nav_db), 'state_dir': str(state_dir), 'nav_url': 'http://127.0.0.1:4533'}

    lock_depth = {'value': 0}
    acquire_calls = []
    compute_lock_depths = []
    write_lock_depths = []

    @contextmanager
    def spy_lock(state_dir_arg, wait_seconds=0.0):
        acquire_calls.append((Path(state_dir_arg), wait_seconds))
        lock_depth['value'] += 1
        try:
            yield True
        finally:
            lock_depth['value'] -= 1

    monkeypatch.setattr(daily_mod, '_integration_lock', spy_lock)

    def fake_seeds(config, user_id, day):
        compute_lock_depths.append(lock_depth['value'])
        return ['s1'], {}, True

    class FakeLastFM:
        def __init__(self, *a, **kw):
            self.allowed_ids = None

        def similar(self, seed):
            compute_lock_depths.append(lock_depth['value'])
            return [{'id': 's1', 'title': 'Track 1', 'artist': 'Artist 1',
                     'musicBrainzId': None, 'bitRate': 320}]

        def artist_recommendations(self, seed):
            compute_lock_depths.append(lock_depth['value'])
            return []

        def cold_start(self, user_id, day):
            compute_lock_depths.append(lock_depth['value'])
            return [{'id': 's1', 'title': 'Track 1', 'artist': 'Artist 1'}]

    create_calls = []

    class FakeClient:
        def __init__(self, url, username, password):
            pass

        def call(self, endpoint, **kw):
            write_lock_depths.append(lock_depth['value'])
            if endpoint == 'getPlaylists':
                return {'playlists': {'playlist': []}}
            if endpoint == 'createPlaylist':
                create_calls.append(kw)
                return {'playlist': {'id': 'pl-daily-1'}}
            if endpoint == 'getPlaylist':
                return {'playlist': {'id': kw['id'], 'public': False, 'owner': 'alice'}}
            return {}

    monkeypatch.setattr(daily_mod, 'accounts', lambda config: [('u1', 'alice', 'pw')])
    monkeypatch.setattr(daily_mod, 'seeds_for', fake_seeds)
    monkeypatch.setattr(daily_mod, 'LastFM', FakeLastFM)
    monkeypatch.setattr(daily_mod, 'Client', FakeClient)

    report = daily_mod.run(cfg, lock_wait_seconds=2.5)
    result = next(r for r in report['results'] if r['user_id'] == 'u1')
    assert result['status'] == 'updated'
    assert create_calls and create_calls[0]['songId'] == ['s1']
    assert compute_lock_depths and all(depth == 0 for depth in compute_lock_depths), \
        '拉取 seeds / Last.fm / 匹配曲目期间绝不能持有 integration.lock'
    assert write_lock_depths and all(depth == 1 for depth in write_lock_depths), \
        '仅在写入 Navidrome 歌单时短时持有 integration.lock'
    assert acquire_calls and any(wait == 2.5 for _, wait in acquire_calls)
    assert lock_depth['value'] == 0, '写入后必须释放 integration.lock'
    state = json.loads((state_dir / 'daily-playlists.json').read_text(encoding='utf-8'))
    assert state['u1']['nav_id'] == 'pl-daily-1'


def test_playlist_import_cli_sync_subscribed_busy_exits_zero(tmp_path, monkeypatch, capsys):
    import playlist_import as pi

    cfg_path = tmp_path / 'account-config.json'
    cfg_path.write_text(json.dumps({'state_dir': str(tmp_path)}), encoding='utf-8')
    lock_waits = []

    @contextmanager
    def busy_lock(state_dir, wait_seconds=0.0):
        lock_waits.append(wait_seconds)
        yield False

    monkeypatch.setattr(pi, '_integration_lock', busy_lock)

    rc = pi._cli_main(['--sync-subscribed', str(cfg_path), '--lock-wait-seconds', '0'])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert lock_waits == [0.0]
    assert payload['skipped'] is True
    assert payload['reason'] == 'busy'
    assert payload['errors'] == 0

    monkeypatch.setattr(
        pi,
        'sync_subscribed_playlists',
        lambda *a, **kw: {
            'checked': 1, 'updated': 0, 'total_added': 0, 'errors': 1,
            'skipped': True, 'reason': 'busy', 'details': [],
        },
    )
    assert pi._cli_main(['--sync-subscribed', str(cfg_path)]) == 1
