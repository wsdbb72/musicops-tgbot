"""Per-account favorites and editable private playlists; all writes use user APIs."""
import collections
import hashlib
from contextlib import closing, contextmanager
import json
import re
import sqlite3
import time
import urllib.error
from pathlib import Path
from daily import save_state, _integration_lock

MANAGED_PLAYLISTS = {
    '华语精选', '欧美精选', '日语精选', '韩语精选', '纯音乐精选',
    '摇滚精选', '说唱精选', '流行精选', '电子精选', '民谣精选',
    '爵士精选', '古典精选', '民乐精选', '原声精选', '动漫精选',
    '游戏精选', 'R&B精选', '跨界精选', 'Live 现场', '热歌榜 · 每日更新', '01 · 网易云热歌榜',
    '网易云热歌榜', 'Apple Music 美区热门歌曲', 'Apple Music 日区热门歌曲',
    'Apple Music 美区热门专辑', 'Apple Music 日区热门专辑',
}
MANAGED_CHART_BASES = {
    '网易云热歌榜', '热歌榜 · 每日更新', '01 · 网易云热歌榜',
    'Apple Music 美区热门歌曲', 'Apple Music 日区热门歌曲',
    'Apple Music 美区热门专辑', 'Apple Music 日区热门专辑',
}
PRESENTED_SIGNATURE = '- Presented by MusicOps'


def has_presented_signature(comment):
    return PRESENTED_SIGNATURE in str(comment or '')


def apply_presented_signature(comment):
    """Idempotently append the MusicOps signature to a managed playlist comment."""
    text = str(comment or '').strip()
    if not text:
        return PRESENTED_SIGNATURE
    count = text.count(PRESENTED_SIGNATURE)
    if count == 0:
        return text + '\n' + PRESENTED_SIGNATURE
    if count == 1:
        return text
    lines = [line for line in text.splitlines() if PRESENTED_SIGNATURE not in line]
    while lines and not lines[-1].strip():
        lines.pop()
    body = '\n'.join(lines).strip()
    return (body + '\n' + PRESENTED_SIGNATURE) if body else PRESENTED_SIGNATURE


LOCAL_SNAPSHOT_MARKERS = (' · 来自 Plex', ' · 来自 Navidrome')


def is_local_snapshot_playlist_name(name):
    """Local snapshots/tombstones never cross-sync in either direction."""
    title = str(name or '')
    return title.startswith('已删除 · ') or any(marker in title for marker in LOCAL_SNAPSHOT_MARKERS)


def unarchived_name(name):
    title = str(name or '')
    return title[len('已删除 · '):] if title.startswith('已删除 · ') else title


def playlist_base_name(name):
    title = unarchived_name(name).strip()
    for suffix in (' · 来自 Plex', ' · 来自 Navidrome', ' · Plex 并行修改'):
        if title.endswith(suffix):
            title = title[:-len(suffix)].strip()
    return re.sub(r' \[(?:tmp|sync-tmp)-[^\]]*\]$', '', title).strip()


def is_managed_playlist_name(name):
    title = (name or '').strip()
    if not title or is_local_snapshot_playlist_name(title) or title in MANAGED_PLAYLISTS:
        return True
    base = title
    if base.startswith('已删除 · '):
        base = base[len('已删除 · '):]
    for suffix in (' · 来自 Plex', ' · 来自 Navidrome', ' · Plex 并行修改'):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
    base = re.sub(r' \[(?:tmp|sync-tmp)-[^\]]*\]$', '', base).strip()
    if base.startswith('#'):
        base = base[1:].strip()
    return base in MANAGED_CHART_BASES or base in MANAGED_PLAYLISTS


class SyncBudgetExceeded(TimeoutError):
    pass

class UnsupportedPlaylist(ValueError):
    pass


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def favorite_plan(old, nav, rating):
    """Plex 8-10 means liked. Preserve fractional ratings and restore prior lower ratings."""
    liked = rating >= 8
    restore = (old or {}).get('restore', 0)
    if rating < 8:
        restore = rating
    if old is None:
        if nav and not liked:
            return {'nav': True, 'rating': 10, 'restore': rating}
        return {'nav': nav or liked, 'rating': rating, 'restore': restore}
    nc, pc = nav != old['nav'], rating != old['rating']
    if pc:  # A real Plex rating edit retains its precise value, including conflicts.
        return {'nav': liked, 'rating': rating, 'restore': restore}
    if nc:
        return {'nav': nav, 'rating': (10 if nav else restore), 'restore': restore}
    return {'nav': nav, 'rating': rating, 'restore': restore}


def playlist_plan(old, nav, plex):
    if nav is None or plex is None:
        return 'deleted'
    if nav == plex:
        return 'equal'
    nc, pc = nav != old, plex != old
    if nc and pc:
        return 'conflict'
    return 'to_plex' if nc else 'to_nav'


