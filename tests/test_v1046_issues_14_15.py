"""v1.0.46 回归测试：覆盖 Issue #14（10 项）与 Issue #15（10 项）全部修复点。"""
import importlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / 'integrations')):
    if p not in sys.path:
        sys.path.insert(0, p)

import account_extras as ae
import bot_accounts as ba
import musicops_bridge as mb


def _make_ui(tmp_path, monkeypatch, client=None):
    monkeypatch.setenv('ADMIN_TG_ID', '9999')
    sent = []
    tg_calls = []

    def send(chat_id, text, keyboard=None):
        sent.append({'chat_id': chat_id, 'text': text, 'keyboard': keyboard})
        return {'ok': True}

    def tg(method, **kwargs):
        tg_calls.append((method, kwargs))
        return {'ok': True}

    class _DefaultClient:
        def call(self, uid, action, **data):
            if action == 'status':
                return {'ok': True, 'ready': False, 'navi': {'bound': False}, 'plex': {'bound': False}}
            return {'ok': True}

    ui = ba.AccountUI(
        send,
        tg,
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=client or _DefaultClient(),
    )
    return ui, sent, tg_calls


def _msg(uid, text, *, chat_type='private', message_id=42):
    return {
        'text': text,
        'from': {'id': uid},
        'chat': {'id': uid, 'type': chat_type},
        'message_id': message_id,
    }


def _cb(uid, data, message_id=10):
    return {
        'id': 'cb-1',
        'data': data,
        'from': {'id': uid},
        'message': {'message_id': message_id, 'chat': {'id': uid, 'type': 'private'}},
    }


# ── Issue #14.1: _download_tg_file & _am_reason 脱敏 ──────────────────────────
def test_issue14_1_download_tg_file_redacts_bot_token(tmp_path, monkeypatch):
    ui, _, _ = _make_ui(tmp_path, monkeypatch)
    secret_token = '123456789:AAFakeSecretTokenValueXYZ'
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', secret_token)
    monkeypatch.setattr(ui, 'tg', lambda method, **kw: {'ok': True, 'result': {'file_path': 'docs/test.apk'}})

    def fake_get(url, timeout=30):
        resp = SimpleNamespace(status_code=502)
        err = requests.HTTPError(f'502 Server Error for url: {url}', response=resp)
        raise err

    monkeypatch.setattr(ba.requests, 'get', fake_get, raising=False)
    with pytest.raises(RuntimeError) as exc_info:
        ui._download_tg_file('file-1')
    err_msg = str(exc_info.value)
    assert secret_token not in err_msg
    assert 'api.telegram.org' not in err_msg
    assert 'HTTP 502' in err_msg

    # _am_reason 同样必须兜底脱敏含 Bot Token 的异常字符串
    leaked = f'HTTPError for url: https://api.telegram.org/file/bot{secret_token}/docs/a.json'
    sanitized = ba.AccountUI._am_reason(leaked)
    assert secret_token not in sanitized
    assert '<redacted>' in sanitized


# ── Issue #14.2 & #14.10: /manga 鉴权、限流与明文密码撤回 ─────────────────────
def test_issue14_2_and_10_manga_auth_ratelimit_and_redact(tmp_path, monkeypatch):
    api_calls = []
    monkeypatch.setattr(ba, 'manga_api_call', lambda ep, payload=None, timeout=25: api_calls.append((ep, payload)) or {'ok': False, 'message': '账号或密码错误'})
    ui, sent, tg_calls = _make_ui(tmp_path, monkeypatch)

    # 未绑定陌生用户：管理命令和回调全部拦截
    for cmd in ('/manga status', '/manga update', '/manga add https://mangadex.org/title/abc', '/manga search one', '/manga https://mangadex.org/title/abc'):
        ui.handle_message(_msg(2001, cmd))
        assert '仅管理员' in sent[-1]['text']
    for cb_data in ('mg:status', 'mg:update', 'mg:add:mid-1'):
        ui.handle_callback(_cb(2001, cb_data))
        assert '仅管理员' in sent[-1]['text']

    # 未绑定陌生用户：禁止自助注册/绑定，但快捷命令仍须立即撤回明文密码消息
    tg_calls.clear()
    ui.handle_message(_msg(2001, '/manga stranger1 secretpass', message_id=77))
    assert '绑定音乐账号' in sent[-1]['text']
    assert any(m == 'deleteMessage' and kw.get('message_id') == 77 for m, kw in tg_calls)

    tg_calls.clear()
    ui.handle_message(_msg(2001, '/manga bind stranger1 secretpass', message_id=88))
    assert '绑定音乐账号' in sent[-1]['text']
    assert any(m == 'deleteMessage' and kw.get('message_id') == 88 for m, kw in tg_calls)
    assert api_calls == []

    # 已绑定用户：/manga bind 连续失败 5 次触发限流
    class _BoundClient:
        def call(self, uid, action, **data):
            if action == 'status':
                return {'ok': True, 'ready': True, 'navi': {'bound': True}}
            return {'ok': True}

    ui2, sent2, _ = _make_ui(tmp_path / 'u2', monkeypatch, client=_BoundClient())
    for i in range(5):
        ui2.handle_message(_msg(3001, f'/manga bind alice wrong{i}', message_id=100 + i))
        assert '账号或密码错误' in sent2[-1]['text']
    assert len(api_calls) == 5
    ui2.handle_message(_msg(3001, '/manga bind alice wrong5', message_id=106))
    assert '失败次数过多' in sent2[-1]['text']
    assert len(api_calls) == 5  # 第 6 次未打到后端


