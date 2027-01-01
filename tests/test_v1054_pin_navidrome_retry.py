"""v1.0.54: pin_chart_playlists 在 Navidrome 数据库被长扫描锁住时重试登录/列表。"""
import io
import json
import sys
import time as real_time
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT, ROOT / 'integrations'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_nav_login_retries_timeout_until_navidrome_unlocks(monkeypatch):
    import pin_chart_playlists as pin

    monkeypatch.setattr(pin, 'nav_admin_credentials', lambda cfg: ('madun', 'secret'))
    monkeypatch.setattr(pin.time, 'sleep', lambda *_: None)
    attempts = []

    def fake_urlopen(request, timeout=0):
        attempts.append(timeout)
        if len(attempts) < 3:
            raise TimeoutError('timed out')
        return _Response(json.dumps({'token': 'ok-token'}).encode())

    monkeypatch.setattr(pin.urllib.request, 'urlopen', fake_urlopen)
    assert pin.nav_login({'nav_db': '/unused'}) == 'ok-token'
    assert len(attempts) == 3


def test_nav_login_does_not_retry_bad_credentials(monkeypatch):
    import pin_chart_playlists as pin

    monkeypatch.setattr(pin, 'nav_admin_credentials', lambda cfg: ('madun', 'wrong'))
    monkeypatch.setattr(pin.time, 'sleep', lambda *_: None)
    attempts = []

    def fake_urlopen(request, timeout=0):
        attempts.append(timeout)
        raise urllib.error.HTTPError(request.full_url, 401, 'Unauthorized', {}, io.BytesIO(b''))

    monkeypatch.setattr(pin.urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(urllib.error.HTTPError):
        pin.nav_login({'nav_db': '/unused'})
    assert len(attempts) == 1


def test_nav_list_playlists_retries_timeout_instead_of_failing_pin(monkeypatch):
    import pin_chart_playlists as pin

    monkeypatch.setattr(pin.time, 'sleep', lambda *_: None)
    statuses = iter([(0, b'timed out'), (502, b'bad gateway'), (200, json.dumps([{'id': 'pl1'}]).encode())])
    monkeypatch.setattr(pin, 'nav_request', lambda *args, **kwargs: next(statuses))
    rows = pin.nav_list_playlists('token')
    assert rows == [{'id': 'pl1'}]


def test_nav_list_playlists_stops_on_auth_failure(monkeypatch):
    import pin_chart_playlists as pin

    calls = []

    def fake_request(*args, **kwargs):
        calls.append(args)
        return 401, b'unauthorized'

    monkeypatch.setattr(pin, 'nav_request', fake_request)
    monkeypatch.setattr(pin.time, 'sleep', lambda *_: pinslept())
    with pytest.raises(RuntimeError):
        pin.nav_list_playlists('token')
    assert len(calls) == 1


def pinslept():
    raise AssertionError('sleep must not run for a non-retryable auth failure')
