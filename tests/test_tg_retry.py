"""Telegram Bot API 瞬时故障自动重试、业务错误不重试与日志脱敏测试。"""
import io
import json
import logging
import sys
import types
import urllib.error
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot_accounts as ba
import musicops_bridge as mb


TOKEN = '123456789:AAHsecretTOKENvalue'


def _json_resp(payload, status=200):
    return types.SimpleNamespace(
        status_code=status,
        headers={},
        json=lambda: payload,
    )


def _fake_sleeps(monkeypatch):
    sleeps = []
    monkeypatch.setattr(ba.time, 'sleep', lambda seconds: sleeps.append(seconds))
    return sleeps


def test_tg_api_connection_error_twice_then_success(monkeypatch, caplog):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json, timeout))
        if len(calls) < 3:
            raise requests.exceptions.ConnectionError(
                f'Max retries exceeded with url: https://api.telegram.org/bot{TOKEN}/sendMessage'
            )
        return _json_resp({'ok': True, 'result': {'message_id': 42}})

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    caplog.set_level(logging.WARNING)
    res = ba.tg_api('sendMessage', token=TOKEN, chat_id=1, text='hi')
    assert res['ok'] is True and res['result']['message_id'] == 42
    assert len(calls) == 3
    assert sleeps == [0.5, 1.5]
    assert calls[0][2] == 30
    assert TOKEN not in caplog.text
    assert 'AAHsecretTOKENvalue' not in caplog.text
    assert 'api.telegram.org/bot' not in caplog.text


@pytest.mark.parametrize('status,body', [
    (400, {'ok': False, 'error_code': 400, 'description': 'Bad Request: message is not modified'}),
    (401, {'ok': False, 'error_code': 401, 'description': 'Unauthorized'}),
    (403, {'ok': False, 'error_code': 403, 'description': 'Forbidden: bot was blocked by the user'}),
    (404, {'ok': False, 'error_code': 404, 'description': 'Not Found'}),
])
def test_tg_api_business_and_auth_errors_not_retried(monkeypatch, status, body):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(1)
        return _json_resp(body, status=status)

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    res = ba._tg_call('editMessageText', token=TOKEN, chat_id=1, message_id=2, text='x')
    assert res.get('ok') is False
    assert len(calls) == 1
    assert sleeps == []


def test_tg_api_expired_callback_is_ignored_quietly(monkeypatch, caplog):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []
    body = {
        'ok': False, 'error_code': 400,
        'description': 'Bad Request: query is too old and response timeout expired or query ID is invalid',
    }

    def fake_post(url, json=None, timeout=None):
        calls.append(1)
        return _json_resp(body, status=400)

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    caplog.set_level(logging.WARNING)
    res = ba.tg_api('answerCallbackQuery', token=TOKEN, callback_query_id='cb-expired')
    assert res == body
    assert len(calls) == 1
    assert sleeps == []
    assert 'query is too old' not in caplog.text
    assert 'answerCallbackQuery' not in caplog.text


