"""v1.0.13 Apple Music 管理员授权管理（/am_auth）回归测试。"""
import json
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for p in (str(ROOT), str(INTEGRATIONS)):
    if str(p) not in sys.path:
        sys.path.insert(0, p)

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None, get=lambda *a, **k: None)

ADMIN = 9001


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _msg(uid, text='', message_id=None, chat_type='private', **extra):
    msg = {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': chat_type}}
    if message_id is not None:
        msg['message_id'] = message_id
    msg.update(extra)
    return msg


def _make_ui(tmp_path):
    import bot_accounts as ba

    sent, tg_calls = [], []

    class DummyClient:
        def call(self, uid, action, **data):
            return {'ok': True}

    ui = ba.AccountUI(
        send=lambda *a, **k: sent.append((a, k)) or {'ok': True},
        tg=lambda *a, **k: tg_calls.append((a, k)),
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=DummyClient(),
    )
    return ui, ba, sent, tg_calls


def _buttons(record):
    args, kwargs = record
    kb = kwargs.get('keyboard')
    if kb is None and len(args) >= 3:
        kb = args[2]
    return kb or []


def _flat_buttons(record):
    return [b for row in _buttons(record) for b in row]


@pytest.fixture(autouse=True)
def _admin_env(monkeypatch):
    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))


# ── 1. MusicOps 客户端新方法 ───────────────────────────────────────────────
def test_bridge_apple_admin_methods_paths_and_payloads(monkeypatch):
    import musicops_bridge as mb

    calls = []
    timeouts = {}

    def fake_v1(path, payload=None, method=None, timeout=60):
        calls.append((path, payload))
        timeouts[path] = timeout
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    assert mb.get_apple_music_wrapper_status() == {'ok': True}
    mb.start_apple_music_wrapper_login('a@example.com', 'secret', prefer_sms=False)
    mb.select_apple_music_wrapper_phone('sess-1', 'phone-1')
    mb.verify_apple_music_wrapper_login('sess-1', '123456')
    mb.cancel_apple_music_wrapper_login('sess-1')
    mb.refresh_apple_music_cookies('cookie-text', fmt='json')

    assert calls == [
        ('/api/applemusic/wrapper/status', None),
        ('/api/applemusic/wrapper/login/start', {'email': 'a@example.com', 'password': 'secret', 'prefer_sms': False}),
        ('/api/applemusic/wrapper/login/select-phone', {'session_id': 'sess-1', 'phone_id': 'phone-1'}),
        ('/api/applemusic/wrapper/login/verify', {'session_id': 'sess-1', 'code': '123456'}),
        ('/api/applemusic/wrapper/login/cancel', {'session_id': 'sess-1'}),
        ('/api/applemusic/cookies/refresh', {'content': 'cookie-text', 'format': 'json'}),
    ]
    assert timeouts['/api/applemusic/wrapper/login/start'] == 130
    assert timeouts['/api/applemusic/wrapper/login/verify'] == 130


def test_bridge_upload_wrapper_apk_multipart(monkeypatch):
    import musicops_bridge as mb

    seen = {}

    def fake_urlopen(req, timeout=60):
        seen['url'] = req.full_url
        seen['headers'] = {k.lower(): v for k, v in req.header_items()}
        seen['data'] = req.data
        return _Resp({'ok': True, 'uploaded': True})

    monkeypatch.setattr(mb, '_auth', lambda: 'Basic token')
    monkeypatch.setattr(mb, '_resolve_base_url', lambda: 'http://127.0.0.1:8080')
    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)
    out = mb.upload_apple_music_wrapper_apk('wrapper.apk', b'PKAPK-DATA')
    assert out == {'ok': True, 'uploaded': True}
    assert seen['url'].endswith('/api/applemusic/wrapper/apk')
    assert seen['headers']['authorization'] == 'Basic token'
    assert 'multipart/form-data' in seen['headers']['content-type']
    assert b'filename="wrapper.apk"' in seen['data']
    assert b'name="file"' in seen['data']
    assert b'PKAPK-DATA' in seen['data']