# ── Issue #14.3: Apple Music 排行榜跨仓契约（订阅 + 非订阅运行） ──────────────
def test_issue14_3_applemusic_charts_native_sub_and_run(tmp_path, monkeypatch):
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'owners.json')
    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    calls = []

    def fake_v1(path, payload=None, **kw):
        calls.append((path, payload))
        if path == '/v1/subscriptions/applemusic-charts':
            return {'ok': True, 'playlist_id': f"applemusic-charts-{payload['storefront']}-{payload['chart_kind']}"}
        if path == '/v1/subscriptions/applemusic-charts/run':
            return {'ok': True, 'playlist_id': 'run-1', 'queued': 12}
        raise AssertionError(path)

    monkeypatch.setattr(mb, '_v1', fake_v1)

    res_alb = mb.process_apple_chart('us', top=25, subscribe=True, tg_id=42, chart_kind='albums')
    assert res_alb['native'] is True
    assert res_alb['playlist_id'] == 'applemusic-charts-us-albums'
    assert calls[-1] == (
        '/v1/subscriptions/applemusic-charts',
        {'storefront': 'us', 'period': 'daily', 'chart_kind': 'albums', 'limit': 25},
    )

    res_run = mb.process_apple_chart('jp', top=50, subscribe=False, chart_kind='songs')
    assert res_run['native'] is True
    assert res_run['subscribed'] is False
    assert res_run['queued'] == 12
    assert calls[-2] == (
        '/v1/subscriptions/applemusic-charts',
        {'storefront': 'jp', 'period': 'daily', 'chart_kind': 'songs', 'limit': 50},
    )
    assert calls[-1] == (
        '/v1/subscriptions/applemusic-charts/run',
        {'playlist_id': 'applemusic-charts-jp-songs', 'limit': 50},
    )


# ── Issue #14.4: resolve_playlist 传 include_tracks=True ──────────────────────
def test_issue14_4_resolve_playlist_sends_include_tracks(monkeypatch):
    captured = []

    def fake_v1(path, payload=None, **kw):
        captured.append((path, payload))
        return {
            'playlist_id': 'pl-1',
            'name': 'Demo',
            'track_count': 2,
            'tracks': [
                {'title': 'Song A', 'artist': 'Artist A', 'album': 'Alb A', 'duration': 180},
                'Artist B - Song B',
            ],
        }

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb.resolve_playlist('https://music.163.com/playlist?id=12345', platform='netease')
    assert captured[0][0] == '/v1/playlists/fetch'
    assert captured[0][1].get('include_tracks') is True
    assert res['complete'] is True
    assert len(res['targets']) == 2
    assert res['targets'][1]['artist'] == 'Artist B' and res['targets'][1]['title'] == 'Song B'


