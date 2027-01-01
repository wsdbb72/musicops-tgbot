"""v1.0.47 单元测试：
1. Issue #16 订阅歌曲入库完成 Telegram 私聊通知 + 用户开关
2. 个人「🎵 播放器订阅令牌」自助签发（scopes + MusicOps 同步 + 解绑吊销）
3. Qobuz 登录态定时巡检防抖告警 + 管理员 /qobuz_auth 快捷更新
"""
import hashlib
import json
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for part in ('', 'integrations'):
    p = str(ROOT / part)
    if p not in sys.path:
        sys.path.insert(0, p)

import bot_accounts as ba
import musicops_bridge as mb
from account_service import AccountService
from listening_api import ListeningStore
import qobuz_guard as qg
import sub_notify as sn


def _make_account_db(tmp_path):
    account = tmp_path / 'account.sqlite'
    activity = tmp_path / 'activity.sqlite'
    with sqlite3.connect(account) as db:
        db.executescript('''
          CREATE TABLE accounts (
            tg_id INTEGER PRIMARY KEY, nav_id TEXT, nav_username TEXT, nav_epoch INTEGER,
            plex_id TEXT, plex_username TEXT, plex_email TEXT, plex_auth_enc TEXT,
            server_token_enc TEXT, plex_verified_at REAL, pair_state TEXT, pair_error TEXT
          );
          CREATE TABLE api_tokens (
            tg_id INTEGER PRIMARY KEY, user_id TEXT UNIQUE, token_hash TEXT UNIQUE,
            token_prefix TEXT, created_at REAL, last_used_at REAL
          );
        ''')
        db.execute(
            'INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (5097154800, 'nav-1', 'alice', 0, 'plex-1', 'alice', None, None, None, None, 'linked', None),
        )
    with sqlite3.connect(activity) as db:
        db.executescript(
            'CREATE TABLE events(id TEXT PRIMARY KEY,uid TEXT,source TEXT,kind TEXT,track TEXT,artist TEXT,seconds REAL,count INT,at REAL);'
        )
    return account, activity


# ──────────────────────────────────────────────────────────────────────────
# 1. Issue #16: 订阅入库完成通知 + 用户开关
# ──────────────────────────────────────────────────────────────────────────


def test_sub_notify_album_single_summary_with_cover_and_dedup(tmp_path):
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'sub-owners.json').write_text(json.dumps({'album-abc123': [1001, 1002]}), encoding='utf-8')
    (state_dir / 'album-subscriptions.json').write_text(
        json.dumps([{
            'id': 'album-abc123',
            'artist': '周杰伦',
            'album': '叶惠美',
            'year': '2003',
            'last_job_id': 'tg-album-001',
            'cover_url': 'https://cdn.example.com/cover.jpg',
        }]),
        encoding='utf-8',
    )

    jobs = [
        {'job_id': 'tg-album-001', 'root_id': 'tg-album-001', 'stage': 'published', 'execution_state': 'completed', 'label': '以父之名', 'updated_ns': int(time.time() * 1e9)},
        {'job_id': 'search:tg-album-001', 'root_id': 'tg-album-001', 'stage': 'completed', 'execution_state': 'completed', 'updated_ns': int(time.time() * 1e9)},
    ]
    calls = []

    def fake_tg(method, token, payload, **kw):
        calls.append((method, payload))
        return {'ok': True, 'result': {'message_id': len(calls)}}

    res = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: [],
        jobs_fetcher=lambda: jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert res['ok'] is True and res['sent'] == 2 and res['failed'] == 0
    assert len(calls) == 2
    assert {p['chat_id'] for _, p in calls} == {1001, 1002}
    for method, payload in calls:
        assert method == 'sendPhoto'
        assert payload['photo'] == 'https://cdn.example.com/cover.jpg'
        assert '叶惠美' in payload['caption']
        assert '已入库 <b>1</b> 首 / 共 <b>1</b> 首' in payload['caption']
        assert payload['reply_markup']['inline_keyboard'][0][0]['callback_data'] == 'acct:sub:manage'
        assert '/opt/' not in payload['caption'] and '127.0.0.1' not in payload['caption']

    # 重启 / 再次扫描绝不重复发
    calls.clear()
    res2 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: [],
        jobs_fetcher=lambda: jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert res2['sent'] == 0 and not calls


