"""离线验证 Apple Music 公开歌单解析、/merge 合并逻辑与 Bot 参数解析。"""
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for p in (str(ROOT), str(INTEGRATIONS)):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None)

import bot_accounts
import playlist_import as pi


AM_HTML = '''<html><body>
<script id="serialized-server-data">
{"data":[{"data":{"sections":[
  {"kind":"containerDetailHeaderLockup","items":[{"title":"Mock Mix","trackCount":2}]},
  {"kind":"trackLockup","items":[
    {"title":"Song A","artistName":"Artist A","duration":201000,
     "tertiaryLinks":[{"title":"Album A"}]},
    {"title":"Song B","subtitleLinks":[{"title":"Artist B"}],
     "duration":185000,"tertiaryLinks":[{"title":"Album B"}]}
  ]}
]}}]}
</script></body></html>'''


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body.encode('utf-8')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return 'https://music.apple.com/cn/playlist/mock/pl.123'


def test_fetch_applemusic_parses_serialized_server_data(monkeypatch):
    seen = {}

    class _Opener:
        def open(self, request, timeout=None):
            seen['url'] = request.full_url
            return _FakeResponse(AM_HTML)

    monkeypatch.setattr(pi, '_applemusic_safe_url', lambda url: True)
    monkeypatch.setattr(pi.urllib.request, 'build_opener', lambda *a, **k: _Opener())

    result = pi.fetch_applemusic('https://music.apple.com/cn/playlist/favourite-songs/pl.123')
    assert seen['url'].startswith('https://music.apple.com/')
    assert result['platform'] == 'applemusic'
    assert result['source_id'] == 'pl.123'
    assert result['name'] == 'Mock Mix'
    assert result['declared'] == 2
    assert result['complete'] is True
    assert result['tracks'] == [
        {'title': 'Song A', 'artist': 'Artist A', 'album': 'Album A', 'duration': 201.0},
        {'title': 'Song B', 'artist': 'Artist B', 'album': 'Album B', 'duration': 185.0},
    ]


def test_fetch_applemusic_rejects_non_public_url(monkeypatch):
    monkeypatch.setattr(pi, '_applemusic_safe_url', lambda url: False)
    with pytest.raises(pi.AccountError) as exc:
        pi.fetch_applemusic('https://music.apple.com/cn/playlist/x/pl.1')
    assert exc.value.code == 'invalid_link'


class _FakeNavClient:
    def __init__(self):
        self.calls = []

    def call(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == 'getPlaylists':
            return {'playlists': {'playlist': []}}
        if action == 'createPlaylist':
            return {'playlist': {'id': 'pl-new', 'name': kwargs.get('name')}}
        if action == 'updatePlaylist':
            return {'ok': True}
        return {}


def test_merge_playlists_stage_preserves_order_and_dedupes_by_song_id(monkeypatch):
    client = _FakeNavClient()
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)

    remotes = {
        'https://music.163.com/playlist?id=1': {
            'name': 'One',
            'tracks': [{'title': 'A'}, {'title': 'B'}],
        },
        'https://music.163.com/playlist?id=2': {
            'name': 'Two',
            'tracks': [{'title': 'B'}, {'title': 'C'}],
        },
    }
    monkeypatch.setattr(pi, '_fetch_remote_playlist', lambda url, error_holder=None: (None, 'local', remotes[url]))
    song_map = {'A': '101', 'B': '102', 'C': '103'}
    monkeypatch.setattr(pi, 'search_one', lambda client, track: {'id': song_map[track['title']]})

    result = pi.merge_playlists_stage(None, 1, '我的合并', list(remotes))
    assert result['ok'] is True
    assert result['added_count'] == 3
    assert result['skipped_dup_count'] == 1
    assert result['total_count'] == 3
    create = next(kw for action, kw in client.calls if action == 'createPlaylist')
    assert create['name'] == '我的合并'
    assert create['songId'] == ['101', '102', '103']


def test_parse_merge_command_modes():
    guide = bot_accounts.parse_merge_command('')
    assert guide == {'mode': 'guide', 'name': '', 'sources': []}
    explicit = bot_accounts.parse_merge_command('Favs | https://a.example/pl/1 | 歌单A')
    assert explicit['mode'] == 'merge'
    assert explicit['name'] == 'Favs'
    assert explicit['sources'] == ['https://a.example/pl/1', '歌单A']
    default = bot_accounts.parse_merge_command('https://a.example/pl/1 https://b.example/pl/2', now=0)
    assert default['name'].startswith('合并歌单 ')
    assert default['sources'] == ['https://a.example/pl/1', 'https://b.example/pl/2']