class Sync:
    def __init__(self, config, uid, username, client, token, catalog, plex_call):
        self.cfg, self.uid, self.username, self.nav = config, uid, username, client
        self.token, self.catalog, self.plex_call = token, catalog, plex_call
        self.path = Path(config['state_dir']) / ('library-sync-' + hashlib.sha256(uid.encode()).hexdigest()[:20] + '.json')
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {'favorites': {}, 'pairs': [], 'operations': {}}
        self.report = collections.Counter()
        self.deadline = time.monotonic() + config.get('library_sync_budget_seconds', 90)
        self.maps = {'song': catalog.nav_tracks, 'album': getattr(catalog, 'nav_albums', {}),
                     'artist': getattr(catalog, 'nav_artists', {})}
        inverse = collections.defaultdict(list)
        for n, p in catalog.nav_tracks.items():
            inverse[str(p)].append(n)
        self.reverse = {p: ids[0] for p, ids in inverse.items() if len(ids) == 1}
        self.machine = None
        self.stage = 'prepare_account'

    def save(self):
        self.state['updated_at'] = time.time()
        save_state(self.path, self.state)

    def managed_registry(self):
        """Load bot-managed nav/plex playlist IDs and names from state files."""
        cached = getattr(self, '_managed_registry_cache', None)
        if cached is not None:
            return cached
        nav_ids, plex_ids, names = set(), set(), set()
        state_dir = Path((self.cfg or {}).get('state_dir') or '')
        uid = str(self.uid)

        def read(path):
            try:
                return json.loads(Path(path).read_text(encoding='utf-8'))
            except Exception:
                return None

        def add_entry(side, entry):
            if not isinstance(entry, dict):
                return
            for key in (('nav_pl_id', 'nav_id', 'nav_playlist_id') if side == 'nav'
                        else ('plex_pl_id', 'plex_id', 'plex_playlist_id')):
                if entry.get(key):
                    (nav_ids if side == 'nav' else plex_ids).add(str(entry[key]))
            name = str(entry.get('name') or '').strip()
            if name:
                names.add(name)

        if state_dir.exists():
            sub = read(state_dir / 'sub-playlist-sync.json')
            if isinstance(sub, dict):
                items = sub.get('items') if isinstance(sub.get('items'), dict) else sub
                if isinstance(items, dict):
                    for entry in items.values():
                        if isinstance(entry, dict) and str(entry.get('nav_uid') or '') == uid:
                            add_entry('nav', entry)
            for path in sorted(state_dir.glob('playlist-imports*.json')):
                data = read(path)
                if isinstance(data, dict):
                    for owner, entries in data.items():
                        if str(owner) != uid or not isinstance(entries, dict):
                            continue
                        for entry in entries.values():
                            if isinstance(entry, dict):
                                add_entry('nav', entry)
                                add_entry('plex', entry)
            daily = read(state_dir / 'daily-playlists.json')
            if isinstance(daily, dict):
                entry = daily.get(uid)
                if isinstance(entry, dict):
                    add_entry('nav', entry)
                    add_entry('plex', entry)
            chart = read(state_dir / 'chart-pin-state.json')
            if isinstance(chart, dict):
                nav_ids.update(str(x) for x in (chart.get('navidrome') or {}).keys())
                plex_ids.update(str(x) for x in (chart.get('plex') or {}).keys())
            apple = read(state_dir / 'apple-charts-state.json')
            if isinstance(apple, dict):
                for entry in apple.get('navidrome') or []:
                    if isinstance(entry, dict) and entry.get('playlist_id'):
                        nav_ids.add(str(entry['playlist_id']))
        self._managed_registry_cache = (nav_ids, plex_ids, names)
        return self._managed_registry_cache

    def is_protected_playlist(self, snapshot, key, side, registry):
        if not isinstance(snapshot, dict):
            return False
        nav_ids, plex_ids, names = registry
        if has_presented_signature(snapshot.get('comment')):
            return True
        if is_managed_playlist_name(snapshot.get('name')):
            return True
        if key and str(key) in (nav_ids if side == 'nav' else plex_ids):
            return True
        return playlist_base_name(snapshot.get('name')) in names

    def pending_write_intent_keys(self):
        """读取未完成的 Navidrome 写入意图（playlist-write-intents/），返回 (nav_ids, names)。

        意图存在说明该歌单正处于写入中断态（Navidrome 侧可能残缺），同步必须跳过它。
        """
        cached = getattr(self, '_write_intent_cache', None)
        if cached is not None:
            return cached
        state_dir = Path((self.cfg or {}).get('state_dir') or '') / 'playlist-write-intents'
        nav_ids, names = set(), set()
        try:
            paths = list(state_dir.glob('*.json'))
        except OSError:
            paths = []
        for path in paths:
            if path.name.endswith('.tmp'):
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get('nav_pl_id'):
                nav_ids.add(str(data['nav_pl_id']))
            name = str(data.get('name') or '').strip()
            if name:
                names.add(name)
        self._write_intent_cache = (nav_ids, names)
        return self._write_intent_cache

    def has_pending_write_intent(self, nav_id, snapshot=None):
        intent_nav_ids, intent_names = self.pending_write_intent_keys()
        if nav_id and str(nav_id) in intent_nav_ids:
            return True
        name = str((snapshot or {}).get('name') or '').strip()
        return bool(name) and name in intent_names

    def check_budget(self):
        if time.monotonic() > self.deadline:
            raise SyncBudgetExceeded('Account synchronization budget reached; durable operations resume next run')

    @contextmanager
    def write_lock(self, wait_seconds=30.0):
        """仅在真正写入 Navidrome/Plex 的临界区短时持有共享 integration.lock。"""
        with _integration_lock(self.cfg['state_dir'], wait_seconds=wait_seconds) as acquired:
            if not acquired:
                raise RuntimeError('integration.lock busy; library sync will retry next timer')
            yield

    def write_call(self, fn, *args, **kwargs):
        with self.write_lock():
            return fn(*args, **kwargs)

    def plex(self, path, method='GET', **params):
        for attempt in range(2 if method=='GET' else 1):
            self.check_budget()
            remaining=self.deadline-time.monotonic()
            if remaining<2:raise SyncBudgetExceeded('Resume next run before starting another network request')
            config={**self.cfg,'plex_request_timeout':min(30,max(0.2,remaining))}
            try:return self.plex_call(config,self.token,path,method,**params)
            except (TimeoutError,ConnectionError,urllib.error.URLError) as error:
                transient=not isinstance(error,urllib.error.HTTPError) or error.code in (429,500,502,503,504)
                if method!='GET' or attempt or not transient or self.deadline-time.monotonic()<2:raise
                self.report['read_retries']+=1
                time.sleep(0.25)

    def collection(self,path,**params):
        result=[];seen=set()
        while True:
            data=self.plex(path,**params,**{'X-Plex-Container-Start':len(result),'X-Plex-Container-Size':500})
            page=data.get('Metadata',[])
            signature=fingerprint(page)
            if page and signature in seen:raise RuntimeError('Plex pagination did not advance; no partial playlist is applied')
            seen.add(signature);result.extend(page)
            if len(page)<500 or len(result)>=int(data.get('totalSize',10**9)):return result

    def items(self,key):
        return self.collection('/playlists/'+key+'/items')

    def backup(self, reason, data):
        directory = self.path.parent / 'sync-recovery' / self.path.stem
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / (str(time.time_ns()) + '-' + reason + '.json')
        save_state(path, {'time': time.time(), 'reason': reason, 'data': data})

    def _nav_starred_via_db(self):
        nav_db = (self.cfg or {}).get('nav_db')
        if not nav_db or not Path(nav_db).exists():
            return None
        try:
            db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
                rows = db.execute(
                    "SELECT item_id, item_type FROM annotation WHERE user_id=? AND starred=1 "
                    "AND item_type IN ('media_file','album','artist')",
                    (str(self.uid),),
                ).fetchall()
            out = {'song': [], 'album': [], 'artist': []}
            kinds = {'media_file': 'song', 'song': 'song', 'album': 'album', 'artist': 'artist'}
            for item_id, item_type in rows:
                kind = kinds.get(str(item_type))
                if kind and item_id:
                    out[kind].append({'id': str(item_id)})
            return out
        except Exception:
            return None

    def favorites(self):
        self.stage='read_native_favorites'
        starred = self._nav_starred_via_db()
        if starred is None:
            starred = self.nav.call('getStarred2').get('starred2', {})
        for kind, number, arg in [('song', 10, 'id'), ('album', 9, 'albumId'), ('artist', 8, 'artistId')]:
            mapping = {n: str(p) for n, p in self.maps[kind].items() if p is not None}
            unique = collections.Counter(mapping.values())
            mapping = {n: p for n, p in mapping.items() if unique[p] == 1}
            nav_stars = {x['id'] for x in starred.get(kind, [])}
            self.stage='read_plex_'+kind+'_ratings'
            rows=self.collection('/library/sections/'+str(self.cfg.get('section',1))+'/all',type=number,**{'userRating>':0})
            ratings={str(x['ratingKey']):float(x.get('userRating') or 0) for x in rows}
            history = self.state['favorites'].setdefault(kind, {})
            for n in sorted(set(nav_stars) | {n for n, p in mapping.items() if p in ratings} | set(history)):
                self.check_budget()
                if n not in mapping:
                    continue
                p, nav = mapping[n], n in nav_stars
                rating, old = ratings.get(p, 0), history.get(n)
                # Recover an interrupted idempotent operation before comparing user changes.
                target = old.get('pending') if old and old.get('pending') else favorite_plan(old, nav, rating)
                if target['nav'] != nav or target['rating'] != rating:
                    self.backup('favorite', {'kind': kind, 'id': n, 'nav': nav, 'rating': rating})
                    history[n] = {**(old or {'nav': nav, 'rating': rating}), 'pending': target}
                    self.save()
                    if target['rating'] != rating:
                        self.stage='write_plex_favorite'
                        self.write_call(self.plex, '/:/rate', 'PUT', key=p, identifier='com.plexapp.plugins.library', rating=target['rating'])
                    if target['nav'] != nav:
                        self.stage='write_native_favorite'
                        self.write_call(self.nav.call, 'star' if target['nav'] else 'unstar', **{arg: n})
                    self.report['favorites_changed'] += 1
                history[n] = target
            self.save()

    def _nav_lists_via_db(self, excluded):
        nav_db = (self.cfg or {}).get('nav_db')
        if not nav_db or not Path(nav_db).exists():
            return None
        try:
            db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
                rows = db.execute(
                    "SELECT id, name, comment FROM playlist WHERE owner_id = ? AND public = 0 AND (rules IS NULL OR rules = '')",
                    (str(self.uid),),
                ).fetchall()
                result = {}
                for pid, pname, pcomment in rows:
                    pid = str(pid)
                    if pid in excluded or is_managed_playlist_name(pname):
                        continue
                    songs = [
                        str(r[0])
                        for r in db.execute(
                            'SELECT media_file_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY id ASC',
                            (pid,),
                        ).fetchall()
                        if r[0]
                    ]
                    result[pid] = {'name': pname or '', 'songs': songs, 'comment': pcomment or ''}
                return result
        except Exception:
            return None

    def nav_lists(self, excluded):
        self.stage='read_native_playlists'
        cached = self._nav_lists_via_db(excluded)
        if cached is not None:
            return cached
        rows = self.nav.call('getPlaylists').get('playlists', {}).get('playlist', [])
        result = {}
        for row in rows:
            if row['id'] in excluded or row.get('owner') != self.username or row.get('public'):
                continue
            if row.get('readonly') or row.get('isSmart') or is_managed_playlist_name(row.get('name')):
                continue
            self.stage='read_native_playlist'
            p = self.nav.call('getPlaylist', id=row['id'])['playlist']
            if p.get('readonly'):
                continue
            result[p['id']] = {'name': p['name'], 'songs': [x['id'] for x in p.get('entry', [])], 'comment': p.get('comment', '')}
        return result

    def plex_lists(self, excluded):
        self.stage='read_plex_playlists'
        result = {}
        for row in self.collection('/playlists', playlistType='audio'):
            p = str(row['ratingKey'])
            if p in excluded or row.get('smart') or row.get('radio'):
                continue
            # 公共分类歌单与排行榜由 chart/mirror 管线管理，不参与双向同步
            if is_managed_playlist_name(row.get('title')):
                continue
            self.stage='read_plex_playlist_tracks'
            items = self.items(p)
            # Never drop inaccessible/foreign-library tracks while translating a playlist.
            if any(str(x['ratingKey']) not in self.reverse for x in items):
                self.report['unmapped_playlists'] += 1
                continue
            result[p] = {'name': row['title'], 'songs': [self.reverse[str(x['ratingKey'])] for x in items], 'comment': row.get('summary', '')}
        return result

    def write_nav(self, key, snapshot, created=None):
        self.stage='write_native_playlist'
        args = {'name': snapshot['name'], 'songId': snapshot['songs']}
        if key:
            args['playlistId'] = key
        with self.write_lock():
            p = self.nav.call('createPlaylist', **args)['playlist']
            key = p['id']
            if created:
                created(key)
            self.nav.call('updatePlaylist', playlistId=key, public='false', name=snapshot['name'], comment=snapshot.get('comment', ''))
        actual = self.nav.call('getPlaylist', id=key)['playlist']
        if actual.get('public') or actual.get('owner') != self.username or [x['id'] for x in actual.get('entry', [])] != snapshot['songs']:
            raise RuntimeError('Navidrome playlist verification failed')
        return key

    def uri(self, songs):
        if any(n not in self.catalog.nav_tracks for n in songs):
            raise ValueError('Playlist contains unmapped songs')
        if not self.machine:
            self.machine = self.plex('/identity')['machineIdentifier']
        return 'server://' + self.machine + '/com.plexapp.plugins.library/library/metadata/' + ','.join(str(self.catalog.nav_tracks[n]) for n in songs)

    @contextmanager
    def _write_phase(self):
        # Atomic playlist writes must never be abandoned midway by the read budget.
        previous = self.deadline
        self.deadline = max(previous, time.monotonic() + 180)
        try:
            yield
        finally:
            self.deadline = previous

    def _plex_append(self, key, songs):
        for start in range(0, len(songs), 100):
            batch = songs[start:start + 100]
            if batch:
                self.write_call(self.plex, '/playlists/' + key + '/items', 'PUT', uri=self.uri(batch))

    def _plex_set_meta(self, key, snapshot):
        self.write_call(self.plex, '/playlists/' + key, 'PUT', title=snapshot['name'], summary=snapshot.get('comment', ''))

    def _plex_create_with_songs(self, name, songs):
        data = self.write_call(self.plex, '/playlists', 'POST', type='audio', smart=0, title=name, uri=self.uri(songs[:100]))
        metadata = data.get('Metadata') or []
        if not metadata or not metadata[0].get('ratingKey'):
            raise RuntimeError('Plex did not create playlist')
        key = str(metadata[0]['ratingKey'])
        try:
            self._plex_append(key, songs[100:])
        except Exception:
            try:
                self.write_call(self.plex, '/playlists/' + key, 'DELETE')
            except Exception:
                pass
            raise
        return key

    def write_plex(self, key, snapshot, created=None):
        self.stage = 'write_plex_playlist'
        songs = list(snapshot['songs'])
        self.check_repeat(songs)
        desired = [str(self.catalog.nav_tracks[n]) for n in songs]
        if not key:
            if not songs:
                raise ValueError('New empty Plex playlists deferred until a track is added')
            with self._write_phase():
                key = self._plex_create_with_songs(snapshot['name'], songs)
                checked = [str(x['ratingKey']) for x in self.items(key)]
                if checked != desired:
                    try:
                        self.write_call(self.plex, '/playlists/' + key, 'DELETE')
                    except Exception:
                        pass
                    raise RuntimeError('Plex playlist order verification failed')
                try:
                    self._plex_set_meta(key, snapshot)
                except Exception:
                    try:
                        self.write_call(self.plex, '/playlists/' + key, 'DELETE')
                    except Exception:
                        pass
                    raise
                if created:
                    created(key)
            return key
        # Read before any mutation: a read failure must never clear the original playlist.
        existing = [str(item['ratingKey']) for item in self.items(key)]
        if existing == desired:
            self._plex_set_meta(key, snapshot)
            return key
        if len(desired) > len(existing) and existing == desired[:len(existing)]:
            # Incremental tail append keeps the existing order; failure leaves the original prefix intact.
            with self._write_phase():
                self._plex_append(key, songs[len(existing):])
                checked = [str(x['ratingKey']) for x in self.items(key)]
            if checked == desired:
                self._plex_set_meta(key, snapshot)
                return key
        # Full replace: build, verify and name an ordered temporary playlist before deleting the old key.
        tmp_name = '%s [sync-tmp-%d]' % (snapshot['name'], time.time_ns())
        with self._write_phase():
            tmp_key = None
            try:
                tmp_key = self._plex_create_with_songs(tmp_name, songs)
                checked = [str(x['ratingKey']) for x in self.items(tmp_key)]
                if checked != desired:
                    raise RuntimeError('Plex playlist order verification failed')
                last_error = None
                for _attempt in range(3):
                    try:
                        self._plex_set_meta(tmp_key, snapshot)
                        last_error = None
                        break
                    except Exception as error:
                        last_error = error
                        time.sleep(0.2)
                if last_error is not None:
                    raise last_error
            except Exception:
                if tmp_key:
                    try:
                        self.write_call(self.plex, '/playlists/' + tmp_key, 'DELETE')
                    except Exception:
                        pass
                raise
            try:
                self.write_call(self.plex, '/playlists/' + key, 'DELETE')
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    try:
                        self.write_call(self.plex, '/playlists/' + tmp_key, 'DELETE')
                    except Exception:
                        pass
                    raise
            except Exception:
                try:
                    self.write_call(self.plex, '/playlists/' + tmp_key, 'DELETE')
                except Exception:
                    pass
                raise
            if created:
                created(tmp_key)
            return tmp_key

    @staticmethod
    def comparable(snapshot):
        return None if snapshot is None else {'name': snapshot['name'], 'songs': snapshot['songs']}

    def mapped_snapshot(self, snapshot):
        if snapshot is None:
            return None
        return {**snapshot, 'songs': [n for n in snapshot.get('songs', []) if n in self.catalog.nav_tracks]}

    def check_repeat(self,songs):
        identities=[]
        for n in songs:
            p=str(self.catalog.nav_tracks.get(n,''));identities.append(self.catalog.items.get(p,{}).get('guid') or 'key:'+p)
        if len(identities)!=len(set(identities)):
            raise UnsupportedPlaylist('Plex does not support repeated tracks in a playlist')

    def operation(self, opid, target, key, snapshot, live):
        """Durable intent and backup precede writes. Creation retries adopt only an exact unique match."""
        ops = self.state['operations']
        op = ops.get(opid)
        if op is None:
            self.backup('playlist', {'target': target, 'id': key, 'before': live.get(key), 'after': snapshot})
            op = ops[opid] = {'target': target, 'key': key, 'snapshot': snapshot, 'started': time.time(), 'before_ids': list(live)}
            self.save()
        snapshot, key = op['snapshot'], op['key']
        if not key and op.get('attempted'):
            new_items = {k: v for k, v in live.items() if k not in op.get('before_ids', [])}
            desired = snapshot['songs']
            candidates = []
            for k, v in new_items.items():
                songs = v.get('songs') or []
                if v.get('name') == snapshot['name'] or v.get('name', '').startswith(snapshot['name'] + ' [sync-tmp-') \
                        or v.get('name', '').startswith(snapshot['name'] + ' [tmp-'):
                    if desired[:len(songs)] == songs:
                        candidates.append(k)
            if len(candidates) == 1:
                key = candidates[0]
            elif candidates:
                # A failed POST may have partially committed. Never blindly create another playlist.
                raise RuntimeError('Uncertain playlist creation; recovery record retained')
            else:
                # Fresh live enumeration contains no candidate: the previous POST did not commit.
                op['attempted'] = False
                self.save()
        op['attempted'] = True;self.save()
        def created(key):
            op['key'] = key;self.save()
        key = self.write_nav(key, snapshot, created) if target == 'nav' else self.write_plex(key, snapshot, created)
        op['key'] = key;op['complete'] = True;self.save()
        live[key] = snapshot
        return key

    def playlists(self, excluded_nav=(), excluded_plex=()):
        self.stage = 'read_native_playlists'
        registry = self.managed_registry()
        nav, plex = self.nav_lists(set(excluded_nav)), self.plex_lists(set(excluded_plex))
        unsupported={}
        for key,snapshot in nav.items():
            mapped = self.mapped_snapshot(snapshot)
            if not mapped['songs']:continue
            try:self.check_repeat(mapped['songs'])
            except UnsupportedPlaylist:unsupported[key]={'name':snapshot['name'],'reason':'Plex 不支持同一歌曲重复出现，已保留 Navidrome 原歌单且暂停此单同步。可在原端复制并去重后再同步。'}
        self.state['unsupported']=unsupported;self.report['unsupported_playlists']=len(unsupported);self.save()
        pairs = self.state['pairs']
        self._protected_restored_targets = set()
        for pair in list(pairs):
            self.check_budget()
            pair_name = (pair.get('snapshot') or {}).get('name')
            if (pair.get('deleted') or is_managed_playlist_name(pair_name)
                    or is_local_snapshot_playlist_name(pair_name)):
                continue
            if pair.get('nav') in unsupported:continue
            prior_plex=pair.get('snapshot_plex') or pair.get('snapshot') or {}
            prior_plex_mapped = self.mapped_snapshot(prior_plex)
            if prior_plex.get('songs') and not prior_plex_mapped.get('songs'):
                self.report['permission_or_mapping_deferred']+=1;continue
            n, p = pair.get('nav'), pair.get('plex')
            ns, ps = nav.get(n), plex.get(p)
            if ((ns and any(m in (ns.get('name') or '') for m in LOCAL_SNAPSHOT_MARKERS))
                    or (ps and any(m in (ps.get('name') or '') for m in LOCAL_SNAPSHOT_MARKERS))):
                self.report['local_snapshot_skipped'] += 1
                continue
            pair_snapshot = pair.get('snapshot') or {}
            protected_pair = (
                self.is_protected_playlist(ns, n, 'nav', registry)
                or self.is_protected_playlist(ps, p, 'plex', registry)
                or self.is_protected_playlist(pair_snapshot, n, 'nav', registry)
                or self.is_protected_playlist(pair_snapshot, p, 'plex', registry)
            )
            # Missing from a filtered response is not proof of deletion. Confirm the ID explicitly.
            if (n and ns is None) or (p and ps is None):
                raw_nav = {x['id']: x for x in self.nav.call('getPlaylists').get('playlists', {}).get('playlist', [])}
                raw_plex = {str(x['ratingKey']): x for x in self.collection('/playlists', playlistType='audio')}
                missing_n, missing_p = n not in raw_nav, p not in raw_plex
                if not missing_n and ns is None or not missing_p and ps is None:
                    self.report['filtered_playlists_deferred'] += 1;continue
                if missing_n or missing_p:
                    if protected_pair:
                        # Bot-managed/subscribed playlists are never tombstoned for a missing or
                        # re-created ID. Restore the surviving side and detach the stale mapping
                        # so the normal unused-playlist pass can relink it safely.
                        self.backup('protected-missing', pair)
                        try:
                            if ns:
                                restored = dict(ns)
                                restored['name'] = unarchived_name(restored.get('name'))
                                restored['comment'] = apply_presented_signature(restored.get('comment'))
                                self.write_call(
                                    self.nav.call, 'updatePlaylist', playlistId=n,
                                    name=restored['name'], comment=restored['comment'])
                                ns.update(name=restored['name'], comment=restored['comment'])
                            if ps:
                                restored = dict(ps)
                                restored['name'] = unarchived_name(restored.get('name'))
                                restored['comment'] = apply_presented_signature(restored.get('comment'))
                                self._plex_set_meta(p, restored)
                                ps.update(name=restored['name'], comment=restored['comment'])
                                self._protected_restored_targets.add(str(p))
                        except Exception:
                            self.report['playlist_errors'] += 1
                            continue
                        try:
                            pairs.remove(pair)
                        except ValueError:
                            pass
                        self.save()
                        self.report['protected_missing_relinked'] += 1
                        continue
                    self.backup('deleted', pair)
                    if ns:
                        archived = {**ns, 'name': '已删除 · ' + ns['name']};self.write_nav(n, archived)
                    if ps:
                        archived = {**ps, 'name': '已删除 · ' + ps['name']};self.write_plex(p, archived)
                    pair['deleted'] = time.time();self.save();self.report['archived'] += 1
                    continue
            if ((ns and is_local_snapshot_playlist_name(ns.get('name')))
                    or (ps and is_local_snapshot_playlist_name(ps.get('name')))):
                self.report['local_snapshot_skipped'] += 1
                continue
            old = pair.get('snapshot')
            pending = pair.get('pending')
            ns_mapped = self.mapped_snapshot(ns)
            if protected_pair and pending and pending.get('plan') == 'to_plex':
                # Navidrome is authoritative for managed playlists. A pending Plex
                # write recorded against an older Navidrome snapshot is stale and
                # must not pin Plex to outdated songs; drop it and mirror the current
                # authoritative list instead.
                if (self.comparable(pending.get('snapshot_nav')) != self.comparable(ns)
                        or self.comparable(pending.get('snapshot_plex')) != self.comparable(ns_mapped)):
                    self.state.setdefault('operations', {}).pop(pending.get('opid'), None)
                    pair.pop('pending', None)
                    pair.pop('resolution', None)
                    pending = None
                    self.report['stale_pending_dropped'] += 1
            base_plex = self.comparable(prior_plex_mapped)
            nc = (self.comparable(ns) != pair.get('snapshot_nav', old)) or (self.comparable(ns_mapped) != base_plex)
            pc = self.comparable(ps) != base_plex
            if nc and pc and ps.get('name') == base_plex.get('name'):
                it = iter(base_plex.get('songs') or [])
                if all(song in it for song in (ps.get('songs') or [])):
                    pc = False
            plan = pending['plan'] if pending else ('equal' if not nc and not pc else
                   'equal' if self.comparable(ns_mapped) == self.comparable(ps) else
                   'conflict' if nc and pc else 'to_plex' if nc else 'to_nav')
            if pair.get('resolution') and not pending:
                resolution = pair['resolution']
                conflict=pair.get('conflict') or {}
                if self.comparable(ns)!=self.comparable(conflict.get('nav')) or self.comparable(ps)!=self.comparable(conflict.get('plex')):
                    pair.pop('resolution',None);pair['conflict']={'nav':ns,'plex':ps,'time':time.time()};self.save();self.report['conflicts']+=1;continue
                if resolution == 'both' and not protected_pair:
                    copy = {**ps, 'name': ps['name']+' · Plex 并行修改'}
                    new_n = self.operation('conflict-nav-'+n+'-'+p, 'nav', None, copy, nav)
                    new_p = self.operation('conflict-plex-'+n+'-'+p, 'plex', None, ns_mapped, plex)
                    pairs.append({'nav': new_n, 'plex': p, 'snapshot_nav': self.comparable(copy), 'snapshot_plex': self.comparable(ps)})
                    pair['plex'] = new_p;pair['snapshot_nav'] = self.comparable(ns);pair['snapshot_plex'] = self.comparable(ns_mapped)
                    pair.pop('conflict', None);pair.pop('resolution',None);self.save();continue
                if resolution == 'both':
                    # Managed/subscribed/chart playlists are Navidrome-authoritative: never fork a Plex copy.
                    resolution = 'nav'
                plan = 'to_plex' if resolution == 'nav' else 'to_nav'
            if plan == 'equal':
                pair['snapshot_nav'] = self.comparable(ns);pair['snapshot_plex'] = self.comparable(ps);pair.pop('conflict', None);continue
            if protected_pair and pending and pending.get('plan') == 'to_nav':
                # Never write Plex-sourced edits back into Navidrome for managed playlists.
                pair.pop('pending', None); pair.pop('resolution', None)
                pending = None
                plan = 'to_plex'
            elif protected_pair and plan == 'to_nav':
                pair.pop('resolution', None)
                plan = 'to_plex'
            if plan == 'conflict' and (protected_pair or 'Presented by MusicOps' in (ns.get('comment') or '')):
                # Bot-managed subscription playlists treat Navidrome as the ordered source of truth;
                # keep a recovery backup before replacing a stale/partial Plex mirror.
                self.backup('conflict-auto-nav', {'nav': ns, 'plex': ps, 'pair': pair})
                pair.pop('conflict', None); pair.pop('resolution', None)
                plan = 'to_plex'
                self.report['conflicts_auto_nav'] += 1
            if plan == 'conflict':
                self.backup('conflict', {'nav': ns, 'plex': ps, 'pair': pair})
                pair['conflict'] = {'nav': ns, 'plex': ps, 'time': time.time()};self.save()
                # Preserve both live originals. User-facing status exposes this conflict for explicit choice.
                self.report['conflicts'] += 1;continue
            if plan == 'to_plex' and self.has_pending_write_intent(pair.get('nav'), ns):
                # Navidrome 侧存在未完成写入意图（可能残缺），禁止把缩水结果同步覆盖 Plex，
                # 等订阅同步自愈补全后（意图清除）再恢复正常镜像。
                self.report['write_intent_deferred'] += 1;continue
            if not pending:
                if plan == 'to_plex':
                    if not ns_mapped['songs']:
                        self.report['permission_or_mapping_deferred'] += 1;continue
                    target_snap = ns_mapped
                    snap_nav_after = self.comparable(ns)
                    snap_plex_after = self.comparable(ns_mapped)
                else:
                    unmapped_tail = [s for s in ns['songs'] if s not in self.catalog.nav_tracks]
                    target_snap = {**ps, 'songs': list(ps['songs']) + unmapped_tail}
                    snap_nav_after = self.comparable(target_snap)
                    snap_plex_after = self.comparable(ps)
                pending = pair['pending'] = {
                    'plan': plan,
                    'snapshot': target_snap,
                    'snapshot_nav': snap_nav_after,
                    'snapshot_plex': snap_plex_after,
                    'opid': 'edit-' + str(time.time_ns()),
                }
                pair.pop('resolution',None)
                self.save()
            snapshot = pending['snapshot'];target = 'plex' if pending['plan'] == 'to_plex' else 'nav'
            try:
                key = self.operation(pending['opid'], target, p if target == 'plex' else n, snapshot, plex if target == 'plex' else nav)
            except SyncBudgetExceeded:
                raise
            except Exception:
                self.report['playlist_errors'] += 1
                continue
            snap_nav_final = pending.get('snapshot_nav') or self.comparable(snapshot)
            snap_plex_final = pending.get('snapshot_plex') or self.comparable(snapshot)
            pair[target] = key;pair['snapshot'] = snap_plex_final;pair['snapshot_nav'] = snap_nav_final;pair['snapshot_plex'] = snap_plex_final;pair.pop('pending', None);pair.pop('conflict', None);self.save()
            self.state['operations'].pop(pending['opid'], None);self.report['playlists_updated'] += 1
        used_n = {x.get('nav') for x in pairs};used_p = {x.get('plex') for x in pairs}
        for source, live, other, used in [('nav', nav, plex, used_n), ('plex', plex, nav, used_p)]:
            for key, snapshot in list(live.items()):
                self.check_budget()
                title = snapshot.get('name') or ''
                if key in used or not snapshot['songs'] or is_local_snapshot_playlist_name(title):
                    continue
                source_protected = self.is_protected_playlist(snapshot, key, source, registry)
                if source == 'plex' and source_protected:
                    # Managed/subscribed/chart playlists mirror Navidrome -> Plex only.
                    self.report['protected_plex_source_skipped'] += 1
                    continue
                if source=='nav' and key in unsupported:continue
                if source == 'nav' and self.has_pending_write_intent(key, snapshot):
                    # 同上：Navidrome 侧写入中断态的新镜像也不建立，防止残缺态扩散到 Plex。
                    self.report['write_intent_deferred'] += 1;continue
                if source == 'nav':
                    sync_snapshot = self.mapped_snapshot(snapshot)
                    if not sync_snapshot['songs']:
                        self.report['unmapped_playlists'] += 1;continue
                    skipped = len(snapshot['songs']) - len(sync_snapshot['songs'])
                    if skipped > 0:
                        self.report['partial_unmapped_tracks'] += skipped
                else:
                    if any(n not in self.catalog.nav_tracks for n in snapshot['songs']):
                        self.report['unmapped_playlists'] += 1;continue
                    sync_snapshot = snapshot
                target = 'plex' if source == 'nav' else 'nav'
                target_used = used_p if target == 'plex' else used_n
                matches = [k for k, v in other.items() if k not in target_used and self.comparable(v) == self.comparable(sync_snapshot)]
                all_same_name = [k for k, v in other.items() if v.get('name') == sync_snapshot.get('name')]
                same_name = [k for k in all_same_name if k not in target_used]
                protected_sync = source_protected or any(
                    self.is_protected_playlist(other[k], k, target, registry) for k in all_same_name)
                if len(matches) == 1 and not (protected_sync and len(same_name) > 1):
                    dest = matches[0]
                elif protected_sync and same_name:
                    # Reuse the exact-content copy when present; otherwise pick one canonical existing
                    # same-name target. Never create a second same-name chart copy.
                    candidates = [k for k in matches if k in same_name]
                    if not candidates:
                        candidates = same_name
                    dest = sorted(candidates, key=lambda x: str(x))[0]
                elif protected_sync and all_same_name:
                    self.report['duplicate_target_deferred'] += 1
                    continue
                elif len(same_name) == 1 and any(
                        self.is_protected_playlist(other[k], k, target, registry) for k in same_name):
                    dest = same_name[0]
                else:
                    copy = dict(sync_snapshot)
                    if any(v['name'] == copy['name'] for v in other.values()):
                        copy['name'] += ' · 来自 ' + ('Navidrome' if source == 'nav' else 'Plex')
                    try:
                        dest = self.operation('new-'+source+'-'+key, target, None, copy, other)
                    except SyncBudgetExceeded:
                        raise
                    except Exception:
                        self.report['playlist_errors'] += 1
                        continue
                    # Keep the source title: differing import suffix is a baseline, not an immediate edit.
                reused_dest = dest
                if (protected_sync and source == 'nav' and target == 'plex'
                        and self.comparable(other.get(dest)) != self.comparable(sync_snapshot)
                        and str(dest) not in self._protected_restored_targets):
                    # Reused an existing same-name Plex target: update it in place/atomically instead of
                    # creating another same-name playlist.
                    opid = 'reuse-' + source + '-' + key
                    try:
                        updated = self.operation(opid, target, dest, sync_snapshot, other)
                    except SyncBudgetExceeded:
                        raise
                    except Exception:
                        self.report['playlist_errors'] += 1
                        continue
                    self.state['operations'].pop(opid, None)
                    if str(updated) != str(dest):
                        other.pop(dest, None)
                        dest = updated
                        other[dest] = sync_snapshot
                if protected_sync:
                    extras = [k for k in same_name if k != reused_dest and k != dest]
                    for extra in extras:
                        self.backup('duplicate-target', {'target': target, 'id': extra,
                                                         'playlist': other.get(extra), 'kept': dest})
                        try:
                            if target == 'plex':
                                self.write_call(self.plex, '/playlists/' + str(extra), 'DELETE')
                            else:
                                self.write_call(self.nav.call, 'deletePlaylist', id=extra)
                            other.pop(extra, None)
                            self.report['duplicate_targets_removed'] += 1
                        except Exception:
                            self.report['duplicate_targets_deferred'] += 1
                pair = {source: key, target: dest, 'snapshot': self.comparable(sync_snapshot)}
                if self.comparable(live[key]) != self.comparable(other[dest]) or len(sync_snapshot['songs']) != len(snapshot['songs']):
                    pair['snapshot_nav'] = self.comparable(nav[pair['nav']]);pair['snapshot_plex'] = self.comparable(plex[pair['plex']])
                pairs.append(pair);used.add(key);target_used.add(dest);self.save()
                self.state['operations'].pop('new-'+source+'-'+key, None);self.report['playlists_linked'] += 1
        self.save()

    def run(self, daily):
        started = time.monotonic()
        total_budget = max(15, float(self.cfg.get('library_sync_budget_seconds', 45)))
        self.deadline = started + min(15.0, total_budget / 3.0)
        try:
            self.favorites()
        except SyncBudgetExceeded:
            self.report['favorites_deferred'] += 1
        except Exception:
            # A blocked favorite must never starve the playlist mirror.
            self.report['favorites_failed'] += 1
        # Reserve the account budget for ordered playlist mirroring even when favorites stall.
        self.deadline = started + total_budget
        self.playlists([daily['nav_id']] if daily.get('nav_id') else [], [str(daily['plex_id'])] if daily.get('plex_id') else [])
        self.state['last_report'] = dict(self.report);self.save()
        return dict(self.report)