def test_sub_notify_playlist_waits_for_in_progress_and_reports_partial_failure(tmp_path):
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'sub-owners.json').write_text(json.dumps({'netease-999': [2001, -100999]}), encoding='utf-8')
    subs = [{'playlist_id': 'netease-999', 'name': '深夜歌单', 'platform': 'netease'}]
    now_ns = int(time.time() * 1e9)

    # 第一轮：1 首已完成，1 首仍在 fallback/queued（尚未终态） -> 不发任何通知
    in_flight_jobs = [
        {'job_id': 'sub-netease-999-a', 'root_id': 'sub-netease-999-a', 'stage': 'published', 'execution_state': 'completed', 'updated_ns': now_ns},
        {'job_id': 'sub-netease-999-b', 'root_id': 'sub-netease-999-b', 'stage': 'completed', 'execution_state': 'completed', 'progress': '已排队流媒体', 'updated_ns': now_ns},
        {'job_id': 'process:search:sub-netease-999-b', 'root_id': 'sub-netease-999-b', 'stage': 'fallback', 'execution_state': 'queued', 'updated_ns': now_ns},
    ]
    calls = []

    def fake_tg(method, token, payload, **kw):
        calls.append((method, payload))
        return {'ok': True}

    res1 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: in_flight_jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert res1['sent'] == 0 and not calls

    # 第二轮：第 2 首失败，且错误信息里含内部路径/URL/token -> 必须脱敏并标为「部分完成」，仅私聊 2001 不发群 -100999
    settled_jobs = [
        {'job_id': 'sub-netease-999-a', 'root_id': 'sub-netease-999-a', 'stage': 'published', 'execution_state': 'completed', 'updated_ns': now_ns},
        {'job_id': 'sub-netease-999-b', 'root_id': 'sub-netease-999-b', 'stage': 'failed', 'execution_state': 'failed',
         'error': '未找到匹配音源 http://127.0.0.1:8080/opt/stack/secret mops_abc123456', 'updated_ns': now_ns},
    ]
    res2 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: settled_jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert res2['sent'] == 1
    assert len(calls) == 1
    method, payload = calls[0]
    assert method == 'sendMessage' and payload['chat_id'] == 2001
    txt = payload['text']
    assert '部分完成' in txt
    assert '已入库 <b>1</b> 首 / 共 <b>2</b> 首' in txt
    assert '失败/未匹配 <b>1</b> 首' in txt
    assert '127.0.0.1' not in txt and '/opt/' not in txt and 'mops_' not in txt


def test_sub_notify_artist_incremental_and_cover_fallback_and_retry(tmp_path):
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'sub-owners.json').write_text(json.dumps({'mbartist-xyz': [3001]}), encoding='utf-8')
    (state_dir / 'artist-mb-subscriptions.json').write_text(
        json.dumps([{'id': 'mbartist-xyz', 'name': '宇多田光', 'mbid': 'xyz', 'cover_url': 'https://img.example.com/u.jpg'}]),
        encoding='utf-8',
    )
    now_ns = int(time.time() * 1e9)

    # 无新增入库（仅失败项）-> 歌手订阅不打扰
    fail_only = [{'job_id': 'sub-mbartist-xyz-0', 'root_id': 'sub-mbartist-xyz-0', 'stage': 'failed', 'execution_state': 'failed', 'updated_ns': now_ns}]
    calls = []
    res0 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: [],
        jobs_fetcher=lambda: fail_only,
        tg_call_fn=lambda m, t, p, **kw: calls.append((m, p)) or {'ok': True},
        seed_baseline=False,
    )
    assert res0['sent'] == 0 and not calls

    # 新增 2 首入库：首次发送 sendPhoto 失败且 sendMessage 也失败 -> 下次扫描重试成功，且 sendPhoto 失败降级为 sendMessage
    new_jobs = [
        {'job_id': 'sub-mbartist-xyz-1', 'root_id': 'sub-mbartist-xyz-1', 'stage': 'imported', 'execution_state': 'completed', 'updated_ns': now_ns},
        {'job_id': 'sub-mbartist-xyz-2', 'root_id': 'sub-mbartist-xyz-2', 'stage': 'imported', 'execution_state': 'completed', 'updated_ns': now_ns},
    ]
    attempt_state = {'round': 0}

    def flaky_tg(method, token, payload, **kw):
        calls.append((method, payload))
        if method == 'sendPhoto':
            return {'ok': False, 'error': 'Bad Request: wrong file identifier'}
        attempt_state['round'] += 1
        if attempt_state['round'] == 1:
            return {'ok': False, 'error': 'HTTP 502'}
        return {'ok': True}

    res1 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: [],
        jobs_fetcher=lambda: new_jobs,
        tg_call_fn=flaky_tg,
        seed_baseline=False,
    )
    assert res1['failed'] == 1 and res1['sent'] == 0

    res2 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: [],
        jobs_fetcher=lambda: new_jobs,
        tg_call_fn=flaky_tg,
        seed_baseline=False,
    )
    assert res2['sent'] == 1 and res2['failed'] == 0
    last_method, last_payload = calls[-1]
    assert last_method == 'sendMessage'
    assert '新增 <b>2</b> 首已入库' in last_payload['text']