# ── 2. 状态面板、权限与群聊拦截 ────────────────────────────────────────────
def test_am_auth_status_panel_and_admin_help(tmp_path, monkeypatch):
    import musicops_bridge as mb

    called = []
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: called.append(1) or {
        'cookie': {'valid': True, 'storefront': 'US'},
        'wrapper': {'enabled': True, 'apk_uploaded': True, 'logged_in': True},
    })
    ui, ba, sent, tg_calls = _make_ui(tmp_path)
    assert ui.handle_message(_msg(ADMIN, '/am_auth')) is True
    # 未保存凭据时先发状态面板，再自动进入首次绑定引导（不再提示发送 Cookie）
    text = sent[-2][0][1]
    assert 'Cookie：有效' in text and 'US' in text
    assert 'Wrapper / ALAC：已就绪' in text
    assert '无需发送 Cookie' in text
    labels = [b['text'] for b in _flat_buttons(sent[-2])]
    assert labels == ['🔐 登录并刷新 ALAC 与 Cookie', '📊 重新检测', '❌ 取消']
    assert 'Apple ID 邮箱与密码' in sent[-1][0][1] and '2FA 验证码' in sent[-1][0][1]
    assert called == [1]

    assert ui.handle_message(_msg(ADMIN, '/apple_auth')) is True
    assert called == [1, 1]

    # 管理员帮助展示命令与别名
    ui.handle_message(_msg(ADMIN, '/help'))
    help_text = sent[-1][0][1]
    assert '/am_auth' in help_text and '/apple_auth' in help_text


@pytest.mark.parametrize('payload,expect', [
    ({'cookie': {'valid': False, 'region': 'JP'}, 'wrapper': {'enabled': False}}, ['Cookie：失效', 'JP', '未启用']),
    ({'cookie': {'valid': True, 'region': 'US'}, 'wrapper': {'enabled': True, 'apk_uploaded': False}}, ['Cookie：有效', '缺少 APK']),
    ({'cookie_valid': True, 'cookie_region': 'HK', 'wrapper_state': 'not_logged_in'}, ['Cookie：有效', 'HK', '未登录']),
])
def test_am_auth_status_variants(tmp_path, monkeypatch, payload, expect):
    import musicops_bridge as mb
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: payload)
    ui, ba, sent, _ = _make_ui(tmp_path)
    ui.handle_message(_msg(ADMIN, '/am_auth'))
    text = sent[-2][0][1]
    for token in expect:
        assert token in text


def test_am_auth_blocks_non_admin_and_group(tmp_path, monkeypatch):
    import musicops_bridge as mb

    called = []
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: called.append(1) or {'ok': True})
    ui, ba, sent, _ = _make_ui(tmp_path)
    assert ui.handle_message(_msg(12345, '/am_auth')) is True
    assert '仅管理员' in sent[-1][0][1]
    assert called == []

    group_ui, _, group_sent, _ = _make_ui(tmp_path / 'grp')
    assert group_ui.handle_message(_msg(ADMIN, '/am_auth', chat_type='group')) is True
    assert '私聊' in group_sent[-1][0][1]
    assert called == []

    # 非管理员点击回调按钮被拦截
    assert ui.handle_callback({'id': 'cb0', 'data': 'acct:amauth:login', 'from': {'id': 54321},
                               'message': {'chat': {'id': 54321, 'type': 'private'}}}) is True
    assert '仅管理员' in sent[-1][0][1]


# ── 3. Wrapper 登录 / 短信 2FA / 取消 / 超时 ────────────────────────────────
def test_am_auth_wrapper_single_phone_sms_flow_and_message_delete(tmp_path, monkeypatch, caplog):
    import musicops_bridge as mb

    starts, verifies = [], []
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: starts.append((email, password, prefer_sms)) or {'state': 'awaiting_sms_code', 'session_id': 's1'})
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login',
                        lambda session_id, code: verifies.append((session_id, code)) or {'ok': True, 'state': 'authenticated'})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)

    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert 'Apple ID 邮箱与密码' in sent[-1][0][1]

    assert ui.handle_message(_msg(ADMIN, 'a@example.com\nsecret-pass', message_id=11)) is True
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 11 for a, k in tg_calls)
    assert starts == [('a@example.com', 'secret-pass', True)]
    assert '短信验证码已发送' in sent[-1][0][1] and '6 位验证码' in sent[-1][0][1]

    assert ui.handle_message(_msg(ADMIN, '123456', message_id=12)) is True
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 12 for a, k in tg_calls)
    assert verifies == [('s1', '123456')]
    assert '登录成功' in sent[-1][0][1] and 'ALAC' in sent[-1][0][1] and 'Cookie' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)) is None
    # 日志不包含密码/验证码
    log_text = '\n'.join(r.getMessage() for r in caplog.records)
    assert 'secret-pass' not in log_text and '123456' not in log_text


