"""v1.0.48 全量审阅修复专项单元测试：
1. P0-1: sub_notify.py 与 MusicOps GET /v1/jobs 跨仓契约对齐（roots=1&live=1 + next 游标分页、
         library_published、空 execution_state、result.state=='failed'、错误提取脱敏、pl-/trk- 前缀、
         _IN_PROGRESS_STAGES 补全与优先级）
2. P0-2: account_service.py player 令牌同步失败不发假令牌
3. P1-1: account_service.py 远端吊销失败落库 pending_token_revocations 并在 work_pending 自动重试
4. P1-2: musicops_bridge.py resolve_playlist duration_ms -> duration(秒) 换算
5. P1-3: sub_notify.py 多订阅者部分失败重试与按 (sub_id, tg_id) 粒度去重及 is_incremental 隔离
6. P1-4: manga_api.py create_user 失败 MySQL stderr 脱敏 + C.esc 统一转义
7. P2-3 & P2-4: listening_api.py scopes 解析异常 fail-closed；sub_notify.py _is_safe_cover_url 严格 IP/域名校验
"""
import hashlib
import importlib
import json
import sqlite3
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
for part in ('', 'integrations'):
    p = str(ROOT / part)
    if p not in sys.path:
        sys.path.insert(0, p)

import musicops_bridge as mb
from account_service import AccountError, AccountService
from listening_api import ListeningStore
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
            tg_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'listening',
            user_id TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
            token_prefix TEXT, scopes TEXT NOT NULL DEFAULT '["listening:read"]',
            created_at REAL, last_used_at REAL,
            PRIMARY KEY (tg_id, kind)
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
# P0-1: sub_notify.py 跨仓契约对齐（真实 jobView 结构 + 游标分页 + 前缀 + 阶段优先级）
# ──────────────────────────────────────────────────────────────────────────


def test_sub_notify_jobs_cursor_pagination_roots_live():
    requested_paths = []
    pages = {
        '/v1/jobs?roots=1&live=1&limit=100': {
            'jobs': [{'job_id': 'pl-net1-1', 'root_id': 'pl-net1-1'}],
            'next': 'cur-page-2',
        },
        '/v1/jobs?roots=1&live=1&limit=100&cursor=cur-page-2': {
            'jobs': [{'job_id': 'pl-net1-2', 'root_id': 'pl-net1-2'}],
            'next': 'cur-page-3',
        },
        '/v1/jobs?roots=1&live=1&limit=100&cursor=cur-page-3': {
            'jobs': [{'job_id': 'pl-net1-3', 'root_id': 'pl-net1-3'}],
            'next': '',
        },
    }

    def fake_get(path):
        requested_paths.append(path)
        return pages[path]

    jobs = sn._fetch_all_live_root_jobs(getter=fake_get, limit=100, max_pages=20)
    assert [j['job_id'] for j in jobs] == ['pl-net1-1', 'pl-net1-2', 'pl-net1-3']
    assert requested_paths[0] == '/v1/jobs?roots=1&live=1&limit=100'
    assert len(requested_paths) == 3

    # max_pages 安全上限防止死循环
    loop_calls = []

    def loop_get(path):
        loop_calls.append(path)
        return {'jobs': [{'job_id': f'j-{len(loop_calls)}'}], 'next': f'c-{len(loop_calls)}'}

    capped = sn._fetch_all_live_root_jobs(getter=loop_get, limit=100, max_pages=3)
    assert len(capped) == 3 and len(loop_calls) == 3

    # roots=1&live=1 超时时自动降级为 /v1/jobs?limit=100 游标分页
    fb_paths = []

    def fallback_get(path):
        fb_paths.append(path)
        if 'live=1' in path:
            raise TimeoutError('timed out')
        if 'cursor=' not in path:
            return {'jobs': [{'job_id': 'fb-1'}], 'next': 'fb-c2'}
        return {'jobs': [{'job_id': 'fb-2'}], 'next': ''}

    fb_jobs = sn._fetch_all_live_root_jobs(getter=fallback_get, limit=100, max_pages=5)
    assert [j['job_id'] for j in fb_jobs] == ['fb-1', 'fb-2']
    assert fb_paths == [
        '/v1/jobs?roots=1&live=1&limit=100',
        '/v1/jobs?limit=100',
        '/v1/jobs?limit=100&cursor=fb-c2',
    ]


