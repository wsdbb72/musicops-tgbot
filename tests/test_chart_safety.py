import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'integrations'), str(ROOT)]

import pin_chart_playlists as pin
import refresh_apple_charts as apple
import refresh_hot_playlist as hot


def test_interleaved_month_saves(tmp_path):
    cfg = {'state_dir': str(tmp_path)}
    pin.save_monthly_state(cfg, {'charts': {'apple': {'active_month': '2026-12'}}})
    stale = pin.load_monthly_state(cfg)
    fresh = pin.load_monthly_state(cfg)
    entry = pin.chart_month_state(fresh, 'apple')
    entry['active_month'] = '2027-01'
    entry['archives']['2026-12'] = {'id': 'archive'}
    pin.save_monthly_state(cfg, fresh, changed_keys=['apple'])
    pin.chart_month_state(stale, hot.CHART_KEY)
    pin.save_monthly_state(cfg, stale, changed_keys=[hot.CHART_KEY])
    saved = pin.load_monthly_state(cfg)['charts']
    assert saved['apple'] == entry
    assert hot.CHART_KEY in saved


@pytest.mark.parametrize('module', [apple, hot])
def test_cleanup_only_expired(monkeypatch, tmp_path, module):
    now = 1800000000
    monkeypatch.setattr(module.time, 'time_ns', lambda: now * 10**9)
    prefs = tmp_path / 'prefs.xml'
    prefs.write_text('<Prefs PlexOnlineToken="test"/>')
    rows = ''.join(f'<Playlist ratingKey="{kind}{delta}" title="Demo [{kind}-{(now-1800)*unit+delta}]"/>'
                   for kind, unit in [('tmp', 1), ('sync-tmp', 10**9)] for delta in [-1, 0, 1])
    deleted = []

    def request(token, method, path, **kwargs):
        if method == 'DELETE':
            deleted.append(path)
        return 200, '<MediaContainer>' + rows + '</MediaContainer>'

    monkeypatch.setattr(apple if module is apple else pin, 'plex_request', request)
    monkeypatch.setitem(sys.modules, 'bindings', Mock(load=lambda cfg: {}))
    assert module.cleanup_stale_tmp_playlists({'plex_preferences': str(prefs)}) == 2
    assert deleted == ['/playlists/tmp-1', '/playlists/sync-tmp-1']


@pytest.mark.parametrize('failure', ['owner', 'update', 'archive'])
def test_apple_failures_block_affected_charts(monkeypatch, tmp_path, failure):
    cfg = {'state_dir': str(tmp_path)}
    config = tmp_path / 'cfg.json'
    config.write_text(json.dumps(cfg))
    (tmp_path / 'catalog-map.json').write_text(json.dumps({'nav_tracks': {'new': '101'}}))
    charts = [dict(key=k, name=k, plex_name=k, kind='songs') for k in ('bad', 'good')]
    monkeypatch.setattr(apple, 'CONFIG_PATH', config)
    monkeypatch.setattr(apple, 'STATE_PATH', tmp_path / 'result.json')
    monkeypatch.setattr(apple, 'CHARTS', charts)
    monkeypatch.setenv('MUSICOPS_SKIP_INGEST', '1')
    monkeypatch.setattr(apple, 'acquire_lock', lambda: (tmp_path / 'test.lock').open('w'))
    monkeypatch.setattr(apple, 'cleanup_stale_tmp_playlists', lambda cfg: None)
    monkeypatch.setattr(apple, 'fetch_all_charts', lambda: {c['key']: ([1], None) for c in charts})
    monkeypatch.setattr(apple, 'merge_live_nav_projection', lambda p, db: p)
    monkeypatch.setattr(apple, 'build_catalog_index', lambda p: {'tracks': []})
    monkeypatch.setattr(apple, 'match_song_entries', lambda *a: [{'nav': 'new', 'plex': '101'}])
    monkeypatch.setattr(apple, 'chart_payload_safe', lambda p: (True, 1))
    monkeypatch.setattr(apple, 'run_pin', lambda: 0)
    monkeypatch.setattr(pin, 'current_month', lambda now=None: '2027-01')
    monkeypatch.setattr(pin, 'ensure_covers', lambda: {})
    monkeypatch.setattr(apple, '_chart_cover_path', lambda *a: None)
    client = Mock()
    client.call.side_effect = lambda method, **kw: {'playlists': {}, 'playlist': {'id': 'p'}}
    monkeypatch.setattr(apple, 'load_nav_owner', Mock(return_value=client,
                        side_effect=RuntimeError() if failure == 'owner' else None))
    if failure == 'update':
        monkeypatch.setattr(apple, 'update_navidrome_charts', Mock(side_effect=TimeoutError()))
    if failure == 'archive':
        pin.save_monthly_state(cfg, {'charts': {k: {'active_month': '2026-12'} for k in ('bad', 'good')}})
        monkeypatch.setattr(apple, 'archive_navidrome_chart', lambda *a: {'action': 'created'})
        monkeypatch.setattr(apple, 'archive_plex_chart', Mock(side_effect=[TimeoutError(), {'errors': []}]))
    mirror = Mock(return_value={'errors': []})
    monkeypatch.setattr(apple, 'mirror_plex_all', mirror)
    assert apple.main([]) == 1
    blocked = {'bad'} if failure == 'archive' else {'bad', 'good'}
    assert mirror.call_args.kwargs['skip_charts'] == blocked
    assert blocked.isdisjoint(mirror.call_args.args[1])
    writes = [c.kwargs['name'] for c in client.call.call_args_list if c.args[0] == 'createPlaylist']
    if failure == 'archive':
        assert writes == ['good']
        saved = pin.load_monthly_state(cfg)['charts']
        assert saved['bad']['active_month'] == '2026-12'
        assert saved['good']['active_month'] == '2027-01'
    else:
        assert not writes
        results = json.loads(apple.STATE_PATH.read_text())['navidrome']
        assert len(results) == 2 and all(r['retryable'] and r['action'] == 'error' for r in results)


