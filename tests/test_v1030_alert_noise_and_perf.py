"""v1.0.30 回归测试：告警防抖去噪与歌单索引匹配性能优化。"""
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'integrations') not in sys.path:
    sys.path.insert(0, str(ROOT / 'integrations'))

from integrations.activity import Activity  # noqa: E402
from integrations import playlist_import as pi  # noqa: E402


def _deliveries(act: Activity):
    with act.db() as db:
        return [dict(r) for r in db.execute('SELECT * FROM deliveries ORDER BY created').fetchall()]


def test_library_batch_timeout_debounced_until_third_consecutive_failure():
    with tempfile.TemporaryDirectory() as tmp:
        act = Activity({'state_dir': tmp, 'admin_tg_id': 123456})
        key = 'library-batch:read_native_favorites:TimeoutError'
        msg = '2 个账号的读取 Navidrome 收藏暂未完成（TimeoutError）。下轮会重试。'

        act.alert(key, msg)
        act.alert(key, msg)
        assert _deliveries(act) == [], '前两次批量超时不应推送 TG'

        # 第 2 次后恢复应清零计数且静默不发恢复消息
        act.recovered(key, '已恢复')
        assert _deliveries(act) == []

        act.alert(key, msg)
        act.alert(key, msg)
        assert _deliveries(act) == []

        act.alert(key, msg)
        rows = _deliveries(act)
        assert len(rows) == 1
        assert 'TimeoutError' in rows[0]['text']


def test_failed_unit_and_job_debounced_until_third_failure():
    with tempfile.TemporaryDirectory() as tmp:
        act = Activity({'state_dir': tmp, 'admin_tg_id': 123456})
        for key in ('failed-unit:navidrome-sub-playlist-sync.service', 'job:navidrome-daily.service'):
            act.alert(key, f'{key} 执行失败')
            act.alert(key, f'{key} 执行失败')
            assert not any(key in r['id'] for r in _deliveries(act))
            act.alert(key, f'{key} 执行失败')
            assert any(key in r['id'] for r in _deliveries(act))


def test_short_recovery_under_30_minutes_is_silent():
    with tempfile.TemporaryDirectory() as tmp:
        act = Activity({'state_dir': tmp, 'admin_tg_id': 123456})
        with patch('integrations.activity.time.time', return_value=100000.0):
            act.alert('service:plex', 'plex 检查异常')
        assert len(_deliveries(act)) == 1
        # 15 分钟后恢复：低于 30 分钟门槛，静默恢复不发成对噪音
        with patch('integrations.activity.time.time', return_value=100900.0):
            act.recovered('service:plex', 'plex 恢复正常')
        assert len(_deliveries(act)) == 1


def test_large_miss_batch_upgrades_to_full_nav_db_without_search3_storm():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        nav_db = tmp_path / 'navidrome.db'
        con = sqlite3.connect(nav_db)
        con.executescript('''
            CREATE TABLE user(id TEXT PRIMARY KEY, is_admin INT);
            CREATE TABLE media_file(id TEXT PRIMARY KEY, title TEXT, artist TEXT, album TEXT, album_artist TEXT, compilation INT, duration REAL, missing INT);
            INSERT INTO user VALUES('u1', 1);
            INSERT INTO media_file VALUES('s1', '晴天', '周杰伦', '叶惠美', '周杰伦', 0, 269.0, 0);
        ''')
        con.commit()
        con.close()

        # 不完整的 catalog-map.json（complete=False）
        (tmp_path / 'catalog-map.json').write_text(
            '{"nav_tracks":{"c1":"p1"},"items":{"p1":{"title":"Other","artist":"Other"}}}',
            encoding='utf-8',
        )

        class DummyService:
            config = {'nav_db': str(nav_db), 'state_dir': str(tmp_path)}

        class BoomClient:
            def call(self, *args, **kwargs):
                raise AssertionError('大批量未命中应升级直读完整 nav_db，绝不轰炸 search3')

        pi._NAV_DB_INDEX_CACHE.clear()
        idx = pi._load_nav_db_index(DummyService(), 'u1', prefer_catalog_map=True)
        assert idx is not None and getattr(idx, 'complete', True) is False
        tracks = [{'title': '晴天', 'artist': '周杰伦'}] + [{'title': f'Missing {i}', 'artist': 'Nobody'} for i in range(25)]
        hits = pi._match_tracks_with_index(BoomClient(), idx, tracks, service=DummyService(), uid='u1')
        assert hits[0] is not None and hits[0]['id'] == 's1'
        assert pi.MATCH_WORKERS <= 2
