"""v1.0.35 深度审阅 P0/P1/P2 全量修复回归测试。"""

import hashlib
import io
import json
import sqlite3
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / 'integrations')):
    if _p not in sys.path:
        sys.path.insert(0, _p)


@pytest.fixture(autouse=True)
def _fake_musicops_token(monkeypatch):
    from account_service import AccountService
    import itertools
    seq = itertools.count(1)
    def _issue(self, user_id, username, display_name, scopes, rotate=False):
        return 'mops_test_' + str(next(seq)).zfill(40)
    monkeypatch.setattr(AccountService, '_musicops_issue_token', _issue)
    monkeypatch.setattr(AccountService, '_musicops_revoke_token', lambda self, *a, **kw: True)


def _make_account_service(tmp_path):
    import account_service

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as con:
        con.executescript('''
            CREATE TABLE user(id TEXT PRIMARY KEY, user_name TEXT, is_admin INT, token_epoch INT);
            CREATE TABLE user_library(user_id TEXT, library_id INT);
            CREATE TABLE library(id INT PRIMARY KEY);
            INSERT INTO library VALUES(1);
            INSERT INTO user VALUES('nav-101', 'alice', 0, 1);
            INSERT INTO user VALUES('nav-202', 'bob', 0, 2);
            INSERT INTO user VALUES('nav-303', 'charlie', 0, 1);
            INSERT INTO user_library VALUES('nav-101', 1);
            INSERT INTO user_library VALUES('nav-202', 1);
            INSERT INTO user_library VALUES('nav-303', 1);
        ''')

    cfg = {
        'state_dir': str(tmp_path),
        'account_db': str(tmp_path / 'accounts.sqlite'),
        'nav_db': str(nav_db),
        'account_api_secret': 'test-secret-123456',
        'admin_tg_id': 9999,
        'image_signing_key': 'test-signing-key-0123456789abcdef',
        'trigger_daily': False,
    }
    return account_service.AccountService(cfg), cfg


# ── P0-1: apply_stage 透传真实 tg_id，不把 nav_uid 错传为 tg_id ────────────────
def test_p0_1_apply_stage_registers_backfill_with_real_tg_id(tmp_path, monkeypatch):
    import playlist_import as pi

    svc, cfg = _make_account_service(tmp_path)
    with svc.db() as db:
        db.execute(
            'INSERT INTO accounts(tg_id, nav_id, nav_username, nav_epoch) VALUES(?,?,?,?)',
            (88001, 'nav-uuid-abc', 'alice', 1),
        )

    # 预先写入 _pending
    key = 'netease:12345'
    skey = pi.session_key('nav-uuid-abc', key)
    store_p = pi.store_path(svc, uid='nav-uuid-abc')
    store_p.parent.mkdir(parents=True, exist_ok=True)
    store_p.write_text(json.dumps({
        '_pending': {
            skey: {
                'name': '我的歌单',
                'url': 'https://music.163.com/playlist?id=12345',
                'playlist_id': 'pl-12345',
                'matched': ['song-1'],
                'missing_all': [{'title': '缺歌1', 'artist': '歌手1'}],
            }
        }
    }), encoding='utf-8')

    class FakeClient:
        def call(self, method, **kwargs):
            if method == 'createPlaylist':
                return {'playlist': {'id': 'nav-pl-9'}}
            if method == 'getPlaylist':
                return {'playlist': {'id': 'nav-pl-9', 'name': '我的歌单', 'entry': [{'id': 'song-1'}]}}
            return {}

    monkeypatch.setattr(pi, 'client_for', lambda _s, _u: FakeClient())
    monkeypatch.setattr(pi, 'dedupe_by_plex', lambda _c, songs: (songs, 0))
    import musicops_bridge as mb
    monkeypatch.setattr(mb, '_save_and_enqueue_lines', lambda *a, **kw: {'playlist_id': 'fill-1'})

    recorded = []
    orig_reg = pi.register_sync_stage

    def spy_reg(service, tg, uid, url, **kw):
        recorded.append((tg, uid, url, kw))
        return orig_reg(service, tg, uid, url, **kw)

    monkeypatch.setattr(pi, 'register_sync_stage', spy_reg)

    res = pi.handle(svc, 88001, {'stage': 'apply', 'key': key, 'mode': 'new'})
    assert res['nav_id'] == 'nav-pl-9'
    assert len(recorded) == 1
    assert recorded[0][0] == 88001, 'tg_id 必须是整数 Telegram ID，绝不能传 nav_uid'
    assert recorded[0][1] == 'nav-uuid-abc'
    assert recorded[0][3].get('backfill_once') is True


