"""Regression tests for the 2027-01-01 duplicate/shadow Plex playlist incident.

Locked invariants:
1. Local snapshots (`` · 来自 Plex`` / `` · 来自 Navidrome`` / ``已删除 · ``
   tombstones) never cross-sync in either direction.
2. Managed/subscribed/chart playlists are Navidrome-authoritative: Plex-only edits
   are overwritten from Navidrome, conflicts never fork a Plex copy, and pending
   write intents still defer Plex writes.
3. Syncing a protected playlist to Plex reuses/dedupes an existing same-name Plex
   playlist instead of creating a second copy with an import suffix.
"""
import collections
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
for path in (ROOT, ROOT / 'integrations'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import library_sync as ls  # noqa: E402
from test_library_sync_protection import FakeSync  # noqa: E402
from test_v1051_timeout_selfheal import _write_intent_for  # noqa: E402

SIG = '- Presented by MusicOps'


class DeletingFakeSync(FakeSync):
    """FakeSync with Plex DELETE support for target-dedup assertions."""

    def __init__(self, tmp_path, state, nav, plex):
        super().__init__(tmp_path, state, nav, plex)
        self.deleted_plex = []
        self.write_call = lambda fn, *args, **kwargs: fn(*args, **kwargs)

    def plex(self, path, method='GET', **params):
        if method == 'DELETE' and path.startswith('/playlists/'):
            key = path.rsplit('/', 1)[-1]
            self.deleted_plex.append(key)
            self._plex.pop(key, None)
            return {}
        raise AssertionError((method, path, params))


def test_local_snapshot_names_detected_in_both_languages_and_tombstones():
    assert ls.is_local_snapshot_playlist_name('歌单 · 来自 Plex')
    assert ls.is_local_snapshot_playlist_name('前缀 · 来自 Navidrome 后缀')
    assert ls.is_local_snapshot_playlist_name('已删除 · 歌单')
    assert not ls.is_local_snapshot_playlist_name('普通歌单')
    assert not ls.is_local_snapshot_playlist_name('')


def test_snapshot_and_tombstone_playlists_never_cross_sync(tmp_path):
    nav = {
        'n1': {'name': '普通歌单 · 来自 Plex', 'songs': ['s1'], 'comment': ''},
        'n2': {'name': '普通歌单 · 来自 Navidrome', 'songs': ['s1'], 'comment': ''},
        'n3': {'name': '已删除 · 普通歌单', 'songs': ['s1'], 'comment': ''},
    }
    plex = {
        'p1': {'name': '普通歌单 · 来自 Plex', 'songs': ['s2'], 'comment': ''},
        'p2': {'name': '普通歌单 · 来自 Navidrome', 'songs': ['s2'], 'comment': ''},
    }
    sync = FakeSync(tmp_path, {'pairs': [], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.created_ops == []
    assert sync.state['pairs'] == []
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []


def test_pair_with_snapshot_names_is_skipped_without_writes(tmp_path):
    pair = {'nav': 'n1', 'plex': 'p1',
            'snapshot': {'name': '普通歌单', 'songs': ['s1'], 'comment': ''}}
    nav = {'n1': {'name': '普通歌单 · 来自 Navidrome', 'songs': ['s1', 's2'], 'comment': ''}}
    plex = {'p1': {'name': '普通歌单 · 来自 Plex', 'songs': ['s2'], 'comment': ''}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.report['local_snapshot_skipped'] == 1
    assert sync.created_ops == []
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []


def test_protected_subscription_conflict_overwrites_plex_without_shadow_copy(tmp_path):
    name = 'Drunbility不叫我喜欢的音乐'
    pair = {'nav': 'n1', 'plex': 'p1',
            'snapshot': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    nav = {'n1': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': name, 'songs': ['s2'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.report['conflicts_auto_nav'] == 1
    assert sync.report['conflicts'] == 0
    assert 'conflict-auto-nav' in sync.backups
    assert len(sync.created_ops) == 1
    opid, target, key, snapshot = sync.created_ops[0]
    assert target == 'plex' and key == 'p1'
    assert snapshot['name'] == name and snapshot['songs'] == ['s1', 's2']
    assert all(' · 来自 Plex' not in (op[3].get('name') or '') for op in sync.created_ops)


def test_protected_playlist_ignores_plex_edit_and_keeps_navidrome_authority(tmp_path):
    name = 'wsdbb72喜欢的音乐'
    pair = {'nav': 'n1', 'plex': 'p1',
            'snapshot': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    nav = {'n1': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    plex = {'p1': {'name': name, 'songs': ['s2'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)
    sync.playlists()

    assert len(sync.created_ops) == 1
    opid, target, key, snapshot = sync.created_ops[0]
    assert target == 'plex' and snapshot['songs'] == ['s1']


def test_protected_resolution_both_never_creates_parallel_plex_copy(tmp_path):
    name = '去洱海烫发喜欢的音乐'
    pair = {'nav': 'n1', 'plex': 'p1',
            'snapshot': {'name': name, 'songs': ['s1'], 'comment': SIG},
            'resolution': 'both',
            'conflict': {'nav': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG},
                         'plex': {'name': name, 'songs': ['s2'], 'comment': SIG}}}
    nav = {'n1': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': name, 'songs': ['s2'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)
    sync.playlists()

    assert len(sync.created_ops) == 1
    assert sync.created_ops[0][1] == 'plex'
    assert all('并行修改' not in (op[3].get('name') or '') for op in sync.created_ops)
    assert all(' · 来自 Plex' not in (op[3].get('name') or '') for op in sync.created_ops)


def test_protected_conflict_respects_pending_write_intent(tmp_path):
    name = '天生是凡人喜欢的音乐'
    pair = {'nav': 'n1', 'plex': 'p1',
            'snapshot': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    nav = {'n1': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': name, 'songs': ['s2'], 'comment': SIG}}
    _write_intent_for(tmp_path, 'n1', name)
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.report['write_intent_deferred'] == 1
    assert sync.created_ops == []
    assert 'pending' not in sync.state['pairs'][0]


def test_same_name_plex_targets_are_deduped_and_updated_not_duplicated(tmp_path):
    name = '网易云热歌榜'
    nav = {'n1': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {
        'p1': {'name': name, 'songs': ['s1'], 'comment': ''},
        'p2': {'name': name, 'songs': ['s2'], 'comment': ''},
    }
    sync = DeletingFakeSync(tmp_path, {'pairs': [], 'operations': {}}, nav, plex)
    sync.playlists()

    # The canonical existing Plex chart is updated in place; the extra duplicate is removed.
    assert len(sync.created_ops) == 1
    opid, target, key, snapshot = sync.created_ops[0]
    assert target == 'plex' and key == 'p1' and snapshot['songs'] == ['s1', 's2']
    assert sync.deleted_plex == ['p2']
    assert sync.report['duplicate_targets_removed'] == 1
    assert all(' · 来自' not in (op[3].get('name') or '') for op in sync.created_ops)
    active = [p for p in sync.state['pairs'] if not p.get('deleted')]
    assert len(active) == 1 and active[0]['nav'] == 'n1'


def test_single_existing_same_name_plex_target_is_reused_and_updated(tmp_path):
    name = 'wsdbb72喜欢的音乐'
    nav = {'n1': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [], 'operations': {}}, nav, plex)
    sync.playlists()

    assert len(sync.created_ops) == 1
    opid, target, key, snapshot = sync.created_ops[0]
    assert target == 'plex' and key == 'p1'
    assert snapshot['name'] == name and snapshot['songs'] == ['s1', 's2']
    assert all(' · 来自' not in (op[3].get('name') or '') for op in sync.created_ops)


def test_protected_playlist_only_on_plex_is_not_copied_to_navidrome(tmp_path):
    name = 'Today’s Hits'
    nav = {}
    plex = {'p1': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [], 'operations': {}}, nav, plex)
    sync.playlists()

    assert sync.created_ops == []
    assert sync.report['protected_plex_source_skipped'] == 1
    assert sync.state['pairs'] == []


def test_ordinary_user_playlist_still_cross_syncs(tmp_path):
    nav = {'n1': {'name': '我的私人歌单', 'songs': ['s1'], 'comment': ''}}
    sync = FakeSync(tmp_path, {'pairs': [], 'operations': {}}, nav, {})
    sync.playlists()

    assert len(sync.created_ops) == 1
    opid, target, key, snapshot = sync.created_ops[0]
    assert target == 'plex' and key is None
    assert snapshot['name'] == '我的私人歌单'


def test_protected_stale_pending_to_plex_mirrors_current_nav_snapshot(tmp_path):
    name = 'wsdbb72喜欢的音乐'
    stale_snapshot = {'name': name, 'songs': ['s1'], 'comment': SIG}
    pair = {
        'nav': 'n1', 'plex': 'p1',
        'snapshot': stale_snapshot,
        'snapshot_nav': {'name': name, 'songs': ['s1']},
        'snapshot_plex': {'name': name, 'songs': ['s1']},
        'pending': {
            'plan': 'to_plex', 'opid': 'edit-old',
            'snapshot': stale_snapshot,
            'snapshot_nav': {'name': name, 'songs': ['s1']},
            'snapshot_plex': {'name': name, 'songs': ['s1']},
        },
    }
    nav = {'n1': {'name': name, 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': name, 'songs': ['s1'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {'edit-old': {'target': 'plex', 'key': 'p1'}}}, nav, plex)
    sync.playlists()

    assert len(sync.created_ops) == 1
    opid, target, key, snapshot = sync.created_ops[0]
    assert target == 'plex' and key == 'p1'
    assert snapshot['songs'] == ['s1', 's2']
    assert opid != 'edit-old'
    assert 'edit-old' not in sync.state['operations']
    assert sync.report['stale_pending_dropped'] == 1