# ── Issue #14.5: POST /v1/subscriptions 两处补传 album_completion ──────────────
def test_issue14_5_subscriptions_pass_album_completion(tmp_path, monkeypatch):
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'owners.json')
    sub_payloads = []

    def fake_v1(path, payload=None, **kw):
        if path == '/v1/playlists':
            return {'playlist': {'id': 'pl-local-1', 'name': 'Test'}}
        if path == '/v1/playlists/fetch':
            return {'playlist_id': 'pl-remote-1', 'job_id': 'job-1', 'track_count': 2, 'name': 'Netease'}
        if path == '/v1/subscriptions':
            sub_payloads.append(dict(payload or {}))
            return {'ok': True}
        if path == '/v1/playlists/enqueue':
            return {'ok': True, 'queued': 2}
        if path == '/v1/subscriptions/list':
            return {'subscriptions': []}
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    monkeypatch.setattr(mb, '_safe_check', lambda pid: None)
    monkeypatch.setattr(mb, 'reconcile_sub_owners', lambda: None)

    mb._save_and_enqueue_lines('Local', ['A - B'], 'deezer', subscribe=True, interval_hours=6, complete_album=True, tg_id=1)
    mb.process_playlist('https://music.163.com/playlist?id=999', subscribe=True, complete_album=True, tg_id=1)

    assert len(sub_payloads) == 2
    assert all(p.get('album_completion') is True for p in sub_payloads)


# ── Issue #14.6: use_saved=True 同步传入 prefer_sms ──────────────────────────
def test_issue14_6_use_saved_forwards_prefer_sms(monkeypatch):
    captured = []
    monkeypatch.setattr(mb, '_v1', lambda path, payload=None, **kw: captured.append(payload) or {'ok': True})
    mb.start_apple_music_wrapper_login(prefer_sms=False, use_saved=True)
    mb.start_apple_music_wrapper_login(prefer_sms=True, use_saved=True)
    assert captured == [
        {'use_saved': True, 'prefer_sms': False},
        {'use_saved': True, 'prefer_sms': True},
    ]


# ── Issue #14.7: 识别原生 applemusic-charts 订阅 ──────────────────────────────
def test_issue14_7_native_applemusic_charts_not_marked_static(tmp_path, monkeypatch):
    monkeypatch.setattr(
        mb,
        'list_subscriptions_for_user',
        lambda tg, **kw: [
            {'playlist_id': 'am-us', 'name': 'Apple US', 'platform': 'applemusic-charts', 'remote_id': ''},
            {'playlist_id': 'am-jp', 'name': 'Apple JP', 'platform': 'applemusic-charts-songs', 'remote_id': ''},
        ],
    )
    service = SimpleNamespace(
        config={'admin_tg_ids': [9999]},
        status=lambda tg, validate=False: {'navi': {'bound': True}},
    )
    res = ae.dispatch(service, 9999, 'musicops_sub', {'op': 'list'})
    assert all(it['static_subscription'] is False for it in res['subscriptions'])

    class _SubClient:
        def call(self, uid, action, **data):
            if action == 'musicops_sub' and data.get('op') == 'list':
                return {'ok': True, **res}
            return {'ok': True}

    ui, sent, _ = _make_ui(tmp_path, monkeypatch, client=_SubClient())
    ui.render_sub_manage(9999)
    assert '🏆' in sent[-1]['text']
    assert '静态订阅' not in sent[-1]['text']


# ── Issue #14.8: reconcile_sub_owners 300s 宽限期保护 ─────────────────────────
def test_issue14_8_reconcile_grace_period_keeps_inflight_pid(tmp_path, monkeypatch):
    owners_file = tmp_path / 'sub-owners.json'
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    url = 'https://music.163.com/playlist?id=888'
    key = mb._pending_claim_key(url)
    owners_file.write_text(json.dumps({
        mb.PENDING_CLAIM_KEY: {
            key: {'url': url, 'tg_ids': [1001], 'at': time.time() - 30, 'playlist_id': 'pl-inflight'},
        }
    }), encoding='utf-8')
    monkeypatch.setattr(mb, 'list_subscriptions', lambda: [])

    mb.reconcile_sub_owners(force=True)
    pending = mb._load_sub_owners().get(mb.PENDING_CLAIM_KEY) or {}
    assert key in pending