def test_sub_notify_user_toggle_and_seed_baseline(tmp_path):
    account, _ = _make_account_db(tmp_path)
    svc = AccountService(
        {'account_db': str(account), 'state_dir': str(tmp_path), 'nav_db': ':memory:', 'secret': 'x' * 24},
        require_secret=False,
    )
    assert svc.get_sub_notify_enabled(5097154800) is True
    assert svc.action(5097154800, 'sub_notify_toggle', {})['sub_notify_enabled'] is False
    assert sn.is_user_notify_enabled(account, 5097154800) is False

    # 关闭开关后跳过通知
    (tmp_path / 'sub-owners.json').write_text(json.dumps({'netease-1': [5097154800]}), encoding='utf-8')
    subs = [{'playlist_id': 'netease-1', 'name': '测试歌单', 'platform': 'netease'}]
    jobs = [{'job_id': 'sub-netease-1-t1', 'root_id': 'sub-netease-1-t1', 'stage': 'published', 'execution_state': 'completed', 'updated_ns': int(time.time() * 1e9)}]
    sent_calls = []
    res = sn.check_and_notify(
        state_dir=tmp_path,
        account_db=account,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: jobs,
        tg_call_fn=lambda m, t, p, **kw: sent_calls.append(p) or {'ok': True},
        seed_baseline=False,
    )
    assert res['skipped'] == 1 and res['sent'] == 0 and not sent_calls

    # 首次启用 seed_baseline=True 不轰炸历史任务
    res_seed = sn.check_and_notify(
        state_dir=tmp_path,
        account_db=account,
        notify_db=tmp_path / 'fresh-notify.sqlite',
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: jobs,
        tg_call_fn=lambda m, t, p, **kw: sent_calls.append(p) or {'ok': True},
        seed_baseline=True,
    )
    assert res_seed.get('seeded') is True and res_seed['sent'] == 0

    # UI 按钮显示通知开关且可切换
    sent = []

    class _Client:
        def call(self, uid, action, **data):
            if action == 'status':
                return {'ok': True, 'navi': {'bound': True}, 'plex': {'bound': True}, 'ready': True, 'sub_notify_enabled': svc.get_sub_notify_enabled(uid)}
            return {'ok': True, **svc.action(uid, action, data)}

    ui = ba.AccountUI(
        lambda chat, text, **kw: sent.append((chat, text, kw)),
        lambda *a, **kw: {},
        'test_bot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=_Client(),
    )
    kb_off = ui.buttons({'navi': {'bound': True}, 'plex': {'bound': True}, 'ready': True, 'sub_notify_enabled': False})
    assert any(b.get('callback_data') == 'acct:notify:toggle' and '关' in b.get('text', '') for row in kb_off for b in row)
    ui.handle_callback({'id': 'cb1', 'data': 'acct:notify:toggle', 'from': {'id': 5097154800}, 'message': {'chat': {'id': 5097154800, 'type': 'private'}}})
    assert svc.get_sub_notify_enabled(5097154800) is True
    assert any('已开启' in t for _, t, _ in sent)


# ──────────────────────────────────────────────────────────────────────────
# 2. 个人「🎵 播放器订阅令牌」自助签发（scopes + MusicOps 同步 + 解绑吊销）
# ──────────────────────────────────────────────────────────────────────────


