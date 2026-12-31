"""2026-12-31 「已删除 · wsdbb72喜欢的音乐」事故回归测试。

事故链：订阅歌单原子替换/去重后 Navidrome 侧 ID 消失 → 旧版 library_sync 把存活的
Plex 侧改名「已删除 · …」墓碑；同日远程歌单部分拉取把 2556 首覆盖成 800 首。
本文件锁定两条防线：
1. library_sync 对注册表内订阅/榜单歌单绝不墓碑化（无签名、无 managed 名也要靠注册表名单兜底）；
2. 防截断 guard 只在「确认缩减」时拦截，歌单增长/小歌单重排不误伤。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for path in (ROOT, ROOT / 'integrations'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import library_sync as ls  # noqa: E402
import playlist_import as pi  # noqa: E402
from test_library_sync_protection import FakeSync  # noqa: E402

SIG = '- Presented by MusicOps'


def _write_sub_registry(tmp_path, name='wsdbb72喜欢的音乐', nav_id='registry-nav'):
    (tmp_path / 'sub-playlist-sync.json').write_text(
        __import__('json').dumps({
            'items': {'u:netease-1': {'nav_uid': 'uid1', 'nav_pl_id': nav_id, 'name': name}},
        }, ensure_ascii=False), encoding='utf-8')


# ── 事故本体：无签名订阅歌单，nav ID 去重/原子替换后消失，Plex 存活 → 绝不改名墓碑 ──
def test_unsigned_stale_pair_with_registry_name_is_never_tombstoned(tmp_path):
    _write_sub_registry(tmp_path)
    stale = {
        'nav': '6vSWG-deleted-id', 'plex': '157519',
        'snapshot': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1'], 'comment': ''},
        'snapshot_nav': {'name': 'wsdbb72喜欢的音乐 · 来自 Plex', 'songs': ['s1'], 'comment': ''},
    }
    # 注册表指向新 nav ID（原子替换后），旧 pair 引用的 nav 已不存在。
    nav = {
        'registry-nav': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1', 's2'], 'comment': ''},
    }
    plex = {
        '157519': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1'], 'comment': ''},
    }
    sync = FakeSync(tmp_path, {'pairs': [stale], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.report['archived'] == 0, '注册表内订阅歌单绝不能被改名「已删除 ·」'
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []
    assert sync.nav_updates == []
    assert 'protected-missing' in sync.backups
    assert sync.report['protected_missing_relinked'] == 1
    # 存活的 Plex 侧保留原名（并被补上托管签名），而不是被改名墓碑。
    assert sync._plex['157519']['name'] == 'wsdbb72喜欢的音乐'
    assert sync._plex['157519']['comment'] == SIG
    # 旧映射被安全摘除，等待按名重链。
    assert all(p.get('deleted') or p['nav'] != '6vSWG-deleted-id' for p in sync.state['pairs'])


# ── 榜单歌单：managed 名单兜底（当天「已删除 · Apple Music 美区热门专辑」同因）──
def test_managed_chart_base_never_tombstoned_even_unsigned(tmp_path):
    stale = {
        'nav': 'old-chart', 'plex': 'gone-plex',
        'snapshot': {'name': 'Apple Music 美区热门专辑', 'songs': ['s1'], 'comment': ''},
    }
    nav = {'new-chart': {'name': 'Apple Music 美区热门专辑', 'songs': ['s1'], 'comment': ''}}
    sync = FakeSync(tmp_path, {'pairs': [stale], 'operations': {}}, nav, {})
    sync.playlists()

    # managed 歌单 pair 在入口处即被整体跳过：绝不墓碑化、绝不重写、也不标记删除。
    assert sync.report['archived'] == 0
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []
    assert sync.nav_updates == []
    assert not stale.get('deleted')
    assert sync.backups == []


# ── 双侧都活着但 Plex 侧已被改名为墓碑：恢复名称而不是再复制一份 ──
def test_tombstoned_plex_side_is_restored_and_relinked(tmp_path):
    _write_sub_registry(tmp_path)
    stale = {
        'nav': 'stale-nav', 'plex': '157882',
        'snapshot': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1'], 'comment': ''},
    }
    nav = {'registry-nav': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1', 's2'], 'comment': ''}}
    plex = {'157882': {'name': '已删除 · wsdbb72喜欢的音乐', 'songs': ['s1'], 'comment': ''}}
    sync = FakeSync(tmp_path, {'pairs': [stale], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.report['archived'] == 0
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []
    assert sync.meta_updates and sync.meta_updates[0][0] == '157882'
    assert sync.meta_updates[0][1]['name'] == 'wsdbb72喜欢的音乐'
    assert SIG in sync.meta_updates[0][1]['comment']
    assert sync.created_ops == []


# ── 防截断 guard：只在确认缩减时拦截 ──────────────────────────────────────
def test_guard_allows_growth_and_reorder():
    assert pi.truncation_guard_block(list('abcdefghij'), list('bacdefghijk'), True, False, True) is None
    # 小歌单增长：旧逻辑会被 MIN_FLOOR=50 误伤，修复后必须放行。
    assert pi.truncation_guard_block(list('0123456789'), list('0123456789ab'), True, False, True) is None
    # 纯尾部追加永不禁。
    assert pi.truncation_guard_block(list('0123456789'), list('0123456789' + 'xy'), True, False, True) is None


def test_guard_allows_mild_shrink_and_clearance():
    existing = list('0123456789') * 10  # 100 首
    assert pi.truncation_guard_block(existing, existing[:80], True, False, True) is None
    # 显式 allow_truncate 放行（清空/归档场景）。
    assert pi.truncation_guard_block(existing, existing[:10], True, True, True) is None
    # 非重写场景/空歌单直接放行。
    assert pi.truncation_guard_block(existing, [], False, False, True) is None
    assert pi.truncation_guard_block([], ['a', 'b'], True, False, False) is None


def test_guard_blocks_hard_truncation_with_message():
    existing = list('0123456789') * 256  # 2560 首
    message = pi.truncation_guard_block(existing, existing[:800], True, False, True)
    assert message and '防截断保护' in message and '2560' in message and '800' in message
