import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / 'integrations')):
    if p not in sys.path:
        sys.path.insert(0, p)


def test_apple_chart_plex_order_mismatch_preserves_old(monkeypatch):
    import refresh_apple_charts as rac

    ops = []

    def fake_xml(token, path, method='GET'):
        if path == '/playlists?playlistType=audio':
            return ET.fromstring(
                '<MediaContainer><Playlist ratingKey="old-us" title="Apple Music 美区热门专辑"/></MediaContainer>')
        if path == '/playlists/old-us/items':
            return ET.fromstring('<MediaContainer><Track ratingKey="1"/></MediaContainer>')
        if path == '/playlists/tmp-99/items':
            return ET.fromstring(
                '<MediaContainer><Track ratingKey="20"/><Track ratingKey="10"/></MediaContainer>')
        return None

    def fake_req(token, method, path, timeout=25):
        ops.append((method, path))
        if method == 'POST' and path.startswith('/playlists?'):
            return 200, b'<MediaContainer><Playlist ratingKey="tmp-99"/></MediaContainer>'
        return 200, b''

    monkeypatch.setattr(rac, 'plex_xml', fake_xml)
    monkeypatch.setattr(rac, 'plex_request', fake_req)
    monkeypatch.setattr(rac, 'PLEX_BATCH', 1)
    res = rac.mirror_plex_for_user(
        {}, 'tk', 'u1', 'mach-1',
        {'us_albums': ['10', '20']}, {}, {}, preserve={'us_albums': False},
    )
    assert 'us_albums' in res['failed_charts']
    assert not any(m == 'DELETE' and p == '/playlists/old-us' for m, p in ops)
    assert any(m == 'DELETE' and p == '/playlists/tmp-99' for m, p in ops)


def test_apple_chart_plex_order_verified_before_swap(monkeypatch):
    import refresh_apple_charts as rac

    ops = []

    def fake_xml(token, path, method='GET'):
        if path == '/playlists?playlistType=audio':
            return ET.fromstring(
                '<MediaContainer><Playlist ratingKey="old-us" title="Apple Music 美区热门专辑"/></MediaContainer>')
        if path == '/playlists/old-us/items':
            return ET.fromstring('<MediaContainer><Track ratingKey="1"/></MediaContainer>')
        if path == '/playlists/tmp-99/items':
            return ET.fromstring(
                '<MediaContainer><Track ratingKey="10"/><Track ratingKey="20"/></MediaContainer>')
        return None

    def fake_req(token, method, path, timeout=25):
        ops.append((method, path))
        if method == 'POST' and path.startswith('/playlists?'):
            return 200, b'<MediaContainer><Playlist ratingKey="tmp-99"/></MediaContainer>'
        return 200, b''

    monkeypatch.setattr(rac, 'plex_xml', fake_xml)
    monkeypatch.setattr(rac, 'plex_request', fake_req)
    monkeypatch.setattr(rac, 'PLEX_BATCH', 1)
    res = rac.mirror_plex_for_user(
        {}, 'tk', 'u1', 'mach-1',
        {'us_albums': ['10', '20']}, {}, {}, preserve={'us_albums': False},
    )
    assert res['updated'] == 1 and not res['errors']
    delete_old = next(i for i, op in enumerate(ops) if op == ('DELETE', '/playlists/old-us'))
    create = next(i for i, op in enumerate(ops) if op[0] == 'POST')
    assert create < delete_old
    assert any(m == 'PUT' and '/playlists/tmp-99?' in p and 'title=' in p for m, p in ops)


class _FakePinHot:
    chart_key = 'netease_hot'
    @staticmethod
    def load_plex_config(cfg):
        return ('tk', [('u1', 'tk')], '/tmp/plex.db')

    @staticmethod
    def plex_all_playlists(token):
        return [{'ratingKey': 'old-1', 'target': {'key': _FakePinHot.chart_key}}]

    @staticmethod
    def plex_item_ids(token, rid):
        return _FakePinHot.items_by_id.get(rid, [])

    @staticmethod
    def plex_machine_identifier(token):
        return 'mach-1'

    @staticmethod
    def plex_create_playlist(token, machine, title, keys):
        _FakePinHot.ops.append(('CREATE', title, list(keys)))
        return 'new-2'

    @staticmethod
    def plex_request(token, method, path, timeout=20):
        _FakePinHot.ops.append((method, path))
        return 200, b''

    @staticmethod
    def apply_presented_signature(s):
        return '- Presented by MusicOps'


def test_hot_chart_plex_order_mismatch_preserves_old(monkeypatch):
    import refresh_hot_playlist as rhp
    _FakePinHot.ops = []
    _FakePinHot.items_by_id = {'old-1': ['10'], 'new-2': ['20', '10']}
    monkeypatch.setattr(rhp, '_pin_module', lambda: _FakePinHot)
    _FakePinHot.chart_key = rhp.CHART_KEY
    res = rhp.mirror_hot_plex({}, {}, ['10', '20'], preserve=False, active_count=1)
    assert res['errors'] and res['updated'] == 0
    assert not any(op[0] == 'DELETE' and op[1] == '/playlists/old-1' for op in _FakePinHot.ops)
    assert any(op[0] == 'DELETE' and op[1] == '/playlists/new-2' for op in _FakePinHot.ops)