def test_player_token_dual_storage_scopes_musicops_sync_and_unbind(tmp_path):
    account, activity = _make_account_db(tmp_path)
    musicops_calls = []

    class FakeMusicOps(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length).decode('utf-8'))
            musicops_calls.append(('POST', self.path, body))
            tok = 'mops_player_synced_' + hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:29]
            resp = json.dumps({'ok': True, 'token': tok, 'user_id': body['user_id'], 'scopes': body['scopes']}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_DELETE(self):
            musicops_calls.append(('DELETE', self.path, None))
            resp = json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, fmt, *args):
            return

    srv = ThreadingHTTPServer(('127.0.0.1', 0), FakeMusicOps)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        svc = AccountService(
            {
                'account_db': str(account),
                'state_dir': str(tmp_path),
                'nav_db': ':memory:',
                'secret': 'x' * 24,
                'musicops_url': f'http://127.0.0.1:{srv.server_port}',
                'musicops_token': 'test-pw',
                'player_api_public_url': 'https://music.example.com',
            },
            require_secret=False,
        )
        # 同时签发只读统计令牌与播放器订阅令牌，互不覆盖
        listen_res = svc.action(5097154800, 'token_issue', {'kind': 'listening'})
        player_res = svc.action(5097154800, 'token_issue', {'kind': 'player'})
        assert listen_res['token'] != player_res['token']
        assert listen_res['scopes'] == ['listening:read']
        assert player_res['scopes'] == ['track_requests:read', 'track_requests:write']
        assert player_res['service_url'] == 'https://music.example.com'
        assert player_res['token'].startswith('mops_player_synced_')

        # 验证 MusicOps 收到了带 scopes 的签发请求
        assert musicops_calls[0][0] == 'POST'
        assert musicops_calls[0][1] == '/v1/open/listening/tokens'
        assert musicops_calls[0][2]['scopes'] == ['track_requests:read', 'track_requests:write']

        # ListeningStore 只接受只读统计令牌，拒绝播放器订阅令牌
        store = ListeningStore(account, activity)
        assert store.authenticate(listen_res['token']) is not None
        assert store.authenticate(player_res['token']) is None

        # AccountService 鉴权正确返回 scopes
        p_auth = svc.authenticate_personal_token(player_res['token'], required_scope='track_requests:write')
        assert p_auth is not None and p_auth['kind'] == 'player'
        assert svc.authenticate_personal_token(listen_res['token'], required_scope='track_requests:write') is None

        # 单独吊销播放器令牌，不影响只读统计令牌，且同步吊销 MusicOps
        rev = svc.action(5097154800, 'token_revoke', {'kind': 'player'})
        assert rev['revoked'] is True
        assert svc.authenticate_personal_token(player_res['token']) is None
        assert svc.authenticate_personal_token(listen_res['token']) is not None
        assert any(m == 'DELETE' and 'slot=track_requests' in p for m, p, _ in musicops_calls)

        # 重新签发播放器令牌后，/unbind 自动吊销两类令牌
        player_res2 = svc.action(5097154800, 'token_issue', {'kind': 'player'})
        assert svc.authenticate_personal_token(player_res2['token']) is not None
        svc.unbind(5097154800, 'all')
        assert svc.authenticate_personal_token(player_res2['token']) is None
        assert svc.authenticate_personal_token(listen_res['token']) is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_bot_token_ui_player_flow_copy_button_and_revoke(tmp_path):
    account, _ = _make_account_db(tmp_path)
    svc = AccountService(
        {
            'account_db': str(account),
            'state_dir': str(tmp_path),
            'nav_db': ':memory:',
            'secret': 'x' * 24,
            'player_api_public_url': 'https://music.example.com',
        },
        require_secret=False,
    )
    svc._musicops_issue_token = lambda uid, uname, dname, scopes, rotate=False: 'mops_player_ui_test_' + ('a' * 28)
    svc._musicops_revoke_token = lambda uid, slot='', enqueue_on_failure=True: True

    class _FakeClient:
        def call(self, uid, action, **data):
            if action == 'status':
                return {'ok': True, 'navi': {'bound': True}, 'plex': {'bound': True}, 'ready': True}
            return {'ok': True, **svc.action(uid, action, data)}

    sent = []
    deleted = []
    ui = ba.AccountUI(
        lambda chat, text, **kw: sent.append((chat, text, kw)),
        lambda method, **kw: deleted.append((method, kw)) or {'ok': True},
        'test_bot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=_FakeClient(),
    )

    # 打开播放器订阅令牌页 -> 展示权限说明与确认签发按钮（不含明文）
    ui.handle_callback({
        'id': 'cb-p1',
        'data': 'acct:token:player',
        'from': {'id': 5097154800},
        'message': {'chat': {'id': 5097154800, 'type': 'private'}},
    })
    assert len(sent) == 1
    assert '个人订阅令牌' in sent[0][1] and 'https://music.example.com' in sent[0][1]
    assert 'track_requests:write' in sent[0][1]
    assert 'https://musicops.example.com/user' in sent[0][1] and '/report' not in sent[0][1]
    assert '只读' not in sent[0][1]
    assert any(b.get('callback_data') == 'acct:token:issue' for row in sent[0][2]['keyboard'] for b in row)

    # 确认签发 -> 返回公网地址 + 完整令牌 + 一键复制按钮
    sent.clear()
    ui.handle_callback({
        'id': 'cb-p2',
        'data': 'acct:token:player:issue',
        'from': {'id': 5097154800},
        'message': {'chat': {'id': 5097154800, 'type': 'private'}},
    })
    assert len(sent) == 1
    txt = sent[0][1]
    kb = sent[0][2]['keyboard']
    assert 'https://music.example.com' in txt and 'mops_' in txt
    assert '播放器订阅' in txt and '后台登录' in txt
    copy_btns = [b for row in kb for b in row if b.get('copy_text')]
    assert len(copy_btns) == 1 and copy_btns[0]['text'] == '📋 一键复制令牌'
    issued_tok = copy_btns[0]['copy_text']['text']
    assert issued_tok.startswith('mops_') and f'<code>{issued_tok}</code>' in txt

    # 再次 /token 查看 -> 仍返回完整令牌 + 一键复制按钮
    sent.clear()
    ui.handle_callback({
        'id': 'cb-p3',
        'data': 'acct:token:player',
        'from': {'id': 5097154800},
        'message': {'chat': {'id': 5097154800, 'type': 'private'}},
    })
    assert f'<code>{issued_tok}</code>' in sent[0][1]
    copy_btns = [b for row in sent[0][2]['keyboard'] for b in row if b.get('copy_text')]
    assert len(copy_btns) == 1 and copy_btns[0]['copy_text'] == {'text': issued_tok}

    # 吊销 -> 删除原消息并失效
    sent.clear()
    ui.handle_callback({
        'id': 'cb-p4',
        'data': 'acct:token:player:revoke',
        'from': {'id': 5097154800},
        'message': {'message_id': 77, 'chat': {'id': 5097154800, 'type': 'private'}},
    })
    assert any(m == 'deleteMessage' and kw.get('message_id') == 77 for m, kw in deleted)
    assert '已吊销个人订阅令牌' in sent[0][1]
    assert svc.authenticate_personal_token(issued_tok) is None


