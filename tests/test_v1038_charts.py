"""v1.0.38 排行榜订阅升级回归测试：Apple 热歌所属专辑榜、网易云热歌榜、菜单与回调路由。"""
import json
import sys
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
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None)

if 'cryptography' not in sys.modules:
    c_mod = types.ModuleType('cryptography')
    c_haz = types.ModuleType('cryptography.hazmat')
    c_prim = types.ModuleType('cryptography.hazmat.primitives')
    c_ciph = types.ModuleType('cryptography.hazmat.primitives.ciphers')
    c_aead = types.ModuleType('cryptography.hazmat.primitives.ciphers.aead')
    c_aead.AESGCM = object
    for name, mod in (
        ('cryptography', c_mod), ('cryptography.hazmat', c_haz),
        ('cryptography.hazmat.primitives', c_prim),
        ('cryptography.hazmat.primitives.ciphers', c_ciph),
        ('cryptography.hazmat.primitives.ciphers.aead', c_aead),
    ):
        sys.modules[name] = mod


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _make_ui(tmp_path, responder):
    import bot_accounts as ba

    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            return responder(uid, action, data)

    ui = ba.AccountUI(
        send=lambda uid, text, keyboard=None, **kw: sent.append((uid, text, keyboard)) or {'ok': True},
        tg=lambda *a, **k: None,
        bot_username='testbot',
        legacy_help='help',
        state=ba.State(filename=str(tmp_path / 'bot.sqlite')),
        client=DummyClient(),
    )
    return ui, ba, sent


# ── 1. songs.json 提取所属专辑并 iTunes Lookup 反查去重 ───────────────────────
def test_fetch_apple_chart_song_albums_lookup_and_dedupe(monkeypatch):
    import musicops_bridge as mb

    seen_urls = []

    def fake_safe_urlopen(url, **kw):
        seen_urls.append(url)
        if '/songs.json' in url:
            return _Resp({'feed': {'results': [
                {'rank': 1, 'name': 'Song 1', 'url': 'https://music.apple.com/us/album/slug-one/111111?i=9001'},
                {'rank': 2, 'name': 'Song 2', 'url': 'https://music.apple.com/us/album/slug-two/222222?i=9002'},
                # 同一专辑出现第二次，应按专辑 ID 去重
                {'rank': 3, 'name': 'Song 3', 'url': 'https://music.apple.com/us/album/slug-one-again/111111?i=9003'},
                # /song/ 链接为歌曲 ID，需浅查映射到所属 collectionId
                {'rank': 4, 'name': 'Song 4', 'url': 'https://music.apple.com/us/song/song-three/333333'},
            ]}})
        if 'itunes.apple.com/lookup' in url:
            return _Resp({'results': [
                {'wrapperType': 'collection', 'collectionId': 111111, 'collectionName': 'Exact Album One', 'artistName': 'Artist One'},
                {'wrapperType': 'track', 'trackId': 9002, 'collectionId': 222222, 'collectionName': 'Exact Album Two', 'artistName': 'Artist Two'},
                {'wrapperType': 'track', 'trackId': 333333, 'collectionId': 444444, 'collectionName': 'Exact Album Three', 'artistName': 'Artist Three'},
            ]})
        raise AssertionError('unexpected url ' + url)

    monkeypatch.setattr(mb, '_safe_urlopen', fake_safe_urlopen)
    albums = mb.fetch_apple_chart_song_albums('us')
    assert '/us/music/most-played/50/songs.json' in seen_urls[0]
    lookup_url = [u for u in seen_urls if 'itunes.apple.com/lookup' in u][0]
    assert 'country=US' in lookup_url
    assert '111111%2C222222%2C333333' in lookup_url or '111111,222222,333333' in lookup_url
    assert albums == [
        {'position': 1, 'album': 'Exact Album One', 'artist': 'Artist One'},
        {'position': 2, 'album': 'Exact Album Two', 'artist': 'Artist Two'},
        {'position': 3, 'album': 'Exact Album Three', 'artist': 'Artist Three'},
    ]

    albums_jp = mb.fetch_apple_chart_song_albums('jp', 10)
    assert '/jp/music/most-played/10/songs.json' in seen_urls[0] or any(
        '/jp/music/most-played/10/songs.json' in u for u in seen_urls
    )
    assert any('country=JP' in u for u in seen_urls)
    assert len(albums_jp) == 3


def test_fetch_apple_chart_song_albums_rejects_bad_region(monkeypatch):
    import musicops_bridge as mb
    with pytest.raises(mb.MusicOpsError):
        mb.fetch_apple_chart_song_albums('cn', 10)