class _FakeState:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None, allow_expired=False):
        return self.data.get(key, default)

    def put(self, key, value, ttl=0):
        self.data[key] = value

    def remove(self, key):
        self.data.pop(key, None)

    def claim_once(self, key, ttl=86400):
        if key in self.data:
            return False
        self.data[key] = True
        return True


class _FakeBotClient:
    def __init__(self, result):
        self.calls = []
        self.result = result

    def call(self, uid, action, **data):
        self.calls.append((uid, action, data))
        return self.result


def _make_ui(client):
    sent = []
    ui = bot_accounts.AccountUI(
        lambda chat_id, text, keyboard=None: sent.append((chat_id, text, keyboard)),
        lambda *a, **k: None,
        'music_bot',
        'legacy help',
        state=_FakeState(),
        client=client,
    )
    return ui, sent


def test_bot_merge_quick_mode_calls_merge_stage():
    client = _FakeBotClient({
        'ok': True, 'name': '新歌单', 'source_count': 2, 'added_count': 3,
        'skipped_dup_count': 1, 'missing_count': 0, 'total_count': 3, 'sources': [],
    })
    ui, sent = _make_ui(client)
    handled = ui.handle_message({
        'text': '/merge 新歌单 | https://music.apple.com/cn/playlist/x/pl.1 | https://music.163.com/playlist?id=2',
        'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
    })
    assert handled is True
    assert client.calls[-1][1] == 'playlist_import'
    payload = client.calls[-1][2]
    assert payload['stage'] == 'merge'
    assert payload['name'] == '新歌单'
    assert payload['sources'] == ['https://music.apple.com/cn/playlist/x/pl.1', 'https://music.163.com/playlist?id=2']
    assert '已合并歌单' in sent[-1][1]


def test_bot_merge_guide_lists_navidrome_playlists():
    client = _FakeBotClient({
        'ok': True,
        'playlists': [{'id': 'p1', 'name': '我的收藏', 'song_count': 12}],
    })
    ui, sent = _make_ui(client)
    handled = ui.handle_message({
        'text': '/合并',
        'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
    })
    assert handled is True
    assert not client.calls
    keyboard = sent[-1][2]
    labels = [btn.get('text', '') for row in keyboard for btn in row]
    assert '📂 合并我的已有歌单' in labels and '🌐 在线歌单 + 本地歌单合并' in labels
    text = sent[-1][1]
    assert '合并歌单' in text and '/merge' in text


AM_HTML_RELATED = '''<html><body>
<script id="serialized-server-data">
{"data":[{"data":{"sections":[
  {"kind":"containerDetailHeaderLockup","items":[{"id":"pl.rel","title":"Main Mix","trackCount":1}]},
  {"kind":"trackLockup","items":[
    {"id":"s1","type":"song","title":"Only Main Song","artistName":"",
     "subtitleLinks":{"title":"Main Artist"},
     "tertiaryLinks":{"title":"Main Album"},"duration":"201000"},
    {"id":"pl.related-hit","type":"playlist","title":"Related Playlist Hit","artistName":"Other"}
  ]},
  {"kind":"shelf","items":[]},
  {"kind":"trackLockup","items":[
    {"id":"s2","type":"song","title":"Related Recommendation","artistName":"Other","duration":180000}
  ]}
]}}]}
</script></body></html>'''


def test_fetch_applemusic_ignores_related_sections_and_handles_link_dicts(monkeypatch):
    class _Opener:
        def open(self, request, timeout=None):
            return _FakeResponse(AM_HTML_RELATED)

    monkeypatch.setattr(pi, '_applemusic_safe_url', lambda url: True)
    monkeypatch.setattr(pi.urllib.request, 'build_opener', lambda *a, **k: _Opener())
    result = pi.fetch_applemusic('https://music.apple.com/us/playlist/main/pl.rel?l=zh-Hans-CN')
    assert result['name'] == 'Main Mix'
    assert result['declared'] == 1
    assert result['complete'] is True
    assert result['tracks'] == [
        {'title': 'Only Main Song', 'artist': 'Main Artist', 'album': 'Main Album', 'duration': 201.0},
    ]
    assert all('Related' not in track['title'] for track in result['tracks'])


