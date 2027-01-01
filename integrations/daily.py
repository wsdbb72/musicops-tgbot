"""Private daily playlists using each user's own local listening history and Last.fm."""
import base64
import collections
from contextlib import closing, contextmanager
import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import secrets
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata


LOG = logging.getLogger('music-daily')
_MEDIA_CACHE_GUARD = threading.Lock()
_MEDIA_CACHE = {}  # 仅保留最新一份 (nav_db路径, 主文件/WAL签名) -> (expire_monotonic, list[dict])
_MEDIA_NORM_CACHE = {}  # 与 _MEDIA_CACHE 同步的归一化键缓存，避免每个用户重复 NFKC 归一化全库
_MEDIA_CACHE_TTL = 900.0
_CATALOG_ENTRY_CACHE = {}
_CATALOG_ENTRY_GUARD = threading.Lock()
_LASTFM_API_DISABLED_UNTIL = 0.0
_LASTFM_DISABLED_SECONDS = 6 * 3600


def _normalize_text(value):
    return ' '.join(unicodedata.normalize('NFKC', value or '').casefold().split())


def _lastfm_api_disabled():
    return time.time() < _LASTFM_API_DISABLED_UNTIL


def _catalog_entry_rows(projection):
    """缓存 catalog-map 中可补充的曲目以及归一化字符串，避免每个用户重复处理 10 万条投影。"""
    nav_tracks = (projection or {}).get('nav_tracks') or {}
    items = (projection or {}).get('items') or {}
    key = (id(nav_tracks), id(items), len(nav_tracks), len(items))
    with _CATALOG_ENTRY_GUARD:
        cached = _CATALOG_ENTRY_CACHE.get(key)
        if cached is not None and cached[0] is nav_tracks and cached[1] is items:
            return cached[2]
    entries = []
    generic = {'various artists', 'various', 'va', 'v.a.', '群星', '众艺人', '眾藝人', 'オムニバス'}
    for nav_id, plex_id in nav_tracks.items():
        info = items.get(plex_id) if plex_id is not None else None
        if not isinstance(info, dict):
            continue
        title, artist = info.get('title'), info.get('artist')
        if not (title and artist) or '\ufffd' in str(title) + str(artist):
            continue
        artist_norm = _normalize_text(artist)
        entries.append((str(nav_id), str(title), str(artist),
                        _normalize_text(title), artist_norm, artist_norm in generic))
    with _CATALOG_ENTRY_GUARD:
        if len(_CATALOG_ENTRY_CACHE) >= 4 and key not in _CATALOG_ENTRY_CACHE:
            _CATALOG_ENTRY_CACHE.pop(next(iter(_CATALOG_ENTRY_CACHE)))
        _CATALOG_ENTRY_CACHE[key] = (nav_tracks, items, entries)
    return entries


