"""版本限定词与歌单匹配回归测试：防止 Live/Remix/Acoustic/伴奏/倍速等版本互相误配。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_version_tokens_word_boundary():
    from integrations import playlist_import as pi

    assert pi.version_tokens('Alive') == frozenset()
    assert pi.version_tokens('Demons') == frozenset()
    assert pi.version_tokens('Discover') == frozenset()
    assert pi.version_tokens('Song (Live)') == frozenset({'live'})
    assert pi.version_tokens('Song (Live) (Remix)') == frozenset({'live', 'remix'})
    assert pi.version_tokens('IVY -acoustic ver-') == frozenset({'acoustic'})
    assert pi.version_tokens('Song (0.8x)') == frozenset({'speed:0.8x'})
    assert pi.version_tokens('Song (1.0x)') == frozenset({'speed:1x'})
    assert pi.version_tokens('触电 (完整版)') == frozenset()
    assert pi.version_tokens('寂寞沙洲冷 (伴奏)') == frozenset({'instrumental'})


def test_pick_rejects_other_version():
    from integrations import playlist_import as pi

    songs = [
        {'id': 'a', 'title': 'Keep You Mine', 'artist': 'NOTD', 'album': 'Keep You Mine'},
        {'id': 'b', 'title': 'Keep You Mine (Acoustic)', 'artist': 'NOTD', 'album': 'Keep You Mine (Acoustic)'},
    ]
    assert pi.pick(songs, 'Keep You Mine (Acoustic)', 'NOTD')['id'] == 'b'
    assert pi.pick(songs, 'Keep You Mine', 'NOTD')['id'] == 'a'
    assert pi.pick(songs, 'Keep You Mine (Live)', 'NOTD') is None


def test_pick_prefers_album_and_duration_and_rejects_far_duration():
    from integrations import playlist_import as pi

    songs = [
        {'id': 'a', 'title': 'Song', 'artist': 'X', 'album': 'A', 'duration': 230},
        {'id': 'b', 'title': 'Song', 'artist': 'X', 'album': 'B', 'duration': 215},
    ]
    assert pi.pick(songs, 'Song', 'X', album='B', duration=214)['id'] == 'b'
    assert pi.pick(songs, 'Song', 'X', duration=300) is None
    assert pi.pick([{'id': 'c', 'title': 'Song (Live)', 'artist': 'X', 'duration': 225}], 'Song', 'X', duration=210) is None


def test_entry_index_uses_version_aware_match():
    from integrations import playlist_import as pi

    idx = pi._build_entry_index([
        {'id': '1', 'title': 'Song (Live)', 'artist': 'X'},
        {'id': '2', 'title': 'Song', 'artist': 'X'},
    ])
    assert pi._find_matching_entry_id({'title': 'Song', 'artist': 'X'}, idx) == '2'
    assert pi._find_matching_entry_id({'title': 'Song (Live)', 'artist': 'X'}, idx) == '1'
    assert pi._find_matching_entry_id({'title': 'Song (Remix)', 'artist': 'X'}, idx) is None