# ── P0-2 & P0-B2: 手动绑定 Plex 不死锁 OAuth、自动回填 token、改绑清空旧 token ──
def test_p0_2_and_b2_userid_bind_plex_no_deadlock_and_token_isolation(tmp_path, monkeypatch):
    import account_extras
    import account_service
    import bindings
    from bindings import save as save_bindings

    def _fake_enc(_cfg, uid, tok):
        return f'enc:{uid}:{tok}'

    def _fake_dec(_cfg, uid, blob):
        prefix = f'enc:{uid}:'
        if not str(blob or '').startswith(prefix):
            raise ValueError('bad aad')
        return str(blob)[len(prefix):]

    monkeypatch.setattr(bindings, 'encrypt_token', _fake_enc)
    monkeypatch.setattr(bindings, 'decrypt_token', _fake_dec)
    monkeypatch.setattr(account_service, 'encrypt_token', _fake_enc)
    monkeypatch.setattr(account_service, 'decrypt_token', _fake_dec)

    svc, cfg = _make_account_service(tmp_path)
    svc.gateway.pin_start = lambda client: {'id': 77, 'code': 'ABCD', 'expiresIn': 600}

    # 1. 手动绑定 Plex（无 server_token_enc）→ 提示需 OAuth，且不死锁 plex_start()
    out = account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind',
        'target_tg_id': 2002,
        'nav_username': 'bob',
        'plex_username': 'bob_p',
        'plex_id': 'plex-202',
    })
    assert out['needs_plex_oauth'] is True
    assert out['plex_token_ready'] is False
    st = svc.status(2002)
    assert st['plex']['bound'] is False
    # 用户仍可正常走 /login plex 补齐 OAuth token，不抛 already_bound 死锁
    pin_res = svc.plex_start(2002, 'bob@example.com')
    assert pin_res['state'] == 'authorize_plex'

    # 2. 若 plex-bindings.json 已有该 plex_id 的有效 token，则自动回填并完成 commit_pair
    save_bindings(cfg, {
        'nav-303': {
            'plex_id': 'plex-303',
            'plex_name': 'charlie_p',
            'token_enc': _fake_enc(cfg, 'nav-303', 'PLEX_SERVER_SECRET_303'),
        }
    })
    out2 = account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind',
        'target_tg_id': 3003,
        'nav_username': 'charlie',
        'plex_username': 'charlie_p',
        'plex_id': 'plex-303',
    })
    assert out2['plex_token_ready'] is True
    assert out2['needs_plex_oauth'] is False
    row3 = svc.row(3003)
    assert row3['server_token_enc']
    assert row3['pair_state'] == 'linked'

    # 3. 改绑到新的 plex_id（无现成 token）必须清空旧 plex_auth_enc / server_token_enc，防止串 token
    svc.patch(3003, plex_auth_enc='OLD_AUTH_ENC')
    out3 = account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind',
        'target_tg_id': 3003,
        'plex_username': 'new_plex_u',
        'plex_id': 'plex-999',
    })
    assert out3['needs_plex_oauth'] is True
    row3_after = svc.row(3003)
    assert row3_after['plex_id'] == 'plex-999'
    assert row3_after['plex_auth_enc'] is None
    assert row3_after['server_token_enc'] is None
    assert row3_after['pair_state'] == 'pending'


# ── P0-3: Apple Music 排行榜 subscribe=False 返回字符串 playlist_id ──────────
def test_p0_3_apple_chart_once_returns_string_playlist_id(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    monkeypatch.setattr(mb, '_v1', lambda *a, **kw: (_ for _ in ()).throw(mb.MusicOpsError('404')))
    monkeypatch.setattr(mb, 'fetch_apple_chart_albums', lambda region, top: [
        {'artist': 'Taylor Swift', 'album': '1989'},
    ])
    monkeypatch.setattr(mb, '_save_and_enqueue_lines', lambda *a, **kw: {
        'playlist_id': 'pl-chart-once-99',
        'queued': 1,
        'name': 'Apple Music 美区 排行榜 Top 1',
    })
    res = mb.process_apple_chart('us', top=10, subscribe=False, tg_id=1001)
    assert isinstance(res['playlist_id'], str)
    assert res['playlist_id'] == 'pl-chart-once-99'
    assert res['subscribed'] is False


# ── P0-B1: search_one 不吞异常时 _fallback_search_tracks 真实触发熔断 ──────────
def test_p0_b1_fallback_search_real_circuit_breaker_without_mocking_search_one():
    import playlist_import as pi

    calls = []

    class SlowTimeoutClient:
        def __init__(self):
            self.timeout = 90
            self.read_attempts = 4
            self.seen_settings = []

        def call(self, method, **kwargs):
            calls.append((method, kwargs.get('query')))
            self.seen_settings.append((self.timeout, self.read_attempts))
            raise TimeoutError('navidrome timed out')

    cli = SlowTimeoutClient()
    tracks = [{'title': f'Song {i}', 'artist': 'Artist'} for i in range(10)]
    with pytest.raises(pi.AccountError) as exc:
        pi._fallback_search_tracks(cli, tracks)
    assert exc.value.code == 'temp_unavailable'
    # 每个 track 尝试 2 个 query，连续 3 首全失败后熔断，绝不会跑完 10 首
    assert len(calls) == pi.SEARCH3_MAX_CONSECUTIVE_ERRORS * 2
    assert all(t <= 15.0 and a == 1 for t, a in cli.seen_settings)
    # 退出后恢复原客户端设置
    assert cli.timeout == 90
    assert cli.read_attempts == 4


# ── P0-B2: listening_api.authenticate 纵深校验 api_tokens.user_id ──────────────
def test_p0_b2_listening_api_authenticate_defense_in_depth(tmp_path):
    from listening_api import ListeningStore

    svc, cfg = _make_account_service(tmp_path)
    activity_db = tmp_path / 'activity.sqlite'
    sqlite3.connect(activity_db).close()

    svc.patch(1001, nav_id='nav-101', nav_username='alice', plex_id='plex-101', plex_username='alice_p')
    tok = svc.issue_personal_token(1001)['token']

    store = ListeningStore(cfg['account_db'], activity_db, now=lambda: 1700000000.0)
    auth = store.authenticate(tok)
    assert auth is not None and auth['user_id'] == 'nav-101'

    # 模拟账号改绑/解绑后数据库残留了指向旧 nav-101 的 api_tokens 记录
    with svc.db() as db:
        db.execute("UPDATE accounts SET nav_id='nav-202' WHERE tg_id=1001")
    assert store.authenticate(tok) is None, 'token user_id 与当前 accounts.nav_id/plex_id 不匹配时必须拒绝'


# ── P1-4: /userid bind 5 参解析 + 改绑 nav_id 清理旧映射 + IntegrityError 转换 ──
def test_p1_4_userid_bind_5_args_rebind_cleanup_and_conflict(tmp_path, monkeypatch):
    import account_extras
    import bot_accounts as ba
    from account_service import AccountError
    from bindings import load as load_bindings, save as save_bindings

    svc, cfg = _make_account_service(tmp_path)
    monkeypatch.setenv('ADMIN_TG_ID', '9999')

    class _LocalClient:
        def call(self, uid, action, **data):
            try:
                return {'ok': True, **svc.action(uid, action, data)}
            except AccountError as err:
                return {'ok': False, 'code': err.code, 'message': err.message}

    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append(text),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=_LocalClient(),
    )

    # 5 参无邮箱写法：/userid bind 2002 plex bob_p plex-202
    ui.handle_message({
        'text': '/userid bind 2002 plex bob_p plex-202',
        'from': {'id': 9999},
        'chat': {'id': 9999, 'type': 'private'},
    })
    row = svc.row(2002)
    assert row['plex_username'] == 'bob_p'
    assert row['plex_id'] == 'plex-202'
    assert '尚未拿到授权令牌' in sent[-1]

    # 改绑 nav_id 清理旧 nav_id 在 plex-bindings.json 的残留映射，重置 pair_state='pending'
    svc.patch(1001, nav_id='nav-101', nav_username='alice', nav_epoch=1, pair_state='linked', pair_error='old')
    save_bindings(cfg, {'nav-101': {'plex_id': 'plex-old', 'token_enc': 'x'}})
    account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind', 'target_tg_id': 1001, 'nav_username': 'bob',
    })
    assert 'nav-101' not in load_bindings(cfg)
    row1 = svc.row(1001)
    assert row1['nav_id'] == 'nav-202'
    assert row1['pair_state'] == 'pending'
    assert row1['pair_error'] is None