def test_hot_chart_plex_order_verified_before_swap(monkeypatch):
    import refresh_hot_playlist as rhp
    _FakePinHot.ops = []
    _FakePinHot.items_by_id = {'old-1': ['10'], 'new-2': ['10', '20']}
    monkeypatch.setattr(rhp, '_pin_module', lambda: _FakePinHot)
    _FakePinHot.chart_key = rhp.CHART_KEY
    res = rhp.mirror_hot_plex({}, {}, ['10', '20'], preserve=False, active_count=1)
    assert res['updated'] == 1 and not res['errors']
    delete_old = next(i for i, op in enumerate(_FakePinHot.ops) if op[0] == 'DELETE' and op[1] == '/playlists/old-1')
    create = next(i for i, op in enumerate(_FakePinHot.ops) if op[0] == 'CREATE')
    assert create < delete_old


def test_pin_create_playlist_cleans_temp_on_append_failure(monkeypatch):
    import pin_chart_playlists as pin
    ops = []

    def fake_req(token, method, path, timeout=20, **kwargs):
        ops.append((method, path))
        if method == 'POST':
            return 200, b'<MediaContainer><Playlist ratingKey="tmp-1"/></MediaContainer>'
        if method == 'PUT':
            return 500, b'boom'
        return 200, b''

    monkeypatch.setattr(pin, 'plex_request', fake_req)
    with pytest.raises(RuntimeError):
        pin.plex_create_playlist('tok', 'mach', 'T', [str(i) for i in range(101)])
    assert ('DELETE', '/playlists/tmp-1') in ops


def test_apple_chart_mirror_exact_order_ignores_per_user_stale_items(monkeypatch):
    import refresh_apple_charts as rac

    ops = []

    def fake_xml(token, path, method='GET'):
        if path == '/playlists?playlistType=audio':
            return ET.fromstring(
                '<MediaContainer><Playlist ratingKey="old-us" title="Apple Music 美区热门专辑"/></MediaContainer>')
        if path == '/playlists/old-us/items':
            return ET.fromstring(
                '<MediaContainer><Track ratingKey="9"/><Track ratingKey="1"/></MediaContainer>')
        if path == '/playlists/tmp-99/items':
            return ET.fromstring(
                '<MediaContainer><Track ratingKey="10"/><Track ratingKey="20"/></MediaContainer>')
        return None

    def fake_req(token, method, path, timeout=25):
        ops.append((method, path))
        if method == 'POST' and path.startswith('/playlists?'):
            return 200, b'<MediaContainer><Playlist ratingKey="tmp-99"/></MediaContainer>'
        return 200, b''

    monkeypatch.setattr(rac, 'plex_xml', fake_xml)
    monkeypatch.setattr(rac, 'plex_request', fake_req)
    monkeypatch.setattr(rac, 'PLEX_BATCH', 1)
    res = rac.mirror_plex_for_user(
        {}, 'tk', 'u1', 'mach-1',
        {'us_albums': ['10', '20']}, {}, {}, preserve={'us_albums': True}, exact_order=True,
    )
    assert res['updated'] == 1 and not res['errors']
    from urllib.parse import parse_qs, urlparse, unquote
    post_path = next(path for method, path in ops if method == 'POST' and 'uri=' in path)
    uri = parse_qs(urlparse(post_path).query)['uri'][0]
    assert unquote(uri).endswith('/metadata/10')
    assert not any(op == ('DELETE', '/playlists/tmp-99') for op in ops)


def test_update_navidrome_charts_returns_final_ordered_nav_ids(monkeypatch):
    import refresh_apple_charts as rac

    chart = rac.CHARTS[0]
    rows = [{'id': 'pid1', 'name': chart['name'], 'owner': rac.OWNER, 'comment': '- Presented by MusicOps'}]

    class FakeClient:
        def __init__(self):
            self.songs = ['old1']

        def call(self, action, **params):
            if action == 'getPlaylists':
                return {'playlists': {'playlist': rows}}
            if action == 'createPlaylist':
                if 'songId' in params:
                    self.songs = list(params.get('songId') or [])
                return {'playlist': {'id': 'pid1'}}
            return {}

    client = FakeClient()
    monkeypatch.setattr(rac, 'nav_existing_ids', lambda cfg, pid: list(client.songs))
    result = rac.update_navidrome_charts(
        {}, {chart['key']: {'entries': 1, 'nav_ids': ['new1'], 'tracks': []}}, client)
    assert result[0]['action'] == 'updated'
    assert result[0]['nav_ids'] == ['new1']
    assert client.songs == ['new1']
    # 与当天榜单完全一致时幂等跳过。
    result = rac.update_navidrome_charts(
        {}, {chart['key']: {'entries': 1, 'nav_ids': ['new1'], 'tracks': []}}, client)
    assert result[0]['action'] == 'unchanged'
    assert result[0]['nav_ids'] == ['new1']
