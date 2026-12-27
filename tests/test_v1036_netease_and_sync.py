"""v1.0.36 回归测试：网易云 #/ 链接规范化、大歌单并发提速、异步检查订阅、/ncm_auth 扫码登录与 Cookie 防抖守卫。"""
import json
import struct
import sys
import threading
import time
import urllib.parse
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for _p in (str(ROOT), str(INTEGRATIONS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

ADMIN = 9001


def _wait_until(pred, timeout=3.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _parse_png_info(png_bytes: bytes):
    assert png_bytes.startswith(b'\x89PNG\r\n\x1a\n'), 'invalid PNG signature'
    pos = 8
    chunks = []
    width = height = bit_depth = color_type = None
    idat_parts = []
    while pos < len(png_bytes):
        length = struct.unpack('>I', png_bytes[pos:pos + 4])[0]
        ctype = png_bytes[pos + 4:pos + 8]
        cdata = png_bytes[pos + 8:pos + 8 + length]
        crc_actual = struct.unpack('>I', png_bytes[pos + 8 + length:pos + 12 + length])[0]
        crc_expected = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        assert crc_actual == crc_expected, f'CRC mismatch in {ctype!r}'
        chunks.append(ctype)
        if ctype == b'IHDR':
            width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack('>IIBBBBB', cdata)
            assert comp == 0 and flt == 0 and interlace == 0
        elif ctype == b'IDAT':
            idat_parts.append(cdata)
        pos += 12 + length
    assert chunks[0] == b'IHDR' and chunks[-1] == b'IEND'
    raw_pixels = zlib.decompress(b''.join(idat_parts))
    return width, height, bit_depth, color_type, raw_pixels


def _make_ui(tmp_path, client=None):
    import bot_accounts as ba

    sent = []
    tg_calls = []

    class DummyClient:
        def call(self, uid, action, **data):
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
        client=client or DummyClient(),
    )
    return ui, ba, sent, tg_calls


# ── 1. 网易云 #/ 歌单链接全兼容规范化 ─────────────────────────────────────────
@pytest.mark.parametrize('raw_url,expected', [
    (
        'https://music.163.com/#/playlist?id=18782291922&creatorId=402361336',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://music.163.com/#/playlist?creatorId=402361336&id=18782291922',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://music.163.com/#/m/playlist?id=18782291922',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://music.163.com/#/my/m/music/playlist?id=18782291922&creatorId=402361336',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://m.music.163.com/m/playlist?creatorId=402361336&id=18782291922',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://y.music.163.com/m/playlist?id=18782291922&userid=123',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://music.163.com/playlist/18782291922',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://music.163.com/#/playlist/18782291922/402361336',
        'https://music.163.com/playlist?id=18782291922',
    ),
    (
        'https://music.163.com/#/discover/toplist?id=19723756',
        'https://music.163.com/playlist?id=19723756',
    ),
    (
        'https://m.music.163.com/m/my/m/?id=18782291922',
        'https://music.163.com/playlist?id=18782291922',
    ),
    # 非歌单链接保持原样，不误改
    ('https://music.163.com/#/artist?id=6452', 'https://music.163.com/#/artist?id=6452'),
    ('https://music.163.com/#/song?id=123456', 'https://music.163.com/#/song?id=123456'),
    ('https://y.qq.com/n/ryqq/playlist/7890123', 'https://y.qq.com/n/ryqq/playlist/7890123'),
])
def test_normalize_netease_playlist_url_variants(raw_url, expected, tmp_path):
    import musicops_bridge as mb

    assert mb._normalize_netease_playlist_url(raw_url) == expected
    ui, _, _, _ = _make_ui(tmp_path)
    assert ui._normalize_playlist_import_url(raw_url, platform='netease') == expected


def test_process_playlist_normalizes_netease_hash_url_before_fetch(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    captured = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        captured.append((path, payload))
        if path == '/v1/playlists/fetch':
            return {'id': 'pl-18782291922', 'name': '测试歌单', 'track_count': 10, 'job_id': 'job-1'}
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb.process_playlist(
        'https://music.163.com/#/playlist?id=18782291922&creatorId=402361336',
        subscribe=False,
    )
    assert res['playlist_id'] == 'pl-18782291922'
    fetch_call = next(p for path, p in captured if path == '/v1/playlists/fetch')
    assert fetch_call['playlist_id'] == 'https://music.163.com/playlist?id=18782291922'
    assert fetch_call['platform'] == 'netease'


@pytest.mark.parametrize('url,expected_id', [
    ('https://music.163.com/#/playlist?id=18782291922&creatorId=402361336', '18782291922'),
    ('https://music.163.com/#/playlist?creatorId=402361336&id=18782291922', '18782291922'),
    ('https://music.163.com/#/m/playlist?id=18782291922', '18782291922'),
    ('https://music.163.com/#/my/m/music/playlist?creatorId=402361336&id=18782291922', '18782291922'),
    ('https://y.music.163.com/m/playlist?creatorId=1&id=18782291922', '18782291922'),
    ('https://music.163.com/playlist/18782291922', '18782291922'),
    ('https://m.music.163.com/m/my/m/?id=18782291922', '18782291922'),
])
def test_playlist_import_fetch_netease_parses_all_variants(url, expected_id, monkeypatch):
    import playlist_import as pi

    seen_urls = []

    def fake_http_json(req_url, data=None, headers=None, timeout=25):
        seen_urls.append(req_url)
        return {
            'playlist': {
                'name': 'Demo',
                'trackCount': 1,
                'tracks': [{'id': 100, 'name': 'Song A', 'ar': [{'name': 'Artist A'}], 'al': {'name': 'Alb'}, 'dt': 180000}],
                'trackIds': [{'id': 100}],
            }
        }

    monkeypatch.setattr(pi, 'http_json', fake_http_json)
    out = pi.fetch_netease(url)
    assert out['source_id'] == expected_id
    assert seen_urls[0].endswith(f'id={expected_id}')
    assert len(out['tracks']) == 1


# ── 2. 大歌单并发拉取顺序保持 + 单批容错 + 异步检查订阅 ─────────────────────────
def test_fetch_netease_concurrent_chunks_preserve_order_and_handle_chunk_failure(monkeypatch):
    import playlist_import as pi

    total = 650
    all_ids = [10000 + i for i in range(total)]

    def fake_http_json_ok(req_url, data=None, headers=None, timeout=25):
        if '/api/v6/playlist/detail' in req_url:
            return {
                'playlist': {
                    'name': '大歌单',
                    'trackCount': total,
                    'tracks': [],
                    'trackIds': [{'id': tid} for tid in all_ids],
                }
            }
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(req_url).query)
        req_items = json.loads(qs['c'][0])
        # 让前面的分片更慢、后面的分片更快，验证并发乱序返回仍严格按 trackIds 排序
        first_id = req_items[0]['id']
        if first_id < 10200:
            time.sleep(0.06)
        elif first_id < 10400:
            time.sleep(0.03)
        return {
            'songs': [
                {'id': it['id'], 'name': f'Track-{it["id"]}', 'ar': [{'name': 'Singer'}], 'al': {'name': 'Album'}, 'dt': 200000}
                for it in req_items
            ]
        }

    monkeypatch.setattr(pi, 'http_json', fake_http_json_ok)
    res = pi.fetch_netease('https://music.163.com/#/playlist?id=18782291922&creatorId=402361336')
    assert res['complete'] is True
    assert res['incomplete'] is False
    assert len(res['tracks']) == total
    assert [int(t['id']) for t in res['tracks']] == all_ids

    # 第 2 批失败（200 首）时，应记录 failed_chunks 且其余 450 首严格保序返回
    def fake_http_json_partial_fail(req_url, data=None, headers=None, timeout=25):
        if '/api/v6/playlist/detail' in req_url:
            return {
                'playlist': {
                    'name': '大歌单容错',
                    'trackCount': total,
                    'tracks': [],
                    'trackIds': [{'id': tid} for tid in all_ids],
                }
            }
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(req_url).query)
        req_items = json.loads(qs['c'][0])
        if req_items[0]['id'] == 10200:
            raise TimeoutError('simulated chunk 2 timeout')
        return {
            'songs': [
                {'id': it['id'], 'name': f'Track-{it["id"]}', 'ar': [{'name': 'Singer'}], 'al': {'name': 'Album'}, 'dt': 200000}
                for it in req_items
            ]
        }

    monkeypatch.setattr(pi, 'http_json', fake_http_json_partial_fail)
    res2 = pi.fetch_netease('https://music.163.com/playlist?id=18782291922')
    assert res2['complete'] is False
    assert res2['incomplete'] is True
    assert '1 批' in res2['reason']
    expected_ok_ids = all_ids[:200] + all_ids[400:]
    assert [int(t['id']) for t in res2['tracks']] == expected_ok_ids


def test_check_subscription_timeout_180_and_async_callback_dedup(monkeypatch, tmp_path):
    import musicops_bridge as mb

    seen_timeout = {}

    def fake_v1(path, payload=None, method=None, timeout=60):
        seen_timeout[path] = timeout
        return {'ok': True, 'queued': 3}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    out = mb.check_subscription('netease-18782291922')
    assert out['queued'] == 3
    assert seen_timeout['/v1/subscriptions/check'] == 180

    # 测试 acct:sub:check:... 异步执行 + (uid, pid) 去重锁 + 完成后同步个人歌单
    started = threading.Event()
    release = threading.Event()
    check_calls = []
    sync_calls = []

    class SlowClient:
        def call(self, uid, action, **data):
            if action == 'musicops_sub' and data.get('op') == 'check':
                check_calls.append((uid, data.get('playlist_id')))
                started.set()
                release.wait(timeout=3.0)
                return {'ok': True, 'checked': {'queued': 5, 'message': '已发现 5 首新歌'}}
            return {'ok': True}

    ui, _, sent, _ = _make_ui(tmp_path, client=SlowClient())
    monkeypatch.setattr(ui, '_async_sync_user_sub_playlists', lambda uid, playlist_id='': sync_calls.append((uid, playlist_id)))

    cq = {
        'id': 'cb-check-1',
        'from': {'id': 42},
        'message': {'chat': {'id': 42, 'type': 'private'}},
        'data': 'acct:sub:check:pl-big',
    }
    t0 = time.monotonic()
    assert ui.handle_callback(cq) is True
    # 必须即时返回而不阻塞
    assert time.monotonic() - t0 < 0.5
    assert any('正在后台检查订阅' in txt for _, txt, _ in sent)
    assert started.wait(timeout=2.0)

    # 重复点击同一 (uid, pid) 应被去重锁拦截
    assert ui.handle_callback({**cq, 'id': 'cb-check-2'}) is True
    assert any('正在后台检查中' in txt for _, txt, _ in sent)
    assert len(check_calls) == 1

    # 放行后台任务后应推送完整结果并触发同步个人歌单
    release.set()
    assert _wait_until(lambda: any('已发现 5 首新歌' in txt for _, txt, _ in sent))
    assert _wait_until(lambda: sync_calls == [(42, 'pl-big')])
    # 完成后锁已释放，再次点击可重新执行
    assert _wait_until(lambda: (42, 'pl-big') not in ui._sub_check_running)


# ── 3. 纯 Python QR Code PNG 生成器 + sendPhoto multipart 校验 ────────────────
def test_pure_python_qr_png_validity_and_tg_send_photo_multipart(monkeypatch):
    import bot_accounts as ba

    url = 'https://music.163.com/login?codekey=12345678-1234-5678-9abc-def012345678'
    png_bytes = ba._pure_python_qr_png(url, scale=6, border=4)
    w, h, bit_depth, color_type, raw_pixels = _parse_png_info(png_bytes)
    assert w == h
    assert w >= 180
    assert bit_depth == 8 and color_type == 0
    # 每行 1 字节 filter + w 字节灰度像素
    assert len(raw_pixels) == h * (1 + w)
    # 同时包含纯黑 (0) 与纯白 (255) 像素
    assert 0 in raw_pixels and 255 in raw_pixels
    # 四周 quiet zone (border=4 -> 24px) 全白
    assert set(raw_pixels[1:1 + w]) == {255}

    # generate_qr_png 对短文本、标准 URL 及较长 URL（触发 Version 7+）均输出合法 PNG
    for sample in ('hi', url, url + '&extra=' + 'a' * 110):
        out = ba.generate_qr_png(sample, scale=4, border=4)
        sw, sh, _, _, _ = _parse_png_info(out)
        assert sw == sh and sw > 0

    # tg_api('sendPhoto', photo=png_bytes, ...) 走 multipart/form-data (files + data)
    captured = {}

    class FakeResp:
        status_code = 200
        headers = {}

        def json(self):
            return {'ok': True, 'result': {'message_id': 77}}

    def fake_post(req_url, json=None, data=None, files=None, timeout=30):
        captured['url'] = req_url
        captured['json'] = json
        captured['data'] = data
        captured['files'] = files
        return FakeResp()

    monkeypatch.setattr(ba.requests, 'post', fake_post)
    res = ba.tg_api(
        'sendPhoto',
        token='123:SECRET_TOK',
        chat_id=ADMIN,
        photo=png_bytes,
        filename='ncm_qr.png',
        caption='扫码登录',
        reply_markup={'inline_keyboard': [[{'text': '取消', 'callback_data': 'acct:ncmauth:cancel'}]]},
    )
    assert res.get('ok') is True
    assert captured['url'].endswith('/sendPhoto')
    assert captured['json'] is None
    assert captured['data']['chat_id'] == str(ADMIN)
    assert 'inline_keyboard' in captured['data']['reply_markup']
    fname, fdata, ctype = captured['files']['photo']
    assert fname == 'ncm_qr.png'
    assert fdata == png_bytes
    assert ctype == 'image/png'


# ── 4. MusicOps 网易云 QR 客户端 + /ncm_auth 全流程 ────────────────────────────
def test_bridge_netease_qr_methods(monkeypatch):
    import musicops_bridge as mb

    calls = []

    def fake_v1(path, payload=None, method=None, timeout=60):
        calls.append((path, payload, method, timeout))
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    assert mb.get_netease_cookie_status() == {'ok': True}
    assert mb.start_netease_qr_login() == {'ok': True}
    assert mb.poll_netease_qr_login('qr-key-001') == {'ok': True}
    assert calls == [
        ('/v1/settings/streaming/netease/status', None, None, 15),
        ('/v1/settings/streaming/netease/qr/start', {}, 'POST', 15),
        ('/v1/settings/streaming/netease/qr/poll', {'key': 'qr-key-001'}, 'POST', 15),
    ]


def test_ncm_auth_permissions_status_and_full_qr_flow(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls = _make_ui(tmp_path)
    ui._NCM_POLL_INTERVAL = 0.01
    ui._NCM_POLL_TIMEOUT = 5.0

    # 1) 非管理员私聊拒绝
    assert ui.handle_message({'text': '/ncm_auth', 'from': {'id': 1234}, 'chat': {'id': 1234, 'type': 'private'}}) is True
    assert '仅管理员可用' in sent[-1][1]
    assert ui.handle_callback({
        'id': 'c1', 'from': {'id': 1234}, 'message': {'chat': {'id': 1234, 'type': 'private'}}, 'data': 'acct:ncmauth:start',
    }) is True
    assert '仅管理员可用' in sent[-1][1]

    # 2) 管理员群聊拒绝
    assert ui.handle_message({'text': '/ncm_auth', 'from': {'id': ADMIN}, 'chat': {'id': -1001, 'type': 'group'}}) is True
    assert '私聊' in sent[-1][1]
    assert ui.handle_callback({
        'id': 'c2', 'from': {'id': ADMIN}, 'message': {'chat': {'id': -1001, 'type': 'group'}}, 'data': 'acct:ncmauth:status',
    }) is True
    assert '私聊' in sent[-1][1]

    # 3) /status 仅对管理员展示「🎧 网易云登录」快捷入口
    sent.clear()
    ui.handle_message({'text': '/status', 'from': {'id': 1234}, 'chat': {'id': 1234, 'type': 'private'}})
    user_cbs = [b.get('callback_data') for row in (sent[-1][2] or []) for b in row]
    assert 'acct:ncmauth:status' not in user_cbs

    ui.handle_message({'text': '/status', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}})
    admin_btns = [b for row in (sent[-1][2] or []) for b in row]
    assert any(b.get('text') == '🎧 网易云登录' and b.get('callback_data') == 'acct:ncmauth:status' for b in admin_btns)

    # 4) /ncm_auth 状态展示：已登录 & 已失效
    monkeypatch.setattr(mb, 'get_netease_cookie_status', lambda: {
        'ok': True, 'logged_in': True, 'nickname': '云音乐达人', 'vip_type': 11,
    })
    ui.handle_message({'text': '/ncm_auth', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}})
    assert '已登录' in sent[-1][1] and '云音乐达人' in sent[-1][1] and '黑胶 VIP' in sent[-1][1]
    assert any(b.get('callback_data') == 'acct:ncmauth:start' for row in (sent[-1][2] or []) for b in row)

    monkeypatch.setattr(mb, 'get_netease_cookie_status', lambda: {
        'ok': True, 'logged_in': False, 'message': 'cookie expired',
    })
    ui.handle_message({'text': '/ncm_auth', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}})
    assert '已失效' in sent[-1][1]

    # 5) 扫码触发发图 + 后台轮询 waiting -> scanned(仅通知1次) -> authorized
    qr_url = 'https://music.163.com/login?codekey=abcdef12-3456-7890-abcd-ef1234567890'
    monkeypatch.setattr(mb, 'start_netease_qr_login', lambda: {'ok': True, 'key': 'k-login-1', 'qr_url': qr_url})
    poll_seq = iter([
        {'ok': True, 'status': 'waiting', 'code': 801},
        {'ok': True, 'status': 'scanned', 'code': 802},
        {'ok': True, 'status': 'scanned', 'code': 802},
        {'ok': True, 'status': 'authorized', 'code': 803, 'nickname': '测试昵称', 'vip_type': 11},
    ])
    monkeypatch.setattr(mb, 'poll_netease_qr_login', lambda key: next(poll_seq))

    sent.clear()
    tg_calls.clear()
    assert ui.handle_message({'text': '/ncm_auth start', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}}) is True
    photo_calls = [kw for m, kw in tg_calls if m == 'sendPhoto']
    assert len(photo_calls) == 1
    w, h, _, _, _ = _parse_png_info(photo_calls[0]['photo'])
    assert w == h and w > 0
    assert qr_url in photo_calls[0]['caption']

    assert _wait_until(lambda: any('网易云登录成功' in txt for _, txt, _ in sent))
    scanned_msgs = [txt for _, txt, _ in sent if '已扫码' in txt]
    assert len(scanned_msgs) == 1, 'scanned 状态只应首次推送一次'
    ok_msg = next(txt for _, txt, _ in sent if '网易云登录成功' in txt)
    assert '测试昵称' in ok_msg and '黑胶 VIP' in ok_msg

    # 6) 过期 (800) 推送过期提示 + 重新生成二维码按钮
    sent.clear()
    monkeypatch.setattr(mb, 'poll_netease_qr_login', lambda key: {'ok': True, 'status': 'expired', 'code': 800})
    assert ui.handle_callback({
        'id': 'c3', 'from': {'id': ADMIN}, 'message': {'chat': {'id': ADMIN, 'type': 'private'}}, 'data': 'acct:ncmauth:start',
    }) is True
    assert _wait_until(lambda: any('已过期' in txt for _, txt, _ in sent))
    exp_kb = next(kb for _, txt, kb in sent if '已过期' in txt)
    assert any(b.get('callback_data') == 'acct:ncmauth:start' and '重新生成二维码' in b.get('text', '') for row in exp_kb for b in row)

    # 7) /cancel 自动中止正在轮询的后台线程
    sent.clear()
    poll_started = threading.Event()
    poll_count = {'n': 0}

    def waiting_poll(key):
        poll_count['n'] += 1
        poll_started.set()
        return {'ok': True, 'status': 'waiting', 'code': 801}

    monkeypatch.setattr(mb, 'poll_netease_qr_login', waiting_poll)
    assert ui.handle_message({'text': '/ncm_auth start', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}}) is True
    assert poll_started.wait(timeout=2.0)
    assert ADMIN in ui._ncm_poll_tokens
    assert ui.handle_message({'text': '/cancel', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}}) is True
    assert ADMIN not in ui._ncm_poll_tokens
    cnt_after_cancel = poll_count['n']
    time.sleep(0.08)
    assert poll_count['n'] <= cnt_after_cancel + 1