# ── P1-5: 解绑 Navidrome / Plex 同步吊销对应 api_tokens ───────────────────────
def test_p1_5_unbind_revokes_matching_api_tokens(tmp_path):
    svc, _ = _make_account_service(tmp_path)
    # 1. Navidrome 令牌随 unbind('navi') 吊销
    svc.patch(1001, nav_id='nav-101', nav_username='alice', plex_id='plex-101', plex_username='alice_p')
    nav_tok = svc.issue_personal_token(1001)['token']
    assert svc.authenticate_personal_token(nav_tok) is not None
    svc.unbind(1001, 'navi')
    assert svc.authenticate_personal_token(nav_tok) is None

    # 2. 纯 Plex 令牌随 unbind('plex') 吊销
    plex_tok = svc.issue_personal_token(1001)['token']
    auth_p = svc.authenticate_personal_token(plex_tok)
    assert auth_p is not None and auth_p['user_id'] == 'plex_plex-101'
    svc.unbind(1001, 'plex')
    assert svc.authenticate_personal_token(plex_tok) is None


# ── P1-6 & P1-B5: BEGIN IMMEDIATE 事务重试 + native_libraries 走 _nav_read ────
def test_p1_6_and_b5_immediate_transactions_and_nav_read(tmp_path, monkeypatch):
    from integrations.activity import Activity
    import account_service

    svc, cfg = _make_account_service(tmp_path)
    # 验证 _write 遇 database is locked 自动重试并显式执行 BEGIN IMMEDIATE
    attempts = [0]
    seen_sql = []
    orig_db = svc.db

    class _SpyDB:
        def __init__(self, inner):
            self._inner = inner
        @property
        def in_transaction(self):
            return self._inner.in_transaction
        def execute(self, sql, *a, **kw):
            seen_sql.append(sql)
            return self._inner.execute(sql, *a, **kw)

    @contextmanager
    def flaky_db():
        attempts[0] += 1
        if attempts[0] == 1:
            raise sqlite3.OperationalError('database is locked')
        with orig_db() as db:
            yield _SpyDB(db)

    monkeypatch.setattr(svc, 'db', flaky_db)
    monkeypatch.setattr(account_service, 'DB_BUSY_RETRY_DELAYS', (0.01, 0.01))
    svc.config['trigger_daily'] = True
    svc.trigger_daily()
    assert attempts[0] == 2
    assert 'BEGIN IMMEDIATE' in seen_sql

    # 验证 Gateway.native_libraries 使用 _nav_read()
    used_nav_read = []
    orig_nav_read = svc.gateway._nav_read
    monkeypatch.setattr(svc.gateway, '_nav_read', lambda: used_nav_read.append(1) or orig_nav_read())
    monkeypatch.setattr(svc.gateway, 'native_admin', lambda *a, **kw: {})
    svc.gateway.native_libraries('nav-101')
    assert used_nav_read == [1]

    # 验证 Activity.playback / recovered 使用 BEGIN IMMEDIATE
    act = Activity({'state_dir': str(tmp_path), 'nav_db': cfg['nav_db'], 'admin_tg_id': 9999})
    immediates = []
    orig_act_db = act.db

    @contextmanager
    def spy_act_db(immediate=False):
        immediates.append(immediate)
        with orig_act_db(immediate=immediate) as db:
            yield db

    monkeypatch.setattr(act, 'db', spy_act_db)
    monkeypatch.setattr(act, 'track', lambda _nid: ('Artist', 180))
    act.playback('u1', 'id1', 't1', {'nav': 0, 'plex': 0}, 1, 0, 1700000000.0, None)
    act.alert('svc:test', 'down')
    act.recovered('svc:test', 'up')
    assert all(immediates), f'Activity 写操作应显式开启 BEGIN IMMEDIATE: {immediates}'

    # 验证 Handler.reply 捕获 ConnectionResetError 不抛异常
    class DummyHandler(account_service.Handler):
        def __init__(self):
            pass
        def send_response(self, code): pass
        def send_header(self, k, v): pass
        def end_headers(self): pass
        @property
        def wfile(self):
            class _W:
                def write(self, _b):
                    raise ConnectionResetError('peer reset')
            return _W()

    DummyHandler().reply(200, {'ok': True})


