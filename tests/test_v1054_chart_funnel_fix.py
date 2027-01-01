"""2027-01 排行榜漏斗修复：收紧专辑/艺人匹配与缺失曲目高优补单。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT, ROOT / 'integrations'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))


def _projection(tracks):
    return {
        'nav_tracks': {t[0]: t[1] for t in tracks},
        'items': {str(t[1]): {'title': t[2], 'artist': t[3], 'album': t[4], 'guid': t[5]} for t in tracks},
    }


def test_short_substring_and_various_artists_no_longer_mis_match():
    import refresh_apple_charts as rac

    index = rac.build_catalog_index(_projection([
        ('n1', '1', 'Huayño Phuju', 'Los Thuthanaka', 'Los Thuthanaka', 'g1'),
        ('n2', '2', '永远的快乐', '张惠妹', 'Star', 'g2'),
        ('n3', '3', 'Echo Song', 'Singer', 'Echoes (Deluxe)', 'g3'),
        ('n4', '4', 'Track A', 'Various Artists', 'Real Compilation', 'g4'),
    ]))
    albums = rac.match_album_entries([
        {'name': 'HANA', 'artistName': 'HANA'},
        {'name': 'RAPSTAR 2026 RAPSTAR CAMP', 'artistName': 'Various Artists'},
        {'name': 'Echo', 'artistName': 'Singer'},
        {'name': 'Real Compilation', 'artistName': 'Various Artists'},
    ], index)
    assert [[t['nav'] for t in tracks] for _, tracks in albums] == [['n3'], ['n4']]


def test_artist_short_substring_no_longer_matches_wrong_singer():
    import refresh_apple_charts as rac

    index = rac.build_catalog_index(_projection([
        ('n1', '1', 'I Want to Be Here', 'case/lang/veirs', 'case/lang/veirs', 'g1'),
        ('n2', '2', 'Be Her', 'Ella Langley', 'Be Her - Single', 'g2'),
    ]))
    matched = rac.match_song_entries([
        {'name': 'Be Her', 'artistName': 'Ella Langley'},
    ], index)
    assert [t['nav'] for t in matched] == ['n2']


def test_update_navidrome_charts_reports_list_failure(monkeypatch):
    import refresh_apple_charts as rac

    class Broken:
        def call(self, *args, **kwargs):
            raise TimeoutError('timed out')

    monkeypatch.setattr(rac.time, 'sleep', lambda *_: None)
    results = rac.update_navidrome_charts({}, {'us_songs': {'nav_ids': ['1']}}, Broken())
    assert len(results) == 1
    assert results[0]['action'] == 'error' and results[0]['retryable'] is True


def test_hot_ingest_submits_only_missing_tracks_with_priority(monkeypatch, tmp_path):
    import refresh_hot_playlist as rh

    calls = []

    def fake_save(name, lines, plat, subscribe, interval_hours, complete_album=False, **kwargs):
        calls.append((name, lines, plat, subscribe, complete_album, kwargs))
        return {'playlist_id': 'hot-missing-test', 'queued': len(lines)}

    monkeypatch.setattr(rh, '_rac_module', lambda: sys.modules['refresh_apple_charts'])
    import musicops_bridge
    monkeypatch.setattr(musicops_bridge, '_save_and_enqueue_lines', fake_save)
    cfg = {'state_dir': str(tmp_path)}
    missing = [{'id': 1969822728, 'title': '慢冷 (Live)', 'artist': '曾沛慈'}]
    rh.ingest_missing(cfg, missing)
    assert len(calls) == 1
    assert calls[0][1] == ['曾沛慈 - 慢冷 (Live)']
    assert calls[0][5].get('priority') == 2
    state = json.loads((tmp_path / 'hot-playlist-ingest.json').read_text())
    assert state['submitted'] == 1 and state['pending'] == []


def test_plex_mirror_skips_charts_with_navidrome_error(monkeypatch):
    import refresh_apple_charts as rac

    calls = []
    monkeypatch.setattr(rac, 'plex_xml', lambda *a, **kw: None)
    monkeypatch.setattr(rac, 'plex_request', lambda *a, **kw: calls.append((a, kw)) or (200, b''))
    counts = rac.mirror_plex_for_user(
        {}, 'tok', 'user', 'machine', {}, {}, {}, skip_charts={c['key'] for c in rac.CHARTS})
    assert not calls
    assert counts['unchanged'] == 4
