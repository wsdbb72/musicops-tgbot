"""交互式 /merge 双模式与后端精准合并的回归测试。"""
import json
import sys
import threading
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

import bot_accounts as ba
import playlist_import as pi


class _State:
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


class _BotClient:
    def __init__(self, list_nav=None, merge_result=None):
        self.list_nav = list_nav or []
        self.merge_result = merge_result or {'ok': True, 'name': '合并结果', 'playlist_id': 'target',
                                             'source_count': 2, 'added_count': 2, 'skipped_dup_count': 0,
                                             'missing_count': 0, 'total_count': 2, 'sources': [],
                                             'missing_urls': [], 'plex_synced': False,
                                             'plex_sync_status': 'Plex 约每 5 分钟自动同步'}
        self.calls = []

    def call(self, uid, action, **data):
        self.calls.append((uid, action, data))
        if action == 'playlist_import' and data.get('stage') == 'list_nav':
            return {'ok': True, 'playlists': self.list_nav, 'count': len(self.list_nav)}
        if action == 'playlist_import' and data.get('stage') == 'merge':
            return self.merge_result
        return {'ok': True}


def _make_ui(client):
    sent = []
    ui = ba.AccountUI(
        lambda chat_id, text, keyboard=None: sent.append((chat_id, text, keyboard)),
        lambda *a, **k: None,
        'bot', '', state=_State(), client=client,
    )
    return ui, sent


def _callback(ui, data, uid=42):
    return ui.handle_callback({'id': 'cb', 'data': data, 'from': {'id': uid},
                               'message': {'chat': {'id': uid, 'type': 'private'}, 'message_id': 7}})


def _lists(n=4):
    return [{'id': f'p{i}', 'name': f'歌单{i}', 'song_count': i + 1} for i in range(n)]


def test_merge_menu_without_args():
    client = _BotClient()
    ui, sent = _make_ui(client)
    handled = ui.handle_message({'text': '/merge', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}})
    assert handled is True
    text, keyboard = sent[-1][1], sent[-1][2]
    labels = [btn.get('text', '') for row in keyboard for btn in row]
    assert '📂 合并我的已有歌单' in labels and '🌐 在线歌单 + 本地歌单合并' in labels
    data = [btn['callback_data'] for row in keyboard for btn in row]
    assert {'merge:mode:local', 'merge:mode:online', 'merge:cancel'} <= set(data)
    assert all(len(x.encode()) <= 64 for x in data)