# ── Issue #14.9: 网易云扫码 803 核验 logged_in 并调用 _ncm_mark_recovered ─────
def test_issue14_9_ncm_qr_803_checks_logged_in_and_marks_recovered(tmp_path, monkeypatch):
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)
    recovered_uids = []
    monkeypatch.setattr(ui, '_ncm_mark_recovered', lambda uid: recovered_uids.append(uid))
    monkeypatch.setattr(ba.time, 'sleep', lambda s: None)

    class _ImmediateThread:
        def __init__(self, target, daemon=True):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(ba.threading, 'Thread', _ImmediateThread)

    # Case 1: code=803 但 logged_in=False -> 报错引导粘贴 Cookie，不标记恢复
    fake_bridge = SimpleNamespace(
        start_netease_qr_login=lambda: {'key': 'k1', 'qr_url': 'https://example.com/qr'},
        poll_netease_qr_login=lambda k: {'code': 803, 'logged_in': False, 'error': 'cookie invalid'},
    )
    monkeypatch.setattr(ui, '_ncm_bridge', lambda: fake_bridge)
    ui._ncm_start_qr_login(9999)
    assert any('会话复核未通过' in m['text'] for m in sent)
    assert recovered_uids == []

    # Case 2: code=803 且 logged_in=True -> 成功并调用 _ncm_mark_recovered
    sent.clear()
    fake_bridge2 = SimpleNamespace(
        start_netease_qr_login=lambda: {'key': 'k2', 'qr_url': 'https://example.com/qr'},
        poll_netease_qr_login=lambda k: {'code': 803, 'logged_in': True, 'nickname': 'Tester'},
    )
    monkeypatch.setattr(ui, '_ncm_bridge', lambda: fake_bridge2)
    ui._ncm_start_qr_login(9999)
    assert any('登录成功' in m['text'] for m in sent)
    assert recovered_uids == [9999]


# ── Issue #15.1 & #15.2: Plex 安全替换、防删空、换月状态仅无错推进 ────────────
def test_issue15_1_hot_plex_safe_replace_and_empty_projection_guard(monkeypatch):
    import refresh_hot_playlist as rhp

    # active_ids 非空但 chart_keys 为空时绝不删除旧歌单
    res_guard = rhp.mirror_hot_plex({}, {}, ['', ''], preserve=False, active_count=10)
    assert res_guard['errors'] and 'projection missing' in res_guard['errors'][0]

    # 安全替换顺序：先 create 临时歌单 -> 再 DELETE 旧歌单 -> 再 PUT 改名
    ops = []

    class _FakePin:
        @staticmethod
        def load_plex_config(cfg):
            return ('tk', [('u1', 'tk')], '/tmp/plex.db')

        @staticmethod
        def plex_all_playlists(token):
            return [{'ratingKey': 'old-1', 'target': {'key': rhp.CHART_KEY}}]

        @staticmethod
        def plex_item_ids(token, rid):
            return ['10'] if rid == 'old-1' else ['20']

        @staticmethod
        def plex_machine_identifier(token):
            return 'mach-1'

        @staticmethod
        def plex_create_playlist(token, machine, title, keys):
            ops.append(('CREATE', title, list(keys)))
            return 'new-2'

        @staticmethod
        def plex_request(token, method, path, timeout=20):
            ops.append((method, path))
            return 200, b''

        @staticmethod
        def apply_presented_signature(s):
            return '- Presented by MusicOps'

    monkeypatch.setattr(rhp, '_pin_module', lambda: _FakePin)
    res = rhp.mirror_hot_plex({}, {}, ['20'], preserve=False, active_count=1)
    assert res['updated'] == 1 and not res['errors']
    assert ops[0][0] == 'CREATE' and '[tmp-' in ops[0][1]
    assert ops[1] == ('DELETE', '/playlists/old-1')
    assert ops[2][0] == 'PUT' and '/playlists/new-2?' in ops[2][1] and 'title=' in ops[2][1]


def test_issue15_1_and_2_apple_plex_safe_replace_preserves_old_on_append_fail(monkeypatch):
    import refresh_apple_charts as rac

    ops = []

    def fake_xml(token, path, method='GET'):
        import xml.etree.ElementTree as ET
        if path == '/playlists?playlistType=audio':
            return ET.fromstring(
                '<MediaContainer><Playlist ratingKey="old-us" title="Apple Music 美区热门专辑"/></MediaContainer>'
            )
        if path == '/playlists/old-us/items':
            return ET.fromstring('<MediaContainer><Track ratingKey="1"/></MediaContainer>')
        return None

    def fake_req(token, method, path, timeout=25):
        ops.append((method, path))
        if method == 'POST' and path.startswith('/playlists?'):
            return 200, b'<MediaContainer><Playlist ratingKey="tmp-99"/></MediaContainer>'
        if method == 'PUT' and '/items?' in path:
            return 500, b'boom'
        return 200, b''

    monkeypatch.setattr(rac, 'plex_xml', fake_xml)
    monkeypatch.setattr(rac, 'plex_request', fake_req)
    monkeypatch.setattr(rac, 'PLEX_BATCH', 1)

    res = rac.mirror_plex_for_user(
        {}, 'tk', 'u1', 'mach-1',
        {'us_albums': ['10', '20']}, {}, {}, preserve={'us_albums': False},
    )
    assert 'us_albums' in res['failed_charts']
    # 原歌单 old-us 绝对不能被删除，且临时歌单 tmp-99 应被清理
    assert not any(m == 'DELETE' and '/playlists/old-us' in p for m, p in ops)
    assert any(m == 'DELETE' and '/playlists/tmp-99' in p for m, p in ops)