@pytest.mark.parametrize('switched', [False, True])
def test_hot_lookup_failure_then_recovery(monkeypatch, tmp_path, switched):
    cfg = {'state_dir': str(tmp_path)}
    config = tmp_path / 'cfg.json'
    config.write_text(json.dumps(cfg))
    month = '2026-12' if switched else '2027-01'
    pin.save_monthly_state(cfg, {'charts': {hot.CHART_KEY: {'active_month': month}}})
    monkeypatch.setattr(hot, 'CONFIG', str(config))
    monkeypatch.setattr(hot, 'accounts', lambda cfg: [('u', hot.OWNER, 'pw')])
    monkeypatch.setattr(hot.time, 'sleep', lambda s: None)
    monkeypatch.setattr(pin, 'current_month', lambda now=None: '2027-01')
    monkeypatch.setattr(pin, 'ensure_covers', lambda: {})
    monkeypatch.setattr(pin, 'archive_navidrome_chart', lambda *a, **kw: {'action': 'created'})
    monkeypatch.setattr(pin, 'archive_plex_chart', lambda *a, **kw: {'errors': []})
    monkeypatch.setattr(hot.pi, 'fetch_netease', lambda *a: {'tracks': []})
    monkeypatch.setattr(hot, 'load_projection', lambda cfg: {})
    monkeypatch.setattr(hot, 'match_hot_tracks', lambda *a, **kw: (['new'], []))
    monkeypatch.setattr(hot.pi, 'dedupe_by_plex', lambda cfg, ids: (ids, 0))
    monkeypatch.setattr(hot, 'MIN_MATCH', 1)
    monkeypatch.setattr(hot, 'ingest_missing', lambda *a: None)
    monkeypatch.setattr(hot, 'run_pin', lambda: 0)
    mirror = Mock(return_value={'errors': []})
    monkeypatch.setattr(hot, 'mirror_hot_plex', mirror)
    client = Mock()
    monkeypatch.setattr(hot, 'Client', lambda *a: client)
    client.call.side_effect = TimeoutError()
    assert hot.main([]) == 1
    assert [c.args[0] for c in client.call.call_args_list] == ['getPlaylists'] * 3
    assert not mirror.called
    assert pin.load_monthly_state(cfg)['charts'][hot.CHART_KEY]['active_month'] == month
    row = {'id': 'old', 'owner': hot.OWNER, 'name': hot.PLAYLIST_NAME}
    client.call.side_effect = lambda *a, **kw: {'playlists': {'playlist': [row]}, 'playlist': row}
    assert hot.main([]) == 0
    assert [c.kwargs['playlistId'] for c in client.call.call_args_list if c.args[0] == 'createPlaylist'] == ['old']
    client.call.side_effect = lambda *a: {'playlists': {}}
    assert hot._find_active_row(client) is None