# ──────────────────────────────────────────────────────────────────────────
# 3. Qobuz 登录态巡检防抖告警 + 管理员 /qobuz_auth 快捷更新
# ──────────────────────────────────────────────────────────────────────────


def test_qobuz_guard_two_round_debounce_and_recovery(tmp_path, monkeypatch):
    class _FakeActivity:
        def __init__(self):
            self.alerts = []
            self.recoveries = []

        def alert(self, key, msg):
            self.alerts.append((key, msg))

        def recovered(self, key, msg, notify=False):
            self.recoveries.append((key, msg, notify))

    act = _FakeActivity()
    state_file = tmp_path / 'qobuz-auth-status.json'
    monkeypatch.setattr(qg, '_deliver_pending', lambda cfg: True)

    # 400 未配置不误报
    monkeypatch.setattr(qg, 'test_qobuz_auth', lambda **kw: (400, {'ok': False, 'code': 'INVALID_REQUEST', 'error': '尚未保存 Qobuz 凭据'}))
    r0 = qg.check_once(config={'state_dir': str(tmp_path)}, state_file=state_file, activity=act, sleep_fn=lambda _: None)
    assert r0['configured'] is False and r0['alerted'] is False and not act.alerts

    # 502 上游瞬断不计入认证失效
    monkeypatch.setattr(qg, 'test_qobuz_auth', lambda **kw: (502, {'ok': False, 'class': 'network', 'message': 'timeout'}))
    r_net = qg.check_once(config={'state_dir': str(tmp_path)}, state_file=state_file, activity=act, sleep_fn=lambda _: None)
    assert r_net['consecutive_failures'] == 0 and r_net['alerted'] is False and not act.alerts

    # 第 1 轮 401 -> 复检仍 401，累计 1 次，不立即告警
    monkeypatch.setattr(qg, 'test_qobuz_auth', lambda **kw: (401, {'ok': False, 'class': 'auth', 'message': 'invalid token'}))
    r1 = qg.check_once(config={'state_dir': str(tmp_path)}, state_file=state_file, activity=act, sleep_fn=lambda _: None)
    assert r1['consecutive_failures'] == 1 and r1['rechecked'] is True and r1['alerted'] is False and not act.alerts

    # 第 2 轮 401 -> 达到阈值 2，触发告警
    r2 = qg.check_once(config={'state_dir': str(tmp_path)}, state_file=state_file, activity=act, sleep_fn=lambda _: None)
    assert r2['consecutive_failures'] == 2 and r2['alerted'] is True
    assert len(act.alerts) == 1 and act.alerts[0][0] == 'qobuz-auth' and '/qobuz_auth' in act.alerts[0][1]

    # 恢复正常 -> 清零计数并调用 recovered
    monkeypatch.setattr(qg, 'test_qobuz_auth', lambda **kw: (200, {'ok': True, 'lossless': True, 'hires': True}))
    r3 = qg.check_once(config={'state_dir': str(tmp_path)}, state_file=state_file, activity=act, sleep_fn=lambda _: None)
    assert r3['valid'] is True and r3['consecutive_failures'] == 0 and r3['alerted'] is False
    assert len(act.recoveries) == 1 and act.recoveries[0][0] == 'qobuz-auth'