# ── P1-7: 长 playlist_id (>46 字符) 按钮短 token 映射 + 普通用户隐藏 pid ──────
def test_p1_7_long_playlist_id_buttons_and_hidden_pid_for_regular_user(tmp_path, monkeypatch):
    import bot_accounts as ba

    monkeypatch.delenv('ADMIN_TG_ID', raising=False)
    long_pid = 'applemusic-playlist-pl.u-' + 'x' * 50
    assert len(long_pid) > 46

    sent = []
    called = []

    class FakeClient:
        def call(self, uid, action, **data):
            called.append((action, data))
            if action == 'musicops_sub' and data.get('op') == 'list':
                return {
                    'ok': True,
                    'is_admin': False,
                    'subscriptions': [
                        {'playlist_id': long_pid, 'name': '深夜爵士精选', 'platform': 'apple', 'interval_hours': 6, 'paused': False},
                    ],
                }
            if action == 'musicops_sub' and data.get('op') in ('pause', 'delete'):
                return {'ok': True, 'paused': data.get('paused', True)}
            return {'ok': True}

    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append((text, keyboard)),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=FakeClient(),
    )
    ui.render_sub_manage(100, page=0)
    text, kb = sent[-1]
    assert '深夜爵士精选' in text
    assert long_pid not in text
    cbs = [b['callback_data'] for row in kb for b in row]
    pause_cb = next((c for c in cbs if c.startswith('acct:sub:pause:t:')), None)
    del_ask_cb = next((c for c in cbs if c.startswith('acct:sub:del_ask:t:')), None)
    assert pause_cb is not None and len(pause_cb.encode('utf-8')) <= 64
    assert del_ask_cb is not None and len(del_ask_cb.encode('utf-8')) <= 64

    # 点击暂停按钮，正确传回真实长 pid，回执显示歌单名且不泄露内部 pid
    ui.handle_callback({'id': 'c1', 'from': {'id': 100}, 'message': {'chat': {'id': 100, 'type': 'private'}}, 'data': pause_cb})
    assert any(a == 'musicops_sub' and d.get('op') == 'pause' and d.get('playlist_id') == long_pid for a, d in called)
    pause_receipt = next(t for t, _ in sent if '已暂停订阅' in t)
    assert '深夜爵士精选' in pause_receipt
    assert long_pid not in pause_receipt


# ── P1-8 & P2-15: radio-uncertain 聚合 + alert-timeout-cnt 时间窗口衰减 ───────
def test_p1_8_and_p2_15_radio_uncertain_aggregation_and_timeout_window_decay(tmp_path, monkeypatch):
    from integrations.activity import Activity

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as con:
        con.executescript('''
            CREATE TABLE annotation(user_id TEXT, item_id TEXT, item_type TEXT, play_count INT);
        ''')

    now = [2_000_000.0]
    monkeypatch.setattr('integrations.activity.time.time', lambda: now[0])
    act = Activity({'state_dir': str(tmp_path), 'nav_db': str(nav_db), 'admin_tg_id': 9999})

    # 插入 5 条超时 writing 状态的 radio_plays
    with act.db() as db:
        for i in range(5):
            db.execute(
                "INSERT INTO radio_plays(id,uid,track,at,state,before_count,writing_at) VALUES(?,?,?,?,?,?,?)",
                (f'rp-{i}', 'u1', f't-{i}', now[0] - 1000, 'writing', 0, now[0] - 700),
            )
    act.radio_pending('u1', object())
    with act.db() as db:
        deliveries = db.execute("SELECT id, text FROM deliveries").fetchall()
        alerts = db.execute("SELECT key FROM alerts").fetchall()
    assert len(deliveries) == 1, '多条 radio-uncertain 必须聚合为一条告警'
    assert alerts[0]['key'] == 'radio-uncertain:u1'
    assert '5 条' in deliveries[0]['text']

    # P2-15: 跨小时零星超时应衰减归零，不触发误报
    key = 'library-batch:sync:TimeoutError'
    act.alert(key, 'TimeoutError #1')
    act.alert(key, 'TimeoutError #2')
    # 超过 1 小时（3600s）后第 3 次：窗口过期归零，仍不触发 TG 告警
    now[0] += 3700.0
    act.alert(key, 'TimeoutError #3 after 1h')
    with act.db() as db:
        lib_dels = db.execute("SELECT * FROM deliveries WHERE id LIKE ?", (f'alert:{key}%',)).fetchall()
    assert lib_dels == [], '超过 1 小时窗口后计数应归零，不累积跨时段误报'


# ── P1-9: daily.py 不把 HTTP 429 缓存为 _missing ──────────────────────────────
def test_p1_9_daily_429_not_cached_as_missing(tmp_path, monkeypatch):
    import daily as daily_mod

    cache_dir = tmp_path / 'lastfm-cache'
    lf = object.__new__(daily_mod.LastFM)
    lf.key = 'test-key'
    lf.cache = cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)

    sleeps = []
    monkeypatch.setattr(daily_mod.time, 'sleep', lambda s: sleeps.append(s))

    def fake_urlopen(req, timeout=25):
        raise urllib.error.HTTPError(req.full_url, 429, 'Too Many Requests', {'Retry-After': '2'}, io.BytesIO(b''))

    monkeypatch.setattr(daily_mod.urllib.request, 'urlopen', fake_urlopen)
    with pytest.raises(RuntimeError, match='429'):
        lf.fetch('track.getSimilar', artist='A', track='B')
    assert sleeps == [2.0], '首次 429 应尊重 Retry-After 退避重试一次'
    assert list(cache_dir.glob('*.json')) == [], 'HTTP 429 绝不可落盘为 _missing 缓存'

    # HTTP 404 仍正常缓存 _missing
    def fake_404(req, timeout=25):
        raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.setattr(daily_mod.urllib.request, 'urlopen', fake_404)
    res404 = lf.fetch('track.getSimilar', artist='A', track='Missing')
    assert res404 == {'_missing': True}
    assert len(list(cache_dir.glob('*.json'))) == 1


