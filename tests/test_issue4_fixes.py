import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / 'integrations')):
    if p not in sys.path:
        sys.path.insert(0, p)

if 'requests' not in sys.modules:
    from unittest import mock
    sys.modules['requests'] = types.SimpleNamespace(post=mock.MagicMock())

import musicops_bridge
from integrations import playlist_import


# ---------------------------------------------------------------------------
# Issue #4-1 [P1] 无 fcntl（Windows）时同步锁不能在非阻塞调用上传 timeout
# ---------------------------------------------------------------------------
def test_issue4_1_windows_fallback_lock_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(playlist_import, 'fcntl', None)
    # 模拟没有 job_lock 模块的环境
    monkeypatch.setitem(sys.modules, 'job_lock', None)

    with playlist_import._integration_lock(str(tmp_path), wait_seconds=0.0) as acquired:
        assert acquired is True
        # 同一线程重入不算占用，用另一个线程验证真正被占用时立即返回 False
        results = []

        def _try():
            with playlist_import._integration_lock(str(tmp_path), wait_seconds=0.0) as got:
                results.append(got)

        worker = threading.Thread(target=_try)
        worker.start()
        worker.join()

        def _try_wait():
            with playlist_import._integration_lock(str(tmp_path), wait_seconds=0.05) as got:
                results.append(got)

        waiter = threading.Thread(target=_try_wait)
        waiter.start()
        waiter.join()

    assert results == [False, False]
    # 释放后可以重新获取（阻塞等待分支同样不能抛 ValueError）
    with playlist_import._integration_lock(str(tmp_path), wait_seconds=0.05) as acquired:
        assert acquired is True


# ---------------------------------------------------------------------------
# Issue #4-2 [P2] 中断的订阅创建：占位可对账补回 owner，孤儿不再无主
# ---------------------------------------------------------------------------
def _pending_entry(url, uid, pid=''):
    return {
        musicops_bridge.PENDING_CLAIM_KEY: {
            musicops_bridge._pending_claim_key(url): {
                'url': url,
                'tg_ids': [uid],
                'at': time.time(),
                'playlist_id': pid,
            }
        }
    }


def test_issue4_2_reconcile_claims_pending_owner(tmp_path, monkeypatch):
    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', owners_file)
    url = 'https://music.163.com/playlist?id=999888'
    owners_file.write_text(json.dumps(_pending_entry(url, 3001, pid='pl-crash-1')), encoding='utf-8')
    monkeypatch.setattr(
        musicops_bridge,
        'list_subscriptions',
        lambda: [{'playlist_id': 'pl-crash-1', 'name': '中断的歌单'}],
    )

    res = musicops_bridge.reconcile_sub_owners(force=True)

    owners = musicops_bridge._load_sub_owners()
    assert owners.get('pl-crash-1') == [3001]
    assert musicops_bridge.PENDING_CLAIM_KEY not in owners
    assert res['claimed'] == 1
    assert musicops_bridge.can_manage_sub(3001, 'pl-crash-1') is True


def test_issue4_2_reconcile_drops_placeholder_when_remote_missing(tmp_path, monkeypatch):
    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', owners_file)
    url = 'https://music.163.com/playlist?id=111'
    # 超过 300s 宽限期后，远端仍不存在时清理占位
    entry = _pending_entry(url, 3002, pid='pl-gone')
    for rec in entry[musicops_bridge.PENDING_CLAIM_KEY].values():
        rec['at'] = time.time() - 360
    owners_file.write_text(json.dumps(entry), encoding='utf-8')
    monkeypatch.setattr(musicops_bridge, 'list_subscriptions', lambda: [])

    musicops_bridge.reconcile_sub_owners(force=True)

    owners = musicops_bridge._load_sub_owners()
    assert 'pl-gone' not in owners
    assert musicops_bridge.PENDING_CLAIM_KEY not in owners


def test_issue4_2_reconcile_keeps_fresh_unknown_placeholder(tmp_path, monkeypatch):
    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', owners_file)
    url = 'https://music.163.com/playlist?id=222'
    owners_file.write_text(json.dumps(_pending_entry(url, 3003)), encoding='utf-8')
    monkeypatch.setattr(musicops_bridge, 'list_subscriptions', lambda: [])

    musicops_bridge.reconcile_sub_owners(force=True)

    pending = musicops_bridge._load_sub_owners().get(musicops_bridge.PENDING_CLAIM_KEY) or {}
    assert musicops_bridge._pending_claim_key(url) in pending


