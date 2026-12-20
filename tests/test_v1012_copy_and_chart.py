"""v1.0.12 文案精简、搜索展示增强、Apple 排行榜订阅与歌单后台回填回归测试。"""
import sys
import time
import types
from pathlib import Path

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


# ── 1. 排行消息末尾不再有冗长口径说明 ─────────────────────────────────────
def test_daily_report_has_no_trailing_methodology_paragraph():
    from integrations.activity import report_text

    rows = [
        {'uid': 1, 'kind': 'play', 'source': 'nav', 'seconds': 600, 'count': 2, 'at': 1_700_000_000, 'artist': 'A'},
    ]
    text = report_text(rows, {1: '小明'}, 1_700_000_000, 1_700_086_400)
    assert '口径' not in text
    assert 'Music日报' not in text
    assert '两端听歌时长' in text
    assert text.rstrip().endswith('次') or text.rstrip().endswith('分钟')


# ── 2. 搜索候选展示：兼容新字段与旧字段 ───────────────────────────────────
def test_artist_candidates_show_new_distinguishing_fields(tmp_path):
    cands = [
        {'id': 'a1', 'name': '林俊杰', 'country': 'TW', 'album_count': 15,
         'representative_tracks': ['江南', '修炼爱情'], 'disambiguation': '华语流行'},
        {'id': 'a2', 'name': '林俊杰', 'country': 'CN', 'album_size': 3,
         'top_tracks': [{'title': '旧字段代表作'}], 'disambiguation': '其他同名歌手'},
    ]

    def responder(uid, action, data):
        if data.get('op') == 'search_artist':
            return {'ok': True, 'candidates': cands}
        return {'ok': True}

    ui, ba, sent = _make_ui(tmp_path, responder)
    ui.do_sub_artist_flow(42, '林俊杰', subscribe=True)
    text = sent[-1][1]
    assert '15 张专辑' in text
    assert '代表作：江南' in text
    assert 'TW' in text
    assert '3 张专辑' in text
    assert '旧字段代表作' in text
    assert 'ID <code>' not in text  # 不再向用户暴露内部 ID


def test_album_candidates_show_year_tracks_and_sample(tmp_path):
    cands = [
        {'mbid': 'm1', 'artist': '周杰伦', 'album': '叶惠美', 'year': '2003',
         'track_count': 11, 'country': 'TW', 'release_type': 'Album',
         'sample_tracks': ['以父之名', '晴天']},
        {'mbid': 'm2', 'artist': '周杰伦', 'album': '叶惠美', 'year': '2003', 'track_count': 0},
    ]

    def responder(uid, action, data):
        if data.get('op') == 'search_album':
            return {'ok': True, 'candidates': cands}
        return {'ok': True}

    ui, ba, sent = _make_ui(tmp_path, responder)
    ui.do_sub_album_flow(42, '周杰伦 - 叶惠美', subscribe=True)
    text = sent[-1][1]
    assert '11 首' in text
    assert '曲目：以父之名' in text
    assert 'MusicBrainz 目录' not in text
    kb = sent[-1][2]
    flat = [b for row in kb for b in row]
    assert any('直接' in b.get('text', '') for b in flat)
    assert all('按原词' not in b.get('text', '') for b in flat)


