"""v1.0.44 排行榜月度归档、本月增量、活跃置顶 vs 归档取消置顶与匹配增强测试。"""
import json
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / 'integrations')):
    if p not in sys.path:
        sys.path.insert(0, p)

SIG = '- Presented by MusicOps'


def _projection(tracks):
    return {
        'nav_tracks': {t[0]: t[1] for t in tracks},
        'items': {str(t[1]): {'title': t[2], 'artist': t[3], 'album': t[4], 'guid': t[5],
                              'duration': (t[6] if len(t) > 6 else 200)}
                  for t in tracks},
    }


def test_archive_names_for_all_five_charts():
    import pin_chart_playlists as pin

    assert pin.archive_playlist_name('网易云热歌榜', '2026-12') == '网易云热歌榜（2026年12月）'
    assert pin.archive_playlist_name('# 网易云热歌榜', '2026-01') == '网易云热歌榜（2026年1月）'
    for target in pin.TARGETS:
        name = pin.archive_playlist_name(target['plex_name'], '2026-12')
        assert name.endswith('（2026年12月）')
        assert not name.startswith('#')
        found, month = pin.archived_target_for_name(name)
        assert found and found['key'] == target['key']
        assert month == '2026-12'
        assert pin.target_for_name(name) is None
        assert pin.is_archived_chart_name(name)
    assert pin.archived_target_for_name('# 网易云热歌榜（2026年12月）')[0]['key'] == 'netease_hot'
    assert pin.archived_target_for_name('网易云热歌榜') == (None, None)


def test_shanghai_month_boundary_and_state_file(tmp_path):
    import pin_chart_playlists as pin

    # UTC 2026-12-31 16:30 == Asia/Shanghai 2027-01-01 00:30
    boundary = datetime(2026, 12, 31, 16, 30, tzinfo=timezone.utc)
    assert pin.current_month(boundary) == '2027-01'
    assert pin.current_month(datetime(2026, 12, 31, 15, 59, tzinfo=timezone.utc)) == '2026-12'
    cfg = {'state_dir': str(tmp_path)}
    state = pin.load_monthly_state(cfg)
    for target in pin.TARGETS:
        entry = pin.chart_month_state(state, target['key'], now=boundary)
        entry['active_month'] = '2026-12'
    state['active_month'] = '2026-12'
    pin.save_monthly_state(cfg, state)
    path = tmp_path / 'chart-monthly-archive.json'
    assert path.exists()
    data = json.loads(path.read_text(encoding='utf-8'))
    assert data['timezone'] == 'Asia/Shanghai'
    assert data['charts']['netease_hot']['active_month'] == '2026-12'
    assert set(data['charts']) == {t['key'] for t in pin.TARGETS}


def test_pin_navidrome_keeps_archive_unpinned_and_signature(monkeypatch, tmp_path):
    import pin_chart_playlists as pin

    rows = [
        {'id': 'active1', 'name': '# 网易云热歌榜', 'comment': '旧说明'},
        {'id': 'arch1', 'name': '网易云热歌榜（2026年12月）', 'comment': '历史\n' + SIG},
        {'id': 'arch2', 'name': '# 网易云热歌榜（2026年12月）', 'comment': SIG},
        {'id': 'u1', 'name': '用户歌单', 'comment': '原说明\n' + SIG},
    ]
    updated, renamed, covers = {}, [], []

    monkeypatch.setattr(pin, 'nav_login', lambda cfg: 'token')
    monkeypatch.setattr(pin, 'nav_list_playlists', lambda token: rows)
    monkeypatch.setattr(pin, 'nav_update_comment',
                        lambda token, pid, comment: updated.__setitem__(pid, comment) or (200, b'{}'))
    monkeypatch.setattr(pin, 'nav_upload_cover',
                        lambda token, pid, path: covers.append(pid) or (200, 'ok'))
    monkeypatch.setattr(pin, 'nav_uploaded_image', lambda cfg, pid: '')
    monkeypatch.setattr(pin, 'nav_rename',
                        lambda cfg, pid, owner, name: renamed.append((pid, name)))
    sunk = []
    monkeypatch.setattr(pin, 'nav_sink_archive',
                        lambda cfg, pid, expected=None: sunk.append((pid, expected)) or True)
    monkeypatch.setattr(pin, 'file_sha256', lambda path: 'hash')
    covers_map = {}
    for target in pin.TARGETS:
        path = tmp_path / (target['key'] + '.png')
        path.write_bytes(b'x')
        covers_map[target['key']] = path
    cfg = {'state_dir': str(tmp_path), 'nav_db': str(tmp_path / 'missing.db')}
    pin.pin_navidrome(cfg, covers_map, {})
    # 归档 1 名称正确：不改名、不重传封面、署名保留；
    # 归档 2 误带 # 前缀：纠正为无 # 的归档名（取消置顶）。
    assert ('arch1', pin.archive_playlist_name('网易云热歌榜', '2026-12')) not in renamed
    assert ('arch2', pin.archive_playlist_name('网易云热歌榜', '2026-12')) in renamed
    assert 'arch1' not in covers and 'arch2' not in covers
    assert updated['active1'] == '旧说明\n' + SIG
    assert updated['u1'] == '原说明'
    assert 'arch1' not in updated
    assert ('arch1', pin.archive_playlist_name('网易云热歌榜', '2026-12')) in sunk
    assert ('arch2', pin.archive_playlist_name('网易云热歌榜', '2026-12')) in sunk
    assert len(sunk) == 2