def test_am_auth_wrapper_email_then_password_and_direct_authenticated(tmp_path, monkeypatch):
    import musicops_bridge as mb

    starts = []
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: starts.append((email, password, prefer_sms)) or {'state': 'authenticated'})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)

    # 空格分隔一步提交
    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'b@example.com pass one', message_id=21))
    assert starts[-1] == ('b@example.com', 'pass one', True)
    assert '登录成功' in sent[-1][0][1]

    # 分步先邮箱再密码
    ui.handle_callback({'id': 'cb2', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'c@example.com', message_id=22))
    assert '请输入 Apple ID 密码' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)).get('step') == 'wrapper_password'
    ui.handle_message(_msg(ADMIN, 'pw2', message_id=23))
    assert starts[-1] == ('c@example.com', 'pw2', True)


def test_am_auth_wrapper_multi_phone_selection_and_masked_labels(tmp_path, monkeypatch):
    import musicops_bridge as mb

    selects, verifies = [], []
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', lambda email, password, prefer_sms=True: {
        'state': 'awaiting_phone_selection',
        'session_id': 's2',
        'phones': [
            {'phone_id': 'p1', 'phone': '13800138000'},
            {'phone_id': 'p2', 'masked': '+86 139****1111'},
        ],
    })
    monkeypatch.setattr(mb, 'select_apple_music_wrapper_phone',
                        lambda session_id, phone_id: selects.append((session_id, phone_id)) or {'state': 'awaiting_code'})
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login',
                        lambda session_id, code: verifies.append((session_id, code)) or {'ok': True, 'state': 'authenticated'})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)

    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'd@example.com\npw', message_id=31))
    buttons = _flat_buttons(sent[-1])
    assert any(b['text'].startswith('*') and b['text'].endswith('8000') for b in buttons)
    assert all('13800138000' not in b['text'] for b in buttons)
    assert any(b['text'] == '+86 139****1111' for b in buttons)
    phone_cb = buttons[0]['callback_data']
    assert phone_cb == 'acct:amauth:phone:0'
    assert '请选择验证手机号' in sent[-1][0][1]

    ui.handle_callback({'id': 'cb2', 'data': phone_cb, 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert selects == [('s2', 'p1')]
    assert '双重认证' in sent[-1][0][1] and '短信验证码已发送' not in sent[-1][0][1]
    ui.handle_message(_msg(ADMIN, '654321', message_id=32))
    assert verifies == [('s2', '654321')]


def test_am_auth_wrapper_cancel_button_and_command_and_timeout(tmp_path, monkeypatch):
    import musicops_bridge as mb

    cancels = []
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', lambda email, password, prefer_sms=True: {'state': 'awaiting_sms_code', 'session_id': 's3'})
    monkeypatch.setattr(mb, 'cancel_apple_music_wrapper_login', lambda session_id: cancels.append(session_id) or {'ok': True})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)

    def begin(sid):
        monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', lambda email, password, prefer_sms=True: {'state': 'awaiting_sms_code', 'session_id': sid})
        ui.handle_callback({'id': 'cb-' + sid, 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                            'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
        ui.handle_message(_msg(ADMIN, f'u{sid}@example.com\npw', message_id=41))
        assert ui.state.get('amflow:' + str(ADMIN)).get('session_id') == sid

    begin('s3')
    ui.handle_callback({'id': 'cb3', 'data': 'acct:amauth:cancel', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert cancels == ['s3']
    assert ui.state.get('amflow:' + str(ADMIN)) is None
    assert '已取消' in sent[-1][0][1]

    begin('s4')
    ui.handle_message(_msg(ADMIN, '/cancel'))
    assert cancels == ['s3', 's4']
    assert ui.state.get('amflow:' + str(ADMIN)) is None

    # 超时自动清理并取消远端会话
    begin('s5')
    key = 'amflow:' + str(ADMIN)
    flow = ui.state.get(key)
    flow['until'] = time.time() - 1
    ui.state.put(key, flow, ttl=600)
    assert ui.handle_message(_msg(ADMIN, '111111', message_id=42)) is True
    assert cancels == ['s3', 's4', 's5']
    assert ui.state.get(key) is None
    assert '超时' in sent[-1][0][1]


def test_am_auth_wrapper_failure_responses_clear_state(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: {'state': 'failed', 'error': '密码错误'})
    ui, ba, sent, _ = _make_ui(tmp_path)
    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'e@example.com pw', message_id=51))
    assert '登录失败' in sent[-1][0][1] and '密码错误' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)) is None

    # 验证码错误（返回 ok=False 而非抛异常）
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: {'state': 'awaiting_code', 'session_id': 's6'})
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login',
                        lambda session_id, code: {'ok': False, 'error': '验证码错误'})
    ui.handle_callback({'id': 'cb2', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'f@example.com pw', message_id=52))
    assert 'awaiting' not in sent[-1][0][1] and '双重认证' in sent[-1][0][1]
    assert '短信验证码已发送' not in sent[-1][0][1]
    ui.handle_message(_msg(ADMIN, '000000', message_id=53))
    assert '登录失败' in sent[-1][0][1] and '验证码错误' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)) is None


