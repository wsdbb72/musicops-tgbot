"""v1.0.37 回归测试：/ncm_auth 轮询遇拒绝立即中止与聊天内粘贴 Cookie 一键更新。"""
import json
import logging
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for _p in (str(ROOT), str(INTEGRATIONS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

ADMIN = 9001
COOKIE_SECRET = 'super-secret-cookie-value-12345'


def _wait_until(pred, timeout=3.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _make_ui(tmp_path, activity=None):
    import bot_accounts as ba

    sent = []
    tg_calls = []
    client_calls = []

    class DummyClient:
        def call(self, uid, action, **data):
            client_calls.append((uid, action, data))
            if action == 'status':
                return {
                    'ok': True,
                    'ready': True,
                    'navi': {'bound': True, 'username': 'admin_nav'},
                    'plex': {'bound': True, 'username': 'admin_plex'},
                }
            return {'ok': True}

    ui = ba.AccountUI(
        send=lambda chat, text, keyboard=None: sent.append((chat, text, keyboard)) or {'ok': True},
        tg=lambda method, **kw: tg_calls.append((method, kw)) or {'ok': True},
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=DummyClient(),
        activity=activity,
    )
    return ui, ba, sent, tg_calls, client_calls


def _cookie_json(value=COOKIE_SECRET):
    return json.dumps(
        [{
            'name': 'MUSIC_U',
            'value': value,
            'domain': '.music.163.com',
            'path': '/',
            'secure': True,
            'httpOnly': True,
        }],
        ensure_ascii=False,
    )


# ── 1. bridge：保存网易云 Cookie 并回查验证状态 ───────────────────────────────
def test_bridge_save_netease_cookie_posts_and_returns_status(monkeypatch):
    import musicops_bridge as mb

    calls = []
    cookie = _cookie_json()

    def fake_v1(path, payload=None, method=None, timeout=60):
        calls.append((path, payload, method, timeout))
        if path == '/v1/settings/streaming/netease':
            return {'ok': True, 'saved': True, 'playlist_ref': True}
        return {'ok': True, 'logged_in': True, 'nickname': '云音乐达人', 'vip_type': 11}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb.save_netease_cookie(cookie)
    assert calls == [
        ('/v1/settings/streaming/netease', {'cookie_json': cookie}, 'POST', 20),
        ('/v1/settings/streaming/netease/status', None, None, 15),
    ]
    assert res['ok'] is True
    assert res['saved'] is True
    assert res['logged_in'] is True
    assert res['nickname'] == '云音乐达人'
    assert res['vip_type'] == 11


# ── 2. /ncm_auth 轮询遇明确拒绝立即中止（仅 1 次 poll）并附带 Cookie 按钮 ──────
def _assert_reject_buttons(kb):
    buttons = [b for row in (kb or []) for b in row]
    assert any(b.get('text') == '🔄 重新扫码' and b.get('callback_data') == 'acct:ncmauth:start' for b in buttons)
    assert any(b.get('text') == '📋 粘贴 Cookie 更新' and b.get('callback_data') == 'acct:ncmauth:cookie' for b in buttons)


def test_ncm_poll_rejected_status_stops_immediately(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    ui._NCM_POLL_INTERVAL = 0.01
    ui._NCM_POLL_TIMEOUT = 5.0
    monkeypatch.setattr(mb, 'start_netease_qr_login', lambda: {
        'ok': True, 'key': 'k-rejected', 'qr_url': 'https://music.163.com/login?codekey=reject-1',
    })
    polls = {'n': 0}

    def rejected_poll(key):
        polls['n'] += 1
        return {
            'ok': True,
            'status': 'rejected',
            'code': 809,
            'message': '请切换其他登录方式或升级新版本再试',
        }

    monkeypatch.setattr(mb, 'poll_netease_qr_login', rejected_poll)
    assert ui.handle_message({
        'text': '/ncm_auth start', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert _wait_until(lambda: any('已停止轮询' in txt for _, txt, _ in sent))
    assert _wait_until(lambda: ADMIN not in ui._ncm_poll_tokens)
    time.sleep(0.08)
    assert polls['n'] == 1, '明确拒绝后不应继续连刷 5 次轮询'
    msg, kb = next((txt, k) for _, txt, k in sent if '已停止轮询' in txt)
    assert '请切换其他登录方式' in msg
    _assert_reject_buttons(kb)
    assert not any('连续失败' in txt for _, txt, _ in sent)


def test_ncm_poll_musicops_error_rejection_stops_after_one_poll(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    ui._NCM_POLL_INTERVAL = 0.01
    ui._NCM_POLL_TIMEOUT = 5.0
    monkeypatch.setattr(mb, 'start_netease_qr_login', lambda: {
        'ok': True, 'key': 'k-err', 'qr_url': 'https://music.163.com/login?codekey=err-1',
    })
    polls = {'n': 0}

    def raise_rejected(key):
        polls['n'] += 1
        raise mb.MusicOpsError('MusicOps 返回错误：请切换其他登录方式或升级新版本再试')

    monkeypatch.setattr(mb, 'poll_netease_qr_login', raise_rejected)
    assert ui.handle_message({
        'text': '/ncm_auth start', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert _wait_until(lambda: any('已停止轮询' in txt for _, txt, _ in sent))
    assert _wait_until(lambda: ADMIN not in ui._ncm_poll_tokens)
    time.sleep(0.08)
    assert polls['n'] == 1
    msg, kb = next((txt, k) for _, txt, k in sent if '已停止轮询' in txt)
    assert '请切换其他登录方式' in msg
    _assert_reject_buttons(kb)
    assert not any('连续失败' in txt for _, txt, _ in sent)


def test_ncm_poll_transient_error_still_retries_five_times(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    ui._NCM_POLL_INTERVAL = 0.01
    ui._NCM_POLL_TIMEOUT = 5.0
    monkeypatch.setattr(mb, 'start_netease_qr_login', lambda: {
        'ok': True, 'key': 'k-net', 'qr_url': 'https://music.163.com/login?codekey=net-1',
    })
    polls = {'n': 0}

    def network_error(key):
        polls['n'] += 1
        raise mb.MusicOpsError('MusicOps 服务不可达：timed out')

    monkeypatch.setattr(mb, 'poll_netease_qr_login', network_error)
    assert ui.handle_message({
        'text': '/ncm_auth start', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert _wait_until(lambda: any('连续失败' in txt for _, txt, _ in sent))
    assert polls['n'] == 5


# ── 3. /ncm_auth 面板同时展示扫码与粘贴 Cookie 入口 ───────────────────────────
def test_ncm_auth_panel_shows_qr_and_cookie_buttons(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    monkeypatch.setattr(mb, 'get_netease_cookie_status', lambda: {
        'ok': True, 'logged_in': True, 'nickname': '云音乐达人', 'vip_type': 11,
    })
    ui, _, sent, _, _ = _make_ui(tmp_path)
    assert ui.handle_message({
        'text': '/ncm_auth', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    buttons = [b for row in (sent[-1][2] or []) for b in row]
    assert any(b.get('text') == '📱 扫码登录网易云' and b.get('callback_data') == 'acct:ncmauth:start' for b in buttons)
    assert any(b.get('text') == '📋 粘贴 Cookie 导入' and b.get('callback_data') == 'acct:ncmauth:cookie' for b in buttons)


# ── 4. 非管理员与群聊严格拒绝 ────────────────────────────────────────────────
def test_ncm_cookie_permissions_reject_non_admin_and_group(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    saved = []
    monkeypatch.setattr(mb, 'save_netease_cookie', lambda c: saved.append(c) or {'ok': True, 'logged_in': True})

    # 非管理员私聊点击按钮
    assert ui.handle_callback({
        'id': 'c1', 'from': {'id': 1234},
        'message': {'chat': {'id': 1234, 'type': 'private'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    assert '仅管理员可用' in sent[-1][1]
    assert ui._ncm_cookie_flow(1234) is None
    # 非管理员私聊直接粘贴：不会进入 Cookie 保存流程
    ui.handle_message({
        'text': _cookie_json('non-admin-secret'), 'message_id': 31,
        'from': {'id': 1234}, 'chat': {'id': 1234, 'type': 'private'},
    })
    assert saved == []
    assert ui._ncm_cookie_flow(1234) is None
    assert not any(kw.get('message_id') == 31 for m, kw in tg_calls if m == 'deleteMessage')

    # 管理员群聊点击按钮 / 发命令
    assert ui.handle_callback({
        'id': 'c2', 'from': {'id': ADMIN},
        'message': {'chat': {'id': -1001, 'type': 'group'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    assert '私聊' in sent[-1][1]
    assert ui._ncm_cookie_flow(ADMIN) is None
    assert ui.handle_message({
        'text': '/ncm_auth', 'from': {'id': ADMIN}, 'chat': {'id': -1001, 'type': 'group'},
    }) is True
    assert '私聊' in sent[-1][1]

    # 管理员进入输入态后在群聊粘贴 Cookie：撤回消息并提示私聊，不调用保存
    assert ui.handle_message({
        'text': '/ncm_auth cookie', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert ui._ncm_cookie_flow(ADMIN) is not None
    sent.clear()
    tg_calls.clear()
    assert ui.handle_message({
        'text': _cookie_json('group-secret'), 'message_id': 32,
        'from': {'id': ADMIN}, 'chat': {'id': -1001, 'type': 'group'},
    }) is True
    assert '私聊' in sent[-1][1]
    assert any(m == 'deleteMessage' and kw.get('message_id') == 32 for m, kw in tg_calls)
    assert saved == []


# ── 5. 管理员粘贴 Cookie / 上传文件：立即删除原消息、保存并恢复告警 ──────────────
def test_admin_paste_cookie_saves_deletes_message_and_recovers_alert(monkeypatch, tmp_path, caplog):
    import musicops_bridge as mb
    from activity import Activity

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    monkeypatch.setenv('STATE_DIR', str(tmp_path))
    act = Activity({'state_dir': str(tmp_path), 'admin_tg_id': ADMIN})
    act.alert('netease-cookie', '网易云音乐登录 Cookie 已失效，请 /ncm_auth')
    with act.db() as db:
        assert db.execute("SELECT 1 FROM alerts WHERE key='netease-cookie'").fetchone() is not None

    ui, _, sent, tg_calls, client_calls = _make_ui(tmp_path, activity=act)
    cookie_json = _cookie_json()
    saved = []

    def fake_save(text):
        saved.append(text)
        return {
            'ok': True, 'saved': True, 'logged_in': True,
            'nickname': '云音乐达人', 'vip_type': 11,
        }

    monkeypatch.setattr(mb, 'save_netease_cookie', fake_save)

    assert ui.handle_callback({
        'id': 'c-cookie', 'from': {'id': ADMIN},
        'message': {'chat': {'id': ADMIN, 'type': 'private'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    assert ui._ncm_cookie_flow(ADMIN) is not None
    assert '粘贴 Cookie' in sent[-1][1]
    sent.clear()
    tg_calls.clear()

    with caplog.at_level(logging.DEBUG, logger='bot-accounts'):
        res = ui.handle_message({
            'text': cookie_json, 'message_id': 555,
            'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
        })
    assert res is True
    assert saved == [cookie_json]
    assert any(
        m == 'deleteMessage' and kw.get('chat_id') == ADMIN and kw.get('message_id') == 555
        for m, kw in tg_calls
    )
    final_txt = sent[-1][1]
    assert '云音乐达人' in final_txt and '黑胶 VIP' in final_txt and '已登录' in final_txt
    all_sent = '\n'.join(txt for _, txt, _ in sent)
    assert COOKIE_SECRET not in all_sent
    assert COOKIE_SECRET not in caplog.text
    assert ui._ncm_cookie_flow(ADMIN) is None

    with act.db() as db:
        assert db.execute("SELECT 1 FROM alerts WHERE key='netease-cookie'").fetchone() is None
    assert any(action == 'netease_recovered' for _, action, _ in client_calls)


def test_admin_cookie_document_upload_saves_and_deletes_message(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    cookie_json = _cookie_json('doc-secret-value-987654321')
    saved = []

    def fake_save(text):
        saved.append(text)
        return {'ok': True, 'saved': True, 'logged_in': True, 'nickname': '文档用户', 'vip_type': 0}

    monkeypatch.setattr(mb, 'save_netease_cookie', fake_save)
    assert ui.handle_callback({
        'id': 'c-doc', 'from': {'id': ADMIN},
        'message': {'chat': {'id': ADMIN, 'type': 'private'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    sent.clear()
    tg_calls.clear()
    assert ui.handle_message({
        'document': {'file_name': 'netease_cookies.txt', 'content': cookie_json.encode('utf-8')},
        'message_id': 777,
        'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert saved == [cookie_json]
    assert any(
        m == 'deleteMessage' and kw.get('chat_id') == ADMIN and kw.get('message_id') == 777
        for m, kw in tg_calls
    )
    assert '文档用户' in sent[-1][1] and '非 VIP' in sent[-1][1] and '已登录' in sent[-1][1]
    assert 'doc-secret-value-987654321' not in '\n'.join(txt for _, txt, _ in sent)


def test_ncm_cookie_state_mutual_exclusion_and_cancel(monkeypatch, tmp_path):
    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, _, _ = _make_ui(tmp_path)

    ui.flow(ADMIN, 'sub_playlist')
    assert ui.state.get('flow:' + str(ADMIN))['step'] == 'sub_playlist'
    ui._am_put_flow(ADMIN, 'wrapper_sms')
    assert ui._am_has_flow(ADMIN)

    assert ui.handle_callback({
        'id': 'c-mix', 'from': {'id': ADMIN},
        'message': {'chat': {'id': ADMIN, 'type': 'private'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    assert not ui._am_has_flow(ADMIN)
    assert ui.state.get('flow:' + str(ADMIN))['step'] == 'ncm_cookie'

    # /cancel 清除 ncm_cookie 输入态
    assert ui.handle_message({
        'text': '/cancel', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert ui.state.get('flow:' + str(ADMIN)) is None
    assert '已取消' in sent[-1][1]


def test_ncm_cookie_invalid_text_deleted_not_saved_and_can_retry(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    saved = []
    monkeypatch.setattr(mb, 'save_netease_cookie', lambda c: saved.append(c) or {'ok': True, 'logged_in': True})
    assert ui.handle_callback({
        'id': 'c-bad', 'from': {'id': ADMIN},
        'message': {'chat': {'id': ADMIN, 'type': 'private'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    sent.clear()
    tg_calls.clear()
    assert ui.handle_message({
        'text': 'not-a-cookie-secret-text', 'message_id': 888,
        'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
    }) is True
    assert any(m == 'deleteMessage' and kw.get('message_id') == 888 for m, kw in tg_calls)
    assert saved == []
    assert 'not-a-cookie-secret-text' not in sent[-1][1]
    assert 'Cookie-Editor' in sent[-1][1]
    assert ui._ncm_cookie_flow(ADMIN) is not None


def test_ncm_cookie_save_failure_does_not_leak_cookie(monkeypatch, tmp_path, caplog):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls, _ = _make_ui(tmp_path)
    secret = 'failure-secret-value-555555'
    cookie_json = _cookie_json(secret)

    def boom(c):
        raise RuntimeError('backend rejected ' + c)

    monkeypatch.setattr(mb, 'save_netease_cookie', boom)
    assert ui.handle_callback({
        'id': 'c-fail', 'from': {'id': ADMIN},
        'message': {'chat': {'id': ADMIN, 'type': 'private'}},
        'data': 'acct:ncmauth:cookie',
    }) is True
    sent.clear()
    with caplog.at_level(logging.DEBUG, logger='bot-accounts'):
        assert ui.handle_message({
            'text': cookie_json, 'message_id': 999,
            'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'},
        }) is True
    out = '\n'.join(txt for _, txt, _ in sent)
    assert '保存失败' in out
    assert secret not in out
    assert secret not in caplog.text
    assert ui._ncm_cookie_flow(ADMIN) is None