def test_pin_plex_unpins_archive_and_keeps_active_pinned(monkeypatch):
    import pin_chart_playlists as pin

    archived_title = pin.archive_playlist_name('Apple Music 美区热门歌曲', '2026-12')
    all_items = {
        '101': {'ratingKey': '101', 'title': 'Apple Music 美区热门歌曲',
                'summary': SIG, 'titleSort': '000_02', 'token': 'tk', 'owner_label': 'u1',
                'target': pin.target_for_name('Apple Music 美区热门歌曲')},
        '102': {'ratingKey': '102', 'title': archived_title,
                'summary': SIG, 'titleSort': '000_02', 'token': 'tk', 'owner_label': 'u1',
                'target': None, 'archived_target': pin.target_for_name('Apple Music 美区歌曲'),
                'archived_month': '2026-12'},
    }
    all_items['102']['archived_target'] = pin.target_for_name('Apple Music 美区热门歌曲')
    calls = []
    monkeypatch.setattr(pin, 'load_plex_config', lambda cfg: ('tk', [('u1', 'tk')], '/tmp/plex.db'))
    monkeypatch.setattr(pin, 'load_managed_playlist_ids', lambda cfg: (set(), set()))
    monkeypatch.setattr(pin, 'list_plex_all', lambda tokens: all_items)
    monkeypatch.setattr(pin, '_update_plex_comment', lambda item, managed=None: ('skipped', None))
    monkeypatch.setattr(pin, 'plex_update_title_tsort',
                        lambda db, rid, tok, title, sort: calls.append((rid, title, sort)) or (
                            200, {'title': title, 'title_sort': sort}))
    monkeypatch.setattr(pin, '_pin_one_plex', lambda *a, **k: ('skipped', None))
    monkeypatch.setattr(pin, 'file_sha256', lambda path: 'hash')
    covers = {t['key']: Path('/tmp') / t['cover'] for t in pin.TARGETS}
    result = pin.pin_plex({'state_dir': '/tmp'}, covers, {})
    expected_tail = pin.archive_plex_sort('2026-12', 'Apple Music 美区热门歌曲')
    assert expected_tail.startswith('zzz_archive_')
    assert calls == [('102', archived_title, expected_tail)]
    assert result['archived_unpinned']
    assert all(rid == '101' for rid, *_ in result['updated'])