def test_am_auth_prefers_backend_message_for_two_factor_and_sms(tmp_path, monkeypatch):
    import musicops_bridge as mb

    ui, ba, sent, _ = _make_ui(tmp_path)
    monkeypatch.setattr(mb, 'cancel_apple_music_wrapper_login', lambda session_id: {'ok': True})

    # two_factor 状态：展示真实后端文案，不伪造“短信已发送”
    expected = 'Apple 已触发双重认证，请查看受信任设备弹窗或短信验证码，回复 6 位验证码'
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: {
                            'state': 'awaiting_code', 'session_id': 's7', 'message': expected,
                        })
    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'g@example.com pw', message_id=54))
    assert sent[-1][0][1] == expected
    assert ui.state.get('amflow:' + str(ADMIN)).get('step') == 'wrapper_sms'

    # 裸 two_factor 状态也进入验证码流程
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: {'state': 'two_factor', 'session_id': 's8'})
    ui.handle_callback({'id': 'cb2', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'h@example.com pw', message_id=55))
    assert '双重认证' in sent[-1][0][1] and '短信验证码已发送' not in sent[-1][0][1]

    # SMS 状态优先展示后端 message
    custom = '短信验证码已发送至 +86 ***1234，请回复 6 位验证码'
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda email, password, prefer_sms=True: {
                            'state': 'awaiting_sms_code', 'session_id': 's9', 'message': custom,
                        })
    ui.handle_callback({'id': 'cb3', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    ui.handle_message(_msg(ADMIN, 'i@example.com pw', message_id=56))
    assert sent[-1][0][1] == custom


# ── 4. 旧 Cookie 按钮/流程迁移到统一代登录 + 2FA；仅保留隐藏降级通道 ─────────
def test_am_auth_cookie_callback_redirects_to_unified_login(tmp_path, monkeypatch):
    import musicops_bridge as mb

    starts = []
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {
        'saved_credentials_configured': False,
        'wrapper': {'enabled': True, 'apk_uploaded': True, 'logged_in': False},
    })
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', lambda *a, **k: starts.append((a, k)) or {'state': 'awaiting_code', 'session_id': 'u1'})
    ui, ba, sent, _ = _make_ui(tmp_path)

    # 旧「刷新 Cookie」回调绝不再提示粘贴/发送 Cookie，而是走首次账号密码 + 2FA 统一流程
    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:cookie', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    prompt = sent[-1][0][1]
    assert 'music.apple.com_cookies' not in prompt and '粘贴 Cookie' not in prompt
    assert 'Apple ID 邮箱与密码' in prompt and '2FA' in prompt and 'Cookie' in prompt
    assert ui.state.get('amflow:' + str(ADMIN)).get('step') == 'wrapper_credentials'

    # 已保存账号时，旧回调直接复用 Vault 凭据只发 2FA
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {
        'saved_credentials_configured': True,
        'saved_account_masked': 'a***@example.com',
    })
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', lambda *a, **k: starts.append((a, k)) or {
        'state': 'awaiting_2fa_code', 'session_id': 'u2', 'message': '已使用已保存账号，请输入 6 位 2FA 验证码。',
    })
    ui.handle_callback({'id': 'cb2', 'data': 'acct:amauth:refresh', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert starts[-1] == (('', ''), {'prefer_sms': True, 'use_saved': True})
    assert '6 位 2FA 验证码' in sent[-1][0][1]


def test_am_auth_legacy_cookie_flow_state_migrates_without_accepting_cookie(tmp_path, monkeypatch):
    import musicops_bridge as mb

    refreshes = []
    monkeypatch.setattr(mb, 'refresh_apple_music_cookies',
                        lambda content, fmt='auto': refreshes.append(content) or {'ok': True})
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {'saved_credentials_configured': True})
    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', lambda *a, **k: {
        'state': 'awaiting_2fa_code', 'session_id': 'legacy-1', 'message': '请输入 6 位 2FA 验证码。',
    })
    ui, ba, sent, tg_calls = _make_ui(tmp_path)
    ui._am_put_flow(ADMIN, 'cookie')
    cookie_text = '{"cookies":[{"domain":"music.apple.com","value":"secret-cookie-value"}]}'
    assert ui.handle_message(_msg(ADMIN, cookie_text, message_id=60)) is True
    assert refreshes == []
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 60 for a, k in tg_calls)
    assert 'music.apple.com_cookies' not in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)).get('step') == 'wrapper_sms'