def test_merge_command_line_compatibility():
    merge_result = {'ok': True, 'name': '新名', 'source_count': 2, 'added_count': 3,
                    'skipped_dup_count': 1, 'missing_count': 0, 'total_count': 3,
                    'sources': [], 'missing_urls': [], 'plex_synced': False,
                    'plex_sync_status': 'Plex 约每 5 分钟自动同步'}
    client = _BotClient(merge_result=merge_result)
    ui, sent = _make_ui(client)
    assert ui.handle_message({'text': '/merge 新名 | https://music.apple.com/us/playlist/x/pl.1 | https://music.163.com/playlist?id=2',
                              'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}) is True
    payload = client.calls[-1][2]
    assert payload['stage'] == 'merge' and payload['name'] == '新名'
    assert payload['sources'] == ['https://music.apple.com/us/playlist/x/pl.1', 'https://music.163.com/playlist?id=2']
    client.calls.clear()
    assert ui.handle_message({'text': '/merge https://music.163.com/playlist?id=1 https://music.163.com/playlist?id=2',
                              'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}) is True
    payload = client.calls[-1][2]
    assert payload['name'].startswith('合并歌单 ')
    assert payload['target_playlist_id'] == ''


def test_merge_local_select_toggle_page_target_and_new_name():
    client = _BotClient(list_nav=_lists(10), merge_result={'ok': True, 'name': '合并结果', 'playlist_id': 'p1',
                                                           'source_count': 1, 'added_count': 1,
                                                           'skipped_dup_count': 0, 'missing_count': 0,
                                                           'total_count': 2, 'sources': [],
                                                           'missing_urls': [], 'plex_synced': False,
                                                           'plex_sync_status': 'Plex 约每 5 分钟自动同步'})
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:local')
    assert ui.state.get('merge:42')['mode'] == 'local'
    _callback(ui, 'merge:page:1')
    text, keyboard = sent[-1][1], sent[-1][2]
    assert '第 2 页' in text
    assert any(btn.get('callback_data') == 'merge:toggle:8' for row in keyboard for btn in row)

    _callback(ui, 'merge:toggle:0')
    _callback(ui, 'merge:toggle:1')
    assert ui.state.get('merge:42')['selected'] == [0, 1]
    _callback(ui, 'merge:local_next')
    text, keyboard = sent[-1][1], sent[-1][2]
    assert '选择合并目标' in text
    assert any(btn.get('callback_data') == 'merge:target:1' for row in keyboard for btn in row)

    client.calls.clear()
    _callback(ui, 'merge:target:1')
    payload = client.calls[-1][2]
    assert payload['stage'] == 'merge'
    assert payload['target_playlist_id'] == 'p1'
    assert payload['sources'] == ['p0']

    _callback(ui, 'merge:mode:local')
    _callback(ui, 'merge:toggle:0')
    _callback(ui, 'merge:toggle:1')
    _callback(ui, 'merge:local_next')
    _callback(ui, 'merge:target:new')
    assert ui.state.get('flow:42')['step'] == 'merge_new_name'
    client.calls.clear()
    assert ui.handle_message({'text': '自定义合并名', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}) is True
    payload = client.calls[-1][2]
    assert payload['name'] == '自定义合并名'
    assert payload['target_playlist_id'] == ''
    assert payload['sources'] == ['p0', 'p1']


def test_merge_local_default_name_button():
    client = _BotClient(list_nav=_lists(2), merge_result={'ok': True, 'name': 'x', 'playlist_id': 'new',
                                                          'source_count': 2, 'added_count': 2,
                                                          'skipped_dup_count': 0, 'missing_count': 0,
                                                          'total_count': 2, 'sources': [], 'missing_urls': [],
                                                          'plex_synced': False, 'plex_sync_status': ''})
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:local')
    _callback(ui, 'merge:toggle:0')
    _callback(ui, 'merge:toggle:1')
    _callback(ui, 'merge:local_next')
    _callback(ui, 'merge:target:new')
    client.calls.clear()
    _callback(ui, 'merge:default_name')
    payload = client.calls[-1][2]
    assert payload['name'].startswith('合并歌单 ')
    assert payload['target_playlist_id'] == ''
    assert payload['sources'] == ['p0', 'p1']


def test_merge_online_append_and_new_with_missing_button():
    missing_result = {'ok': True, 'name': '歌单0', 'playlist_id': 'p0', 'source_count': 2,
                      'added_count': 1, 'skipped_dup_count': 0, 'missing_count': 1,
                      'total_count': 4, 'sources': [], 'missing_urls': ['https://music.163.com/playlist?id=9'],
                      'plex_synced': False, 'plex_sync_status': 'Plex 约每 5 分钟自动同步'}
    client = _BotClient(list_nav=_lists(2), merge_result=missing_result)
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:online')
    _callback(ui, 'merge:pick_local:0')
    assert ui.state.get('flow:42')['step'] == 'merge_online_url'
    handled = ui.handle_message({
        'text': 'music.apple.com/jp/playlist/pl.1?l=zh-Hans-CN https://music.163.com/playlist?id=2',
        'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
    })
    assert handled is True
    session = ui.state.get('merge:42')
    assert session['urls'] == ['https://music.apple.com/jp/playlist/pl.1?l=zh-Hans-CN',
                               'https://music.163.com/playlist?id=2']
    client.calls.clear()
    _callback(ui, 'merge:online_exec:append')
    payload = client.calls[-1][2]
    assert payload['target_playlist_id'] == 'p0'
    assert payload['sources'] == ['p0', 'https://music.apple.com/jp/playlist/pl.1?l=zh-Hans-CN',
                                  'https://music.163.com/playlist?id=2']
    assert 'Plex 约每 5 分钟自动同步' in sent[-1][1]
    data = [btn['callback_data'] for row in sent[-1][2] for btn in row]
    assert 'merge:sub_missing:0' in data

    ui.state.put('merge:42', {'mode': 'online', 'lists': _lists(2), 'local_idx': 0,
                              'urls': ['https://music.163.com/playlist?id=2']})
    _callback(ui, 'merge:online_exec:new')
    assert ui.state.get('flow:42')['step'] == 'merge_online_new_name'
    client.calls.clear()
    assert ui.handle_message({'text': '在线混合', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}) is True
    payload = client.calls[-1][2]
    assert payload['name'] == '在线混合'
    assert payload['target_playlist_id'] == ''
    assert payload['sources'] == ['p0', 'https://music.163.com/playlist?id=2']


def test_merge_missing_button_uses_once_flow():
    missing_result = {'ok': True, 'name': 'N', 'playlist_id': 'p', 'source_count': 1,
                      'added_count': 0, 'skipped_dup_count': 0, 'missing_count': 1,
                      'total_count': 1, 'sources': [],
                      'missing_urls': ['https://music.163.com/playlist?id=9'],
                      'plex_synced': False, 'plex_sync_status': ''}
    client = _BotClient(merge_result=missing_result)
    ui, sent = _make_ui(client)
    ui._render_merge_result(42, missing_result)
    assert ui.state.get('merge:missing:42') == ['https://music.163.com/playlist?id=9']
    client.calls.clear()
    _callback(ui, 'merge:sub_missing:0')
    assert not client.calls
    assert any(k.startswith('pl-scope:') for k in ui.state.data)


class _MergeNavClient:
    def __init__(self):
        self.calls = []

    def call(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == 'getPlaylists':
            return {'playlists': {'playlist': [
                {'id': 'p0', 'name': '本地A', 'songCount': 2},
                {'id': 'p1', 'name': '本地B', 'songCount': 1},
                {'id': 'other', 'name': '别人', 'songCount': 9},
            ]}}
        if action == 'getPlaylist':
            if kwargs.get('id') == 'p0':
                return {'playlist': {'id': 'p0', 'name': '本地A', 'entry': [{'id': 's1'}, {'id': 's2'}]}}
            return {'playlist': {'id': kwargs.get('id'), 'name': 'Other', 'entry': []}}
        if action in ('createPlaylist', 'updatePlaylist'):
            return {'playlist': {'id': kwargs.get('playlistId') or 'new-pl', 'name': kwargs.get('name')}, 'ok': True}
        return {}


def test_backend_target_playlist_id_append_and_skip_self():
    client = _MergeNavClient()
    calls = []
    monkeypatch_remote = {
        'https://music.163.com/playlist?id=2': {'name': '在线', 'tracks': [{'title': 'A'}, {'title': 'D'}]},
    }
    def fake_remote(url, error_holder=None):
        calls.append(url)
        return None, 'local', monkeypatch_remote[url]
    import pytest as _pytest
    original_client_for = pi.client_for
    pi.client_for = lambda service, uid: client
    original_fetch = pi._fetch_remote_playlist
    pi._fetch_remote_playlist = fake_remote
    original_search = pi.search_one
    pi.search_one = lambda client, track: {'id': {'A': 's1', 'D': 's3'}[track['title']]}
    try:
        result = pi.merge_playlists_stage(None, 'u1', '', ['p0', 'https://music.163.com/playlist?id=2'],
                                          target_playlist_id='p0')
    finally:
        pi.client_for = original_client_for
        pi._fetch_remote_playlist = original_fetch
        pi.search_one = original_search
    assert calls == ['https://music.163.com/playlist?id=2']
    assert result['playlist_id'] == 'p0'
    assert result['plex_synced'] is False
    assert result['plex_sync_status']
    assert result['missing_urls'] == []
    updates = [kw for action, kw in client.calls if action == 'updatePlaylist']
    assert any(kw.get('playlistId') == 'p0' and kw.get('songIdToAdd') == ['s3'] for kw in updates)


def test_backend_rejects_foreign_or_missing_target_playlist_id():
    client = _MergeNavClient()
    original_client_for = pi.client_for
    pi.client_for = lambda service, uid: client
    try:
        with pytest.raises(pi.AccountError) as exc:
            pi.merge_playlists_stage(None, 'u1', 'N', ['p0'], target_playlist_id='foreign')
        assert exc.value.code == 'not_found'
    finally:
        pi.client_for = original_client_for


def test_backend_normalizes_schemeless_and_punctuated_online_source():
    client = _MergeNavClient()
    calls = []

    def fake_remote(url, error_holder=None):
        calls.append(url)
        return None, 'local', {'name': 'Apple', 'tracks': [{'title': 'A'}]}

    original_client_for = pi.client_for
    original_fetch = pi._fetch_remote_playlist
    original_search = pi.search_one
    pi.client_for = lambda service, uid: client
    pi._fetch_remote_playlist = fake_remote
    pi.search_one = lambda client, track: {'id': 's1'}
    try:
        result = pi.merge_playlists_stage(
            None, 'u1', '新合并',
            ['music.apple.com/us/playlist/x/pl.1?l=zh-Hans-CN）'],
            target_playlist_id='',
        )
    finally:
        pi.client_for = original_client_for
        pi._fetch_remote_playlist = original_fetch
        pi.search_one = original_search
    assert calls == ['https://music.apple.com/us/playlist/x/pl.1?l=zh-Hans-CN']
    assert result['playlist_id'] == 'new-pl'


def test_playlist_import_merge_dispatch_passes_target_playlist_id(monkeypatch):
    seen = {}

    def fake_merge(service, uid, target_name, sources, target_playlist_id=''):
        seen.update({'uid': uid, 'name': target_name, 'sources': sources,
                     'target_playlist_id': target_playlist_id})
        return {'ok': True, 'name': target_name, 'playlist_id': target_playlist_id,
                'source_count': 1, 'added_count': 0, 'skipped_dup_count': 0,
                'missing_count': 0, 'total_count': 0, 'sources': [],
                'missing_urls': [], 'plex_synced': False, 'plex_sync_status': ''}

    monkeypatch.setattr(pi, 'merge_playlists_stage', fake_merge)
    service = types.SimpleNamespace(row=lambda tg: {'nav_id': 'u1'})
    result = pi.handle(service, 42, {
        'stage': 'merge', 'name': 'N', 'sources': ['p0'],
        'target_playlist_id': 'p0',
    })
    assert result['ok'] is True
    assert seen == {'uid': 'u1', 'name': 'N', 'sources': ['p0'], 'target_playlist_id': 'p0'}

def test_backend_returns_missing_online_urls():
    client = _MergeNavClient()
    calls = []

    def fake_remote(url, error_holder=None):
        calls.append(url)
        return None, 'local', {'name': '在线', 'tracks': [{'title': 'A'}, {'title': 'C'}]}

    original_client_for = pi.client_for
    original_fetch = pi._fetch_remote_playlist
    original_search = pi.search_one
    pi.client_for = lambda service, uid: client
    pi._fetch_remote_playlist = fake_remote
    pi.search_one = lambda client, track: {'id': 's1'} if track['title'] == 'A' else {}
    try:
        result = pi.merge_playlists_stage(
            None, 'u1', '', ['p0', 'https://music.163.com/playlist?id=2'],
            target_playlist_id='p0',
        )
    finally:
        pi.client_for = original_client_for
        pi._fetch_remote_playlist = original_fetch
        pi.search_one = original_search
    assert result['missing_count'] == 1
    assert result['missing_urls'] == ['https://music.163.com/playlist?id=2']



def test_merge_cancel_clears_flow_and_session():
    client = _BotClient(list_nav=_lists(2))
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:online')
    _callback(ui, 'merge:pick_local:0')
    assert ui.state.get('merge:42') and ui.state.get('flow:42')
    _callback(ui, 'merge:cancel')
    assert not ui.state.get('merge:42')
    assert not ui.state.get('flow:42')

    _callback(ui, 'merge:mode:local')
    _callback(ui, 'merge:toggle:0')
    assert ui.state.get('merge:42')
    assert ui.handle_message({'text': '/cancel', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}) is True
    assert not ui.state.get('merge:42')
    assert not ui.state.get('flow:42')


def test_merge_callback_data_stays_within_telegram_limit():
    client = _BotClient(list_nav=_lists(30))
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:local')
    _callback(ui, 'merge:page:1')
    _callback(ui, 'merge:local_next')
    data = [btn['callback_data'] for _, _, kb in sent for row in (kb or []) for btn in row]
    assert data
    assert all(len(str(x).encode()) <= 64 for x in data)


class _SecurityNavClient:
    def __init__(self, target_row, target_pl):
        self.target_row = target_row
        self.target_pl = target_pl
        self.calls = []

    def call(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == 'getPlaylists':
            return {'playlists': {'playlist': [self.target_row]}}
        if action == 'getPlaylist' and kwargs.get('id') == self.target_row.get('id'):
            return {'playlist': self.target_pl}
        if action == 'updatePlaylist':
            return {'playlist': {'id': kwargs.get('playlistId')}, 'ok': True}
        return {}


def _run_security_merge(monkeypatch, target_row, target_pl, sources=('p-target',)):
    client = _SecurityNavClient(target_row, target_pl)
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    monkeypatch.setattr(pi, '_nav_username', lambda service, uid: 'alice')
    return client, pi.merge_playlists_stage(
        None, 'u1', '', list(sources), target_playlist_id='p-target'
    )


@pytest.mark.parametrize('target_row,target_pl,expected', [
    (
        {'id': 'p-target', 'name': '他人', 'owner': 'bob'},
        {'id': 'p-target', 'name': '他人', 'owner': 'bob', 'entry': []},
        '不属于当前账号',
    ),
    (
        {'id': 'p-target', 'name': '只读', 'owner': 'alice'},
        {'id': 'p-target', 'name': '只读', 'owner': 'alice', 'readonly': True, 'entry': []},
        '只读歌单',
    ),
    (
        {'id': 'p-target', 'name': '智能', 'owner': 'alice'},
        {'id': 'p-target', 'name': '智能', 'owner': 'alice', 'rules': 'genre = Rock', 'entry': []},
        '智能歌单',
    ),
    (
        {'id': 'p-target', 'name': '公开', 'public': True},
        {'id': 'p-target', 'name': '公开', 'public': True, 'entry': []},
        '公开/他人歌单',
    ),
])
def test_backend_rejects_unsafe_merge_targets(monkeypatch, target_row, target_pl, expected):
    with pytest.raises(pi.AccountError) as exc:
        _run_security_merge(monkeypatch, target_row, target_pl)
    assert exc.value.code == 'forbidden'
    assert expected in exc.value.message


def test_backend_rejects_local_source_outside_visible_playlists(monkeypatch):
    client = _SecurityNavClient(
        {'id': 'p-target', 'name': 'Mine', 'owner': 'alice'},
        {'id': 'p-target', 'name': 'Mine', 'owner': 'alice', 'entry': [{'id': 's1'}]},
    )
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    monkeypatch.setattr(pi, '_nav_username', lambda service, uid: 'alice')
    original_fetch = pi._fetch_remote_playlist
    original_search = pi.search_one
    pi._fetch_remote_playlist = lambda url, error_holder=None: (_ for _ in ()).throw(AssertionError('不应解析在线链接'))
    pi.search_one = lambda client, track: {'id': 's1'}
    try:
        result = pi.merge_playlists_stage(
            None, 'u1', '', ['p-target', 'ghost-id'], target_playlist_id='p-target'
        )
    finally:
        pi._fetch_remote_playlist = original_fetch
        pi.search_one = original_search
    assert not any(kw.get('id') == 'ghost-id' for action, kw in client.calls if action == 'getPlaylist')
    assert result['sources'][-1]['kind'] == 'playlist'
    assert '没有找到当前账号可见' in result['sources'][-1]['error']


def test_backend_keeps_dot_local_playlist_name(monkeypatch):
    client = _SecurityNavClient(
        {'id': 'p-target', 'name': 'Mine', 'owner': 'alice'},
        {'id': 'p-target', 'name': 'Mine', 'owner': 'alice', 'entry': [{'id': 's1'}]},
    )
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    monkeypatch.setattr(pi, '_nav_username', lambda service, uid: 'alice')
    original_fetch = pi._fetch_remote_playlist
    fetch_calls = []

    def fake_fetch(url, error_holder=None):
        fetch_calls.append(url)
        return None, 'local', {'name': 'Remote', 'tracks': []}

    pi._fetch_remote_playlist = fake_fetch
    try:
        result = pi.merge_playlists_stage(
            None, 'u1', '', ['p-target', 'Taylor.Swift'], target_playlist_id='p-target'
        )
    finally:
        pi._fetch_remote_playlist = original_fetch
    assert fetch_calls == []
    assert result['sources'][-1]['source'] == 'Taylor.Swift'
    assert '没有找到当前账号可见' in result['sources'][-1]['error']


def test_online_merge_default_name_button():
    client = _BotClient(list_nav=_lists(2), merge_result={'ok': True, 'name': 'x', 'playlist_id': 'new',
                                                          'source_count': 2, 'added_count': 1,
                                                          'skipped_dup_count': 0, 'missing_count': 0,
                                                          'total_count': 1, 'sources': [],
                                                          'missing_urls': [], 'plex_synced': False,
                                                          'plex_sync_status': ''})
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:online')
    _callback(ui, 'merge:pick_local:0')
    ui.handle_message({
        'text': 'https://music.163.com/playlist?id=2',
        'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
    })
    _callback(ui, 'merge:online_exec:new')
    assert ui.state.get('flow:42')['step'] == 'merge_online_new_name'
    _callback(ui, 'merge:online_default_name')
    payload = client.calls[-1][2]
    assert payload['name'].startswith('合并歌单 ')
    assert payload['target_playlist_id'] == ''
    assert payload['sources'] == ['p0', 'https://music.163.com/playlist?id=2']


def test_online_page_preserves_picked_local_and_urls():
    client = _BotClient(list_nav=_lists(2))
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:online')
    _callback(ui, 'merge:pick_local:0')
    ui.handle_message({
        'text': 'https://music.163.com/playlist?id=2',
        'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
    })
    _callback(ui, 'merge:page:1')
    session = ui.state.get('merge:42')
    assert session['local_idx'] == 0
    assert session['urls'] == ['https://music.163.com/playlist?id=2']
    assert '已选本地歌单' in sent[-1][1]


def test_other_command_clears_pending_merge_input():
    client = _BotClient(list_nav=_lists(2))
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:online')
    _callback(ui, 'merge:pick_local:0')
    assert ui.state.get('flow:42') and ui.state.get('merge:42')
    assert ui.handle_message({'text': '/status', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}}) is True
    assert not ui.state.get('flow:42')
    assert not ui.state.get('merge:42')


def test_plex_false_is_not_reported_as_triggered(monkeypatch):
    module = types.ModuleType('library_sync')
    module.sync_playlist = lambda playlist_id: False
    monkeypatch.setitem(sys.modules, 'library_sync', module)
    synced, status = pi._maybe_sync_merged_playlist_to_plex(None, 'u1', 'p0', 'N')
    assert synced is False
    assert '未成功' in status


def test_merge_callback_prevents_duplicate_concurrent_execution():
    client = _BotClient(list_nav=_lists(2))
    ui, sent = _make_ui(client)
    _callback(ui, 'merge:mode:local')
    _callback(ui, 'merge:toggle:0')
    _callback(ui, 'merge:toggle:1')
    _callback(ui, 'merge:local_next')
    claim_key = ui._merge_claim_key(42, '歌单0', ['p1'], 'p0')
    assert ui.state.claim_once(claim_key, ttl=900)
    client.calls.clear()
    assert _callback(ui, 'merge:target:0') is True
    assert not [data for _, action, data in client.calls
                if action == 'playlist_import' and data.get('stage') == 'merge']
    assert any('请勿重复点击' in item[1] for item in sent)

    # 失败后释放，允许用户重试；成功路径会在 _execute_merge 清理会话/claim。
    ui.state.remove(claim_key)
    client.merge_result = {'ok': False, 'code': 'temporary', 'message': '暂时失败'}
    client.calls.clear()
    assert _callback(ui, 'merge:target:0') is True
    assert len([data for _, action, data in client.calls
                if action == 'playlist_import' and data.get('stage') == 'merge']) == 1
    assert ui.state.get(claim_key, allow_expired=True) is None
    assert not ui.state.get('merge:42')