def test_tg_api_429_uses_retry_after_and_caps_delay(monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            return _json_resp({
                'ok': False, 'error_code': 429, 'description': 'Too Many Requests',
                'parameters': {'retry_after': 2},
            }, status=429)
        if len(calls) == 2:
            return _json_resp({
                'ok': False, 'error_code': 429, 'description': 'Too Many Requests',
                'parameters': {'retry_after': 60},
            }, status=429)
        return _json_resp({'ok': True, 'result': True})

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    res = ba.tg_api('answerCallbackQuery', token=TOKEN, callback_query_id='cb1')
    assert res.get('ok') is True
    assert len(calls) == 3
    assert sleeps == [2.0, 10.0]


def test_tg_api_502_retries_then_succeeds(monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            # 模拟网关返回非 JSON 的 502 响应
            return types.SimpleNamespace(
                status_code=502, headers={},
                json=lambda: (_ for _ in ()).throw(ValueError('not json')),
            )
        return _json_resp({'ok': True, 'result': True})

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    res = ba.tg_api('deleteMessage', token=TOKEN, chat_id=1, message_id=3)
    assert res.get('ok') is True
    assert len(calls) == 2
    assert sleeps == [0.5]


def test_send_tg_text_connection_error_twice_then_success(monkeypatch, caplog):
    sleeps = _fake_sleeps(monkeypatch)
    monkeypatch.setattr(mb, '_read_tg_bot_token', lambda: TOKEN)
    calls = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({'ok': True, 'result': {'message_id': 9}}).encode()

    def fake_urlopen(req, timeout=15):
        calls.append((req.full_url, timeout))
        if len(calls) < 3:
            raise ConnectionError(f'connection reset {req.full_url}')
        return FakeResp()

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    caplog.set_level(logging.WARNING)
    assert mb._send_tg_text(1001, 'hello') is True
    assert len(calls) == 3
    assert sleeps == [0.5, 1.5]
    assert calls[0][1] == 15
    assert TOKEN not in caplog.text
    assert 'AAHsecretTOKENvalue' not in caplog.text


def test_send_tg_text_http_400_not_retried(monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)
    monkeypatch.setattr(mb, '_read_tg_bot_token', lambda: TOKEN)
    calls = []

    def fake_urlopen(req, timeout=15):
        calls.append(1)
        body = json.dumps({'ok': False, 'error_code': 400, 'description': 'Bad Request: query is too old'}).encode()
        raise urllib.error.HTTPError(req.full_url, 400, 'Bad Request', {}, io.BytesIO(body))

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    assert mb._send_tg_text(1001, 'hello') is False
    assert len(calls) == 1
    assert sleeps == []


def test_send_tg_text_http_429_honors_retry_after_then_succeeds(monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)
    monkeypatch.setattr(mb, '_read_tg_bot_token', lambda: TOKEN)
    calls = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({'ok': True}).encode()

    def fake_urlopen(req, timeout=15):
        calls.append(1)
        if len(calls) == 1:
            body = json.dumps({
                'ok': False, 'error_code': 429, 'description': 'Too Many Requests',
                'parameters': {'retry_after': 3},
            }).encode()
            raise urllib.error.HTTPError(req.full_url, 429, 'Too Many Requests', {}, io.BytesIO(body))
        return FakeResp()

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    assert mb._send_tg_text(1001, 'hello') is True
    assert len(calls) == 2
    assert sleeps == [3.0]


def test_send_tg_audio_retries_transient_and_resets_body(tmp_path, monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)
    monkeypatch.setattr(mb, '_read_tg_bot_token', lambda: TOKEN)
    audio = tmp_path / 'a.flac'
    audio.write_bytes(b'FLACDATA')
    calls = []
    reads = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({'ok': True}).encode()

    def fake_urlopen(req, timeout=120):
        calls.append(1)
        reads.append(req.data.read())
        if len(calls) == 1:
            raise TimeoutError('timed out')
        return FakeResp()

    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    assert mb._send_tg_audio_file(1, str(audio), 'T', 'A') is True
    assert len(calls) == 2
    assert reads[0] == reads[1] and b'FLACDATA' in reads[0]
    assert sleeps == [0.5]


def test_tg_safe_log_masks_token_and_url():
    text = f'POST https://api.telegram.org/bot{TOKEN}/sendMessage failed token={TOKEN}'
    masked = mb._tg_safe_log(text, TOKEN)
    assert TOKEN not in masked
    assert 'AAHsecretTOKENvalue' not in masked
    assert 'api.telegram.org/bot<' in masked or 'bot<redacted>' in masked


def test_tg_poll_updates_retries_connection_error_then_success(monkeypatch, caplog):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, params, timeout))
        if len(calls) < 3:
            raise requests.exceptions.ConnectionError(
                f'connection reset https://api.telegram.org/bot{TOKEN}/getUpdates'
            )
        return _json_resp({'ok': True, 'result': [{'update_id': 7}]})

    monkeypatch.setattr(ba.requests, 'get', fake_get)
    caplog.set_level(logging.WARNING)
    res = ba.tg_poll_updates(token=TOKEN, offset=7, timeout=30, http_timeout=40)
    assert res['ok'] is True and res['result'] == [{'update_id': 7}]
    assert len(calls) == 3 and sleeps == [0.5, 1.5]
    assert calls[0][1]['offset'] == 7 and calls[0][2] == 40
    assert TOKEN not in caplog.text and 'AAHsecretTOKENvalue' not in caplog.text


def test_tg_poll_updates_does_not_retry_409_conflict(monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append(1)
        return _json_resp({
            'ok': False, 'error_code': 409,
            'description': 'Conflict: terminated by other getUpdates request',
        }, status=409)

    monkeypatch.setattr(ba.requests, 'get', fake_get)
    res = ba.tg_poll_updates(token=TOKEN)
    assert res.get('ok') is False and res.get('error_code') == 409
    assert len(calls) == 1 and sleeps == []


def test_tg_poll_updates_exhausted_returns_error(monkeypatch):
    sleeps = _fake_sleeps(monkeypatch)

    def fake_get(url, params=None, timeout=None):
        raise requests.exceptions.ConnectionError('remote disconnected')

    monkeypatch.setattr(ba.requests, 'get', fake_get)
    res = ba.tg_poll_updates(token=TOKEN)
    assert res.get('ok') is False and res.get('description') == 'ConnectionError'
    assert sleeps == [0.5, 1.5]