def test_am_auth_hidden_admin_cookie_fallback_still_updates(tmp_path, monkeypatch):
    import musicops_bridge as mb

    calls = []
    responses = iter([
        {'ok': True, 'storefront': 'JP', 'subscribed': True},
        {'ok': True, 'cookie': {'region': 'US', 'subscription': 'active'}},
    ])
    monkeypatch.setattr(mb, 'refresh_apple_music_cookies',
                        lambda content, fmt='auto': calls.append((content, fmt)) or next(responses))
    ui, ba, sent, tg_calls = _make_ui(tmp_path)

    cookie_text = '{"cookies":[{"domain":"music.apple.com","value":"secret-cookie-value"}]}'
    ui.handle_message(_msg(ADMIN, cookie_text, message_id=61))
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 61 for a, k in tg_calls)
    assert calls == [(cookie_text, 'auto')]
    assert 'Cookie 已更新' in sent[-1][0][1] and '区服：JP' in sent[-1][0][1] and '订阅：已订阅' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)) is None

    file_content = b'[{"domain":"music.apple.com","value":"file-cookie"}]'
    doc_msg = _msg(ADMIN, '', message_id=62, document={
        'file_name': 'music.apple.com_cookies.json', 'file_bytes': file_content,
    })
    ui.handle_message(doc_msg)
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 62 for a, k in tg_calls)
    assert calls[-1] == (file_content.decode('utf-8'), 'auto')
    assert 'Cookie 已更新' in sent[-1][0][1] and '区服：US' in sent[-1][0][1] and '订阅：已订阅' in sent[-1][0][1]


def test_am_auth_cookie_failure_and_unsolicited_cookie_file_deleted(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'refresh_apple_music_cookies',
                        lambda content, fmt='auto': {'ok': False, 'error': 'Cookie 格式无效'})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)
    # 未进入流程时管理员误发 Cookie 文件也应撤回并尝试刷新
    ui.handle_message(_msg(ADMIN, '', message_id=71, document={
        'file_name': 'music.apple.com_cookies.txt', 'content': 'music.apple.com\tTRUE\t/\tFALSE\t0\tx\ty',
    }))
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 71 for a, k in tg_calls)
    assert 'Cookie 更新失败' in sent[-1][0][1] and 'Cookie 格式无效' in sent[-1][0][1]


def test_am_auth_apk_upload_document(tmp_path, monkeypatch):
    import musicops_bridge as mb

    uploads = []
    monkeypatch.setattr(mb, 'upload_apple_music_wrapper_apk',
                        lambda filename, data: uploads.append((filename, data)) or {'ok': True})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)
    ui.handle_message(_msg(ADMIN, '', message_id=81, document={
        'file_name': 'wrapper.apk', 'file_bytes': b'PK-APK',
    }))
    assert uploads == [('wrapper.apk', b'PK-APK')]
    assert 'APK 已上传' in sent[-1][0][1]