def test_archive_navidrome_idempotent_and_cover_comment(monkeypatch, tmp_path):
    import pin_chart_playlists as pin

    cover = tmp_path / 'cover.png'
    cover.write_bytes(b'img')
    rows, created = [], []

    class FakeClient:
        def call(self, action, **params):
            if action == 'getPlaylists':
                return {'playlists': {'playlist': list(rows)}}
            if action == 'createPlaylist':
                created.append(params)
                row = {'id': 'new1', 'name': params['name'], 'owner': 'madun', 'comment': ''}
                rows.append(row)
                return {'playlist': {'id': 'new1'}}
            return {}

    monkeypatch.setattr(pin, 'nav_login', lambda cfg: 'token')
    monkeypatch.setattr(pin, 'nav_list_playlists', lambda token: list(rows))
    monkeypatch.setattr(pin, '_nav_playlist_client', lambda cfg, owner='madun': FakeClient())
    monkeypatch.setattr(pin, 'nav_upload_cover', lambda token, pid, path: (200, 'ok'))
    result = pin.archive_navidrome_chart(
        {'state_dir': str(tmp_path)}, '网易云热歌榜', '2026-12', ['n1', 'n2'],
        comment='本月说明', cover_path=cover)
    assert result['action'] == 'created'
    assert created[0]['name'] == '网易云热歌榜（2026年12月）'
    assert created[0]['songId'] == ['n1', 'n2']
    result2 = pin.archive_navidrome_chart(
        {'state_dir': str(tmp_path)}, '网易云热歌榜', '2026-12', ['n1', 'n2'],
        comment='本月说明', cover_path=cover)
    assert result2['action'] == 'existing'
    assert len(created) == 1


def test_archive_plex_idempotent_skips_existing(monkeypatch, tmp_path):
    import pin_chart_playlists as pin

    archived = pin.archive_playlist_name('网易云热歌榜', '2026-12')
    items = [{'ratingKey': '9', 'title': archived, 'titleSort': archived, 'summary': SIG,
              'target': None, 'archived_target': pin.target_for_name('网易云热歌榜'),
              'archived_month': '2026-12'}]
    monkeypatch.setattr(pin, 'load_plex_config', lambda cfg: ('tk', [('u1', 'tk')], '/tmp/x.db'))
    monkeypatch.setattr(pin, 'plex_all_playlists', lambda token: items)
    monkeypatch.setattr(pin, 'plex_create_playlist', lambda *a, **k: (_ for _ in ()).throw(AssertionError('should not create')))
    result = pin.archive_plex_chart({'state_dir': str(tmp_path)}, '网易云热歌榜', '2026-12')
    assert result['created'] == []
    assert result['existing'] and result['existing'][0][1] == archived


def test_refresh_apple_strict_daily_update_drop_and_safety_guards(monkeypatch, tmp_path):
    import refresh_apple_charts as rac

    chart = rac.CHARTS[0]
    payloads = {
        chart['key']: {'entries': 2, 'nav_ids': ['new1'], 'tracks': []},
    }
    rows = [{'id': 'pid1', 'name': chart['name'], 'owner': rac.OWNER, 'comment': SIG}]

    class FakeClient:
        def __init__(self):
            self.calls = []
            self.songs = []
        def call(self, action, **params):
            self.calls.append((action, params))
            if action == 'getPlaylists':
                return {'playlists': {'playlist': rows}}
            if action == 'createPlaylist':
                if 'songId' in params:
                    self.songs = list(params.get('songId') or [])
                return {'playlist': {'id': 'pid1'}}
            return {}

    monkeypatch.setattr(rac, 'nav_existing_ids', lambda cfg, pid: list(client.songs))
    monkeypatch.setattr(rac, 'load_nav_owner', lambda cfg: client)
    client = FakeClient()
    client.songs = ['old1', 'new1']
    # 严格按当天真实榜单与排名顺序更新：本月旧曲目掉榜即移除。
    rac.update_navidrome_charts({'state_dir': str(tmp_path)}, payloads, client)
    assert client.songs == ['new1']
    # 命中顺序变化时同样严格跟随当天排名。
    payloads[chart['key']] = {'entries': 2, 'nav_ids': ['new2', 'new1'], 'tracks': []}
    rac.update_navidrome_charts({'state_dir': str(tmp_path)}, payloads, client)
    assert client.songs == ['new2', 'new1']
    # A failed read is not an empty playlist. Never replace it.
    client.calls.clear()
    monkeypatch.setattr(rac, 'nav_existing_ids', lambda cfg, pid: None)
    result = rac.update_navidrome_charts({}, payloads, client, preserve={chart['key']: True})
    assert result[0]['action'] == 'error' and result[0]['retryable']
    assert client.songs == ['new2', 'new1']
    assert not any(action in ('createPlaylist', 'updatePlaylist') for action, _ in client.calls)
    # 安全阈值保护：完整榜单命中数异常偏低时保留原榜，绝不清空。
    monkeypatch.setattr(rac, 'nav_existing_ids', lambda cfg, pid: list(client.songs))
    low = {chart['key']: {'entries': 50, 'matched_entries': 3,
                          'nav_ids': ['x1', 'x2', 'x3'], 'tracks': []}}
    client.calls.clear()
    result = rac.update_navidrome_charts({}, low, client)
    assert result[0]['action'] == 'kept_low_match'
    assert result[0]['nav_ids'] == ['new2', 'new1']
    assert client.songs == ['new2', 'new1']
    assert not any(action == 'createPlaylist' for action, _ in client.calls)
    # 上游抓空同样保留原榜。
    empty = {chart['key']: {'entries': 50, 'matched_entries': 0, 'nav_ids': [], 'tracks': []}}
    result = rac.update_navidrome_charts({}, empty, client)
    assert result[0]['action'] == 'kept_empty_guard'
    assert client.songs == ['new2', 'new1']
    # 跨月同样严格替换为新月首日榜单。
    client.calls.clear()
    payloads[chart['key']] = {'entries': 2, 'nav_ids': ['new1'], 'tracks': []}
    rac.update_navidrome_charts({'state_dir': str(tmp_path)}, payloads, client, preserve={chart['key']: False})
    assert client.songs == ['new1']
    client.songs = []
    monkeypatch.setattr(rac, 'nav_existing_ids', lambda cfg, pid: [])
    result = rac.update_navidrome_charts({}, payloads, client)
    assert result[0]['action'] == 'updated' and client.songs == ['new1']