def test_sub_notify_real_musicops_jobview_and_prefixes(tmp_path):
    now_ns = int(time.time() * 1e9)

    # 1) library_published=True + 空 execution_state -> imported
    out1, _, _, _ = sn.classify_item_jobs([{
        'job_id': 'pl-netease-888-1',
        'stage': 'completed',
        'execution_state': '',
        'library_published': True,
        'updated_ns': now_ns,
    }])
    assert out1 == 'imported'

    # 2) stage=='completed' + 空 execution_state + result.state=='failed' -> failed 且提取 result.message 脱敏
    out2, _, reason2, _ = sn.classify_item_jobs([{
        'job_id': 'trk-netease-888-2',
        'stage': 'completed',
        'execution_state': '',
        'library_published': False,
        'result': {'state': 'failed', 'message': '曲目版权受限 http://10.0.0.5:8080/internal /opt/stack/x'},
        'updated_ns': now_ns,
    }])
    assert out2 == 'failed'
    assert '曲目版权受限' in reason2
    assert '10.0.0.5' not in reason2 and '/opt/' not in reason2

    # 3) _IN_PROGRESS_STAGES 补全且优先于 _IMPORTED_PROGRESS_HINTS
    for st in ('preparing', 'identifying', 'snapshotting', 'metadata', 'requesting', 'validating', 'publishing', 'notifying'):
        out_ip, _, _, _ = sn.classify_item_jobs([{
            'job_id': f'sub-x-{st}',
            'stage': st,
            'execution_state': '',
            'headline': '已入库准备通知',  # 含 _IMPORTED_PROGRESS_HINTS 但仍在途
            'updated_ns': now_ns,
        }])
        assert out_ip == 'in_progress', f'stage={st} should remain in_progress'

    # 4) _match_sub_for_root 支持 pl-{pid}- / trk-{pid}- 前缀
    subs_by_id = {'netease-888': {'id': 'netease-888', 'name': '首发歌单', 'kind': 'playlist', 'cover_url': ''}}
    assert sn._match_sub_for_root('pl-netease-888-t1', '', subs_by_id, {}) == 'netease-888'
    assert sn._match_sub_for_root('trk-netease-888-t2', '', subs_by_id, {}) == 'netease-888'
    assert sn._match_sub_for_root('job-other', 'pl-netease-888-batch', subs_by_id, {}) == 'netease-888'

    # 5) 端到端通过真实 jobView 结构触发部分完成通知
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'sub-owners.json').write_text(json.dumps({'netease-888': [4001]}), encoding='utf-8')
    subs = [{'playlist_id': 'netease-888', 'name': '首发歌单', 'platform': 'netease'}]
    jobs = [
        {
            'job_id': 'pl-netease-888-t1',
            'stage': 'completed',
            'execution_state': '',
            'library_published': True,
            'updated_ns': now_ns,
        },
        {
            'job_id': 'trk-netease-888-t2',
            'stage': 'completed',
            'execution_state': '',
            'result': {'state': 'failed', 'message': '无可用音源'},
            'updated_ns': now_ns,
        },
    ]
    calls = []
    res = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: jobs,
        tg_call_fn=lambda m, t, p, **kw: calls.append((m, p)) or {'ok': True},
        seed_baseline=False,
    )
    assert res['sent'] == 1
    assert '部分完成' in calls[0][1]['text']
    assert '无可用音源' in calls[0][1]['text']


# ──────────────────────────────────────────────────────────────────────────
# P1-3: 多订阅者部分失败重试与按 (sub_id, tg_id) 维度去重
# ──────────────────────────────────────────────────────────────────────────


