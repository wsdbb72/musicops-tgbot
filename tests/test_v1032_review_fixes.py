"""v1.0.32 新一轮深度自审修复回归测试。"""

import sqlite3
import time
from pathlib import Path

import pytest


def test_large_playlist_refuses_unbounded_search3_fallback(monkeypatch):
    from integrations import playlist_import

    calls = []
    monkeypatch.setattr(playlist_import, 'search_one', lambda _c, t: calls.append(t) or None)
    tracks = [{'title': f'Song {i}', 'artist': 'Artist'} for i in range(60)]
    with pytest.raises(playlist_import.AccountError) as exc:
        playlist_import._match_tracks_with_index(object(), None, tracks)
    assert exc.value.code == 'temp_unavailable'
    assert calls == [], '超过阈值时禁止回退大批量 search3'


def test_search3_fallback_circuit_breaks_on_consecutive_errors(monkeypatch):
    from integrations import playlist_import

    calls = []

    def failing_search(_c, t):
        calls.append(t)
        raise TimeoutError('navidrome slow')

    monkeypatch.setattr(playlist_import, 'search_one', failing_search)
    tracks = [{'title': f'Song {i}', 'artist': 'Artist'} for i in range(10)]
    with pytest.raises(playlist_import.AccountError) as exc:
        playlist_import._match_tracks_with_index(object(), None, tracks)
    assert exc.value.code == 'temp_unavailable'
    assert len(calls) == playlist_import.SEARCH3_MAX_CONSECUTIVE_ERRORS


def test_listening_schema_retries_when_initially_missing(tmp_path):
    from integrations.listening_api import ListeningStore

    account_db = tmp_path / 'accounts.sqlite'
    activity_db = tmp_path / 'activity.sqlite'
    sqlite3.connect(account_db).close()

    # 启动时 activity_db 尚不存在，绝不可永久置 _schema_ready = True
    store = ListeningStore(account_db, activity_db)
    assert store._schema_ready is False

    # 随后建库并跳过 5s 冷却后应能自动完成 schema 与 backfill
    with sqlite3.connect(activity_db) as con:
        con.executescript('''
            CREATE TABLE events(
                id TEXT PRIMARY KEY,
                uid TEXT,
                kind TEXT,
                source TEXT,
                track TEXT,
                artist TEXT,
                seconds REAL,
                count INT,
                at REAL
            );
            INSERT INTO events(id, uid, kind, source, track, artist, seconds, count, at)
            VALUES('p1', 'u1', 'play', 'nav', 'T1', 'A1', 180, 1, 1700000000);
        ''')
    store._schema_retry_after = 0.0
    store._ensure_schema_once()
    assert store._schema_ready is True
    with sqlite3.connect(activity_db) as con:
        cnt = con.execute('SELECT COUNT(*) FROM event_changes').fetchone()[0]
    assert cnt == 1


def test_listening_artwork_shares_8s_budget_across_upstreams(tmp_path, monkeypatch):
    from integrations.listening_api import ListeningStore

    account_db = tmp_path / 'accounts.sqlite'
    activity_db = tmp_path / 'activity.sqlite'
    nav_db = tmp_path / 'nav.db'
    sqlite3.connect(account_db).close()
    sqlite3.connect(activity_db).close()
    with sqlite3.connect(nav_db) as con:
        con.executescript('''
            CREATE TABLE media_file(id TEXT, album_id TEXT, missing INT, has_cover_art INT);
            INSERT INTO media_file VALUES('t1', 'alb1', 0, 1);
        ''')
    store = ListeningStore(account_db, activity_db, nav_db=nav_db, config={'nav_url': 'http://127.0.0.1:4533'})
    monkeypatch.setattr(store, '_nav_credentials', lambda: ('admin', 'pass'))

    timeouts = []

    def fake_fetch(_url, headers=None, timeout=8.0):
        timeouts.append(timeout)
        return None

    def fake_plex(_track_id, timeout=8.0):
        timeouts.append(timeout)
        return (b'\xff\xd8\xff', 'image/jpeg')

    monkeypatch.setattr(store, '_fetch_image_bytes', fake_fetch)
    monkeypatch.setattr(store, '_fetch_plex_artwork', fake_plex)
    img = store.artwork('t1')
    assert img == (b'\xff\xd8\xff', 'image/jpeg')
    assert len(timeouts) == 2
    assert timeouts[0] <= 4.5
    assert timeouts[1] <= 8.0
