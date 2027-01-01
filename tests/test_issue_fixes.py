import json
import sqlite3
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / 'integrations')):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=mock.MagicMock())
try:
    import cryptography.hazmat.primitives.ciphers.aead  # noqa: F401
except ImportError:
    c_mod = types.ModuleType('cryptography')
    c_haz = types.ModuleType('cryptography.hazmat')
    c_prim = types.ModuleType('cryptography.hazmat.primitives')
    c_ciph = types.ModuleType('cryptography.hazmat.primitives.ciphers')
    c_aead = types.ModuleType('cryptography.hazmat.primitives.ciphers.aead')
    c_aead.AESGCM = mock.MagicMock()
    for name, mod in (
        ('cryptography', c_mod),
        ('cryptography.hazmat', c_haz),
        ('cryptography.hazmat.primitives', c_prim),
        ('cryptography.hazmat.primitives.ciphers', c_ciph),
        ('cryptography.hazmat.primitives.ciphers.aead', c_aead),
    ):
        sys.modules[name] = mod

import bot_accounts
import musicops_bridge
from integrations import lastfm_bridge, playlist_import


# ---------------------------------------------------------------------------
# A10-1 [P0] 订阅归属表支持多 owner 集合，不互相覆盖/误删
# ---------------------------------------------------------------------------
def test_a10_1_multi_owner_subscriptions(tmp_path, monkeypatch):
    owners_file = tmp_path / 'sub-owners.json'
    album_file = tmp_path / 'album-subscriptions.json'
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', owners_file)
    monkeypatch.setattr(musicops_bridge, 'ALBUM_SUBS_FILE', album_file)
    monkeypatch.setattr(musicops_bridge, 'ADMIN_TG_ID', 999999)

    pid = 'album-abc1234567'
    album_file.write_text(json.dumps([{'id': pid, 'artist': 'A', 'album': 'B'}]), encoding='utf-8')

    # 用户 1001 与 1002 先后订阅同一张专辑
    musicops_bridge.record_sub_owner(pid, 1001)
    musicops_bridge.record_sub_owner(pid, 1002)

    assert musicops_bridge.can_manage_sub(1001, pid) is True
    assert musicops_bridge.can_manage_sub(1002, pid) is True
    assert musicops_bridge.can_manage_sub(1003, pid) is False

    # 用户 1002 取消订阅时，仅解除自己的归属，不删除底层共享订阅
    res = musicops_bridge.delete_subscription(pid, tg_id=1002, is_admin=False)
    assert res.get('ok') is True
    assert res.get('detached') is True
    assert musicops_bridge.can_manage_sub(1001, pid) is True
    assert musicops_bridge.can_manage_sub(1002, pid) is False
    assert len(json.loads(album_file.read_text(encoding='utf-8'))) == 1

    # 最后一位 owner 1001 取消时，真正删除底层订阅
    res2 = musicops_bridge.delete_subscription(pid, tg_id=1001, is_admin=False)
    assert res2.get('ok') is True
    assert not res2.get('detached')
    assert json.loads(album_file.read_text(encoding='utf-8')) == []


# ---------------------------------------------------------------------------
# A10-2 [P1] 分批入队失败重试与如实汇报失败批次
# ---------------------------------------------------------------------------
def test_a10_2_batched_enqueue_retries_and_reports_failures(monkeypatch):
    calls = []

    def fake_v1(path, payload=None, timeout=180):
        indices = (payload or {}).get('indices') or []
        calls.append(indices[0] if indices else -1)
        # 第 2 批（indices 从 200 开始）持续失败
        if indices and indices[0] == 200:
            raise musicops_bridge.MusicOpsError('502 Bad Gateway')
        return {
            'ok': True,
            'report': {
                'created': ['t1'],
                'albums': 1,
                'skipped': [],
                'unmatched': ['u1'],
            },
        }

    monkeypatch.setattr(musicops_bridge, '_v1', fake_v1)
    out = musicops_bridge._enqueue_playlist_batched(
        'job-1', total_tracks=450, complete_album=False, batch_size=200, max_retries=2, retry_delay=0.0
    )
    assert out['ok'] is False
    rep = out['report']
    assert rep['failed_batches'] == 1
    assert rep['failed_ranges'] == [[200, 400]]
    assert rep['unmatched_count'] == 2
    # 第 2 批被调用了 1 + 2 = 3 次
    assert calls.count(200) == 3