def test_issue4_2_placeholder_written_before_remote_create(tmp_path, monkeypatch):
    """fetch 抛错时占位仍保留，随后可对账；成功时占位与 owner 一次写入。"""
    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', owners_file)
    monkeypatch.setattr(musicops_bridge, 'expand_short_url', lambda u: u)
    monkeypatch.setattr(musicops_bridge, '_last_sub_reconcile', time.time())
    seen = {}

    def failing_v1(path, payload=None, method='POST', timeout=30):
        if path == '/v1/playlists/fetch':
            seen['pending'] = musicops_bridge._load_sub_owners()
            raise musicops_bridge.MusicOpsError('fetch boom')
        return {'ok': True}

    monkeypatch.setattr(musicops_bridge, '_v1', failing_v1)
    url = 'https://music.163.com/playlist?id=333'
    with pytest.raises(musicops_bridge.MusicOpsError, match='fetch boom'):
        musicops_bridge.process_playlist(url, subscribe=True, tg_id=3004)

    assert musicops_bridge._pending_claim_key(url) in (seen['pending'].get(musicops_bridge.PENDING_CLAIM_KEY) or {})
    assert 'pl-ok-1' not in seen['pending']

    def ok_v1(path, payload=None, method='POST', timeout=30):
        if path == '/v1/playlists/fetch':
            return {'id': 'pl-ok-1', 'job_id': 'job-ok', 'track_count': 1, 'name': '正常歌单'}
        if path == '/v1/playlists/enqueue':
            return {'ok': True, 'queued': 1}
        return {'ok': True}

    monkeypatch.setattr(musicops_bridge, '_v1', ok_v1)
    monkeypatch.setattr(musicops_bridge.threading, 'Thread', lambda *a, **k: types.SimpleNamespace(start=lambda: None))
    musicops_bridge.process_playlist(url, subscribe=True, tg_id=3004)

    owners = musicops_bridge._load_sub_owners()
    assert owners.get('pl-ok-1') == [3004]
    assert musicops_bridge.PENDING_CLAIM_KEY not in owners


def test_issue4_2_reconcile_claims_pid_only_placeholder(tmp_path, monkeypatch):
    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(musicops_bridge, 'SUB_OWNERS_FILE', owners_file)
    key = musicops_bridge._record_pending_sub_claim('', 3005, pid='pl-pidonly')
    assert key
    monkeypatch.setattr(
        musicops_bridge,
        'list_subscriptions',
        lambda: [{'playlist_id': 'pl-pidonly', 'name': '内置歌单'}],
    )
    musicops_bridge.reconcile_sub_owners(force=True)
    owners = musicops_bridge._load_sub_owners()
    assert owners.get('pl-pidonly') == [3005]
    assert musicops_bridge.PENDING_CLAIM_KEY not in owners


# ---------------------------------------------------------------------------
# Issue #4-3 [P2] 裸数字 ID 与不带 scheme 的链接仍按网易云识别
# ---------------------------------------------------------------------------
def test_issue4_3_detect_platform_legacy_defaults():
    assert musicops_bridge.detect_platform('12345') == 'netease'
    assert musicops_bridge.detect_platform('music.163.com/playlist?id=12345') == 'netease'
    assert musicops_bridge.detect_platform('https://music.163.com/playlist?id=12345') == 'netease'
    assert musicops_bridge.detect_platform('y.qq.com/n/ryqq/playlist/1') == 'qqmusic'
    # 未知平台仍报 unknown，不再误投网易云
    assert musicops_bridge.detect_platform('https://tidal.com/browse/playlist/123') == 'unknown'
    assert musicops_bridge.detect_platform('随便一句话') == 'unknown'
    assert playlist_import.platform_of('12345') == 'netease'
    assert playlist_import.platform_of('music.163.com/playlist?id=12345') == 'netease'
    assert playlist_import.platform_of('https://tidal.com/browse/playlist/123') is None