def test_sub_notify_multi_owner_partial_failure_retry_preserves_initial_summary(tmp_path):
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    (state_dir / 'sub-owners.json').write_text(json.dumps({'netease-777': [5001, 5002]}), encoding='utf-8')
    subs = [{'playlist_id': 'netease-777', 'name': '共享歌单', 'platform': 'netease'}]
    now_ns = int(time.time() * 1e9)
    jobs = [
        {'job_id': 'pl-netease-777-1', 'stage': 'completed', 'execution_state': '', 'library_published': True, 'updated_ns': now_ns},
        {'job_id': 'pl-netease-777-2', 'stage': 'completed', 'execution_state': '', 'library_published': True, 'updated_ns': now_ns},
    ]

    sent_log = []
    fail_5002 = {'active': True}

    def fake_tg(method, token, payload, **kw):
        uid = payload['chat_id']
        if uid == 5002 and fail_5002['active']:
            return {'ok': False, 'error': 'HTTP 502'}
        sent_log.append((uid, payload['text']))
        return {'ok': True}

    # 第一轮：5001 成功，5002 失败
    r1 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert r1['sent'] == 1 and r1['failed'] == 1
    assert len(sent_log) == 1 and sent_log[0][0] == 5001
    assert '歌单入库完成' in sent_log[0][1]
    assert '有新曲目入库' not in sent_log[0][1]

    # 第二轮：5002 恢复；5001 绝不重复收到；5002 收到的是首次完成汇总而非被翻转的“有新曲目入库”
    fail_5002['active'] = False
    r2 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert r2['sent'] == 1 and r2['failed'] == 0
    assert len(sent_log) == 2 and sent_log[1][0] == 5002
    assert '歌单入库完成' in sent_log[1][1]
    assert '有新曲目入库' not in sent_log[1][1]

    # 第三轮：两人都已结算，均不再重复发送
    r3 = sn.check_and_notify(
        state_dir=state_dir,
        bot_token='123:TESTTOKEN',
        subs_fetcher=lambda: subs,
        jobs_fetcher=lambda: jobs,
        tg_call_fn=fake_tg,
        seed_baseline=False,
    )
    assert r3['sent'] == 0 and len(sent_log) == 2


# ──────────────────────────────────────────────────────────────────────────
# P0-2 & P1-1: player 令牌禁止发假令牌 + 远端吊销失败补偿重试
# ──────────────────────────────────────────────────────────────────────────


