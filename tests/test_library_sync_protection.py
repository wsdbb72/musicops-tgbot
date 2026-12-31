"""Managed playlist deletion-protection tests for library_sync."""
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

import library_sync as ls

SIG = '- Presented by MusicOps'


class FakeSync(ls.Sync):
    def __init__(self, tmp_path, state, nav, plex):
        self.cfg = {'state_dir': str(tmp_path), 'library_sync_budget_seconds': 60}
        self.uid = 'uid1'
        self.username = 'user'
        self.path = tmp_path / 'library-sync-test.json'
        self.state = state
        self.nav = SimpleNamespace(call=self.nav_call)
        self.nav_updates = []
        self.meta_updates = []
        self.backups = []
        self.created_ops = []
        self.write_nav_calls = []
        self.write_plex_calls = []
        self.catalog = SimpleNamespace(
            nav_tracks={'s1': 'p1', 's2': 'p2'},
            items={'p1': {'guid': 'g1'}, 'p2': {'guid': 'g2'}},
            nav_albums={}, nav_artists={},
        )
        self.report = collections.Counter()
        self.deadline = time.monotonic() + 60
        self.stage = 'test'
        self._nav = nav
        self._plex = plex
        self._raw_nav_ids = set(nav)
        self._raw_plex_ids = {str(k) for k in plex}

    def nav_call(self, method, **params):
        if method == 'getPlaylists':
            rows = [{'id': pid, 'name': self._nav[pid]['name']} for pid in self._raw_nav_ids]
            return {'playlists': {'playlist': rows}}
        if method == 'updatePlaylist':
            self.nav_updates.append(params)
            if params['playlistId'] in self._nav:
                self._nav[params['playlistId']]['name'] = params.get('name', self._nav[params['playlistId']]['name'])
                self._nav[params['playlistId']]['comment'] = params.get('comment', self._nav[params['playlistId']].get('comment', ''))
            return {'status': 'ok'}
        raise AssertionError(method)

    def collection(self, path, **params):
        if path == '/playlists':
            assert path == '/playlists'
            return [{'ratingKey': int(k) if str(k).isdigit() else k, 'title': v['name']} for k, v in self._plex.items()]
        raise AssertionError(path)

    def nav_lists(self, excluded):
        return {k: dict(v) for k, v in self._nav.items() if k not in excluded}

    def plex_lists(self, excluded):
        return {k: dict(v) for k, v in self._plex.items() if k not in excluded}

    def backup(self, reason, data):
        self.backups.append(reason)

    def write_nav(self, key, snapshot, created=None):
        self.write_nav_calls.append((key, snapshot))
        raise AssertionError('protected playlist must not be archived/rewritten as deleted')

    def write_plex(self, key, snapshot, created=None):
        self.write_plex_calls.append((key, snapshot))
        raise AssertionError('protected playlist must not be archived/rewritten as deleted')

    def _plex_set_meta(self, key, snapshot):
        self.meta_updates.append((key, snapshot))
        if key in self._plex:
            self._plex[key]['name'] = snapshot['name']
            self._plex[key]['comment'] = snapshot.get('comment', '')

    def operation(self, opid, target, key, snapshot, live):
        self.created_ops.append((opid, target, key, snapshot))
        new_key = 'new-' + target
        live[new_key] = snapshot
        return new_key


def _write_sub_registry(tmp_path, nav_id='newnav', name='wsdbb72喜欢的音乐'):
    (tmp_path / 'sub-playlist-sync.json').write_text(json.dumps({
        'items': {'u:netease-1': {'nav_uid': 'uid1', 'nav_pl_id': nav_id, 'name': name}},
    }, ensure_ascii=False), encoding='utf-8')


def test_protected_missing_pair_restores_name_and_relinks_existing_playlist(tmp_path):
    _write_sub_registry(tmp_path)
    stale = {
        'nav': 'oldnav', 'plex': 'p1',
        'snapshot': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1']},
    }
    nav = {
        'newnav': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1', 's2'], 'comment': SIG},
    }
    plex = {
        'p1': {'name': '已删除 · wsdbb72喜欢的音乐', 'songs': ['s1'], 'comment': ''},
    }
    sync = FakeSync(tmp_path, {'pairs': [stale], 'operations': {}}, nav, plex)
    sync.playlists()

    assert 'protected-missing' in sync.backups
    assert sync.report['archived'] == 0
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []
    assert sync.nav_updates == []
    assert sync.meta_updates and sync.meta_updates[0][0] == 'p1'
    assert sync.meta_updates[0][1]['name'] == 'wsdbb72喜欢的音乐'
    assert SIG in sync.meta_updates[0][1]['comment']
    # Existing Plex copy was restored and paired by name, not duplicated.
    assert sync.created_ops == []
    active = [p for p in sync.state['pairs'] if not p.get('deleted')]
    assert len(active) == 1 and active[0]['nav'] == 'newnav' and active[0]['plex'] == 'p1'
    assert active[0]['snapshot_nav']['songs'] == ['s1', 's2']
    assert active[0]['snapshot_plex']['songs'] == ['s1']


def test_signed_subscription_with_missing_plex_is_not_archived(tmp_path):
    _write_sub_registry(tmp_path, nav_id='live', name='wsdbb72喜欢的音乐')
    pair = {
        'nav': 'live', 'plex': 'missingp',
        'snapshot': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1']},
    }
    nav = {'live': {'name': 'wsdbb72喜欢的音乐', 'songs': ['s1'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, {})
    sync.playlists()

    assert sync.report['archived'] == 0
    assert sync.write_nav_calls == [] and sync.write_plex_calls == []
    assert sync.report['protected_missing_relinked'] == 1
    # It created only the missing Plex mirror, never an archived/nav rename.
    assert len(sync.created_ops) == 1
    op = sync.created_ops[0]
    assert op[1] == 'plex' and op[3]['name'] == 'wsdbb72喜欢的音乐'
    assert SIG in op[3]['comment']


def test_write_plex_names_and_verifies_temp_before_deleting_old_key(tmp_path):
    sync = object.__new__(ls.Sync)
    sync.stage = ''
    sync.deadline = time.monotonic() + 60
    sync.catalog = SimpleNamespace(nav_tracks={'n1': 'p1'}, items={'p1': {'guid': 'g1'}})
    events = []

    def items(key):
        return [{'ratingKey': 'p1'}] if key == 'tmp1' else [{'ratingKey': 'oldp1'}]

    def plex_call(path, method='GET', **params):
        events.append(method + ':' + path)
        return {}

    sync.items = items
    sync.plex = plex_call
    sync._plex_create_with_songs = lambda name, songs: 'tmp1'
    sync._plex_set_meta = lambda key, snapshot: events.append('meta:' + key)
    sync.write_call = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    created = []
    result = sync.write_plex('oldp1', {'name': 'wsdbb72喜欢的音乐', 'songs': ['n1'], 'comment': SIG},
                             created=created.append)

    assert result == 'tmp1' and created == ['tmp1']
    assert events == ['meta:tmp1', 'DELETE:/playlists/oldp1']