# ---------------------------------------------------------------------------
# A10-3 [P1] 统一 Bot Token 解析，缺 token 时明确报错不静默
# ---------------------------------------------------------------------------
def test_a10_3_token_resolution_and_fail_fast(monkeypatch):
    monkeypatch.delenv('MUSIC_TELEGRAM_TOKEN', raising=False)
    monkeypatch.delenv('TG_TOKEN', raising=False)
    monkeypatch.delenv('TELEGRAM_BOT_TOKEN', raising=False)
    monkeypatch.setattr(musicops_bridge.os.path, 'isfile', lambda p: False)

    assert musicops_bridge._read_tg_bot_token() == ''
    assert musicops_bridge._send_tg_text(12345, 'hello') is False
    with pytest.raises(musicops_bridge.MusicOpsError):
        musicops_bridge.qobuz_direct_send_async(12345, 'track-1', 'Title', 'Artist')

    monkeypatch.setenv('TG_TOKEN', 'fallback-tg-token')
    assert musicops_bridge._read_tg_bot_token() == 'fallback-tg-token'


# ---------------------------------------------------------------------------
# A10-4 [P1] 状态文件损坏时备份并拒绝覆写，同时兼容 UTF-8 BOM
# ---------------------------------------------------------------------------
def test_a10_4_corrupt_state_file_backed_up_not_overwritten(tmp_path):
    state_file = tmp_path / 'sub-owners.json'
    state_file.write_text('{corrupt json', encoding='utf-8')

    with pytest.raises(musicops_bridge.MusicOpsError):
        musicops_bridge._update_json_file(state_file, dict, lambda d: {**d, 'a': [1]})

    backups = list(tmp_path.glob('sub-owners.json.corrupt-*'))
    assert len(backups) == 1
    assert backups[0].read_text(encoding='utf-8') == '{corrupt json'

    # 顶层类型不符也应备份并拒绝覆写
    list_file = tmp_path / 'album-subscriptions.json'
    list_file.write_text('{"wrong": "type"}', encoding='utf-8')
    with pytest.raises(musicops_bridge.MusicOpsError):
        musicops_bridge._update_json_file(list_file, list, lambda rows: rows)
    assert len(list(tmp_path.glob('album-subscriptions.json.corrupt-*'))) == 1

    # UTF-8 BOM 文件应能正常解析
    bom_file = tmp_path / 'bom.json'
    bom_file.write_bytes(b'\xef\xbb\xbf{"k": [1001]}')
    res = musicops_bridge._update_json_file(bom_file, dict, lambda d: {**d, 'k2': [1002]})
    assert res == {'k': [1001], 'k2': [1002]}


# ---------------------------------------------------------------------------
# A11-1 [P1] Last.fm collect() 跳过坏 roon-sync 记录且 run() 隔离阶段异常
# ---------------------------------------------------------------------------
def test_a11_1_lastfm_collect_skips_corrupt_roon_payload(tmp_path):
    nav_db = tmp_path / 'navidrome.db'
    with sqlite3.connect(nav_db) as conn:
        conn.execute('CREATE TABLE user (id TEXT, user_name TEXT)')
        conn.execute("INSERT INTO user VALUES ('u1', 'wsdbb72')")
        conn.execute(
            'CREATE TABLE scrobbles (id INTEGER, user_id TEXT, media_file_id TEXT, submission_time INTEGER)'
        )
        conn.execute(
            'CREATE TABLE media_file (id TEXT, title TEXT, artist TEXT, album TEXT, duration INTEGER)'
        )

    roon_db = tmp_path / 'roon-sync.sqlite'
    with sqlite3.connect(roon_db) as conn:
        conn.execute('CREATE TABLE events (track TEXT, payload TEXT, state TEXT)')
        conn.execute("INSERT INTO events VALUES ('t1', '{bad json', 'sent')")
        conn.execute("INSERT INTO events VALUES ('t2', '{\"duration\": 10}', 'sent')")
        conn.execute(
            "INSERT INTO events VALUES ('t3', '{\"duration\": 20, \"listened\": 10, \"at\": 1700000000}', 'sent')"
        )

    cfg = {
        'state_dir': str(tmp_path),
        'nav_db': str(nav_db),
        'lastfm_db': str(tmp_path / 'lastfm.sqlite'),
        'lastfm_api_key': 'k',
        'lastfm_api_secret': 's',
    }
    bridge = lastfm_bridge.Bridge(cfg)
    # 不应抛异常
    bridge.collect()