# ── Issue #15.3: ingest_missing_charts 失败当日可重试 ─────────────────────────
def test_issue15_3_ingest_missing_charts_retries_after_error(tmp_path, monkeypatch):
    import refresh_apple_charts as rac

    today = time.strftime('%Y-%m-%d')
    state_file = tmp_path / 'chart-ingest-state.json'
    state_file.write_text(json.dumps({
        'us_albums': {'date': today, 'missing_count': 5, 'error': 'timeout'},
    }), encoding='utf-8')
    called = []
    monkeypatch.setattr(mb, 'process_apple_chart', lambda region, **kw: called.append(region) or {'playlist_id': 'p1', 'queued': 5})

    rac.ingest_missing_charts({'state_dir': str(tmp_path)}, {'us_albums': {'missing_count': 5}}, state_path=state_file)
    assert called == ['us']


# ── Issue #15.4: manga_api 事务、退出码告警与 500 脱敏 ────────────────────────
def test_issue15_4_manga_api_transaction_and_update_rc(monkeypatch):
    import types

    fake_md_core = types.ModuleType('md_core')
    reports = []
    fake_md_core.send_tg_report = lambda msg: reports.append(msg)
    fake_md_core.esc = lambda s: "'" + str(s).replace("'", "''") + "'"
    fake_md_add = types.ModuleType('md_add_one')
    monkeypatch.setitem(sys.modules, 'md_core', fake_md_core)
    monkeypatch.setitem(sys.modules, 'md_add_one', fake_md_add)
    manga_api = importlib.import_module('manga_api')
    importlib.reload(manga_api)

    sqls = []

    def fake_mysql(sql, timeout=30):
        sqls.append(sql)
        return SimpleNamespace(returncode=0, stdout='0\n', stderr='')

    monkeypatch.setattr(manga_api, 'mysql', fake_mysql)
    ok, _ = manga_api.create_user('alice01', 'secret123')
    assert ok is True
    assert any('START TRANSACTION;' in s and 'COMMIT;' in s for s in sqls)

    # trigger_update_async 检查退出码并在失败时告警且不继续执行 md_ingest.sh
    cmds = []

    def fake_run(cmd, timeout=0):
        cmds.append(cmd)
        return SimpleNamespace(returncode=2)

    class _SyncThread:
        def __init__(self, target, daemon=True):
            self._t = target

        def start(self):
            self._t()

    monkeypatch.setattr(manga_api.subprocess, 'run', fake_run)
    monkeypatch.setattr(manga_api.threading, 'Thread', _SyncThread)
    manga_api.trigger_update_async()
    assert len(cmds) == 1
    assert reports and '退出码：<code>2</code>' in reports[0]


# ── Issue #15.5: account_extras radio 动作返回 AccountError('unsupported') ────
def test_issue15_5_radio_action_returns_unsupported():
    from account_service import AccountError
    service = SimpleNamespace(
        config={'state_dir': '/tmp'},
        status=lambda tg, validate=True: {'ready': True},
        row=lambda tg: {'nav_id': 'u1', 'nav_username': 'u1'},
    )
    with pytest.raises(AccountError) as exc_info:
        ae.dispatch(service, 1001, 'radio', {})
    assert exc_info.value.code == 'unsupported'


# ── Issue #15.6: Apple Music 授权外部错误回显 HTML 转义 ───────────────────────
def test_issue15_6_apple_music_errors_html_escaped(tmp_path, monkeypatch):
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)
    fake_bridge = SimpleNamespace(
        start_apple_music_wrapper_login=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('bad <nil> & <b>tag</b>')),
    )
    monkeypatch.setattr(ui, '_am_bridge', lambda: fake_bridge)
    ui._am_submit_login(9999, 'a@b.com', 'pw')
    assert '&lt;nil&gt;' in sent[-1]['text']
    assert '&lt;b&gt;tag&lt;/b&gt;' in sent[-1]['text']