def test_am_auth_unified_success_reports_alac_and_cookie(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login',
                        lambda *a, **k: {'state': 'awaiting_2fa_code', 'session_id': 'uni-1'})
    ui, ba, sent, _ = _make_ui(tmp_path)
    ui._am_begin_wrapper_login(ADMIN)
    ui.handle_message(_msg(ADMIN, 'u@example.com pw', message_id=201))
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login', lambda sid, code: {
        'ok': True, 'state': 'authenticated', 'wrapper_logged_in': True,
        'alac_ready': True, 'cookie_valid': True, 'cookie_synced': True,
    })
    ui.handle_message(_msg(ADMIN, '135790', message_id=202))
    text = sent[-1][0][1]
    assert '登录成功' in text and 'ALAC/wrapper' in text and 'Cookie' in text and '统一刷新' in text

    # 后端明确返回 Cookie 未同步时如实提示并引导重试统一刷新，不提示发送 Cookie
    ui._am_begin_wrapper_login(ADMIN)
    ui.handle_message(_msg(ADMIN, 'v@example.com pw', message_id=203))
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login', lambda sid, code: {
        'ok': True, 'state': 'authenticated', 'wrapper_logged_in': True,
        'alac_ready': True, 'cookie_valid': False, 'cookie_synced': False,
        'message': 'wrapper 未提供 Cookie 导出，请通过 /am_auth 单独更新 Cookie',
    })
    ui.handle_message(_msg(ADMIN, '246802', message_id=204))
    text = sent[-1][0][1]
    assert 'Wrapper 登录成功' in text and 'Cookie 未同步' in text and '重试统一刷新' in text
    assert '单独更新 Cookie' not in text and '请直接发送' not in text

# ── 5. 失效提醒联动按钮 ────────────────────────────────────────────────────
def test_alert_delivery_attaches_apple_refresh_buttons(tmp_path, monkeypatch):
    from integrations.activity import Activity

    cfg = {'state_dir': str(tmp_path), 'admin_tg_id': ADMIN}
    act = Activity(cfg)

    assert act.apple_music_alert_buttons('applemusic-cookie', 'Apple Music Cookie 已失效，请重新登录。')
    assert act.apple_music_alert_buttons('applemusic-wrapper-expired', 'Wrapper 登录已过期')
    assert act.apple_music_alert_buttons('job:disk-full', '磁盘空间不足') is None

    act.alert('applemusic-cookie-expired', 'Apple Music Cookie 已失效，请重新登录。')
    with act.db() as db:
        row = db.execute("SELECT id, text, keyboard FROM deliveries WHERE id LIKE 'alert:applemusic-cookie-expired:%'").fetchone()
    assert row is not None
    keyboard = json.loads(row['keyboard'])
    flat = [b for r in keyboard for b in r]
    assert [b['text'] for b in flat] == ['🔐 刷新 Apple Music 授权（2FA）']
    assert [b['callback_data'] for b in flat] == ['acct:amauth:refresh']

    # 按钮回调可直接进入管理员统一刷新流程（未保存凭据时引导首次绑定账号）
    import musicops_bridge as mb
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {'saved_credentials_configured': False})
    ui, ba, sent, _ = _make_ui(tmp_path / 'ui')
    refresh_cb = flat[0]['callback_data']
    assert ui.handle_callback({'id': 'cb-alert', 'data': refresh_cb, 'from': {'id': ADMIN},
                               'message': {'chat': {'id': ADMIN, 'type': 'private'}}}) is True
    assert 'Apple ID 邮箱与密码' in sent[-1][0][1]
    assert '发送 Cookie' in sent[-1][0][1] and '无需发送 Cookie' in sent[-1][0][1]

    # 普通告警不附带按钮
    act.alert('job:disk-full', '磁盘空间不足')
    with act.db() as db:
        plain = db.execute("SELECT keyboard FROM deliveries WHERE id LIKE 'alert:job:disk-full:%'").fetchone()
    assert plain is not None and plain['keyboard'] is None