# ── P1-10: sub:import_pl 回调失败释放幂等锁 ───────────────────────────────────
def test_p1_10_sub_import_pl_releases_lock_on_failure(tmp_path):
    import bot_accounts as ba

    st = ba.State(str(tmp_path / 'state.sqlite'))
    st.put('sub-import:k1', {'url': 'https://music.163.com/playlist?id=1', 'subscribe': False, 'name': 'P'}, ttl=3600)
    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append(text),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=st,
        client=types.SimpleNamespace(call=lambda *a, **kw: {'ok': True}),
    )
    ui.start_import = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('boom'))
    ui.handle_callback({'id': 'c1', 'from': {'id': 42}, 'message': {'chat': {'id': 42, 'type': 'private'}}, 'data': 'acct:sub:import_pl:k1'})
    assert st.claim_once('sub-import-used:k1', ttl=60) is True, '异常失败后必须释放幂等锁允许重试'


# ── P1-11: 共享订阅并发删除只删当前 owner + 非管理员禁止全局暂停共享订阅 ───────
def test_p1_11_shared_subscription_delete_and_pause_isolation(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    (tmp_path / 'chart-subs.json').write_text(json.dumps([
        {'id': 'applechart-us', 'region': 'us', 'top': 25, 'paused': False, 'last_result': ''},
    ]), encoding='utf-8')
    (tmp_path / 'sub-owners.json').write_text(json.dumps({'applechart-us': [1001, 2002]}), encoding='utf-8')

    # 多人共享订阅：非管理员暂停应被拒绝
    with pytest.raises(mb.MusicOpsError, match='多位用户共享'):
        mb.pause_subscription('applechart-us', paused=True, tg_id=1001, is_admin=False)
    # 管理员可以全局暂停
    res_admin = mb.pause_subscription('applechart-us', paused=True, tg_id=9999, is_admin=True)
    assert res_admin['paused'] is True

    # 并发删除只移当前 uid：假设 1001 触发删除时，3003 恰好并发写入 owner，删除结束只删 1001 不误删 3003
    (tmp_path / 'sub-owners.json').write_text(json.dumps({'applechart-us': [1001]}), encoding='utf-8')
    orig_update = mb._update_json_file

    def race_update(path, factory, fn):
        out = orig_update(path, factory, fn)
        if path == mb.CHART_SUBS_FILE:
            mb.record_sub_owner('applechart-us', 3003)
        return out

    monkeypatch.setattr(mb, '_update_json_file', race_update)
    mb.delete_subscription('applechart-us', tg_id=1001, is_admin=False)
    owners = mb._load_sub_owners()
    assert owners.get('applechart-us') == [3003]


# ── P1-B3: 仅绑 Navidrome 用户可执行 unregister_sync / list_sync ──────────────
def test_p1_b3_navi_only_user_can_unregister_and_list_sync(tmp_path):
    import account_extras
    import playlist_import as pi

    svc, _ = _make_account_service(tmp_path)
    svc.patch(1001, nav_id='nav-101', nav_username='alice', nav_epoch=1)
    assert svc.status(1001)['ready'] is False
    pi.register_sync_stage(svc, 1001, 'nav-101', 'https://music.163.com/playlist?id=1', playlist_id='pl-1', name='P')
    listed = account_extras.dispatch(svc, 1001, 'playlist_import', {'stage': 'list_sync'})
    assert len(listed.get('items') or []) == 1
    unreg = account_extras.dispatch(svc, 1001, 'playlist_import', {'stage': 'unregister_sync', 'playlist_id': 'pl-1'})
    assert unreg.get('unregistered') == 1


# ── P1-B4: /userid 30+ 用户安全分段不超 4096 字符 ─────────────────────────────
def test_p1_b4_userid_list_chunks_safely_under_4096_chars(tmp_path, monkeypatch):
    import bot_accounts as ba

    monkeypatch.setenv('ADMIN_TG_ID', '9999')
    big_users = [
        {
            'tg_id': 100000 + i,
            'nav_id': f'nav-long-identifier-uuid-{i:04d}-' + 'a' * 24,
            'nav_username': f'long_nav_username_{i:04d}_' + 'n' * 20,
            'plex_id': f'plex-long-identifier-{i:04d}-' + 'p' * 20,
            'plex_username': f'long_plex_username_{i:04d}_' + 'u' * 20,
            'plex_email': f'very.long.email.address.user.{i:04d}@subdomain.example.com',
            'pair_state': 'linked',
        }
        for i in range(35)
    ]

    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append(text),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=types.SimpleNamespace(call=lambda uid, action, **kw: {'ok': True, 'users': big_users, 'total': len(big_users)}),
    )
    ui.handle_message({'text': '/userid', 'from': {'id': 9999}, 'chat': {'id': 9999, 'type': 'private'}})
    assert len(sent) >= 2, '30+ 长字段用户应自动分段发送'
    assert all(len(msg) < 4096 for msg in sent)
    assert '另有 5 人' in sent[-1]