# ── 2. Apple 热歌所属专辑榜：原生委托与优雅回退 ─────────────────────────────
def test_process_apple_song_chart_delegates_to_native_when_supported(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'owners.json')
    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    calls = []

    def fake_v1(path, payload=None, **kw):
        calls.append((path, payload))
        if path == '/v1/subscriptions/apple-music-charts':
            return {'ok': True, 'subscription': {'id': 'am-native-songs-1', 'name': 'Apple 热歌专辑榜'}}
        raise AssertionError('unexpected ' + path)

    monkeypatch.setattr(mb, '_v1', fake_v1)
    res = mb.process_apple_chart('jp', top=50, subscribe=True, tg_id=42, chart_kind='songs')
    assert res['native'] is True
    assert res['playlist_id'] == 'am-native-songs-1'
    assert res['subscribed'] is True
    assert calls[0][0] == '/v1/subscriptions/apple-music-charts'
    assert calls[0][1]['chart_kind'] == 'songs'
    assert calls[0][1]['region'] == 'jp' and calls[0][1]['top'] == 50
    owners = json.loads((tmp_path / 'owners.json').read_text(encoding='utf-8'))
    assert owners.get('am-native-songs-1') == [42]


def test_process_apple_song_chart_falls_back_to_local_and_checks(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'owners.json')
    monkeypatch.setattr(mb, 'ALBUM_SUBS_FILE', tmp_path / 'album-subs.json')
    monkeypatch.setattr(mb, 'ARTIST_MB_SUBS_FILE', tmp_path / 'artist-subs.json')

    def fake_v1(path, payload=None, **kw):
        if path == '/v1/subscriptions/apple-music-charts':
            raise mb.MusicOpsError('MusicOps 返回错误：HTTP 404')
        return {'ok': True}

    monkeypatch.setattr(mb, '_v1', fake_v1)
    current = {'rows': [
        {'artist': 'A', 'album': 'Alb 1'},
        {'artist': 'B', 'album': 'Alb 2'},
    ]}
    monkeypatch.setattr(mb, 'fetch_apple_chart_song_albums', lambda region, top: list(current['rows']))
    saved = []
    monkeypatch.setattr(mb, '_save_and_enqueue_lines', lambda name, lines, plat, **kw: saved.append((name, lines)) or {'playlist_id': 'pl-songs-1'})

    res = mb.process_apple_chart('us', top=10, subscribe=True, tg_id=77, chart_kind='songs')
    assert res['playlist_id'] == 'applechart-us-songs'
    assert res['subscribed'] is True and res.get('native') is None
    assert saved[-1][1] == ['A - Alb 1', 'B - Alb 2']
    rows = mb._load_chart_subs()
    assert rows[0]['id'] == 'applechart-us-songs' and rows[0]['chart_kind'] == 'songs'
    listed = mb.list_subscriptions()
    assert any(r['playlist_id'] == 'applechart-us-songs' and '热门歌曲所属专辑' in r['name'] for r in listed)

    chk = mb.check_subscription('applechart-us-songs')
    assert chk['ok'] is True and chk['queued'] == 0
    current['rows'].append({'artist': 'C', 'album': 'Alb 3'})
    chk2 = mb.check_subscription('applechart-us-songs')
    assert chk2['queued'] == 1 and saved[-1][1] == ['C - Alb 3']


# ── 3. 网易云热歌榜规范化调用 ───────────────────────────────────────────────
def test_process_netease_hot_chart_calls_process_playlist(monkeypatch):
    import musicops_bridge as mb

    captured = {}

    def fake_process_playlist(url, **kw):
        captured['url'] = url
        captured.update(kw)
        return {'playlist_id': 'netease-hot-pl', 'queued': 100, 'subscribed': kw.get('subscribe')}

    monkeypatch.setattr(mb, 'process_playlist', fake_process_playlist)
    res = mb.process_netease_hot_chart(subscribe=True, complete_album=True, tg_id=42)
    assert res['playlist_id'] == 'netease-hot-pl'
    assert captured['url'] == 'https://music.163.com/playlist?id=3778678'
    assert captured['subscribe'] is True
    assert captured['platform'] == 'netease'
    assert captured['interval_hours'] == 24
    assert captured['complete_album'] is True
    assert captured['tg_id'] == 42