def test_apple_music_urls_preserved_for_sub_and_sync():
    client = _FakeBotClient({'ok': True})
    ui, sent = _make_ui(client)
    with_query = 'https://music.apple.com/us/playlist/my-mix/pl.u-abc?l=zh-Hans-CN'
    no_slug = 'https://music.apple.com/jp/playlist/pl.xyz'
    assert ui.playlist_link(with_query) == with_query
    assert ui.playlist_link('music.apple.com/jp/playlist/pl.xyz?l=zh-Hans-CN') == 'https://music.apple.com/jp/playlist/pl.xyz?l=zh-Hans-CN'
    assert ui.playlist_link('（https://music.apple.com/us/playlist/x/pl.1?l=zh-Hans-CN）') == 'https://music.apple.com/us/playlist/x/pl.1?l=zh-Hans-CN'
    assert ui._normalize_playlist_import_url(with_query) == with_query
    assert ui._normalize_playlist_import_url(no_slug) == no_slug
    assert pi.platform_of(with_query) == 'applemusic'
    assert pi.platform_of(no_slug) == 'applemusic'
    assert pi._extract_source_id_from_import_url(with_query) == 'pl.u-abc'
    assert pi._extract_source_id_from_import_url(no_slug + '/') == 'pl.xyz'

    # 不带协议头的 Apple Music 链接也应进入歌单订阅流程，而不是歌手检索
    handled = ui.handle_message({
        'text': '/sub music.apple.com/jp/playlist/pl.xyz?l=zh-Hans-CN',
        'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
    })
    assert handled is True
    assert not client.calls
    assert any(k.startswith('pl-scope:') for k in ui.state.data)
    assert '选择下载范围' in sent[-1][1]


def test_apple_music_legacy_itunes_host_is_supported():
    assert pi.platform_of('https://itunes.apple.com/us/playlist/pl.legacy') == 'applemusic'
    assert pi._extract_source_id_from_import_url('https://itunes.apple.com/us/playlist/pl.legacy?l=zh-Hans-CN') == 'pl.legacy'
    assert bot_accounts.AccountUI.playlist_link(bot_accounts.AccountUI, 'https://itunes.apple.com/us/playlist/pl.legacy?l=zh-Hans-CN') == 'https://itunes.apple.com/us/playlist/pl.legacy?l=zh-Hans-CN'


def test_apple_music_local_incomplete_result_falls_back_to_musicops(monkeypatch):
    local = {
        'platform': 'applemusic', 'source_id': 'pl.1', 'name': 'Local',
        'tracks': [{'title': 'A', 'artist': 'X', 'album': 'Y'}],
        'declared': 2, 'complete': False, 'incomplete': True, 'reason': 'incomplete',
    }
    remote = {
        'platform': 'applemusic', 'source_id': 'pl.1', 'name': 'Remote',
        'tracks': [{'title': 'A', 'artist': 'X', 'album': 'Y'}, {'title': 'B', 'artist': 'X', 'album': 'Y'}],
        'declared': 2, 'complete': True, 'incomplete': False, 'reason': '',
    }
    monkeypatch.setattr(pi, 'fetch_applemusic', lambda url: local)
    monkeypatch.setattr(pi, 'parse_via_musicops', lambda url, platform, error_holder=None: remote)
    platform, origin, playlist = pi._fetch_remote_playlist('https://music.apple.com/us/playlist/x/pl.1')
    assert (platform, origin) == ('applemusic', 'musicops')
    assert playlist is remote and len(playlist['tracks']) == 2


def test_apple_music_incomplete_local_is_kept_when_musicops_is_worse(monkeypatch):
    local = {
        'platform': 'applemusic', 'source_id': 'pl.1', 'name': 'Local',
        'tracks': [{'title': 'A', 'artist': 'X', 'album': 'Y'}],
        'declared': 2, 'complete': False, 'incomplete': True, 'reason': 'incomplete',
    }
    remote = {
        'platform': 'applemusic', 'source_id': 'pl.1', 'name': 'Remote',
        'tracks': [], 'declared': 2, 'complete': False, 'incomplete': True, 'reason': 'worse',
    }
    monkeypatch.setattr(pi, 'fetch_applemusic', lambda url: local)
    monkeypatch.setattr(pi, 'parse_via_musicops', lambda url, platform, error_holder=None: remote)
    platform, origin, playlist = pi._fetch_remote_playlist('https://music.apple.com/us/playlist/x/pl.1')
    assert (platform, origin) == ('applemusic', 'local')
    assert playlist is local


def test_apple_music_playlist_id_is_extracted_from_path_segment_only():
    url = 'https://music.apple.com/us/playlist/some-pl.foo/pl.real?l=zh-Hans-CN'
    assert pi._extract_apple_playlist_id(url) == 'pl.real'
    assert pi._extract_apple_playlist_id('music.apple.com/jp/playlist/pl.no-slug?l=zh-Hans-CN') == 'pl.no-slug'
    assert pi._extract_apple_playlist_id('https://music.apple.com/us/playlist/pl.legacy-id.') == 'pl.legacy-id'