# ── P1-B6: amflow 与 flow 互清 + _am_verify_code 二次挑战/失败释放会话 ────────
def test_p1_b6_amflow_and_flow_mutual_clear_and_verify_code(tmp_path, monkeypatch):
    import bot_accounts as ba
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', '9999')
    cancelled = []
    monkeypatch.setattr(mb, 'cancel_apple_music_wrapper_login', lambda sid: cancelled.append(sid) or {'ok': True})

    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append(text),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=types.SimpleNamespace(call=lambda *a, **kw: {'ok': True}),
    )

    # 1. 进入普通 flow 后启动 amflow → 自动清理普通 flow
    ui.flow(9999, 'sub_playlist')
    assert ui.state.get('flow:9999') is not None
    ui._am_put_flow(9999, 'wrapper_sms', session_id='sid-1')
    assert ui.state.get('flow:9999') is None
    assert ui._am_has_flow(9999) is True

    # 2. 有 amflow 时进入普通 flow → 自动中止 amflow 并调 cancel
    ui.flow(9999, 'sub_artist')
    assert ui._am_has_flow(9999) is False
    assert cancelled == ['sid-1']

    # 3. acct:cancel 回调同样中止 amflow
    ui._am_put_flow(9999, 'wrapper_sms', session_id='sid-2')
    ui.handle_callback({'id': 'c-cancel', 'from': {'id': 9999}, 'message': {'chat': {'id': 9999, 'type': 'private'}}, 'data': 'acct:cancel'})
    assert ui._am_has_flow(9999) is False
    assert cancelled == ['sid-1', 'sid-2']

    # 4. _am_verify_code 二次挑战进入下一步；失败则中止并取消后端会话
    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login', lambda sid, code: {'state': 'sms_required', 'session_id': sid})
    ui._am_put_flow(9999, 'wrapper_sms', session_id='sid-3')
    ui._am_verify_code(9999, {'session_id': 'sid-3'}, '123456')
    assert ui._am_has_flow(9999) is True

    monkeypatch.setattr(mb, 'verify_apple_music_wrapper_login', lambda sid, code: {'ok': False, 'error': '验证码错误'})
    ui._am_verify_code(9999, {'session_id': 'sid-3'}, '000000')
    assert ui._am_has_flow(9999) is False
    assert 'sid-3' in cancelled


# ── P1-B7: pending_claims 确定性失败清理 + wrapper status 15s + applechart seen 合并
def test_p1_b7_pending_claims_cleanup_chart_seen_and_playlist_perf(tmp_path, monkeypatch):
    import musicops_bridge as mb
    import playlist_import as pi

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')

    # 1. 确定性失败清理 _pending_claims（传纯数字网易云歌手 ID 直走 /v1/subscriptions，不触发外部 MusicBrainz 请求）
    monkeypatch.setattr(mb, '_v1', lambda path, *a, **kw: (_ for _ in ()).throw(mb.MusicOpsError('MusicOps 返回错误：无效链接')))
    with pytest.raises(mb.MusicOpsError):
        mb.process_artist('123456', subscribe=True, tg_id=1001)
    assert mb.PENDING_CLAIM_KEY not in mb._load_sub_owners()

    # 2. 不确定网络超时保留 _pending_claims 供对账
    monkeypatch.setattr(mb, '_v1', lambda path, *a, **kw: (_ for _ in ()).throw(mb.MusicOpsError('MusicOps 服务不可达：timed out')))
    with pytest.raises(mb.MusicOpsError):
        mb.process_artist('123456', subscribe=True, tg_id=1001)
    assert mb.PENDING_CLAIM_KEY in mb._load_sub_owners()

    # 3. get_apple_music_wrapper_status timeout=15
    seen_timeout = []
    monkeypatch.setattr(mb, '_v1', lambda path, payload=None, method=None, timeout=60: seen_timeout.append(timeout) or {'ok': True})
    mb.get_apple_music_wrapper_status()
    assert seen_timeout == [15]

    # 4. applechart seen 与历史合并（保留历史已入库记录）
    (tmp_path / 'chart-subs.json').write_text(json.dumps([
        {'id': 'applechart-us', 'region': 'us', 'top': 25, 'paused': False, 'seen': ['old artist - old album']},
    ]), encoding='utf-8')
    monkeypatch.setattr(mb, 'fetch_apple_chart_albums', lambda r, t: [{'artist': 'New Artist', 'album': 'New Album'}])
    monkeypatch.setattr(mb, '_save_and_enqueue_lines', lambda *a, **kw: {'playlist_id': 'x'})
    mb.check_subscription('applechart-us')
    saved_seen = json.loads((tmp_path / 'chart-subs.json').read_text(encoding='utf-8'))[0]['seen']
    assert 'old artist - old album' in saved_seen and 'new artist - new album' in saved_seen

    # 5. playlist_import.client_for 使用 account_for 而不是全服 accounts
    import daily
    called_single = []
    monkeypatch.setattr(daily, 'account_for', lambda cfg, uid: called_single.append(uid) or (uid, 'alice', 'pw'))
    monkeypatch.setattr(daily, 'accounts', lambda cfg: (_ for _ in ()).throw(AssertionError('禁止调用全服 accounts()')))
    cli = pi.client_for(types.SimpleNamespace(config={'nav_url': 'http://127.0.0.1:4533'}), 'u1')
    assert cli.username == 'alice' and called_single == ['u1']

    # 6. sync_subscribed_playlists 在 integration.lock 之外拉取远端歌单
    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    pi.register_sync_stage(svc, 42, 'u1', 'https://music.163.com/playlist?id=99', playlist_id='pl99', name='P99', nav_pl_id='n99')
    lock_held = [False]
    fetch_saw_lock = []

    @contextmanager
    def spy_lock(_dir, wait_seconds=0.0):
        lock_held[0] = True
        try:
            yield True
        finally:
            lock_held[0] = False

    monkeypatch.setattr(pi, '_integration_lock', spy_lock)
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url: fetch_saw_lock.append(lock_held[0]) or ('netease', 'web', {'tracks': [{'title': 'A', 'artist': 'B'}], 'name': 'P99'}))
    monkeypatch.setattr(pi, '_sync_single_subscription', lambda service, rec, prefetched_playlist=None: {
        'status': 'ok', 'nav_pl_id': 'n99', 'name': 'P99', 'remote_count': 1, 'added': 0, 'reordered': False, 'nav_count': 1, 'missing_after': 0,
    })
    pi.sync_subscribed_playlists(svc)
    assert fetch_saw_lock == [False], '远端歌单网络拉取必须在 integration.lock 之外完成'


