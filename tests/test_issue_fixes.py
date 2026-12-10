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

if 'requests' not in sys.modules:
    sys.modules['requests'] = types.SimpleNamespace(post=mock.MagicMock())
if 'cryptography' not in sys.modules:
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