def test_track_candidates_show_duration_and_region(tmp_path):
    ui, ba, sent = _make_ui(tmp_path, lambda *a: {'ok': True})
    ui.state.put('flow:42', {'step': 'once_track', 'until': time.time() + 600})
    cands = [
        {'artist': '陈奕迅', 'title': '十年', 'album': '黑白灰', 'year': '2003',
         'duration': 205000, 'country': 'HK'},
        {'artist': '陈奕迅', 'title': '十年 (Live)', 'album': '现场', 'year': '2005'},
    ]

    class Client:
        def call(self, uid, action, **data):
            if data.get('op') == 'search_track':
                return {'ok': True, 'tracks': cands}
            return {'ok': True}

    ui.client = Client()
    ui.handle_message({'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}, 'text': '陈奕迅 十年'})
    text = sent[-1][1]
    assert '3:25' in text
    assert 'HK' in text
    assert '十年 (Live)' in text


# ── 3. Apple Music 美/日区排行榜订阅 ───────────────────────────────────────
def test_apple_chart_bridge_fetch_and_subscribe(monkeypatch, tmp_path):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    monkeypatch.setattr(mb, 'ALBUM_SUBS_FILE', tmp_path / 'album-subs.json')
    monkeypatch.setattr(mb, 'ARTIST_MB_SUBS_FILE', tmp_path / 'artist-subs.json')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'owners.json')
    seen_urls = []

    class _Resp:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            import json
            return json.dumps(self.payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_safe_urlopen(url, **kw):
        seen_urls.append(url)
        return _Resp({'feed': {'results': [
            {'rank': 1, 'name': 'Album A', 'artistName': 'Artist A'},
            {'rank': 2, 'name': 'Album B', 'artistName': 'Artist B'},
        ]}})

    monkeypatch.setattr(mb, '_safe_urlopen', fake_safe_urlopen)
    saved_calls = []
    monkeypatch.setattr(mb, '_save_and_enqueue_lines', lambda name, lines, plat, **kw: saved_calls.append((name, lines, plat)) or {'playlist_id': 'pl-chart'})

    albums = mb.fetch_apple_chart_albums('jp', 10)
    assert albums[0] == {'position': 1, 'album': 'Album A', 'artist': 'Artist A'}
    assert '/jp/music/most-played/10/albums.json' in seen_urls[-1]

    monkeypatch.setattr(mb, '_v1', lambda *a, **k: {'subscriptions': []})
    res = mb.process_apple_chart('us', top=10, subscribe=True, tg_id=42)
    assert res['subscribed'] is True
    assert res['playlist_id'] == 'applechart-us'
    assert saved_calls[-1][1] == ['Artist A - Album A', 'Artist B - Album B']
    rows = mb._load_chart_subs()
    assert rows and rows[0]['region'] == 'us' and rows[0]['top'] == 10

    listed = mb.list_subscriptions()
    assert any(r['platform'] == 'apple_chart' and '美区' in r['name'] for r in listed)

    # 第二次检查：榜单未变化则新增为 0
    chk = mb.check_subscription('applechart-us')
    assert chk['ok'] is True and chk['queued'] == 0

    # 新进榜专辑会被提交入库
    monkeypatch.setattr(mb, '_safe_urlopen', lambda url, **kw: _Resp({'feed': {'results': [
        {'rank': 1, 'name': 'Album A', 'artistName': 'Artist A'},
        {'rank': 3, 'name': 'Album C', 'artistName': 'Artist C'},
    ]}}))
    chk2 = mb.check_subscription('applechart-us')
    assert chk2['queued'] == 1
    assert saved_calls[-1][1] == ['Artist C - Album C']


def test_apple_chart_invalid_region_rejected(monkeypatch):
    import musicops_bridge as mb
    try:
        mb.fetch_apple_chart_albums('cn')
        assert False, 'should reject'
    except mb.MusicOpsError as e:
        assert '美区' in str(e) and '日区' in str(e)


def test_apple_chart_bot_flow_and_command(tmp_path):
    calls = []

    def responder(uid, action, data):
        if action == 'musicops_sub' and data.get('op') == 'add_chart':
            calls.append(data)
            return {'ok': True, 'added': {'playlist_id': 'applechart-' + str(data.get('region')), 'name': 'Apple Music 排行榜', 'queued': int(data.get('top') or 25), 'subscribed': bool(data.get('subscribe'))}}
        return {'ok': True}

    ui, ba, sent = _make_ui(tmp_path, responder)
    ui.handle_sub_command(42, 'chart 日区 20')
    text = sent[-1][1]
    assert '日区' in text and 'Top 20' in text
    assert calls[-1]['region'] == 'jp' and calls[-1]['top'] == 20

    ui.handle_sub_command(42, 'once chart 美')
    assert calls[-1]['region'] == 'us' and calls[-1]['subscribe'] is False

    ui.handle_callback({'from': {'id': 42}, 'data': 'acct:sub:chart:jp'})
    assert calls[-1]['region'] == 'jp' and calls[-1]['subscribe'] is True


def test_apple_chart_op_via_account_extras(monkeypatch):
    import account_extras as ae
    import musicops_bridge as mb

    captured = {}
    monkeypatch.setattr(mb, 'process_apple_chart', lambda region, **kw: captured.update(region=region, **kw) or {'playlist_id': 'applechart-us', 'queued': 25})
    monkeypatch.setattr(mb, 'record_sub_owner', lambda *a, **k: None)
    svc = types.SimpleNamespace(config={}, status=lambda tg, validate=False: {'navi': {'bound': True}})
    out = ae.dispatch(svc, 42, 'musicops_sub', {'op': 'add_chart', 'region': 'us', 'top': 15, 'subscribe': True})
    assert out['kind'] == 'chart'
    assert captured['region'] == 'us' and captured['top'] == 15


# ── 4. 歌单后台入库按原位自动回填 ─────────────────────────────────────────
def test_backfill_once_record_removed_after_all_matched(tmp_path, monkeypatch):
    import json
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    pi.register_sync_stage(svc, 42, 'u1', 'https://music.163.com/playlist?id=1', playlist_id='pl1', name='P', nav_pl_id='nav1', backfill_once=True)
    monkeypatch.setattr(pi, '_sync_single_subscription', lambda service, rec: {
        'status': 'ok', 'nav_pl_id': 'nav1', 'name': 'P', 'remote_count': 1,
        'added': 1, 'reordered': False, 'nav_count': 1, 'missing_after': 0,
    })
    summary = pi.sync_subscribed_playlists(svc)
    assert summary['checked'] == 1 and summary['updated'] == 1
    store = json.loads(pi.sub_sync_store_path(svc).read_text(encoding='utf-8'))
    assert store.get('items') == {}

    # 仍有缺失时保留记录以便下轮继续按原位回填
    pi.register_sync_stage(svc, 42, 'u1', 'https://music.163.com/playlist?id=2', playlist_id='pl2', name='P2', nav_pl_id='nav2', backfill_once=True)
    monkeypatch.setattr(pi, '_sync_single_subscription', lambda service, rec: {
        'status': 'ok', 'nav_pl_id': 'nav2', 'name': 'P2', 'remote_count': 2,
        'added': 1, 'reordered': False, 'nav_count': 1, 'missing_after': 1,
    })
    pi.sync_subscribed_playlists(svc)
    store = json.loads(pi.sub_sync_store_path(svc).read_text(encoding='utf-8'))
    assert len(store['items']) == 1
    assert list(store['items'].values())[0]['backfill_once'] is True


def test_sync_single_subscription_exposes_missing_after_field():
    from pathlib import Path as _P
    src = (_P(__file__).resolve().parent.parent / 'integrations' / 'playlist_import.py').read_text(encoding='utf-8')
    assert "'missing_after': missing_after" in src


def test_register_sync_backfill_once_flag(tmp_path):
    import playlist_import as pi

    svc = types.SimpleNamespace(config={'state_dir': str(tmp_path)})
    res = pi.register_sync_stage(svc, 42, 'u1', 'https://music.163.com/playlist?id=1', playlist_id='pl1', name='P', nav_pl_id='nav1', backfill_once=True)
    assert res['item'].get('backfill_once') is True

    path = pi.sub_sync_store_path(svc)
    import json
    store = json.loads(path.read_text(encoding='utf-8'))
    rec = list(store['items'].values())[0]
    assert rec['backfill_once'] is True and rec['nav_pl_id'] == 'nav1'


def test_bot_playlist_messages_mention_auto_backfill(tmp_path):
    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            if action == 'playlist_import' and data.get('stage') == 'apply':
                return {'ok': True, 'name': '我的歌单', 'count': 10, 'mode': 'new', 'auto_queued_missing': 3}
            if action == 'playlist_import' and data.get('stage') == 'ingest':
                return {'ok': True, 'submitted': 3}
            return {'ok': True}

    import bot_accounts as ba
    ui = ba.AccountUI(lambda uid, text, **kw: sent.append(text) or {'ok': True}, lambda *a, **k: None,
                      'testbot', 'help', state=ba.State(filename=str(tmp_path / 's.sqlite')), client=DummyClient())
    ui.apply_import(42, 'k', 'new')
    combined = '\n'.join(sent)
    assert '按原顺序加入歌单' in combined
    assert 'MusicOps' not in combined
    sent.clear()
    ui.apply_import(42, 'k', 'ingest')
    assert '按原顺序加入歌单' in '\n'.join(sent)


# ── 5. 文案精简回归 ───────────────────────────────────────────────────────
def test_user_messages_do_not_expose_internal_pipeline(tmp_path):
    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            return {'ok': True, 'added': {'name': 'X', 'playlist_id': 'pl-1', 'queued': 2, 'subscribed': True}}

    import bot_accounts as ba
    ui = ba.AccountUI(lambda uid, text, **kw: sent.append(text) or {'ok': True}, lambda *a, **k: None,
                      'testbot', 'help', state=ba.State(filename=str(tmp_path / 's.sqlite')), client=DummyClient())
    ui.do_sub_add(42, 'playlist', 'https://music.163.com/playlist?id=1', subscribe=True)
    combined = '\n'.join(sent)
    assert 'Qobuz 优先' not in combined
    assert '刮削' not in combined
    assert '每批 200' not in combined
    assert '已提交入库' in combined