# ── P2-12, P2-13, P2-14, P2-B8: /start token, render_token, passwords TTL, UI ──
def test_p2_bot_accounts_token_passwords_ttl_and_ux_fixes(tmp_path, monkeypatch):
    import bot_accounts as ba

    sent = []
    calls = []

    class FakeClient:
        def call(self, uid, action, **data):
            calls.append((action, data))
            if action == 'status':
                return {'ok': True, 'navi': {'bound': True}, 'plex': {'bound': True}, 'ready': True}
            if action == 'token_info':
                return {'ok': False, 'code': 'temporary', 'message': '账号服务暂时繁忙'}
            if action == 'sync_resolve':
                return {'ok': True}
            return {'ok': True}

    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append((text, keyboard)),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=FakeClient(),
    )

    # P2-12 & P2-13: /start token 直达令牌页，且 token_info 遇 temporary 直接报错不误调 token_issue
    assert ui.handle_message({'text': '/start token', 'from': {'id': 100}, 'chat': {'id': 100, 'type': 'private'}}) is True
    assert any(a == 'token_info' for a, _ in calls)
    assert not any(a == 'token_issue' for a, _ in calls)
    assert '繁忙' in sent[-1][0]

    # P2-14: passwords 带 15 分钟 TTL 自动过期
    now = [1000.0]
    monkeypatch.setattr(ba.time, 'time', lambda: now[0])
    ui._set_password(100, 'SecretPass123')
    assert ui._get_password(100) == 'SecretPass123'
    now[0] += 901.0
    assert ui._get_password(100) is None
    assert 100 not in ui.passwords

    # P2-B8: 合并歌单按钮文案不做多余 HTML 转义
    session = {'lists': [{'id': '1', 'name': 'R&B <Classic>', 'song_count': 5}], 'selected': []}
    _, rows = ui._merge_page_keyboard(session, 'merge:toggle', 'merge:page', 0)
    assert 'R&B <Classic>' in rows[0][0]['text']
    assert '&amp;' not in rows[0][0]['text']

    # P2-B8: /sub 缺参给用法提示而不落入搜索歌手
    calls.clear()
    for bad_cmd in ('/sub del', '/sub pause', '/sub album', '/sub once'):
        ui.handle_message({'text': bad_cmd, 'from': {'id': 100}, 'chat': {'id': 100, 'type': 'private'}})
        assert '用法：' in sent[-1][0]
    assert not any(a == 'musicops_sub' for a, _ in calls)

    # P2-B8: 普通 flow 收到纯附件提示发送文字
    ui.flow(100, 'sub_artist')
    ui.handle_message({
        'from': {'id': 100},
        'chat': {'id': 100, 'type': 'private'},
        'document': {'file_id': 'f1', 'file_name': 'foo.txt'},
    })
    assert '文字输入' in sent[-1][0]

    # P2-B8: 冲突回调 version 含冒号时 split(':', 3) 正常解析
    calls.clear()
    ui.handle_callback({
        'id': 'c-res',
        'from': {'id': 100},
        'message': {'chat': {'id': 100, 'type': 'private'}},
        'data': 'acct:resolve:0:nav:2026-12-26T10:00:00Z',
    })
    assert ('sync_resolve', {'index': 0, 'choice': 'nav', 'version': '2026-12-26T10:00:00Z'}) in calls


# ── P2-16: lastfm_bridge 锁外 sleep 且不重复 DDL ──────────────────────────────
def test_p2_16_lastfm_rate_sleep_outside_lock_and_no_repeated_ddl(tmp_path, monkeypatch):
    import lastfm_bridge as lfb

    bridge = lfb.Bridge({'state_dir': str(tmp_path), 'lastfm_api_key': 'k', 'lastfm_shared_secret': 's'})
    lock_was_held_during_sleep = []

    def spy_sleep(sec):
        # 若 _API_RATE_LOCK 仍被持有，非阻塞 acquire 会返回 False
        acquired = lfb._API_RATE_LOCK.acquire(blocking=False)
        lock_was_held_during_sleep.append(not acquired)
        if acquired:
            lfb._API_RATE_LOCK.release()

    monkeypatch.setattr(lfb.time, 'sleep', spy_sleep)
    lfb._API_LAST_REQUEST = time.monotonic()

    class _FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true}'

    monkeypatch.setattr(lfb.urllib.request, 'urlopen', lambda req, timeout=20: _FakeResp())
    bridge.api('track.getInfo', track='A')
    assert lock_was_held_during_sleep == [False], 'time.sleep 必须在 _API_RATE_LOCK 之外执行'

    # 校验 _reserve_shared_rate_slot 不在已初始化库上重复执行 CREATE TABLE
    executed_sql = []
    orig_connect = lfb.sqlite3.connect

    class _SpyConn:
        def __init__(self, inner):
            self._inner = inner
        def execute(self, sql, *a, **kw):
            executed_sql.append(sql)
            return self._inner.execute(sql, *a, **kw)
        def close(self):
            return self._inner.close()

    monkeypatch.setattr(lfb.sqlite3, 'connect', lambda *a, **kw: _SpyConn(orig_connect(*a, **kw)))
    bridge._reserve_shared_rate_slot(0.0)
    assert not any('CREATE TABLE' in s.upper() for s in executed_sql)