# ── 5. netease_cookie_guard.py 连续失败防抖与恢复清零 ─────────────────────────
def test_netease_cookie_guard_debounce_alert_and_recovery(monkeypatch, tmp_path):
    import netease_cookie_guard as guard
    from activity import Activity

    state_file = tmp_path / 'netease-cookie-status.json'
    cfg = {'state_dir': str(tmp_path), 'admin_tg_id': ADMIN}
    act = Activity(cfg)

    alerts = []
    recoveries = []
    orig_alert = act.alert
    orig_recovered = act.recovered

    def spy_alert(key, text):
        alerts.append((key, text))
        return orig_alert(key, text)

    def spy_recovered(key, text, notify=True):
        recoveries.append((key, text, notify))
        return orig_recovered(key, text, notify=notify)

    monkeypatch.setattr(act, 'alert', spy_alert)
    monkeypatch.setattr(act, 'recovered', spy_recovered)

    # 1) 首次返回 False，但 3s 复检恢复 True -> 视为瞬时抖动，不累计失败、不报警
    blip_seq = iter([{'logged_in': False}, {'logged_in': True, 'nickname': 'ok_user', 'vip_type': 11}])
    monkeypatch.setattr(guard, 'fetch_netease_status', lambda **kw: next(blip_seq))
    st_blip = guard.check_once(config=cfg, state_file=state_file, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st_blip['logged_in'] is True
    assert st_blip['consecutive_failures'] == 0
    assert alerts == []

    # 2) 第 1 轮持续 False（初检 + 复检均 False）-> 仅记录 consecutive_failures=1，防抖不告警
    monkeypatch.setattr(guard, 'fetch_netease_status', lambda **kw: {'logged_in': False, 'message': 'session kicked'})
    st1 = guard.check_once(config=cfg, state_file=state_file, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st1['logged_in'] is False
    assert st1['consecutive_failures'] == 1
    assert st1['alerted'] is False
    assert alerts == []
    saved1 = json.loads(state_file.read_text(encoding='utf-8'))
    assert saved1['consecutive_failures'] == 1

    # 3) 第 2 轮连续 False -> 确认失效并触发告警，文案包含 /ncm_auth 指引，且投递队列附带一键扫码按钮
    st2 = guard.check_once(config=cfg, state_file=state_file, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st2['logged_in'] is False
    assert st2['consecutive_failures'] == 2
    assert st2['alerted'] is True
    assert len(alerts) == 1
    assert alerts[0][0] == 'netease-cookie'
    assert '/ncm_auth' in alerts[0][1]
    with act.db() as db:
        row = db.execute("SELECT chat, text, keyboard FROM deliveries WHERE id LIKE 'alert:netease-cookie:%'").fetchone()
    assert row is not None
    assert row['chat'] == ADMIN
    assert '/ncm_auth' in row['text']
    kb = json.loads(row['keyboard'])
    assert kb[0][0]['callback_data'] == 'acct:ncmauth:start'

    # 4) 恢复 logged_in=True -> consecutive_failures 归零并调用 activity.recovered('netease-cookie', ..., notify=False)
    recoveries.clear()
    monkeypatch.setattr(guard, 'fetch_netease_status', lambda **kw: {'logged_in': True, 'nickname': '已恢复', 'vip_type': 11})
    st3 = guard.check_once(config=cfg, state_file=state_file, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st3['logged_in'] is True
    assert st3['consecutive_failures'] == 0
    assert st3['alerted'] is False
    saved3 = json.loads(state_file.read_text(encoding='utf-8'))
    assert saved3['consecutive_failures'] == 0
    assert len(recoveries) == 1
    assert recoveries[0][0] == 'netease-cookie'
    assert recoveries[0][2] is False


# ── 6. 补充：sendPhoto 失败兜底与 guard 平铺导入/投递/状态路径 ────────────────
def test_ncm_auth_start_handles_sendphoto_failure_without_polling(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setenv('ADMIN_TG_ID', str(ADMIN))
    ui, _, sent, tg_calls = _make_ui(tmp_path)
    monkeypatch.setattr(mb, 'start_netease_qr_login', lambda: {
        'ok': True, 'key': 'k-fail', 'qr_url': 'https://music.163.com/login?codekey=fail-case',
    })

    def boom(method, **kw):
        tg_calls.append((method, kw))
        raise RuntimeError('network down')

    ui.tg = boom
    assert ui.handle_message({'text': '/ncm_auth start', 'from': {'id': ADMIN}, 'chat': {'id': ADMIN, 'type': 'private'}}) is True
    assert any('二维码图片发送失败' in txt for _, txt, _ in sent)
    assert ADMIN not in ui._ncm_poll_tokens


def test_netease_cookie_guard_state_dir_delivery_and_saved_expired(monkeypatch, tmp_path):
    import netease_cookie_guard as guard
    from activity import Activity
    import types

    monkeypatch.delenv('NETEASE_COOKIE_STATE_FILE', raising=False)
    # 兼容旧接口形态：saved=True 且 expired=False 视为已登录
    assert guard._parse_logged_in({'saved': True, 'expired': False}) is True
    assert guard._parse_logged_in({'saved': True, 'expired': True}) is False
    assert guard._parse_logged_in({'saved': False, 'expired': False}) is False

    delivered = []
    fake_reports = types.SimpleNamespace(send_pending=lambda cfg: delivered.append(cfg['state_dir']))
    monkeypatch.setitem(sys.modules, 'reports', fake_reports)

    cfg = {'state_dir': str(tmp_path), 'admin_tg_id': ADMIN}
    act = Activity(cfg)
    state_file = tmp_path / 'netease-cookie-status.json'
    monkeypatch.setattr(guard, 'fetch_netease_status', lambda **kw: {'logged_in': False, 'message': 'expired'})
    st1 = guard.check_once(config=cfg, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st1['consecutive_failures'] == 1 and delivered == []
    # 不传 state_file 时状态文件应落在 config.state_dir 下
    assert state_file.exists()
    st2 = guard.check_once(config=cfg, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st2['alerted'] is True
    assert delivered == [str(tmp_path)]

    # 恢复后清零并再次触发投递
    monkeypatch.setattr(guard, 'fetch_netease_status', lambda **kw: {'logged_in': True, 'nickname': 'ok'})
    st3 = guard.check_once(config=cfg, activity=act, recheck_delay=0.01, sleep_fn=lambda _: None)
    assert st3['consecutive_failures'] == 0
    assert len(delivered) == 2
