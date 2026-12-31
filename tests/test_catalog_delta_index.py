"""回归测试：catalog-map + nav_db 增量索引合并，避免机械盘全表扫描 navidrome.db。"""
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
for p in (ROOT, INTEGRATIONS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _build_nav_db(tmp_path):
    db_path = tmp_path / 'navidrome.db'
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE user (id TEXT PRIMARY KEY, is_admin INTEGER DEFAULT 0);
        CREATE TABLE library (id INTEGER PRIMARY KEY);
        CREATE TABLE user_library (user_id TEXT, library_id INTEGER);
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY,
            title TEXT,
            artist TEXT,
            album TEXT,
            album_artist TEXT,
            compilation INTEGER DEFAULT 0,
            duration REAL DEFAULT 0,
            missing INTEGER DEFAULT 0,
            library_id INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        );
        INSERT INTO library (id) VALUES (1);
        INSERT INTO user (id, is_admin) VALUES ('u-admin', 1);
        """
    )
    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    con.execute(
        "INSERT INTO media_file VALUES ('old-1', '旧歌', '旧歌手', '旧专辑', '旧歌手', 0, 200.0, 0, 1, '2025-01-01 00:00:00', '2025-01-01 00:00:00')"
    )
    con.execute(
        "INSERT INTO media_file VALUES ('new-1', '新入库歌', '新歌手', '新专辑', '新歌手', 0, 215.0, 0, 1, ?, ?)",
        (now_iso, now_iso),
    )
    con.execute(
        "INSERT INTO media_file VALUES ('comp-1', '同名曲', '原唱', '群星合辑', '群星', 1, 240.0, 0, 1, '2025-01-01 00:00:00', '2025-01-01 00:00:00')"
    )
    con.execute(
        "INSERT INTO media_file VALUES ('orig-1', '同名曲', '原唱', '原版专辑', '原唱', 0, 240.0, 0, 1, '2025-01-01 00:00:00', '2025-01-01 00:00:00')"
    )
    con.commit()
    con.close()
    return db_path


def test_catalog_map_plus_delta_is_complete_and_includes_new_tracks(tmp_path):
    import playlist_import as pi

    db_path = _build_nav_db(tmp_path)
    (tmp_path / 'catalog-map.json').write_text(
        json.dumps({
            'updated_at': time.time() - 600,
            'nav_tracks': {'old-1': 'p1', 'comp-1': 'p2', 'orig-1': 'p3'},
            'items': {
                'p1': {'title': '旧歌', 'artist': '旧歌手', 'album': '旧专辑', 'duration': 200.0},
                'p2': {'title': '同名曲', 'artist': '原唱', 'album': '群星合辑', 'duration': 240.0},
                'p3': {'title': '同名曲', 'artist': '原唱', 'album': '原版专辑', 'duration': 240.0},
            },
        }),
        encoding='utf-8',
    )
    service = type('Svc', (), {'config': {'nav_db': str(db_path), 'state_dir': str(tmp_path)}})()
    pi._NAV_DB_INDEX_CACHE.clear()
    pi._CATALOG_MAP_CACHE.clear()

    idx = pi._load_nav_db_index(service, 'u-admin', prefer_catalog_map=True)
    assert idx is not None
    assert idx.complete is True
    assert idx.source == 'catalog-map+delta'
    assert pi.norm('旧歌') in idx
    assert pi.norm('新入库歌') in idx

    # 大批量未命中时不应回退全表扫描 nav_db，也不应触发 search3
    class BoomClient:
        def call(self, *a, **k):
            raise AssertionError('不应触发 search3')

    tracks = [{'title': '新入库歌', 'artist': '新歌手'}] + [{'title': f'缺失{i}', 'artist': '无'} for i in range(30)]
    hits = pi._match_tracks_with_index(BoomClient(), idx, tracks, service=service, uid='u-admin')
    assert hits[0] and hits[0]['id'] == 'new-1'
    assert all(h is None for h in hits[1:])


def test_hydrate_candidates_from_nav_db_enriches_compilation_fields(tmp_path):
    import playlist_import as pi

    db_path = _build_nav_db(tmp_path)
    service = type('Svc', (), {'config': {'nav_db': str(db_path), 'state_dir': str(tmp_path)}})()
    raw = [
        {'id': 'comp-1', 'title': '同名曲', 'artist': '原唱', 'album': '群星合辑', 'duration': 240.0},
        {'id': 'orig-1', 'title': '同名曲', 'artist': '原唱', 'album': '原版专辑', 'duration': 240.0},
    ]
    enriched = pi._hydrate_candidates_from_nav_db(service, raw)
    by_id = {c['id']: c for c in enriched}
    assert by_id['comp-1']['album_artist'] == '群星'
    assert by_id['comp-1']['compilation'] == 1
    assert by_id['orig-1']['album_artist'] == '原唱'
    assert by_id['orig-1']['compilation'] == 0
    best = pi.pick(enriched, '同名曲', '原唱', album='原版专辑', duration=240.0)
    assert best['id'] == 'orig-1'