# ── Issue #15.7: poll_events 对 self.send 返回 None 判空 ──────────────────────
def test_issue15_7_poll_events_handles_none_send(tmp_path, monkeypatch):
    acked = []

    class _Client:
        def call(self, uid, action, **data):
            if action == 'events':
                return {'ok': True, 'events': [
                    {'id': 1, 'tg_id': 1001, 'kind': 'binding_complete'},
                    {'id': 2, 'tg_id': 1002, 'kind': 'binding_complete'},
                ], 'guide': 'g'}
            if action == 'status':
                return {'ok': True, 'ready': True, 'navi': {'username': 'u'}, 'plex': {'username': 'p'}}
            if action == 'ack_event':
                acked.append(data['event_id'])
                return {'ok': True}
            return {'ok': True}

    ui, _, _ = _make_ui(tmp_path, monkeypatch, client=_Client())
    monkeypatch.setattr(ui, 'poll_manga_updates', lambda: None)
    returns = [None, {'ok': True}]
    monkeypatch.setattr(ui, 'send', lambda *a, **kw: returns.pop(0))

    ui.poll_events()
    assert acked == [2]


# ── Issue #15.8 & #15.9: 截断大歌单跳过 _bg_enqueue + bilibili 明确提示 ───────
def test_issue15_8_and_9_truncated_no_job_and_bilibili(monkeypatch):
    with pytest.raises(mb.MusicOpsError) as exc_info:
        mb.process_playlist('https://www.bilibili.com/video/BV1xx411c7mD')
    assert 'Bilibili' in str(exc_info.value)

    enqueue_called = []

    def fake_v1(path, payload=None, **kw):
        if path == '/v1/playlists/fetch':
            return {
                'playlist_id': 'pl-big',
                'job_id': '',
                'track_count': 500,
                'truncated': True,
                'canonical_reused': False,
                'name': 'Big PL',
            }
        if path == '/v1/playlists/enqueue':
            enqueue_called.append(payload)
            return {'ok': True}
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb.process_playlist('https://music.163.com/playlist?id=555', subscribe=False)
    assert res['async_enqueue'] is False
    assert res['enqueue_skipped'] is True
    assert res['truncated'] is True
    assert enqueue_called == []


# ── Issue #15.10: merge_playlists_stage 保留 public 并登记托管状态 ────────────
def test_issue15_10_merge_preserves_public_and_registers_managed_state(tmp_path, monkeypatch):
    import playlist_import as pi
    import pin_chart_playlists as pin

    calls = []

    class _FakeNavClient:
        def call(self, action, **kw):
            calls.append((action, dict(kw)))
            if action == 'getPlaylists':
                return {'playlists': {'playlist': [
                    {'id': 'p-pub', 'name': '公开歌单', 'owner': 'u1', 'public': True},
                    {'id': 'p-src', 'name': '来源歌单', 'owner': 'u1', 'public': False},
                ]}}
            if action == 'getPlaylist':
                pid = kw.get('id')
                if pid == 'p-pub':
                    return {'playlist': {'id': 'p-pub', 'name': '公开歌单', 'owner': 'u1', 'public': True, 'entry': [{'id': 's1'}]}}
                return {'playlist': {'id': 'p-src', 'name': '来源歌单', 'owner': 'u1', 'entry': [{'id': 's2'}]}}
            if action == 'createPlaylist':
                return {'playlist': {'id': 'p-new-merged', 'name': kw.get('name')}}
            return {'ok': True}

    monkeypatch.setattr(pi, 'client_for', lambda service, uid: _FakeNavClient())
    monkeypatch.setattr(pi, '_nav_username', lambda service, uid: 'u1')
    monkeypatch.setattr(pi, '_ensure_nav_playlist_signature', lambda client, pid: None)
    monkeypatch.setattr(pi, '_maybe_sync_merged_playlist_to_plex', lambda service, uid, pid, name: (False, 'skip'))
    service = SimpleNamespace(config={'state_dir': str(tmp_path)})

    # 1. 追加至已有公开歌单时，绝不把 public 改为 false
    pi.merge_playlists_stage(service, 'u1', '', ['p-src'], target_playlist_id='p-pub')
    assert not any(a == 'updatePlaylist' and kw.get('playlistId') == 'p-pub' and kw.get('public') == 'false' for a, kw in calls)

    # 2. 新建合并歌单时，登记进 playlist-imports-*.json，pin_chart_playlists 可识别为托管歌单
    res = pi.merge_playlists_stage(service, 'u1', '新建合并', ['p-pub', 'p-src'], target_playlist_id='')
    assert res['playlist_id'] == 'p-new-merged'
    nav_ids, _ = pin.load_managed_playlist_ids({'state_dir': str(tmp_path)})
    assert 'p-new-merged' in nav_ids
