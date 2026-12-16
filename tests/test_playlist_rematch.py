"""歌单匹配回归：原专辑优先、合辑副本不抢占、已匹配条目可重新匹配。"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for p in (ROOT, INTEGRATIONS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _nav_db(tmp_path):
    db_path = tmp_path / 'nav.db'
    db = sqlite3.connect(db_path)
    db.execute('create table user(id text primary key, is_admin int)')
    db.execute('create table library(id text primary key)')
    db.execute('create table user_library(user_id text, library_id text)')
    db.execute(
        'create table media_file(id text, title text, artist text, album text, '
        'album_artist text, compilation int, duration real, missing int, library_id text)'
    )
    db.execute("insert into user values('u1', 1)")
    db.execute("insert into library values('l1')")
    db.execute(
        "insert into media_file values('nav-comp', '不是因为寂寞才想你', 'T.R.Y.', "
        "'80、90网络歌曲', '群星', 1, 260.45, 0, 'l1')"
    )
    db.execute(
        "insert into media_file values('nav-orig', '不是因为寂寞才想你', 'T.R.Y.', "
        "'精彩TRY', 'T.R.Y.', 0, 260.45, 0, 'l1')"
    )
    db.commit()
    db.close()
    return db_path


def test_pick_prefers_original_release_over_compilation_copy():
    import playlist_import as pi

    comp = {
        'id': 'nav-comp', 'title': '不是因为寂寞才想你', 'artist': 'T.R.Y.',
        'album': '80、90网络歌曲', 'album_artist': '群星', 'duration': 260.45,
    }
    orig = {
        'id': 'nav-orig', 'title': '不是因为寂寞才想你', 'artist': 'T.R.Y.',
        'album': '精彩TRY', 'album_artist': 'T.R.Y.', 'duration': 260.45,
    }
    assert pi.pick([comp, orig], '不是因为寂寞才想你', 'T.R.Y.', album='精彩TRY', duration=260.45)['id'] == 'nav-orig'
    assert pi.pick([comp], '不是因为寂寞才想你', 'T.R.Y.', album='精彩TRY', duration=260.45)['id'] == 'nav-comp'
    assert pi.pick([comp], '不是因为寂寞才想你', 'T.R.Y.', album='80、90网络歌曲', duration=260.45)['id'] == 'nav-comp'
    # catalog-map 合辑条目 artist 常为专辑艺人（群星），即使没有 album_artist/compilation 字段也能识别。
    comp_plex = {
        'id': 'nav-comp', 'title': '不是因为寂寞才想你', 'artist': '群星',
        'album': '80、90网络歌曲', 'duration': 260.45,
    }
    assert pi._is_compilation_song(comp_plex)


def test_nav_db_index_keeps_album_artist_and_replaces_compilation_match(tmp_path):
    import playlist_import as pi

    db_path = _nav_db(tmp_path)
    service = type('Svc', (), {'config': {'nav_db': str(db_path), 'state_dir': str(tmp_path / 'state')}})()
    pi._NAV_DB_INDEX_CACHE.clear()
    index = pi._load_nav_db_index(service, 'u1')
    items = index[pi.norm('不是因为寂寞才想你')]
    comp = next(x for x in items if x['id'] == 'nav-comp')
    orig = next(x for x in items if x['id'] == 'nav-orig')
    assert comp['album_artist'] == '群星' and comp['compilation'] == 1
    assert orig['album_artist'] == 'T.R.Y.' and orig['compilation'] == 0

    # 模拟 _sync_single_subscription 中的重新匹配：旧条目是合辑版，但曲库已有原专辑。
    existing_meta = {'id': 'nav-comp', 'title': '不是因为寂寞才想你', 'artist': 'T.R.Y.', 'album': '80、90网络歌曲', 'duration': 260.45}
    candidates = [existing_meta] + [x for x in items if x['id'] != 'nav-comp']
    better = pi.pick(candidates, '不是因为寂寞才想你', 'T.R.Y.', album='精彩TRY', duration=260.45)
    assert better['id'] == 'nav-orig'