# ── 6. 已保存账号快照：直接 2FA / 更换凭据 / 清除已保存 ─────────────────────
def test_bridge_saved_login_and_clear_credentials(monkeypatch):
    import musicops_bridge as mb

    calls = []
    timeouts = {}

    def fake_v1(path, payload=None, method=None, timeout=60):
        calls.append((path, payload, method))
        timeouts[(path, method)] = timeout
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    assert mb.start_apple_music_wrapper_login('', '', prefer_sms=True, use_saved=True) == {'ok': True}
    assert mb.start_apple_music_wrapper_login() == {'ok': True}
    assert mb.start_apple_music_wrapper_login('user@example.com', 'pw', prefer_sms=False) == {'ok': True}
    assert mb.clear_apple_music_wrapper_credentials() == {'ok': True}
    assert calls == [
        ('/api/applemusic/wrapper/login/start', {'use_saved': True, 'prefer_sms': True}, None),
        ('/api/applemusic/wrapper/login/start', {'use_saved': True, 'prefer_sms': True}, None),
        ('/api/applemusic/wrapper/login/start',
         {'email': 'user@example.com', 'password': 'pw', 'prefer_sms': False}, None),
        ('/api/applemusic/wrapper/credentials', None, 'DELETE'),
    ]
    assert timeouts[('/api/applemusic/wrapper/login/start', None)] == 130
    assert timeouts[('/api/applemusic/wrapper/credentials', 'DELETE')] == 30

    # 后端未升级（404/405）时给出明确可读错误
    def old_backend(path, payload=None, method=None, timeout=60):
        raise mb.MusicOpsError('MusicOps 返回错误：HTTP 404')

    monkeypatch.setattr(mb, '_v1', old_backend)
    with pytest.raises(mb.MusicOpsError) as excinfo:
        mb.clear_apple_music_wrapper_credentials()
    assert '尚未升级' in str(excinfo.value) and '不支持' in str(excinfo.value)


def test_am_auth_saved_credentials_panel_and_buttons(tmp_path, monkeypatch):
    import musicops_bridge as mb

    masked = 'a***@example.com'
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {
        'cookie': {'valid': True, 'storefront': 'US'},
        'wrapper': {'enabled': True, 'apk_uploaded': True, 'logged_in': True},
        'saved_credentials_configured': True,
        'saved_account_masked': masked,
    })
    ui, ba, sent, _ = _make_ui(tmp_path)
    ui.handle_message(_msg(ADMIN, '/am_auth'))
    text = sent[-1][0][1]
    assert masked in text and '已保存账号' in text
    labels = [b['text'] for b in _flat_buttons(sent[-1])]
    assert '🔐 刷新 ALAC 与 Cookie（2FA）' in labels
    assert '🔑 更换账号密码' in labels
    assert '🗑 清除已保存账号' in labels
    assert labels[0] == '🔐 刷新 ALAC 与 Cookie（2FA）'
    assert all('Cookie' not in b['text'] or 'ALAC 与 Cookie' in b['text'] for b in _flat_buttons(sent[-1]))

    # saved_credentials_configured=False：发 /am_auth 自动进入首次账号密码 + 2FA 引导，不要求发 Cookie
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {
        'cookie': {'valid': False, 'region': 'JP'},
        'wrapper': {'enabled': True, 'apk_uploaded': True, 'logged_in': False},
        'saved_credentials_configured': False,
    })
    ui.handle_message(_msg(ADMIN, '/am_auth'))
    text = sent[-2][0][1]
    assert '未保存' in text and masked not in text and '无需发送 Cookie' in text
    labels = [b['text'] for b in _flat_buttons(sent[-2])]
    assert labels == ['🔐 登录并刷新 ALAC 与 Cookie', '📊 重新检测', '❌ 取消']
    prompt = sent[-1][0][1]
    assert 'Apple ID 邮箱与密码' in prompt and '加密保存' in prompt and '2FA 验证码' in prompt
    assert '无需发送 Cookie' in prompt
    assert ui.state.get('amflow:' + str(ADMIN)).get('step') == 'wrapper_credentials'

    # 未保存时点击主按钮也进入同一首次引导
    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:refresh', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    prompt = sent[-1][0][1]
    assert 'Apple ID 邮箱与密码' in prompt and '加密保存' in prompt and '2FA 验证码' in prompt