def test_player_token_sync_failure_raises_and_does_not_issue_fake_token(tmp_path):
    account, _ = _make_account_db(tmp_path)
    # 1) 未配置 MusicOps 端点 -> 抛出 AccountError('temporary', ...) 且不落库
    svc_unconfigured = AccountService(
        {'account_db': str(account), 'state_dir': str(tmp_path), 'nav_db': ':memory:', 'secret': 'x' * 24},
        require_secret=False,
    )
    with pytest.raises(AccountError) as exc1:
        svc_unconfigured.issue_personal_token(5097154800, kind='player')
    assert exc1.value.code == 'temporary'
    assert '同步播放器订阅令牌到 MusicOps 失败' in exc1.value.message
    assert svc_unconfigured.personal_token_info(5097154800, kind='player')['configured'] is False

    # 2) 配置了 MusicOps 但远端返回 500 -> 同样报错且不落库
    class FailingMusicOps(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(500)
            self.end_headers()

        def log_message(self, *args):
            return

    srv = ThreadingHTTPServer(('127.0.0.1', 0), FailingMusicOps)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        svc_err = AccountService(
            {
                'account_db': str(account),
                'state_dir': str(tmp_path),
                'nav_db': ':memory:',
                'secret': 'x' * 24,
                'musicops_url': f'http://127.0.0.1:{srv.server_port}',
                'musicops_token': 'test-pw',
            },
            require_secret=False,
        )
        with pytest.raises(AccountError) as exc2:
            svc_err.issue_personal_token(5097154800, kind='player')
        assert exc2.value.code == 'temporary'
        assert svc_err.personal_token_info(5097154800, kind='player')['configured'] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_player_token_revoke_failure_persists_and_retries_in_work_pending(tmp_path):
    account, _ = _make_account_db(tmp_path)
    state = {'delete_status': 503, 'deletes': []}

    class FlakyRevokeMusicOps(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length).decode('utf-8'))
            tok = 'mops_player_retry_' + hashlib.sha1(body['user_id'].encode()).hexdigest()[:30]
            resp = json.dumps({'ok': True, 'token': tok}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_DELETE(self):
            state['deletes'].append((self.path, state['delete_status']))
            self.send_response(state['delete_status'])
            self.end_headers()

        def log_message(self, *args):
            return

    srv = ThreadingHTTPServer(('127.0.0.1', 0), FlakyRevokeMusicOps)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        svc = AccountService(
            {
                'account_db': str(account),
                'state_dir': str(tmp_path),
                'nav_db': ':memory:',
                'secret': 'x' * 24,
                'trigger_daily': False,
                'musicops_url': f'http://127.0.0.1:{srv.server_port}',
                'musicops_token': 'test-pw',
            },
            require_secret=False,
        )
        issued = svc.issue_personal_token(5097154800, kind='player')
        assert issued['ok'] is True

        # 远端吊销返回 503 -> 持久化写入 pending_token_revocations
        rev = svc.revoke_personal_token(5097154800, kind='player')
        assert rev['revoked'] is True
        with svc.db() as db:
            pending = db.execute('SELECT user_id, slot, attempts FROM pending_token_revocations').fetchall()
        assert len(pending) == 1
        assert pending[0]['user_id'] == 'nav-1' and pending[0]['slot'] == 'track_requests'

        # work_pending 重试仍失败（503）-> 记录保留且 attempts 递增
        svc.work_pending()
        with svc.db() as db:
            pending2 = db.execute('SELECT attempts FROM pending_token_revocations WHERE user_id=?', ('nav-1',)).fetchone()
        assert pending2['attempts'] >= 2

        # MusicOps 恢复返回 404（已不存在视为成功）-> work_pending 自动清除补偿记录
        state['delete_status'] = 404
        svc.work_pending()
        with svc.db() as db:
            remaining = db.execute('SELECT COUNT(*) FROM pending_token_revocations').fetchone()[0]
        assert remaining == 0
    finally:
        srv.shutdown()
        srv.server_close()


# ──────────────────────────────────────────────────────────────────────────
# P1-2: resolve_playlist 时长字段对齐（duration 优先，缺失时换算 duration_ms）
# ──────────────────────────────────────────────────────────────────────────


def test_resolve_playlist_duration_and_duration_ms(monkeypatch):
    monkeypatch.setattr(mb, 'expand_short_url', lambda u: u)
    monkeypatch.setattr(
        mb,
        '_v1',
        lambda path, payload=None, method=None, timeout=60: {
            'state': 'completed',
            'name': '时长测试歌单',
            'playlist_id': 'netease-123',
            'track_count': 3,
            'tracks': [
                {'title': 'A', 'artist': 'X', 'album': 'Alb', 'duration': 210, 'duration_ms': 999000},
                {'title': 'B', 'artist': 'Y', 'album': 'Alb', 'duration_ms': 245600},
                {'title': 'C', 'artist': 'Z', 'album': 'Alb', 'duration': 0, 'duration_ms': 180400},
            ],
        },
    )
    res = mb.resolve_playlist('https://music.163.com/playlist?id=123', platform='netease')
    assert [t['duration'] for t in res['targets']] == [210, 246, 180]


# ──────────────────────────────────────────────────────────────────────────
# P1-4: manga_api.py create_user stderr 脱敏 + C.esc 统一转义
# ──────────────────────────────────────────────────────────────────────────


def test_manga_api_create_user_sanitizes_stderr_and_uses_esc(monkeypatch):
    esc_calls = []
    fake_md_core = types.ModuleType('md_core')
    fake_md_core.esc = lambda s: esc_calls.append(s) or ("'" + str(s).replace("'", "''") + "'")
    fake_md_add_one = types.ModuleType('md_add_one')
    monkeypatch.setitem(sys.modules, 'md_core', fake_md_core)
    monkeypatch.setitem(sys.modules, 'md_add_one', fake_md_add_one)

    sys.modules.pop('manga_api', None)
    manga_api = importlib.import_module('manga_api')

    logged = []
    monkeypatch.setattr(manga_api, 'log', lambda m: logged.append(m))

    sqls = []

    def fake_mysql(sql, timeout=30):
        sqls.append(sql)
        if sql.startswith('SELECT COUNT(*)'):
            return SimpleNamespace(returncode=0, stdout='0\n', stderr='')
        return SimpleNamespace(returncode=1, stdout='', stderr='ERROR 1062 (23000) at line 2: Duplicate entry root@172.18.0.2')

    monkeypatch.setattr(manga_api, 'mysql', fake_mysql)

    ok, msg = manga_api.create_user('alice01', 'secret123')
    assert ok is False
    assert msg == '创建失败，请稍后重试或联系管理员'
    assert 'ERROR 1062' not in msg and '172.18.0.2' not in msg
    assert any('ERROR 1062' in m for m in logged)
    assert 'alice01' in esc_calls


# ──────────────────────────────────────────────────────────────────────────
# P2-3 & P2-4: listening_api scopes fail-closed + _is_safe_cover_url 严格校验
# ──────────────────────────────────────────────────────────────────────────


def test_listening_api_scopes_parse_error_fail_closed(tmp_path):
    account, activity = _make_account_db(tmp_path)
    bad_tok = 'mops_' + ('z' * 40)
    digest = hashlib.sha256(bad_tok.encode('utf-8')).hexdigest()
    with sqlite3.connect(account) as db:
        db.execute(
            'INSERT INTO api_tokens(tg_id, kind, user_id, token_hash, token_prefix, scopes, created_at, last_used_at) VALUES (?,?,?,?,?,?,?,NULL)',
            (5097154800, 'listening', 'nav-1', digest, bad_tok[:10] + '…', '{corrupt-json', time.time()),
        )
    store = ListeningStore(account, activity)
    assert store.authenticate(bad_tok) is None

    # 非 list 的合法 JSON（如 dict）同样拒绝
    with sqlite3.connect(account) as db:
        db.execute('UPDATE api_tokens SET scopes=? WHERE token_hash=?', ('{"scope":"listening:read"}', digest))
    assert store.authenticate(bad_tok) is None


def test_sub_notify_is_safe_cover_url_strict_ip_and_no_false_positive():
    # 不再误杀包含 "10." 的公网域名或路径
    assert sn._is_safe_cover_url('https://cdn10.example.com/covers/10.jpg') is True
    assert sn._is_safe_cover_url('https://p1.music.126.net/abc10.def/cover.jpg') is True
    assert sn._is_safe_cover_url('https://1.1.1.1/cover.jpg') is True

    # 严格拦截私有/回环/链路本地/IPv6 内网与本地域名
    for bad in (
        'http://127.0.0.1/a.jpg',
        'http://localhost/a.jpg',
        'http://10.0.0.1/a.jpg',
        'http://172.16.0.1/a.jpg',
        'http://172.31.255.254/a.jpg',
        'http://192.168.1.1/a.jpg',
        'http://169.254.169.254/latest/meta-data',
        'http://[::1]/a.jpg',
        'http://[fc00::1]/a.jpg',
        'http://[fe80::1]/a.jpg',
        'http://[::ffff:127.0.0.1]/a.jpg',
        'http://service.internal/a.jpg',
        'http://user:pass@cdn.example.com/a.jpg',
        'file:///etc/passwd',
    ):
        assert sn._is_safe_cover_url(bad) is False, f'expected unsafe: {bad}'


def test_musicops_endpoint_auto_discovers_default_pw_file(tmp_path, monkeypatch):
    pw = tmp_path / 'web-password'
    pw.write_text('auto-discovered-secret\n', encoding='utf-8')
    monkeypatch.delenv('MUSICOPS_URL', raising=False)
    monkeypatch.delenv('MUSICOPS_PASSWORD_FILE', raising=False)
    monkeypatch.delenv('MUSICOPS_TOKEN', raising=False)
    monkeypatch.setattr(AccountService, '_DEFAULT_MUSICOPS_PW_FILE', pw)
    svc = AccountService(
        {
            'account_db': str(tmp_path / 'account.sqlite'),
            'state_dir': str(tmp_path),
            'nav_db': ':memory:',
            'secret': 'x' * 24,
            'trigger_daily': False,
        },
        require_secret=False,
    )
    base, secret = svc._musicops_token_endpoint_config()
    assert base == 'http://127.0.0.1:8080'
    assert secret == 'auto-discovered-secret'