def test_record_archive_state_advances_active_month_and_keeps_archives(tmp_path):
    import pin_chart_playlists as pin
    import refresh_apple_charts as rac

    cfg = {'state_dir': str(tmp_path)}
    state = pin.load_monthly_state(cfg)
    for t in pin.TARGETS:
        entry = pin.chart_month_state(state, t['key'])
        entry['active_month'] = '2026-12'
    pin.save_monthly_state(cfg, state)
    results = {
        c['key']: {'navidrome': {'action': 'created', 'playlist_id': 'arc-' + c['key']},
                   'plex': {'created': [('u1', '1', 'x')], 'existing': [], 'errors': []}}
        for c in rac.CHARTS
    }
    rac.record_archive_state(cfg, '2026-12', results, advance_to='2027-01',
                             advance_keys=[c['key'] for c in rac.CHARTS])
    data = pin.load_monthly_state(cfg)
    for c in rac.CHARTS:
        key = rac._chart_state_key(c)
        entry = data['charts'][key]
        assert entry['active_month'] == '2027-01'
        assert entry['archives']['2026-12']['name'].endswith('（2026年12月）')
    assert data['charts']['netease_hot']['active_month'] == '2026-12'


def test_hot_matching_handles_brackets_fullwidth_and_romaji_artist():
    import refresh_hot_playlist as rh

    projection = _projection([
        ('n1', 'p1', 'Lemon（日剧主题曲）', 'Kenshi Yonezu', 'Lemon', 'g1'),
        ('n2', 'p2', 'Ｍｒｓ． ＧＲＥＥＮ ＡＰＰＬＥ', 'Ｍｒｓ． ＧＲＥＥＮ ＡＰＰＬＥ', 'Attitude', 'g2'),
        ('n3', 'p3', '打上花火', 'DAOKO × 米津玄師', '打上花火', 'g3'),
        ('n4', 'p4', 'Other Song', 'Other', 'Other', 'g4'),
    ])
    tracks = [
        {'id': '1', 'title': 'Lemon', 'artist': '米津玄師', 'album': 'Lemon', 'duration': 200},
        {'id': '2', 'title': '打上花火', 'artist': 'DAOKO', 'album': '打上花火', 'duration': 200},
        {'id': '3', 'title': 'Missing', 'artist': 'Nobody', 'album': '', 'duration': 200},
    ]
    matched, missing = rh.match_hot_tracks(tracks, projection)
    assert matched == ['n1', 'n3']
    assert [m['id'] for m in missing] == ['3']
    assert rh.merge_unique(['a', 'b'], ['b', 'c']) == ['a', 'b', 'c']


