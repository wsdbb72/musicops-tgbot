"""2026-12-21 线上痛点优化回归：MusicBrainz 瞬态重试与 Bot 网络/错误提示。"""
import json
import sys
import time
import types
import urllib.error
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


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_mb_time(monkeypatch, mb):
    sleeps = []
    monkeypatch.setattr(
        mb, 'time',
        types.SimpleNamespace(monotonic=time.monotonic, time=time.time,
                              sleep=lambda seconds: sleeps.append(seconds)),
    )
    return sleeps


def test_mb_503_retry_honors_retry_after_then_succeeds(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    sleeps = _fake_mb_time(monkeypatch, mb)
    calls = []

    def fake_urlopen(req, timeout=15):
        calls.append(getattr(req, 'full_url', req))
        if len(calls) == 1:
            err = urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable',
                                         {'Retry-After': '2'}, None)
            raise err
        return _Resp({'artists': [{'id': 'a1', 'name': 'Taylor Swift'}]})

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    out = mb._mb_get('artist', {'query': 'Taylor Swift', 'limit': '5'})
    assert out['artists'][0]['name'] == 'Taylor Swift'
    assert len(calls) == 2
    assert sleeps == [2.0]


def test_mb_429_retries_exhausted_default_backoff_and_backoff(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    sleeps = _fake_mb_time(monkeypatch, mb)
    calls = []

    def fake_urlopen(req, timeout=15):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 429, 'Too Many Requests', None, None)

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(mb.MusicOpsError) as exc:
        mb._mb_get('artist', {'query': 'retry-test', 'limit': '1'})
    assert '429' in str(exc.value)
    assert len(calls) == 4
    assert sleeps == [1.5, 3.0, 6.0]
    with pytest.raises(mb.MusicOpsError):
        mb._mb_get('artist', {'query': 'retry-test', 'limit': '1'})
    assert len(calls) == 4


def test_mb_503_retry_after_clamped_to_cap(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_RETRY_BUDGET', 100.0)
    sleeps = _fake_mb_time(monkeypatch, mb)

    def fake_urlopen(req, timeout=15):
        raise urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable',
                                     {'Retry-After': '999'}, None)

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(mb.MusicOpsError):
        mb._mb_get('release-group', {'artist': 'm', 'type': 'album|ep', 'limit': '1', 'offset': '0'})
    assert all(0.0 <= delay <= mb._MB_RETRY_MAX_DELAY for delay in sleeps)
    assert sleeps == [mb._MB_RETRY_MAX_DELAY] * 3


def test_mb_discography_partial_page_failure_keeps_previous_pages(monkeypatch):
    import musicops_bridge as mb

    def fake_mb_get(path, params):
        offset = int(params.get('offset', 0))
        if offset == 0:
            return {
                'release-group-count': 150,
                'release-groups': [
                    {'id': f'rg-{i}', 'title': f'Album {i}', 'first-release-date': '2020-01-01',
                     'primary-type': 'Album', 'secondary-types': []}
                    for i in range(100)
                ],
            }
        raise mb.MusicOpsError('MusicBrainz 查询失败：HTTP Error 503: Service Temporarily Unavailable')

    monkeypatch.setattr(mb, '_mb_get', fake_mb_get)
    res = mb.fetch_mb_artist_discography('mbid-taylor', 'Taylor Swift')
    assert len(res) == 100
    assert res[0]['title']
    assert res.complete is False and res.truncated is True
    assert '第 2 页拉取失败' in res.reason
    assert '已保留前 1 页' in res.reason