# ── P2-17: listening_api _last_used_written 容量裁剪 + artwork 负缓存 ─────────
def test_p2_17_listening_api_last_used_cap_and_artwork_negative_cache(tmp_path, monkeypatch):
    import listening_api as la

    svc, cfg = _make_account_service(tmp_path)
    activity_db = tmp_path / 'activity.sqlite'
    with sqlite3.connect(activity_db) as db:
        db.executescript('CREATE TABLE events(id TEXT PRIMARY KEY,uid TEXT,source TEXT,kind TEXT,track TEXT,artist TEXT,seconds REAL,count INT,at REAL);')
    svc.patch(1001, nav_id='nav-101', nav_username='alice')
    tok = svc.issue_personal_token(1001)['token']

    now = [1700000000.0]
    store = la.ListeningStore(cfg['account_db'], activity_db, now=lambda: now[0])

    # 1. _last_used_written 超过上限自动裁剪
    monkeypatch.setattr(la, 'MAX_LAST_USED_ENTRIES', 4)
    for i in range(10):
        store._last_used_written[5000 + i] = now[0] - 600 + i
    assert store.authenticate(tok) is not None
    assert len(store._last_used_written) <= 4

    # 2. artwork_track 未命中加 60s 负缓存，重复查无效 hash 不再扫库
    db_opens = []
    orig_open = store._open

    @contextmanager
    def spy_open(path, readonly=True):
        db_opens.append(path)
        with orig_open(path, readonly=readonly) as db:
            yield db

    monkeypatch.setattr(store, '_open', spy_open)
    bad_hash = 'a' * 64
    assert store.artwork_track('nav-101', bad_hash) is None
    assert store.artwork_track('nav-101', bad_hash) is None
    assert len(db_opens) == 1, '60 秒负缓存期内重复查无效 hash 不应重复扫描 activity.sqlite'
    # 超过 60s 后才重新查库
    now[0] += 61.0
    assert store.artwork_track('nav-101', bad_hash) is None
    assert len(db_opens) == 2


# ── P2-18: upload_apple_music_wrapper_apk 使用 SpooledTemporaryFile 流式上传 ──
def test_p2_18_apk_upload_uses_spooled_stream(monkeypatch):
    import musicops_bridge as mb

    seen = {}

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true}'

    def fake_urlopen(req, timeout=120):
        seen['data_type'] = type(req.data).__name__
        seen['content_length'] = int(req.get_header('Content-length'))
        seen['stream_read'] = req.data.read()
        seen['data_obj'] = req.data
        return _Resp()

    monkeypatch.setattr(mb, '_auth', lambda: 'Basic x')
    monkeypatch.setattr(mb, '_resolve_base_url', lambda: 'http://127.0.0.1:8080')
    monkeypatch.setattr(mb.urllib.request, 'urlopen', fake_urlopen)

    out = mb.upload_apple_music_wrapper_apk('app.apk', io.BytesIO(b'APK-STREAM-BYTES'))
    assert out == {'ok': True}
    assert seen['data_type'] == '_SpooledMultipartBody'
    assert seen['content_length'] == len(seen['stream_read'])
    assert b'APK-STREAM-BYTES' in seen['stream_read']
    assert seen['data_obj']._closed is True, '上传结束后必须关闭 SpooledTemporaryFile'


# ── 复核追加 1 & 2: integration_lock 未持锁不写 bindings + 改绑删旧 api_tokens + authenticate 纵深校验
def test_review_followup_rebind_lock_guard_token_cleanup_and_auth_check(tmp_path, monkeypatch):
    import account_extras
    from bindings import load as load_bindings, save as save_bindings

    svc, cfg = _make_account_service(tmp_path)

    # 1. integration_lock 未拿到锁时，改绑 nav_id 绝不无锁覆写 plex-bindings.json
    svc.patch(1001, nav_id='nav-101', nav_username='alice', nav_epoch=1)
    save_bindings(cfg, {'nav-101': {'plex_id': 'plex-old', 'token_enc': 'x'}})
    tok_nav = svc.issue_personal_token(1001)['token']
    assert svc.authenticate_personal_token(tok_nav) is not None

    @contextmanager
    def busy_integration_lock():
        yield False

    monkeypatch.setattr(svc, 'integration_lock', busy_integration_lock)
    account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind', 'target_tg_id': 1001, 'nav_username': 'bob',
    })
    assert 'nav-101' in load_bindings(cfg), '未拿到 integration_lock 时绝不能写 plex-bindings.json'
    # 2a. 改绑 nav_id 事务内同步删除旧 nav_id 的 api_tokens
    with svc.db() as db:
        assert db.execute('SELECT COUNT(*) FROM api_tokens WHERE user_id=?', ('nav-101',)).fetchone()[0] == 0
    assert svc.authenticate_personal_token(tok_nav) is None

    # 2b. 改绑 plex_id 事务内同步删除旧 plex_id 的 api_tokens
    svc.patch(2002, plex_id='plex-202', plex_username='bob_p')
    tok_plex = svc.issue_personal_token(2002)['token']
    assert svc.authenticate_personal_token(tok_plex) is not None
    account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind', 'target_tg_id': 2002, 'plex_username': 'bob_new', 'plex_id': 'plex-999',
    })
    with svc.db() as db:
        assert db.execute('SELECT COUNT(*) FROM api_tokens WHERE user_id=?', ('plex_plex-202',)).fetchone()[0] == 0
    assert svc.authenticate_personal_token(tok_plex) is None

    # 2c. AccountService.authenticate_personal_token 纵深校验 allowed_uids，且不匹配时不更新 last_used_at
    svc.patch(3003, nav_id='nav-303', nav_username='charlie', nav_epoch=1)
    tok3 = svc.issue_personal_token(3003)['token']
    with svc.db() as db:
        db.execute("UPDATE accounts SET nav_id='nav-other' WHERE tg_id=3003")
    assert svc.authenticate_personal_token(tok3) is None
    with svc.db() as db:
        last_used = db.execute('SELECT last_used_at FROM api_tokens WHERE tg_id=3003').fetchone()[0]
    assert last_used is None, '鉴权未通过绝不能更新 last_used_at'