# ---------------------------------------------------------------------------
# A11-2 [P1] start_import 失败返回 None，不误触发 register_sync
# ---------------------------------------------------------------------------
def test_a11_2_start_import_failure_returns_none():
    fake_client = mock.MagicMock()
    fake_client.call.return_value = {'ok': False, 'message': '歌单私密'}
    sent = []

    accounts = object.__new__(bot_accounts.AccountUI)
    accounts.client = fake_client
    accounts.send = lambda uid, text, **kw: sent.append(text) or {'ok': True}
    accounts.error = lambda uid, res: sent.append(str(res)) or {'ok': True}

    out = accounts.start_import(1001, 'https://music.163.com/playlist?id=1', auto_apply=True)
    assert out is None


# ---------------------------------------------------------------------------
# A11-3 [P1] 补齐歌单名称按用户/会话隔离，避免同名互相覆盖
# ---------------------------------------------------------------------------
def test_a11_3_scoped_fill_playlist_name_is_unique():
    n1 = playlist_import._scoped_fill_playlist_name('userA', 'sess-1', '我喜欢的音乐')
    n2 = playlist_import._scoped_fill_playlist_name('userB', 'sess-1', '我喜欢的音乐')
    assert n1.startswith('[补齐]我喜欢的音乐-')
    assert n2.startswith('[补齐]我喜欢的音乐-')
    assert n1 != n2


# ---------------------------------------------------------------------------
# A11-4 [P1] 三张平台域名白名单一致，移除未实现的 tidal.com
# ---------------------------------------------------------------------------
def test_a11_4_domain_whitelists_consistent():
    accounts = object.__new__(bot_accounts.AccountUI)
    assert accounts.playlist_link('https://tidal.com/browse/playlist/123') is None
    assert accounts.playlist_link('https://migu.cn/playlist/1') is not None
    assert accounts.playlist_link('https://luna.music.douyin.com/p/1') is not None
    assert accounts.playlist_link('https://163cn.link/abc') is not None
    assert playlist_import.platform_of('https://163cn.link/abc') == 'netease'
    assert musicops_bridge.detect_platform('https://163cn.link/abc') == 'netease'


# ---------------------------------------------------------------------------
# Issue #3-1 [P1] 订阅创建后立即落盘 owner，避免 enqueue 失败形成孤儿订阅
# ---------------------------------------------------------------------------
def test_issue3_1_owner_recorded_before_enqueue_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    monkeypatch.setattr(musicops_bridge, 'expand_short_url', lambda u: u)

    def fake_v1(path, payload=None, method='POST', timeout=30):
        if path == '/v1/playlists/fetch':
            return {'id': 'pl-orphan-1', 'job_id': 'job-1', 'track_count': 10, 'name': '测试歌单'}
        if path == '/v1/subscriptions':
            return {'ok': True}
        if path == '/v1/playlists/enqueue':
            raise musicops_bridge.MusicOpsError('enqueue boom')
        return {'ok': True}

    monkeypatch.setattr(musicops_bridge, '_v1', fake_v1)

    with pytest.raises(musicops_bridge.MusicOpsError, match='enqueue boom'):
        musicops_bridge.process_playlist(
            'https://music.163.com/playlist?id=12345',
            subscribe=True,
            tg_id=2001,
        )

    owners = musicops_bridge._load_sub_owners()
    assert owners.get('pl-orphan-1') == [2001]