def test_bot_friendly_errors_and_readonly_retry(monkeypatch):
    import bot_accounts as ba

    sent = []
    state = ba.State(filename=str(Path('/tmp') / f'bot-test-{time.time_ns()}.sqlite'))
    ui = ba.AccountUI(lambda uid, text, **kw: sent.append(text), lambda *a, **k: None,
                      'bot', '', state=state, client=object())
    ui.error(1, {'code': 'musicops', 'message': 'MusicOps 返回错误：AI 未鉴权 (401)'})
    assert '重新登录' in sent[-1] or '鉴权' in sent[-1]
    ui.error(1, {'code': 'musicops', 'message': 'cache full'})
    assert '缓存' in sent[-1]
    ui.error(1, {'code': 'temporary', 'message': 'Traceback (most recent call last):\n  File "x.py", line 1'})
    assert 'Traceback' not in sent[-1]

    class TransientConn(Exception):
        pass

    class TransientTimeout(Exception):
        pass

    calls = []
    sleeps = []

    def post(*args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise TransientConn('connection reset')
        return types.SimpleNamespace(json=lambda: {'ok': True, 'events': []})

    monkeypatch.setattr(ba, 'requests', types.SimpleNamespace(
        post=post,
        exceptions=types.SimpleNamespace(ConnectionError=TransientConn, Timeout=TransientTimeout),
    ))
    monkeypatch.setattr(ba, 'time', types.SimpleNamespace(sleep=lambda s: sleeps.append(s)))
    result = ba.Client().call(1, 'find')
    assert result.get('ok') is True
    assert len(calls) == 3 and sleeps == [0.5, 1.0]

    calls.clear()
    sleeps.clear()

    def always_fail(*args, **kwargs):
        calls.append(1)
        raise TransientTimeout('timed out')

    monkeypatch.setattr(ba.requests, 'post', always_fail)
    result = ba.Client().call(1, 'status')
    assert result.get('ok') is False and '超时' in result.get('message', '')
    assert len(calls) == 3
    assert 'timed out' not in result.get('message', '')

def test_mb_retry_budget_limits_single_timeout_and_total_delay(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_RETRY_BUDGET', 2.0)
    clock = [1000.0]
    sleeps = []
    timeouts = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(
        mb, 'time',
        types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=fake_sleep),
    )

    def fake_urlopen(req, timeout=15):
        timeouts.append(timeout)
        clock[0] += min(0.5, timeout)
        raise urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable', None, None)

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(mb.MusicOpsError) as exc:
        mb._mb_get('artist', {'query': 'budget-test', 'limit': '1'})
    assert '503' in str(exc.value)
    assert timeouts and timeouts[0] <= 2.0
    assert sleeps and sum(sleeps) <= 2.0
    assert clock[0] - 1000.0 <= 2.0 + 1e-6


def test_mb_retry_budget_exhausted_skips_large_retry_after(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_MB_CACHE', {})
    monkeypatch.setattr(mb, '_MB_INFLIGHT', {})
    monkeypatch.setattr(mb, '_MB_LAST_REQUEST', 0.0)
    monkeypatch.setattr(mb, '_MB_MIN_INTERVAL', 0.0)
    monkeypatch.setattr(mb, '_MB_BACKOFF_UNTIL', 0.0)
    monkeypatch.setattr(mb, '_MB_RETRY_BUDGET', 25.0)
    sleeps = _fake_mb_time(monkeypatch, mb)
    calls = []

    def fake_urlopen(req, timeout=15):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable',
                                     {'Retry-After': '999'}, None)

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(mb.MusicOpsError):
        mb._mb_get('artist', {'query': 'budget-999', 'limit': '1'})
    assert len(calls) == 1
    assert sleeps == []


def test_bot_events_is_not_retried_on_transient_failure(monkeypatch):
    import bot_accounts as ba

    class TransientConn(Exception):
        pass

    class TransientTimeout(Exception):
        pass

    calls = []
    sleeps = []

    def post(*args, **kwargs):
        calls.append(1)
        raise TransientConn('connection reset')

    monkeypatch.setattr(ba, 'requests', types.SimpleNamespace(
        post=post,
        exceptions=types.SimpleNamespace(ConnectionError=TransientConn, Timeout=TransientTimeout),
    ))
    monkeypatch.setattr(ba, 'time', types.SimpleNamespace(sleep=lambda s: sleeps.append(s)))
    result = ba.Client().call(1, 'events')
    assert result.get('ok') is False
    assert len(calls) == 1
    assert sleeps == []


def test_bot_error_mapping_avoids_false_positive_counts_and_technical_exceptions():
    import bot_accounts as ba

    # 正常业务文案中的数字不能被误判为 HTTP 限流/超时
    msg = ba._friendly_error_text({'code': 'musicops', 'message': '歌单包含 503 首曲目，ID 1429 已存在'})
    assert msg == '歌单包含 503 首曲目，ID 1429 已存在'
    assert '重新登录' in ba._friendly_error_text({'message': 'AI authentication failed (401)'})
    assert '重新登录' in ba._friendly_error_text({'message': 'auth failed'})
    assert '请求过于频繁' in ba._friendly_error_text({'message': 'HTTP 429 Too Many Requests'})
    assert '超时' in ba._friendly_error_text({'message': 'HTTP Error 503: Service Unavailable'})
    # 技术异常类名不能原样泄露
    for raw in ("KeyError: 'uid'", 'ValueError: invalid literal', 'RuntimeError: boom',
                'sqlite3.OperationalError: database is locked'):
        text = ba._friendly_error_text({'code': 'temporary', 'message': raw})
        assert raw.split(':', 1)[0] not in text
        assert '操作暂未完成' in text