def test_am_auth_saved_login_direct_2fa_and_message_delete(tmp_path, monkeypatch, caplog):
    import musicops_bridge as mb

    starts, verifies = [], []
    monkeypatch.setattr(mb, 'get_apple_music_wrapper_status', lambda: {
        'saved_credentials_configured': True,
        'saved_account_masked': 'b***@example.com',
        'wrapper': {'enabled': True, 'apk_uploaded': True, 'logged_in': False},
    })

    def fake_start(email='', password='', prefer_sms=True, use_saved=False):
        starts.append((email, password, prefer_sms, use_saved))
        return {'state': 'awaiting_2fa_code', 'session_id': 'saved-1', 'message': '已使用已保存账号，请输入 6 位 2FA 验证码。'}

    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', fake_start)
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login',
                        lambda session_id, code: verifies.append((session_id, code)) or {'ok': True, 'state': 'authenticated'})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)
    ui.handle_message(_msg(ADMIN, '/am_auth'))
    buttons = _flat_buttons(sent[-1])
    saved_cb = next(b['callback_data'] for b in buttons if b['text'] == '🔐 刷新 ALAC 与 Cookie（2FA）')
    assert saved_cb == 'acct:amauth:refresh'
    assert ui.handle_callback({'id': 'cb1', 'data': saved_cb, 'from': {'id': ADMIN},
                               'message': {'chat': {'id': ADMIN, 'type': 'private'}}}) is True
    assert starts == [('', '', True, True)]
    assert '2FA' in sent[-1][0][1] or '6 位' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)).get('step') == 'wrapper_sms'
    assert ui.state.get('amflow:' + str(ADMIN)).get('session_id') == 'saved-1'

    assert ui.handle_message(_msg(ADMIN, '246810', message_id=91)) is True
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 91 for a, k in tg_calls)
    assert verifies == [('saved-1', '246810')]
    assert '登录成功' in sent[-1][0][1]
    assert ui.state.get('amflow:' + str(ADMIN)) is None
    log_text = '\n'.join(r.getMessage() for r in caplog.records)
    assert '246810' not in log_text


def test_am_auth_replace_credentials_and_clear_saved(tmp_path, monkeypatch):
    import musicops_bridge as mb

    starts, clears = [], []

    def fake_start(email='', password='', prefer_sms=True, use_saved=False):
        starts.append((email, password, prefer_sms, use_saved))
        return {'state': 'awaiting_sms_code', 'session_id': 'new-1'}

    monkeypatch.setattr(mb, 'start_apple_music_wrapper_login', fake_start)
    monkeypatch.setattr(mb, 'clear_apple_music_wrapper_credentials',
                        lambda: clears.append(1) or {'ok': True})
    monkeypatch.setattr(mb, 'cancel_apple_music_wrapper_login', lambda session_id: {'ok': True})
    ui, ba, sent, tg_calls = _make_ui(tmp_path)

    # 更换账号密码仍走原一次性输入流程，密码消息立即删除，成功后提交真实凭据
    ui.handle_callback({'id': 'cb1', 'data': 'acct:amauth:login', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert '加密保存' in sent[-1][0][1] and '2FA' in sent[-1][0][1]
    assert ui.handle_message(_msg(ADMIN, 'new@example.com\nnew-secret', message_id=101)) is True
    assert any(a and a[0] == 'deleteMessage' and k.get('message_id') == 101 for a, k in tg_calls)
    assert starts == [('new@example.com', 'new-secret', True, False)]

    # 清除已保存账号
    ui.handle_callback({'id': 'cb2', 'data': 'acct:amauth:clear_saved', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert clears == [1]
    assert '已清除' in sent[-1][0][1]

    # 后端未升级时优雅提示，不抛异常
    def old_backend():
        raise mb.MusicOpsError('当前 MusicOps 后端尚未升级，暂不支持清除已保存账号。')

    monkeypatch.setattr(mb, 'clear_apple_music_wrapper_credentials', old_backend)
    ui.handle_callback({'id': 'cb3', 'data': 'acct:amauth:clear_saved', 'from': {'id': ADMIN},
                        'message': {'chat': {'id': ADMIN, 'type': 'private'}}})
    assert '清除已保存账号失败' in sent[-1][0][1] and '尚未升级' in sent[-1][0][1]