# ---------------------------------------------------------------------------
# Issue #3-2 [P1] 订阅同步 CLI 与在线入口获取 integration.lock 互斥
# ---------------------------------------------------------------------------
def test_issue3_2_sync_subscribed_acquires_integration_lock(tmp_path, monkeypatch):
    from contextlib import contextmanager

    cfg_path = tmp_path / 'account-config.json'
    cfg_path.write_text(json.dumps({'state_dir': str(tmp_path)}), encoding='utf-8')

    @contextmanager
    def busy_lock(state_dir, wait_seconds=0.0):
        yield False

    monkeypatch.setattr(playlist_import, '_integration_lock', busy_lock)

    class DummyService:
        config = {'state_dir': str(tmp_path)}

    res = playlist_import.sync_subscribed_playlists(DummyService())
    assert res['skipped'] is True
    assert res['reason'] == 'busy'

    rc = playlist_import._cli_main(['--sync-subscribed', str(cfg_path)])
    assert rc == 0


# ---------------------------------------------------------------------------
# Issue #3-3 [P1] Subsonic error.code=70 透传到异常信息
# ---------------------------------------------------------------------------
def test_issue3_3_subsonic_error_code_70_preserved(monkeypatch):
    import integrations.daily as daily

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                'subsonic-response': {
                    'status': 'failed',
                    'error': {'code': 70, 'message': 'Playlist not found'},
                }
            }).encode('utf-8')

    monkeypatch.setattr(daily.urllib.request, 'urlopen', lambda req, timeout=45: FakeResp())
    client = daily.Client('http://127.0.0.1:4533', 'u', 'p')
    with pytest.raises(RuntimeError) as exc_info:
        client.call('getPlaylist', id='missing-1')
    msg = str(exc_info.value).lower()
    assert 'code=70' in msg
    assert 'not found' in msg


# ---------------------------------------------------------------------------
# Issue #3-4 [P1] Deezer/Qobuz/汽水兜底后台分批入队失败记录补偿并推送回执
# ---------------------------------------------------------------------------
def test_issue3_4_fallback_enqueue_records_failure_and_notifies(tmp_path, monkeypatch):
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')

    def fake_v1(path, payload=None, method='POST', timeout=30):
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-fb-1', 'name': '兜底大歌单'}}
        if path == '/v1/subscriptions':
            return {'ok': True}
        return {'ok': True}

    monkeypatch.setattr(musicops_bridge, '_v1', fake_v1)
    monkeypatch.setattr(
        musicops_bridge,
        '_enqueue_playlist_batched',
        lambda *a, **kw: {
            'ok': False,
            'queued': 50,
            'report': {
                'created_count': 50,
                'albums': 5,
                'skipped_count': 0,
                'unmatched_count': 0,
                'failed_batches': 1,
                'failed_ranges': [[100, 120]],
            },
        },
    )

    sent_msgs = []
    monkeypatch.setattr(musicops_bridge, '_send_tg_text', lambda uid, text: sent_msgs.append((uid, text)) or True)

    # 同步执行后台线程以便断言
    class SyncThread:
        def __init__(self, target=None, daemon=True):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr(musicops_bridge.threading, 'Thread', SyncThread)

    lines = [f'Artist {i} - Track {i}' for i in range(120)]
    res = musicops_bridge._save_and_enqueue_lines(
        '兜底大歌单', lines, 'deezer', subscribe=True, interval_hours=6, complete_album=False, tg_id=3001
    )
    assert res['async_enqueue'] is True
    failed_file = tmp_path / 'failed-enqueue-batches.json'
    assert failed_file.exists()
    rows = json.loads(failed_file.read_text(encoding='utf-8'))
    assert len(rows) == 1
    assert rows[0]['playlist_id'] == 'pl-fb-1'
    assert rows[0]['failed_batches'] == 1
    assert len(sent_msgs) == 1
    assert sent_msgs[0][0] == 3001
    assert '部分失败' in sent_msgs[0][1]