def test_hot_archive_month_cli_idempotent_state_and_active_kept(monkeypatch, tmp_path):
    import pin_chart_playlists as pin
    import refresh_hot_playlist as rh

    cfg = {'state_dir': str(tmp_path), 'nav_url': 'http://127.0.0.1:4533'}
    pin.save_monthly_state(cfg, {'charts': {'netease_hot': {'active_month': '2026-12',
                                                           'month': '2026-12', 'archives': {}}}})
    calls = []
    monkeypatch.setattr(pin, 'ensure_covers', lambda: {'netease_hot': tmp_path / 'c.png'})
    monkeypatch.setattr(pin, 'archive_navidrome_chart',
                        lambda cfg, base, month, ids, comment='', cover_path=None: calls.append(('nav', month)) or {'action': 'created', 'playlist_id': 'arc'})
    monkeypatch.setattr(pin, 'archive_plex_chart',
                        lambda cfg, base, month, cover_path=None: calls.append(('plex', month)) or {'created': [], 'existing': [], 'errors': []})
    monkeypatch.setattr(rh, '_archive_active',
                        lambda cfg, month, client, pin_mod, covers: {
                            'navidrome': {'action': 'existing', 'playlist_id': 'arc'},
                            'plex': {'created': [], 'existing': [('u1', 'x')], 'errors': []}})
    monkeypatch.setattr(rh.Client, '__init__', lambda self, *a, **k: None)
    # Owner must exist from accounts; patch accounts to a fixed tuple.
    monkeypatch.setattr(rh, 'accounts', lambda cfg: [('madun', 'madun', 'pw')])
    code = rh.run_archive_month_cli(cfg, '2026-12')
    assert code == 0
    data = pin.load_monthly_state(cfg)
    assert data['charts']['netease_hot']['archives']['2026-12']['name'] == '网易云热歌榜（2026年12月）'
    # 手动归档不改变当前活跃月份
    assert data['charts']['netease_hot']['active_month'] == '2026-12'


def test_sanitize_apple_chart_lines_avoids_ambiguous_delimiters():
    import refresh_apple_charts as rac

    lines = rac.sanitize_apple_chart_lines([
        {'artist': '米津玄師', 'album': '春が灯り - When Spring Glows - Single'},
        {'artist': 'back number', 'album': 'Heroine - EP'},
        {'artist': 'A - B', 'album': 'Normal'},
    ])
    assert lines == [
        '米津玄師 - 春が灯り – When Spring Glows',
        'back number - Heroine',
        'A – B - Normal',
    ]
    assert all(line.count(' - ') == 1 for line in lines)


def test_archive_sort_helpers_keep_clean_title_and_tail_sort_keys(tmp_path):
    import pin_chart_playlists as pin
    import sqlite3

    key = pin.archive_plex_sort('2026-12', '网易云热歌榜')
    assert key.startswith('zzz_archive_2026-12_')
    assert not key.startswith('#')
    nav_db = tmp_path / 'navidrome.db'
    con = sqlite3.connect(nav_db)
    con.execute('CREATE TABLE playlist (id TEXT PRIMARY KEY, name TEXT, updated_at TEXT)')
    con.execute("INSERT INTO playlist VALUES ('p1','# 网易云热歌榜（2026年12月）','2026-12-31 19:55:33.285812268+00:00')")
    con.commit(); con.close()
    clean = pin.archive_playlist_name('网易云热歌榜', '2026-12')
    assert pin.nav_sink_archive({'nav_db': str(nav_db)}, 'p1', clean) is True
    con = sqlite3.connect(nav_db)
    row = con.execute("SELECT name,updated_at FROM playlist WHERE id='p1'").fetchone()
    con.close()
    assert row[0] == clean and not row[0].startswith('#')
    assert row[1] == pin.ARCHIVE_NAV_SINK_TIMESTAMP