# ── 4. account_extras 分发：songs / netease ─────────────────────────────────
def test_account_extras_chart_dispatch(monkeypatch):
    import account_extras as ae
    import musicops_bridge as mb

    apple = {}
    monkeypatch.setattr(mb, 'process_apple_chart', lambda region, **kw: apple.update(region=region, **kw) or {'playlist_id': 'applechart-jp-songs', 'queued': 50})
    hot = {}
    monkeypatch.setattr(mb, 'process_netease_hot_chart', lambda **kw: hot.update(kw) or {'playlist_id': 'netease-hot', 'queued': 100})
    monkeypatch.setattr(mb, 'record_sub_owner', lambda *a, **k: None)
    svc = types.SimpleNamespace(config={}, status=lambda tg, validate=False: {'navi': {'bound': True}})

    out = ae.dispatch(svc, 42, 'musicops_sub', {'op': 'add_chart', 'region': 'jp', 'top': 50, 'subscribe': True, 'chart_kind': 'songs'})
    assert out['kind'] == 'chart'
    assert apple['region'] == 'jp' and apple['chart_kind'] == 'songs' and apple['top'] == 50

    out2 = ae.dispatch(svc, 42, 'musicops_sub', {'op': 'add_chart', 'region': 'netease', 'subscribe': True})
    assert out2['kind'] == 'hot_chart'
    assert hot['subscribe'] is True and hot['complete_album'] is True and hot['tg_id'] == 42

    hot.clear()
    out3 = ae.dispatch(svc, 42, 'musicops_sub', {'op': 'add_hot_chart', 'subscribe': False, 'complete_album': False})
    assert out3['kind'] == 'hot_chart'
    assert hot['subscribe'] is False and hot['complete_album'] is False


# ── 5. /sub chart 命令解析、回调路由与菜单按钮 ───────────────────────────────
def test_bot_sub_chart_commands_and_callbacks(tmp_path):
    calls = []

    def responder(uid, action, data):
        if action == 'musicops_sub' and data.get('op') == 'add_chart':
            calls.append(dict(data))
            if data.get('region') == 'netease':
                return {'ok': True, 'added': {'playlist_id': 'netease-hot', 'name': '网易云音乐热歌榜', 'queued': 100, 'track_count': 100, 'subscribed': bool(data.get('subscribe'))}}
            kind = data.get('chart_kind') or 'albums'
            pid = f"applechart-{data.get('region')}{'-songs' if kind == 'songs' else ''}"
            return {'ok': True, 'added': {'playlist_id': pid, 'name': 'chart', 'queued': int(data.get('top') or 25), 'subscribed': bool(data.get('subscribe'))}}
        if action == 'musicops_sub' and data.get('op') == 'list':
            return {'ok': True, 'subscriptions': []}
        return {'ok': True}

    ui, ba, sent = _make_ui(tmp_path, responder)

    ui.handle_sub_command(42, 'chart us songs')
    assert calls[-1]['region'] == 'us' and calls[-1]['chart_kind'] == 'songs'
    assert calls[-1]['top'] == 50 and calls[-1]['subscribe'] is True
    assert '美区' in sent[-1][1] and '热门歌曲所属专辑' in sent[-1][1] and 'Top 50' in sent[-1][1]

    ui.handle_sub_command(42, 'chart jp songs 15')
    assert calls[-1]['region'] == 'jp' and calls[-1]['chart_kind'] == 'songs'
    assert calls[-1]['top'] == 15 and calls[-1]['subscribe'] is True
    assert '日区' in sent[-1][1] and 'Top 15' in sent[-1][1]

    ui.handle_sub_command(42, 'once chart us songs')
    assert calls[-1]['region'] == 'us' and calls[-1]['chart_kind'] == 'songs'
    assert calls[-1]['subscribe'] is False

    ui.handle_sub_command(42, 'chart us')
    assert calls[-1]['region'] == 'us' and calls[-1]['chart_kind'] == 'albums' and calls[-1]['top'] == 25

    ui.handle_sub_command(42, 'chart netease')
    assert calls[-1]['region'] == 'netease' and calls[-1]['subscribe'] is True
    assert '网易云音乐热歌榜' in sent[-1][1]

    ui.handle_sub_command(42, 'chart 热歌榜')
    assert calls[-1]['region'] == 'netease'

    ui.handle_callback({'from': {'id': 42}, 'data': 'acct:sub:chart:us:songs'})
    assert calls[-1]['region'] == 'us' and calls[-1]['chart_kind'] == 'songs' and calls[-1]['subscribe'] is True

    ui.handle_callback({'from': {'id': 42}, 'data': 'acct:sub:chart:jp:songs'})
    assert calls[-1]['region'] == 'jp' and calls[-1]['chart_kind'] == 'songs'

    ui.handle_callback({'from': {'id': 42}, 'data': 'acct:sub:chart:netease'})
    assert calls[-1]['region'] == 'netease' and calls[-1]['subscribe'] is True

    # 订阅菜单与排行榜子菜单均提供 5 个一键快捷按钮
    expected_cbs = {
        'acct:sub:chart:us',
        'acct:sub:chart:jp',
        'acct:sub:chart:us:songs',
        'acct:sub:chart:jp:songs',
        'acct:sub:chart:netease',
    }
    ui.render_subscriptions(42)
    flat = [b for row in (sent[-1][2] or []) for b in row]
    assert expected_cbs.issubset({b.get('callback_data') for b in flat})

    ui.handle_callback({'from': {'id': 42}, 'data': 'acct:sub:charts'})
    flat2 = [b for row in (sent[-1][2] or []) for b in row]
    assert expected_cbs.issubset({b.get('callback_data') for b in flat2})