def _catalog_map_for(config):
    """复用 playlist_import 的 catalog-map 共享缓存，避免每个用户重复解析大文件。"""
    state_dir = str((config or {}).get('state_dir') or '').strip()
    if not state_dir:
        return {}
    try:
        from playlist_import import load_catalog_map_cached
        data = load_catalog_map_cached(state_dir)
        return data if isinstance(data, dict) else {}
    except Exception:
        projection = Path(state_dir) / 'catalog-map.json'
        if not projection.exists():
            return {}
        try:
            data = json.loads(projection.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


def _media_db_signature(nav_db):
    """签名同时纳入主库与 -wal 文件（SQLite WAL 写入不更新主库 mtime），并用短 TTL 兜底。
    主库本身不存在或 stat 失败时返回 None，由调用方按无曲库处理。"""
    main_path = Path(str(nav_db))
    try:
        main_st = main_path.stat()
    except OSError:
        return None
    parts = [('', main_st.st_mtime_ns, main_st.st_size)]
    wal_path = Path(str(nav_db) + '-wal')
    try:
        wal_st = wal_path.stat()
        parts.append(('-wal', wal_st.st_mtime_ns, wal_st.st_size))
    except OSError:
        parts.append(('-wal', None, None))
    return (str(main_path.resolve()), tuple(parts))


def _media_source_signature(config):
    """缓存签名同时包含主库/WAL 与 catalog-map.json 的 stat，避免大表重复扫描同时感知曲库更新。"""
    nav_db = (config or {}).get('nav_db')
    base = _media_db_signature(nav_db) if nav_db else None
    if base is None:
        return None
    state_dir = str((config or {}).get('state_dir') or '').strip()
    if not state_dir:
        return base
    path = Path(state_dir) / 'catalog-map.json'
    try:
        stat = path.stat()
    except OSError:
        return base
    return (base, str(path), stat.st_mtime_ns, stat.st_size)


def _songs_from_projection(projection):
    """优先用已缓存的小体积 catalog-map.json 构建全库曲目，避免扫描含歌词的大 media_file 表。"""
    if not isinstance(projection, dict):
        return None
    nav_tracks = projection.get('nav_tracks') or {}
    items = projection.get('items') or {}
    if not isinstance(nav_tracks, dict) or not isinstance(items, dict) or not nav_tracks:
        return None
    songs = []
    for nav_id, plex_key in nav_tracks.items():
        info = items.get(plex_key) if plex_key is not None else None
        if not isinstance(info, dict):
            continue
        title = info.get('title')
        if not title:
            continue
        songs.append({
            'id': str(nav_id),
            'title': str(title),
            'artist': str(info.get('artist') or ''),
            'musicBrainzId': str(info.get('musicBrainzId') or ''),
            'bitRate': info.get('bitRate') or info.get('bit_rate') or 0,
        })
    return songs or None


_UNSET = object()


def _all_media_songs(config, projection=_UNSET):
    """按主库/WAL 签名与短 TTL 缓存全量曲目基础信息，只保留最新 1 份；各用户再按权限过滤并复制字典。"""
    nav_db = config['nav_db']
    signature = _media_source_signature(config)
    if signature is None:
        return []
    with _MEDIA_CACHE_GUARD:
        cached = _MEDIA_CACHE.get(signature)
        if cached and cached[0] > time.monotonic():
            return cached[1]
    if projection is _UNSET:
        projection = _catalog_map_for(config) if (config or {}).get('state_dir') else {}
    songs = _songs_from_projection(projection)
    if songs is None:
        with closing(sqlite3.connect('file:' + nav_db + '?mode=ro', uri=True)) as db:
            columns = {r[1] for r in db.execute('PRAGMA table_info(media_file)')}
            mbid_col = 'mbz_recording_id' if 'mbz_recording_id' in columns else "''"
            bitrate_col = 'bit_rate' if 'bit_rate' in columns else '0'
            # NOT INDEXED 强制顺序表扫描，避免 missing 索引在机械盘/高负载下触发大量随机读。
            rows = db.execute(
                'SELECT id,title,artist,' + mbid_col + ',' + bitrate_col + ' FROM media_file NOT INDEXED WHERE missing=0'
            ).fetchall()
        songs = [
            {'id': row[0], 'title': row[1], 'artist': row[2], 'musicBrainzId': row[3], 'bitRate': row[4] or 0}
            for row in rows
        ]
    norm_rows = [
        (song['id'], _normalize_text(song['title']), _normalize_text(song['artist']))
        for song in songs
    ]
    with _MEDIA_CACHE_GUARD:
        _MEDIA_CACHE.clear()
        _MEDIA_CACHE[signature] = (time.monotonic() + _MEDIA_CACHE_TTL, songs)
        _MEDIA_NORM_CACHE.clear()
        _MEDIA_NORM_CACHE[signature] = norm_rows
    return songs


def _media_norm_rows(config, signature):
    with _MEDIA_CACHE_GUARD:
        cached = _MEDIA_NORM_CACHE.get(signature)
        if cached is not None:
            return cached
    songs = _all_media_songs(config)
    rows = [(song['id'], _normalize_text(song['title']), _normalize_text(song['artist'])) for song in songs]
    with _MEDIA_CACHE_GUARD:
        _MEDIA_NORM_CACHE.clear()
        _MEDIA_NORM_CACHE[signature] = rows
    return rows


def choose(candidates, history, limit=30):
    """Prefer unheard tracks, avoid duplicate recordings and monopolies by one artist."""
    songs, seen, artists = [], set(), collections.Counter()
    ordered = sorted(enumerate(candidates), key=lambda pair: (history.get(pair[1]['id'], 0) > 0, pair[0]))
    for _, song in ordered:
        artist = song.get('artist', '')
        recording = song.get('musicBrainzId') or (song.get('title', '').casefold(), artist.casefold())
        if not song.get('id') or not song.get('title') or recording in seen or artists[artist] >= 3:
            continue
        seen.add(recording)
        artists[artist] += 1
        songs.append(song)
        if len(songs) >= limit:
            break
    return songs


class Client:
    # 只读请求可安全重试；写操作绝不自动重试，避免高负载抖动造成重复建单/重复写入
    READ_METHODS = frozenset({
        'ping', 'getPlaylists', 'getPlaylist', 'getSong', 'getAlbum', 'getArtist',
        'getArtists', 'getGenres', 'getMusicFolders', 'getStarred', 'getStarred2',
        'search', 'search2', 'search3', 'getAlbumList', 'getAlbumList2',
        'getTopSongs', 'getSimilarSongs', 'getSimilarSongs2', 'getUser',
    })

    def __init__(self, base, username, password, timeout=90, read_attempts=4):
        self.base, self.username, self.password = base.rstrip('/'), username, password
        self.timeout = timeout
        self.read_attempts = max(1, int(read_attempts or 1))

    def call(self, method, **params):
        salt = secrets.token_hex(12)
        query = {'u': self.username, 't': hashlib.md5((self.password + salt).encode()).hexdigest(),
                 's': salt, 'v': '1.16.1', 'c': 'MusicOps-Daily', 'f': 'json', **params}
        data = urllib.parse.urlencode(query, doseq=True).encode()
        # Keep authentication and song selections out of HTTP access-log query strings.
        req = urllib.request.Request(self.base + '/rest/' + method + '.view', data=data)
        attempts = max(1, int(getattr(self, 'read_attempts', 4))) if method in self.READ_METHODS else 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as response:
                    result = json.load(response)['subsonic-response']
                break
            except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as err:
                if attempt + 1 >= attempts:
                    raise
                delay = 3.0 * (2 ** attempt)
                LOG.warning('Subsonic %s 读取瞬态失败，%.1fs 后重试（%d/%d）: %s',
                            method, delay, attempt + 2, attempts, type(err).__name__)
                time.sleep(delay)
        if result.get('status') != 'ok':
            err = result.get('error') if isinstance(result.get('error'), dict) else {}
            code = err.get('code')
            msg = str(err.get('message') or '').strip()
            detail = f'code={code}' if code is not None else ''
            if msg:
                detail = f'{detail} {msg}'.strip()
            suffix = f' ({detail})' if detail else ''
            raise RuntimeError(f'Subsonic operation failed: {method}{suffix}')
        return result


def _user_library_scope(config, user_id):
    """返回 (是否不受限, 可访问的 library_id 列表)；管理员不受限，缺失权限表时兼容为不受限。"""
    with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'user_library' not in tables:
            return True, None
        if 'user' in tables:
            row = db.execute('SELECT is_admin FROM user WHERE id=?', (str(user_id),)).fetchone()
            if row is not None and row[0]:
                return True, None
        libs = [r[0] for r in db.execute('SELECT library_id FROM user_library WHERE user_id=?', (str(user_id),))]
        return False, libs


def _allowed_media_ids(config, user_id):
    """按 Navidrome user_library 权限返回用户可访问的 media_file.id 集合；受限无权限时返回空集。"""
    unrestricted, libs = _user_library_scope(config, user_id)
    if unrestricted:
        return None
    if not libs:
        return set()
    try:
        with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as db:
            all_libs = {r[0] for r in db.execute('SELECT id FROM library')}
        if all_libs and set(libs) >= all_libs:
            # 用户可访问全部媒体库时等价于不受限，避免每次为 9 万曲目构建 id 集合。
            return None
    except Exception:
        pass
    placeholders = ','.join('?' for _ in libs)
    with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as db:
        return {str(r[0]) for r in db.execute(
            'SELECT id FROM media_file WHERE missing=0 AND library_id IN (%s)' % placeholders, libs
        )}


class LastFM:
    def __init__(self, config, username, password, allowed_ids=None):
        self.config = config
        self.allowed_ids = {str(x) for x in allowed_ids} if allowed_ids is not None else None
        self.unavailable = _lastfm_api_disabled()
        self.key = config.get('lastfm_api_key')
        plugin_key_present = False
        with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plugin'").fetchone():
                row = db.execute("SELECT config FROM plugin WHERE id='plexbridge' AND enabled=1").fetchone()
                if row:
                    values = json.loads(row[0] or '{}')
                    if 'lastfm_api_key' in values:
                        plugin_key_present = True
                        self.key = values['lastfm_api_key']
        if plugin_key_present and not str(self.key or '').strip():
            raise RuntimeError('Last.fm API key is not configured')
        if not self.key:
            base = config.get('nav_url', 'http://127.0.0.1:4533')
            request = urllib.request.Request(base + '/auth/login',
                data=json.dumps({'username': username, 'password': password}).encode(),
                headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, timeout=20) as response:
                token = json.load(response)['token']
            request = urllib.request.Request(base + '/api/lastfm/link',
                headers={'X-ND-Authorization': 'Bearer ' + token})
            with urllib.request.urlopen(request, timeout=20) as response:
                self.key = json.load(response).get('apiKey')
        if not self.key:
            raise RuntimeError('Last.fm API key is not configured')
        self.key = str(self.key).strip()
        self.by_id, self.by_name, self.by_mbid = {}, collections.defaultdict(list), collections.defaultdict(list)
        self.by_artist = collections.defaultdict(set)
        projection = {} if self.unavailable else _catalog_map_for(config)
        signature = _media_source_signature(config)
        songs = _all_media_songs(config, projection=projection) if not self.unavailable else _all_media_songs(config)
        norm_map = {sid: (title_n, artist_n) for sid, title_n, artist_n in _media_norm_rows(config, signature)}
        if self.unavailable:
            # API 不可用时只需本地兜底索引（by_id/by_artist），跳过高开销的 by_name/by_mbid 与投影增强。
            for base_song in songs:
                song_id = base_song['id']
                if self.allowed_ids is not None and str(song_id) not in self.allowed_ids:
                    continue
                _title_n, artist_n = norm_map.get(song_id) or (
                    self.normalize(base_song['title']), self.normalize(base_song['artist']))
                self.by_id[song_id] = base_song
                self.by_artist[artist_n].add(song_id)
        else:
            for base_song in songs:
                song_id = base_song['id']
                if self.allowed_ids is not None and str(song_id) not in self.allowed_ids:
                    continue
                # 复制字典：同一进程内后续会写入 seed_title/seed_artist，不能污染共享缓存。
                song = dict(base_song)
                title_n, artist_n = norm_map.get(song_id) or (
                    self.normalize(song['title']), self.normalize(song['artist']))
                self.by_id[song_id] = song
                self.by_name[(title_n, artist_n)].append(song)
                self.by_artist[artist_n].add(song_id)
                if song['musicBrainzId']:
                    self.by_mbid[song['musicBrainzId']].append(song)
        self.cache = Path(config['state_dir']) / 'lastfm-cache'
        self.cache.mkdir(mode=0o700, exist_ok=True)
        stamp = self.cache / '.cleanup'
        try:
            need_cleanup = not stamp.exists() or time.time() - stamp.stat().st_mtime > 86400
        except FileNotFoundError:
            need_cleanup = True
        if need_cleanup:
            entries = []
            for file in self.cache.glob('*.json'):
                try:
                    st = file.stat()
                    entries.append((st.st_mtime, st.st_size, file))
                except FileNotFoundError:
                    continue
            entries.sort(key=lambda item: item[0])
            total = sum(size for _, size, _ in entries)
            now = time.time()
            for mtime, size, file in entries:
                if total <= 100 * 1024 * 1024 and now - mtime <= 30 * 86400:
                    break
                total -= size
                try:
                    file.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
            stamp.touch()
        if projection:
            for nav_id, title, artist, title_n, artist_n, generic in _catalog_entry_rows(projection):
                if self.allowed_ids is not None and nav_id not in self.allowed_ids:
                    continue
                nav_key = nav_id if nav_id in self.by_id else (str(nav_id) if str(nav_id) in self.by_id else None)
                song = self.by_id.get(nav_key)
                if not song:
                    continue
                if generic:
                    artist = song['artist']  # A compilation's album artist is not the track performer.
                    artist_n = _normalize_text(artist)
                self.by_name[(title_n, artist_n)].append(song)
                self.by_artist[artist_n].add(nav_key)
                song['seed_title'], song['seed_artist'] = title, artist

    @staticmethod
    def normalize(value):
        return _normalize_text(value)

    @classmethod
    def generic_artist(cls, name):
        return cls.normalize(name) in {'various artists', 'various', 'va', 'v.a.', '群星', '众艺人', '眾藝人', 'オムニバス'}

    def fetch(self, method, **parameters):
        global _LASTFM_API_DISABLED_UNTIL
        if _lastfm_api_disabled():
            self.unavailable = True
            return {}
        query = {'method': method, **parameters, 'format': 'json'}
        fingerprint = hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()
        file = self.cache / (fingerprint + '.json')
        data = None
        if file.exists():
            try:
                cached = json.loads(file.read_text(encoding='utf-8'))
                ttl = 3600 if cached.get('_missing') else (86400 if method == 'chart.getTopTracks' else 7 * 86400)
                if time.time() - file.stat().st_mtime < ttl:
                    data = cached
            except (OSError, ValueError):
                pass
        if data is None:
            request = urllib.request.Request('https://ws.audioscrobbler.com/2.0/?' +
                urllib.parse.urlencode({**query, 'api_key': self.key}),
                headers={'User-Agent': 'MusicOps-Navidrome-Daily/0.1'})
            for attempt in range(2):
                try:
                    with urllib.request.urlopen(request, timeout=25) as response:
                        data = json.load(response)
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        retry_after = 1.0
                        try:
                            hdr = exc.headers.get('Retry-After') if exc.headers else None
                            if hdr is not None:
                                retry_after = max(0.2, min(float(str(hdr).strip()), 5.0))
                        except (TypeError, ValueError):
                            retry_after = 1.0
                        if attempt == 0:
                            time.sleep(retry_after)
                            continue
                        raise RuntimeError('Last.fm API rate limited (HTTP 429)') from exc
                    parsed = None
                    try:
                        raw = exc.read(1024 * 1024)
                        if raw:
                            body = json.loads(raw.decode('utf-8', 'replace'))
                            if isinstance(body, dict) and 'error' in body:
                                parsed = body
                    except Exception:
                        parsed = None
                    if parsed is not None:
                        data = parsed
                        break
                    if exc.code == 404:
                        data = {'_missing': True}
                        break
                    raise
            err_code = data.get('error')
            try:
                err_num = int(err_code) if err_code is not None else None
            except (ValueError, TypeError):
                err_num = None
            if err_num == 33:
                # Last.fm 当前 API key 需要 Pro 订阅；立即熔断，剩余用户走本地曲库推荐。
                _LASTFM_API_DISABLED_UNTIL = time.time() + _LASTFM_DISABLED_SECONDS
                self.unavailable = True
                LOG.warning('Last.fm API unavailable (error 33, Pro required); fallback to local library recommendations')
                return {}
            if err_num in (6, 7):
                data = {'_missing': True}
            elif err_code:
                raise RuntimeError('Last.fm API unavailable')
            save_state(file, data)
            time.sleep(0.4)
        return data

    def resolve(self, tracks):
        matches = []
        if isinstance(tracks, dict):
            tracks = [tracks]
        for track in tracks or []:
            artist = track.get('artist', {})
            name = artist.get('name', '') if isinstance(artist, dict) else artist
            options = self.by_mbid.get(track.get('mbid')) or self.by_name.get((self.normalize(track.get('name')), self.normalize(name)), [])
            if self.allowed_ids is not None:
                options = [song for song in options if str(song['id']) in self.allowed_ids]
            # Different editions of one matching recording use the best available local bit rate.
            if options:
                matches.append(max(options, key=lambda s: s['bitRate']))
        return matches

    def similar(self, seed):
        if self.unavailable or _lastfm_api_disabled():
            return []
        song = self.by_id.get(seed)
        if not song:
            return []
        data = self.fetch('track.getSimilar', artist=song.get('seed_artist') or song['artist'],
                          track=song.get('seed_title') or song['title'], limit=100, autocorrect=1)
        return self.resolve(data.get('similartracks', {}).get('track', []))

    def artist_recommendations(self, seed):
        if self.unavailable or _lastfm_api_disabled():
            return []
        song = self.by_id.get(seed)
        if not song:
            return []
        name = song.get('seed_artist') or song['artist']
        if self.generic_artist(name):
            return []
        top = self.fetch('artist.getTopTracks', artist=name, limit=100, autocorrect=1)
        matches = self.resolve(top.get('toptracks', {}).get('track', []))
        related = self.fetch('artist.getSimilar', artist=name, limit=30, autocorrect=1)
        count = 0
        for artist in related.get('similarartists', {}).get('artist', []):
            name = artist.get('name', '')
            if self.normalize(name) not in self.by_artist or self.generic_artist(name):
                continue
            top = self.fetch('artist.getTopTracks', artist=name, limit=100, autocorrect=1)
            matches.extend(self.resolve(top.get('toptracks', {}).get('track', [])))
            count += 1
            if count == 3:
                break
        return matches

    def local_recommendations(self, seeds, history, user_id, day, limit=30):
        """Last.fm 不可用时的纯本地兜底：优先同艺人未听曲目，再按日期种子补足全库。"""
        rng = random.Random(hashlib.sha256((user_id + ':' + day + ':local').encode()).digest())
        candidates = []
        seen_artists = set()
        for seed in seeds or []:
            song = self.by_id.get(seed)
            if not song:
                continue
            artist_key = self.normalize(song.get('seed_artist') or song.get('artist'))
            if not artist_key or artist_key in seen_artists:
                continue
            seen_artists.add(artist_key)
            ids = list(self.by_artist.get(artist_key) or ())
            rng.shuffle(ids)
            for sid in ids:
                if self.allowed_ids is not None and str(sid) not in self.allowed_ids:
                    continue
                entry = self.by_id.get(sid)
                if entry:
                    candidates.append(entry)
        rng.shuffle(candidates)
        pool = [s for s in self.by_id.values()
                if self.allowed_ids is None or str(s['id']) in self.allowed_ids]
        rng.shuffle(pool)
        return choose(candidates + pool, history, limit)

    def cold_start(self, user_id, day):
        # Public charts and catalogue contents are not another account's listening history.
        data = {} if (self.unavailable or _lastfm_api_disabled()) else self.fetch('chart.getTopTracks', limit=500)
        matches = self.resolve(data.get('tracks', {}).get('track', []))
        rng = random.Random(hashlib.sha256((user_id + day + ':cold-start').encode()).digest())
        rng.shuffle(matches)
        if matches:
            return matches
        if not self.unavailable and not _lastfm_api_disabled():
            artists = sorted(self.by_artist, key=lambda name: (-len(self.by_artist[name]), name))[:40]
            rng.shuffle(artists)
            for name in artists[:8]:
                if self.generic_artist(name):
                    continue
                songs = sorted(sid for sid in self.by_artist[name]
                               if self.allowed_ids is None or str(sid) in self.allowed_ids)
                if not songs:
                    continue
                matches.extend(self.artist_recommendations(songs[0]))
                if len(choose(matches, {})) >= 30:
                    break
        if not matches:
            pool = [s for s in self.by_id.values() if self.allowed_ids is None or str(s['id']) in self.allowed_ids]
            rng.shuffle(pool)
            matches = pool[:120]
        return matches


def _decrypt_nav_password(key, encrypted):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(encrypted or '')
    return AESGCM(key).decrypt(raw[:12], raw[12:], None).decode()


def account_for(config, user_id):
    """仅查询并解密单个 Navidrome 用户凭据，减少全表明文暴露面。"""
    key = hashlib.sha256(config.get('nav_password_key', 'just for obfuscation').encode()).digest()
    with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT id,user_name,password FROM user WHERE id=?', (user_id,)).fetchone()
    if not row:
        return None
    uid, username, encrypted = row
    try:
        return (uid, username, _decrypt_nav_password(key, encrypted))
    except Exception:
        LOG.warning('Unable to decrypt local credentials for user %s', uid)
        return None


def accounts(config):
    # Navidrome uses reversible encryption for Subsonic authentication. Decrypt only in memory.
    key = hashlib.sha256(config.get('nav_password_key', 'just for obfuscation').encode()).digest()
    with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT id,user_name,password FROM user').fetchall()
    result = []
    for user_id, username, encrypted in rows:
        try:
            password = _decrypt_nav_password(key, encrypted)
            result.append((user_id, username, password))
        except Exception:
            # 单条凭据解密失败仅记告警并跳过，避免连坐全服瘫痪；绝不输出密码内容。
            LOG.warning('Skipping user %s: unable to decrypt local credentials', user_id)
    return result


def _owned_playlists(config, username):
    """直接从 Navidrome SQLite 读取该用户的歌单，避免 Subsonic getPlaylists 聚合全站歌单超时。"""
    nav_db = (config or {}).get('nav_db')
    if not nav_db:
        return None
    try:
        with closing(sqlite3.connect('file:' + nav_db + '?mode=ro', uri=True, timeout=5)) as db:
            rows = db.execute(
                'SELECT p.id,p.name,p.comment FROM playlist p JOIN user u ON u.id=p.owner_id '
                'WHERE u.user_name=?', (username,)).fetchall()
    except Exception:
        return None
    return [{'id': row[0], 'name': row[1], 'comment': row[2] or '', 'owner': username} for row in rows]


def _verify_private_playlist(config, username, playlist_id):
    """只读 SQLite 校验歌单归属与私有状态；无法读取时返回 None 交由 API 兜底。"""
    nav_db = (config or {}).get('nav_db')
    if not nav_db:
        return None
    try:
        with closing(sqlite3.connect('file:' + nav_db + '?mode=ro', uri=True, timeout=5)) as db:
            row = db.execute(
                'SELECT p.public, u.user_name FROM playlist p JOIN user u ON u.id=p.owner_id WHERE p.id=?',
                (playlist_id,)).fetchone()
    except Exception:
        return None
    if not row:
        return False
    return (not bool(row[0])) and str(row[1]) == username


def seeds_for(config, user_id, day):
    unrestricted, libs = _user_library_scope(config, user_id)
    allowed_ids = None if unrestricted else _allowed_media_ids(config, user_id)
    lib_params = ()
    if unrestricted:
        rights = ''
    elif libs:
        placeholders = ','.join('?' for _ in libs)
        rights = ' AND m.library_id IN (%s)' % placeholders
        lib_params = tuple(libs)
    else:
        rights = ' AND 1=0'
    with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as db:
        history = {}
        for item_id, play_count in db.execute(
                "SELECT item_id,play_count FROM annotation WHERE user_id=? AND item_type='media_file'", (user_id,)):
            if allowed_ids is None or str(item_id) in allowed_ids:
                history[item_id] = play_count
        rows = db.execute(
            'SELECT m.id,m.artist,a.starred,a.play_count,a.play_date FROM annotation a '
            'JOIN media_file m ON m.id=a.item_id WHERE a.user_id=? AND m.missing=0 ' + rights +
            ' AND (a.starred=1 OR a.play_count>0) '
            'ORDER BY a.starred DESC,a.play_date DESC,a.play_count DESC LIMIT 80', (user_id, *lib_params)).fetchall()
        signals_path = Path(config['state_dir']) / 'plex-user-signals.json'
        plex_signals = json.loads(signals_path.read_text(encoding='utf-8')).get(user_id, {}) if signals_path.exists() else {}
        local_ids = {r[0] for r in rows}
        for song_id, signal in sorted(plex_signals.items(), key=lambda p: p[1].get('time', 0), reverse=True)[:80]:
            if allowed_ids is not None and str(song_id) not in allowed_ids:
                continue
            history[song_id] = max(history.get(song_id, 0), int(signal.get('count') or 0))
            if song_id not in local_ids:
                found = db.execute(
                    'SELECT id,artist,0,0,NULL FROM media_file m WHERE id=? AND missing=0' + rights,
                    (song_id, *lib_params),
                ).fetchone()
                if found:
                    rows.append(found)
        personalized = bool(rows)
    if not rows:
        # Cold start uses the shared in-memory catalogue (already WAL-signature cached),
        # avoiding a per-user full-table scan of the 90k+ track library.
        rng = random.Random(hashlib.sha256((day + ':' + user_id).encode()).digest())
        pool = [song for song in _all_media_songs(config)
                if (allowed_ids is None or str(song['id']) in allowed_ids) and song.get('artist')]
        rng.shuffle(pool)
        seen, seeds = set(), []
        for song in pool:
            if song['artist'] in seen:
                continue
            seen.add(song['artist'])
            seeds.append(song['id'])
            if len(seeds) == 6:
                break
        return seeds, history, False
    rng = random.Random(hashlib.sha256((day + ':' + user_id).encode()).digest())
    rng.shuffle(rows)
    seen, seeds = set(), []
    for row in rows:
        if row[1] in seen:
            continue
        seen.add(row[1])
        seeds.append(row[0])
        if len(seeds) == 6:
            break
    return seeds, history, personalized


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=str(path.parent),
            prefix=path.name + '.',
            suffix='.tmp',
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(state, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        for attempt in range(5):
            try:
                os.replace(temp_path, path)
                temp_path = None
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


_LOCK_STATE_GUARD = threading.Lock()
_LOCK_STATE = {}


def _thread_lock_for(path):
    key = str(Path(path).resolve())
    with _LOCK_STATE_GUARD:
        lock = _LOCK_STATE.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCK_STATE[key] = lock
        return lock


@contextmanager
def _integration_lock(state_dir, wait_seconds=0.0):
    """短时获取 integration.lock，仅包裹真正写入 Navidrome 歌单与状态文件的阶段。"""
    lock_dir = Path(state_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / 'integration.lock'
    lock_fp = open(lock_path, 'a', encoding='utf-8')
    acquired = False
    fcntl = None
    try:
        try:
            from job_lock import acquire as _job_acquire
        except ImportError:
            _job_acquire = None
        try:
            import fcntl as _fcntl
            fcntl = _fcntl
        except ImportError:
            fcntl = None
        if _job_acquire is not None:
            acquired = bool(_job_acquire(lock_fp, wait_seconds))
            yield acquired
            return
        if fcntl is not None:
            deadline = time.monotonic() + max(0.0, float(wait_seconds or 0.0))
            while True:
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
            yield acquired
            return
        rlock = _thread_lock_for(lock_path)
        wait = max(0.0, float(wait_seconds or 0.0))
        if wait > 0:
            acquired = bool(rlock.acquire(timeout=wait))
        else:
            acquired = bool(rlock.acquire(blocking=False))
        if acquired:
            try:
                yield True
            finally:
                rlock.release()
        else:
            yield False
    finally:
        if acquired and fcntl is not None:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            lock_fp.close()
        except Exception:
            pass


def recommendation_day(now=None):
    zone = dt.timezone(dt.timedelta(hours=8))
    now = now.astimezone(zone) if now is not None else dt.datetime.now(zone)
    return (now.date() - dt.timedelta(days=1) if now.hour < 6 else now.date()).isoformat()


def _write_playlist_for_user(config, state_path, user_id, username, client, songs,
                             personalized, day, previous, lock_wait_seconds):
    with _integration_lock(config['state_dir'], wait_seconds=lock_wait_seconds) as acquired:
        if not acquired:
            LOG.warning('integration.lock busy; scheduled daily update will retry.')
            raise RuntimeError('Integration job is busy; scheduled daily update will retry.')
        state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
        previous = state.get(user_id, previous)
        owned = _owned_playlists(config, username)
        if owned is None:
            owned = client.call('getPlaylists').get('playlists', {}).get('playlist', [])
        existing = next((p for p in owned if p.get('id') == previous.get('nav_id')
                         and p.get('owner') == username), None)
        name = '每日推荐 · ' + username
        if existing is None:
            # Recover managed playlists after interrupted state writes; do not adopt unrelated lists.
            existing = next((p for p in owned if p.get('owner') == username and
                p.get('name') in (name, '每日推荐 · Last.fm') and (p.get('comment') or '').startswith('[MusicOps Daily]')), None)
        args = {'songId': [song['id'] for song in songs]}
        if existing:
            args['playlistId'] = existing['id']
        else:
            args['name'] = name
        result = client.call('createPlaylist', **args)['playlist']
        playlist_id = result['id']
        # Journal the returned ID before follow-up calls so a retry updates this list.
        pending = {**previous, 'nav_id': playlist_id, 'needs_regeneration': True}
        state[user_id] = pending
        save_state(state_path, state)
        comment = '[MusicOps Daily] ' + day + '；Last.fm 相似歌曲；' + (
            '依据本人的播放与收藏记录' if personalized else '使用公开推荐与本地曲库冷启动')
        try:
            from pin_chart_playlists import apply_presented_signature
        except Exception:
            import sys
            _here = os.path.dirname(os.path.abspath(__file__))
            if _here not in sys.path:
                sys.path.insert(0, _here)
            from pin_chart_playlists import apply_presented_signature
        comment = apply_presented_signature(comment)
        client.call('updatePlaylist', playlistId=playlist_id, public='false', comment=comment, name=name)
        verified_ok = _verify_private_playlist(config, username, playlist_id)
        if verified_ok is None:
            verified = client.call('getPlaylist', id=playlist_id)['playlist']
            verified_ok = not verified.get('public') and verified.get('owner') == username
        if not verified_ok:
            raise RuntimeError('Private playlist verification failed')
        record = {'date': day, 'nav_id': playlist_id, 'song_ids': [s['id'] for s in songs],
                  'name': name,
                  'personalized': personalized, 'count': len(songs),
                  'plex': 'pending_user_binding'}
        if previous.get('plex_id'):
            record['plex_id'] = previous['plex_id']
            record['plex_date'] = None
        if previous.get('plex_pending_delete'):
            record['plex_pending_delete'] = list(previous['plex_pending_delete'])
        state[user_id] = record
        save_state(state_path, state)
        return {'user_id': user_id, 'status': 'updated', 'count': len(songs),
                'personalized': personalized, 'private': True}


def run(config, force=False, user_filter=None, lock_wait_seconds=0.0):
    day = recommendation_day()
    if not config.get('nav_db') or _media_db_signature(config.get('nav_db')) is None:
        report = {'date': day, 'results': []}
        print(json.dumps(report), flush=True)
        return report
    path = Path(config['state_dir']) / 'daily-playlists.json'
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    results = []
    lastfm = None
    bindings_file = Path(config['state_dir']) / 'plex-bindings.json'
    bound_users = set(json.loads(bindings_file.read_text(encoding='utf-8'))) if bindings_file.exists() else set()
    projection = _catalog_map_for(config)
    plex_songs = set(projection.get('nav_tracks', {})) if projection else set()
    for user_id, username, password in accounts(config):
        if user_filter and username != user_filter:
            continue
        previous = state.get(user_id, {})
        if previous.get('date') == day and not force and not previous.get('needs_regeneration'):
            continue
        client = Client(config.get('nav_url', 'http://127.0.0.1:4533'), username, password)
        try:
            # 耗时只读查询、Last.fm 外部请求与曲库匹配全部在 integration.lock 之外完成。
            seeds, history, personalized = seeds_for(config, user_id, day)
            # 先按用户 Navidrome 音乐库权限过滤；绑定 Plex 时再与 Plex 投影集合取交集。
            allowed_ids = _allowed_media_ids(config, user_id)
            filter_plex = bool(user_id in bound_users and plex_songs)
            if filter_plex:
                plex_allowed = {str(x) for x in plex_songs}
                allowed_ids = plex_allowed if allowed_ids is None else (allowed_ids & plex_allowed)
            # seeds_for 只按 Navidrome 权限过滤，这里必须再按最终 allowed_ids（含 Plex 交集）过滤，
            # 否则 LastFM.__init__ 只装载 allowed_ids 内曲目时会因 self.by_id 缺键导致 KeyError。
            if allowed_ids is not None:
                seeds = [seed for seed in seeds if str(seed) in allowed_ids]

            def _allowed_only(songs):
                if allowed_ids is None:
                    return songs
                return [song for song in songs if str(song.get('id')) in allowed_ids]

            lastfm = LastFM(config, username, password, allowed_ids=allowed_ids)
            lastfm.allowed_ids = allowed_ids
            if (not getattr(lastfm, 'unavailable', False)
                    and (Path(config['state_dir']) / 'lastfm.sqlite').exists()):
                try:
                    from lastfm_bridge import Bridge
                    bridge = Bridge(config)
                    profile = bridge.user(user_id)
                    if profile:
                        external = bridge.api('user.getTopTracks', user=profile['name'], period='1month', limit=20)
                        external_seeds = [song['id'] for song in lastfm.resolve(external.get('toptracks', {}).get('track', []))]
                        if external_seeds:
                            seeds = [seed for seed in dict.fromkeys(external_seeds[:5] + seeds) if allowed_ids is None or str(seed) in allowed_ids][:10]
                            personalized = True
                except Exception:
                    pass  # Keep local recommendations available during a Last.fm outage.
            candidates = []
            if not getattr(lastfm, 'unavailable', False):
                for seed in seeds:
                    candidates.extend(lastfm.similar(seed))
                    if getattr(lastfm, 'unavailable', False):
                        break
            candidates = _allowed_only(candidates)
            songs = choose(candidates, history)
            if len(songs) < 30 and not getattr(lastfm, 'unavailable', False):
                for seed in seeds:
                    candidates.extend(lastfm.artist_recommendations(seed))
                    candidates = _allowed_only(candidates)
                    songs = choose(candidates, history)
                    if len(songs) >= 30 or getattr(lastfm, 'unavailable', False):
                        break
            if getattr(lastfm, 'unavailable', False):
                local_fn = getattr(lastfm, 'local_recommendations', None)
                if callable(local_fn):
                    songs = _allowed_only(local_fn(seeds, history, user_id, day))
            if not songs:
                candidates = _allowed_only(lastfm.cold_start(user_id, day))
                songs = choose(candidates, history)
                personalized = False
            if not songs:
                # Retain the last good playlist on network failure or insufficient matches.
                results.append({'user_id': user_id, 'status': 'no_matches_preserved_previous'})
                continue
            results.append(_write_playlist_for_user(
                config, path, user_id, username, client, songs, personalized, day, previous, lock_wait_seconds
            ))
        except Exception as error:
            results.append({'user_id': user_id, 'status': 'failed', 'error': type(error).__name__})
    report = {'date': day, 'results': results}
    with _integration_lock(config['state_dir'], wait_seconds=lock_wait_seconds) as acquired:
        if acquired:
            save_state(Path(config['state_dir']) / 'daily-last-run.json', report)
        else:
            LOG.warning('integration.lock busy; skip writing daily-last-run.json')
    print(json.dumps(report), flush=True)
    return report


def run_current(config, force=False, user_filter=None, lock_wait_seconds=0.0):
    # A maintenance run started before 06:00 must not swallow the calendar trigger
    # while the oneshot is still active. Catch the date rollover before releasing its lock.
    report = run(config, force, user_filter, lock_wait_seconds)
    if report['date'] != recommendation_day():
        report = run(config, False, user_filter, lock_wait_seconds)
    return report


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--user')
    parser.add_argument('--lock-wait-seconds', type=float, default=0)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    report = run_current(config, args.force, args.user, args.lock_wait_seconds)
    raise SystemExit(1 if any(r['status'] == 'failed' for r in report['results']) else 0)
