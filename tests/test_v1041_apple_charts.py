"""v1.0.41 Apple Music 四榜自动建单/置顶/封面脚本单元测试。"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
INTEGRATIONS = ROOT / 'integrations'
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


def _projection(tracks):
    """tracks: [(nav, plex, title, artist, album, guid)] -> catalog-map 结构。"""
    return {
        'nav_tracks': {t[0]: t[1] for t in tracks},
        'items': {str(t[1]): {'title': t[2], 'artist': t[3], 'album': t[4], 'guid': t[5]} for t in tracks},
    }


def test_chart_names_align_with_pin_targets_and_new_api_domain():
    import pin_chart_playlists as pin
    import refresh_apple_charts as rac

    assert 'rss.marketingtools.apple.com/api/v2/' in rac.APPLE_API
    sorts = []
    for chart in rac.CHARTS:
        target = pin.target_for_name(chart['name'])
        assert target is not None and target['new_name'] == chart['name']
        sorts.append(target['plex_sort'])
        assert (ROOT / 'integrations' / 'pin_chart_playlists.py').exists()
    assert sorts == ['000_02', '000_03', '000_04', '000_05']
    # 同步兼容历史/订阅名称，避免重复建单。
    assert pin.target_for_name('Apple Music 排行榜 · US · 每日')['key'] == 'apple_us_albums'
    assert pin.target_for_name('Apple Music 热门歌曲所属专辑榜 · JP · 每日')['key'] == 'apple_jp_songs'


def test_artist_tokens_split_multiple_separators():
    import refresh_apple_charts as rac

    assert 'artist' in rac.artist_tokens('Artist / Guest & More')
    assert rac.artist_tokens('A & B') & rac.artist_tokens('A, B, C')
    assert rac.norm('Last Christmas (Single Version)') == 'lastchristmas'


def test_match_songs_rejects_wrong_artist_and_dedupes_guid_in_rank_order():
    import refresh_apple_charts as rac

    index = rac.build_catalog_index(_projection([
        ('n1', 'p1', 'Song One', 'Alice', 'Album A', 'guid-alice'),
        ('n2', 'p2', 'Song One', 'Bob', 'Album B', 'guid-bob'),
        ('n3', 'p3', 'Song Two', 'Carol', 'Album C', 'guid-carol'),
    ]))
    entries = [
        {'name': 'Song One', 'artistName': 'Alice'},
        {'name': 'Song One', 'artistName': 'Bob'},
        {'name': 'Song One (Radio Edit)', 'artistName': 'Alice'},  # 同 guid 去重，不重复收入
        {'name': 'Song Two', 'artistName': 'Wrong Artist'},       # 歌手不匹配，拒绝误配
    ]
    matched = rac.match_song_entries(entries, index)
    assert [t['nav'] for t in matched] == ['n1', 'n2']
    assert [t['plex'] for t in matched] == ['p1', 'p2']


def test_match_albums_by_artist_and_sort_tracks_by_plex_index(tmp_path):
    import refresh_apple_charts as rac

    index = rac.build_catalog_index(_projection([
        ('n1', '10', 'Track 2', 'Singer', 'Echo', 'g1'),
        ('n2', '11', 'Track 1', 'Singer', 'Echo', 'g2'),
        ('n3', '20', 'Other', 'Different', 'Echo', 'g3'),
        ('n4', '30', 'Next', 'Singer', 'Later Album', 'g4'),
    ]))
    entries = [
        {'name': 'Echo (Deluxe)', 'artistName': 'Singer'},
        {'name': 'Later Album', 'artistName': 'Singer'},
    ]
    albums = rac.match_album_entries(entries, index)
    assert [[t['nav'] for t in tracks] for _, tracks in albums] == [['n1', 'n2'], ['n4']]

    plex_db = tmp_path / 'plex.db'
    db = sqlite3.connect(plex_db)
    db.execute('CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, parent_id INTEGER, "index" INTEGER)')
    db.executemany('INSERT INTO metadata_items VALUES (?,?,?)', [(10, 1, 2), (11, 1, 1), (20, 2, 1), (30, 3, 1)])
    db.commit()
    db.close()
    ordered = rac.order_album_tracks(str(plex_db), albums)
    assert [t['nav'] for t in ordered[0][1]] == ['n2', 'n1']
    assert [entry['name'] for entry, _ in ordered] == ['Echo (Deluxe)', 'Later Album']


def test_v3_names_have_no_numeric_prefix_and_support_aliases():
    import pin_chart_playlists as pin

    assert pin.COVER_VERSION == 3
    for target in pin.TARGETS:
        assert not target['new_name'].startswith(tuple('0123456789'))
        assert target['new_name'].startswith('# ')
        assert not target['plex_name'].startswith(tuple('0123456789'))
        assert target['plex_name'].isascii() is False or 'Apple Music' in target['plex_name'] or target['plex_name'] == '网易云热歌榜'
    assert pin.target_for_name('# 网易云热歌榜')['plex_name'] == '网易云热歌榜'
    assert pin.target_for_name('01 · 网易云热歌榜')['key'] == 'netease_hot'
    assert pin.target_for_name('Apple Music 美区热门歌曲')['key'] == 'apple_us_songs'


def test_normalization_suffixes_fullwidth_multiarist_and_album_containment():
    import refresh_apple_charts as rac

    assert rac.norm('Ｍｒｓ． ＧＲＥＥＮ ＡＰＰＬＥ') == 'mrsgreenapple'
    assert rac.norm('Song (feat. Guest) - Single') == 'song'
    assert rac.norm('Track - EP') == 'track'
    assert rac.norm('Song feat. Someone') == 'song'
    assert rac.artist_tokens('Ａ＆Ｂ／Ｃ') & rac.artist_tokens('B, D')
    index = rac.build_catalog_index(_projection([
        ('n1', '1', '曲名', '歌手A', 'Echoes (Deluxe)', 'g1'),
        ('n2', '2', '歌二', 'Various Artists', 'Compilation', 'g2'),
        ('n3', '3', '歌三', 'Another', 'Compilation', 'g3'),
    ]))
    albums = rac.match_album_entries([
        {'name': 'Echo', 'artistName': '歌手A'},              # 专辑名包含匹配
        {'name': 'Compilation', 'artistName': 'Various Artists'},  # 合辑整张匹配
    ], index)
    assert [[t['nav'] for t in tracks] for _, tracks in albums] == [['n1'], ['n2', 'n3']]