def test_bot_qobuz_auth_command_deletes_plaintext_and_verifies(tmp_path, monkeypatch):
    sent = []
    tg_calls = []
    saved_tokens = []

    monkeypatch.setattr(mb, 'qobuz_settings_save', lambda tok, user_id='', enabled=True: saved_tokens.append((tok, user_id, enabled)) or {'ok': True})
    monkeypatch.setattr(mb, 'qobuz_settings_test', lambda: {'ok': True, 'lossless': True, 'hires': True, 'user_id': '889900'})
    monkeypatch.setattr(mb, 'qobuz_settings_status', lambda: {'ok': True, 'enabled': True, 'saved': True, 'has_token': True, 'user_id': '889900'})

    ui = ba.AccountUI(
        lambda chat, text, **kw: sent.append((chat, text, kw)),
        lambda method, **kw: tg_calls.append((method, kw)) or {'ok': True},
        'test_bot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=None,
    )
    ui._is_admin = lambda uid, res=None: int(uid) == 5097154800

    # 普通用户被拒绝，但若误带参数也立即撤回
    ui.handle_message({
        'message_id': 11,
        'text': '/qobuz_auth SUPER_SECRET_TOKEN_999',
        'from': {'id': 999999},
        'chat': {'id': 999999, 'type': 'private'},
    })
    assert any(m == 'deleteMessage' and kw.get('message_id') == 11 for m, kw in tg_calls)
    assert '仅管理员可用' in sent[-1][1]
    assert not saved_tokens

    # 管理员直接 /qobuz_auth <token> -> 立即撤回原消息，保存并校验，回复绝不含明文
    sent.clear()
    tg_calls.clear()
    secret = 'QOBUZ_PLAIN_SECRET_XYZ12345'
    ui.handle_message({
        'message_id': 22,
        'text': f'/qobuz_auth {secret} 889900',
        'from': {'id': 5097154800},
        'chat': {'id': 5097154800, 'type': 'private'},
    })
    assert any(m == 'deleteMessage' and kw.get('message_id') == 22 for m, kw in tg_calls)
    assert saved_tokens == [(secret, '889900', True)]
    assert '已更新并校验通过' in sent[-1][1] and 'Hi-Res' in sent[-1][1]
    assert secret not in sent[-1][1]

    # 交互式粘贴流程
    sent.clear()
    tg_calls.clear()
    saved_tokens.clear()
    ui.handle_callback({
        'id': 'cb-q1',
        'data': 'acct:qobuzauth:paste',
        'from': {'id': 5097154800},
        'message': {'chat': {'id': 5097154800, 'type': 'private'}},
    })
    assert '请粘贴 Qobuz user_auth_token' in sent[-1][1]

    secret2 = 'QOBUZ_INTERACTIVE_TOKEN_67890'
    ui.handle_message({
        'message_id': 33,
        'text': secret2,
        'from': {'id': 5097154800},
        'chat': {'id': 5097154800, 'type': 'private'},
    })
    assert any(m == 'deleteMessage' and kw.get('message_id') == 33 for m, kw in tg_calls)
    assert saved_tokens == [(secret2, '', True)]
    assert secret2 not in sent[-1][1]
    assert not ui._qobuz_has_flow(5097154800)