# ---------------------------------------------------------------------------
# Issue #3-5 [P1] _send_tg_text 校验 ok 字段且 .env.example 包含 token
# ---------------------------------------------------------------------------
def test_issue3_5_send_tg_text_checks_ok_and_env_example_has_token(monkeypatch):
    monkeypatch.setattr(musicops_bridge, '_read_tg_bot_token', lambda: 'fake-token')

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({'ok': False, 'description': 'Forbidden'}).encode('utf-8')

    monkeypatch.setattr(musicops_bridge.urllib.request, 'urlopen', lambda req, timeout=15: FakeResp())
    assert musicops_bridge._send_tg_text(1001, 'hello') is False

    env_example = (ROOT / '.env.example').read_text(encoding='utf-8')
    assert 'MUSIC_TELEGRAM_TOKEN=' in env_example


# ---------------------------------------------------------------------------
# Issue #3-6 [P1] Last.fm collect 跳过 duration/listened 为 null/字符串/布尔的坏记录
# ---------------------------------------------------------------------------
def test_issue3_6_lastfm_collect_skips_null_and_string_duration(tmp_path):
    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as db:
        db.execute('CREATE TABLE user (id TEXT, user_name TEXT)')
        db.execute("INSERT INTO user VALUES ('u1', 'wsdbb72')")
        db.execute('CREATE TABLE scrobbles (id INTEGER, user_id TEXT, media_file_id TEXT, submission_time INTEGER)')
        db.execute('CREATE TABLE media_file (id TEXT, title TEXT, artist TEXT, album TEXT, duration INTEGER)')

    roon_db = tmp_path / 'roon-sync.sqlite'
    with sqlite3.connect(roon_db) as db:
        db.execute('CREATE TABLE events (track TEXT, payload TEXT, state TEXT)')
        db.execute("INSERT INTO events VALUES ('t1', ?, 'sent')", (json.dumps({'duration': None, 'listened': 10, 'at': 1700000001}),))
        db.execute("INSERT INTO events VALUES ('t2', ?, 'sent')", (json.dumps({'duration': 'bad', 'listened': 10, 'at': 1700000002}),))
        db.execute("INSERT INTO events VALUES ('t3', ?, 'sent')", (json.dumps({'duration': 200, 'listened': None, 'at': 1700000003}),))
        db.execute("INSERT INTO events VALUES ('t4', ?, 'sent')", (json.dumps({'duration': True, 'listened': 10, 'at': 1700000004}),))

    bridge = lastfm_bridge.Bridge({
        'state_dir': str(tmp_path),
        'nav_db': str(nav_db),
        'lastfm_db': str(tmp_path / 'lastfm.sqlite'),
        'lastfm_api_key': 'k',
        'lastfm_api_secret': 's',
    })
    bridge.collect()


# ---------------------------------------------------------------------------
# Issue #3-7 [P1] detect_platform 对未知平台返回 unknown 而非 netease
# ---------------------------------------------------------------------------
def test_issue3_7_detect_platform_unknown_not_netease():
    assert musicops_bridge.detect_platform('https://tidal.com/browse/playlist/123') == 'unknown'
    assert musicops_bridge.detect_platform('https://example.com/playlist/1') == 'unknown'
    with pytest.raises(musicops_bridge.MusicOpsError, match='暂不支持该音乐平台链接'):
        musicops_bridge.process_playlist('https://tidal.com/browse/playlist/123', subscribe=False)


# ---------------------------------------------------------------------------
# Issue #3-8 [P0 残留] delete_subscription 远端删除失败时保留 owner 记录
# ---------------------------------------------------------------------------
def test_issue3_8_delete_subscription_preserves_owner_on_remote_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')

    musicops_bridge.record_sub_owner('pl-keep', 1001)

    def fail_v1(path, payload=None, method='POST', timeout=30):
        raise musicops_bridge.MusicOpsError('remote delete failed')

    monkeypatch.setattr(musicops_bridge, '_v1', fail_v1)

    with pytest.raises(musicops_bridge.MusicOpsError, match='remote delete failed'):
        musicops_bridge.delete_subscription('pl-keep', tg_id=1001, is_admin=False)

    owners = musicops_bridge._load_sub_owners()
    assert owners.get('pl-keep') == [1001]
