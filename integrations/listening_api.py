"""Read-only personal listening statistics API for bound MusicOps users.

Tokens are personal, read-only and stored in account_db as SHA-256 digests only.
The surface is /v1/open/listening/me, /me/days, /me/history and /me/sync plus
/v1/media/artwork/<sha256>.jpg. It reads the de-duplicated activity.sqlite
events and (optionally) Navidrome's media_file table / Plex artwork endpoint
for metadata; no downstream tokens, passwords or internal URLs are returned.
"""
from __future__ import annotations

import base64
import collections
import contextlib
import datetime as dt
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

DEFAULT_TZ = 'Asia/Shanghai'
MAX_DAYS = 366
MAX_DAY_SECONDS = 86400
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SYNC_DEFAULT_LIMIT = 500
SYNC_MAX_LIMIT = 500
RATE_MAX = 60
RATE_WINDOW = 60.0
LAST_USED_THROTTLE_SECONDS = 300.0
MAX_LAST_USED_ENTRIES = 4096
ARTWORK_TIMEOUT_SECONDS = 8.0
MAX_ARTWORK_CACHE_ENTRIES = 16384
ARTWORK_MISS_TTL_SECONDS = 60.0
MAX_ARTWORK_MISS_ENTRIES = 2048
TOMBSTONE_RETENTION_SECONDS = 30 * 86400


def _zone(name):
    name = (name or '').strip() or DEFAULT_TZ
    if len(name) > 64 or '..' in name or any(c in name for c in '\x00\r\n'):
        raise ValueError('时区名称无效')
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        raise ValueError('时区名称无效')


_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_ARTWORK_RE = re.compile(r'^/v1/media/artwork/([0-9a-f]{64})\.jpg$')
MAX_ARTWORK_BYTES = 8 * 1024 * 1024


class CursorExpiredError(Exception):
    """Raised when a sync cursor is no longer valid (e.g. epoch changed or pruned)."""


def _parse_date(raw):
    if not raw or not _DATE_RE.match(raw):
        raise ValueError('日期格式无效')
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise ValueError('日期格式无效')


def _parse_range(from_raw, to_raw, required):
    a = (from_raw or '').strip()
    b = (to_raw or '').strip()
    if not a and not b:
        if required:
            raise ValueError('日期格式无效')
        return None, None
    if required and (not a or not b):
        raise ValueError('日期格式无效')
    start = _parse_date(a) if a else None
    end = _parse_date(b) if b else None
    if start and end:
        if start > end:
            raise ValueError('from 不能晚于 to')
        if (end - start).days + 1 > MAX_DAYS:
            raise ValueError('单次查询跨度不能超过 366 天')
    return start, end


def _date_bounds_ts(start, end, zone):
    """Convert optional inclusive [start, end] dates in `zone` to [start_ts, end_ts) epoch bounds."""
    start_ts = None
    end_ts = None
    if start is not None:
        start_ts = dt.datetime(start.year, start.month, start.day, tzinfo=zone).timestamp()
    if end is not None:
        nxt = end + dt.timedelta(days=1)
        end_ts = dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=zone).timestamp()
    return start_ts, end_ts


def _artwork_digest(track_id):
    return hashlib.sha256(str(track_id or '').encode('utf-8')).hexdigest()


def _artwork_key(track_id):
    return '/v1/media/artwork/' + _artwork_digest(track_id) + '.jpg'


def _encode_cursor(at, play_id):
    raw = json.dumps({'at': at, 'id': str(play_id)}, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _decode_cursor(raw):
    try:
        pad = '=' * (-len(raw) % 4)
        doc = json.loads(base64.urlsafe_b64decode((raw + pad).encode('ascii')))
        if not isinstance(doc, dict) or 'at' not in doc or 'id' not in doc:
            raise ValueError('bad cursor')
        return float(doc['at']), str(doc['id'])
    except Exception:
        raise ValueError('游标无效')


def _encode_sync_cursor(epoch, seq):
    raw = json.dumps({'e': str(epoch), 's': int(seq)}, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _decode_sync_cursor(raw):
    try:
        pad = '=' * (-len(raw) % 4)
        doc = json.loads(base64.urlsafe_b64decode((raw + pad).encode('ascii')))
        if not isinstance(doc, dict) or 'e' not in doc or 's' not in doc:
            raise ValueError('bad sync cursor')
        seq = int(doc['s'])
        if seq < 0 or not str(doc['e']).strip():
            raise ValueError('bad sync cursor')
        return str(doc['e']), seq
    except Exception:
        raise ValueError('游标无效')


def _ensure_activity_schema(activity_db):
    """Idempotently ensure indexes, event_changes table, triggers and initial backfill."""
    if not activity_db.exists():
        return False
    db = sqlite3.connect(str(activity_db), timeout=10)
    try:
        db.execute('PRAGMA busy_timeout=10000')
        # 兼容极简测试库：确认 events 表存在再建索引和触发器
        has_events = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
        ).fetchone()
        if not has_events:
            return False
        with db:
            db.executescript('''
CREATE INDEX IF NOT EXISTS idx_events_uid_kind_at ON events(uid, kind, at DESC, id DESC);
CREATE TABLE IF NOT EXISTS journal(id TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS event_changes(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL,
    play_id TEXT NOT NULL,
    op TEXT NOT NULL,
    source TEXT,
    track TEXT,
    artist TEXT,
    seconds REAL,
    count INT,
    played_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_changes_uid_seq ON event_changes(uid, seq);
CREATE TRIGGER IF NOT EXISTS trg_events_play_ins
AFTER INSERT ON events WHEN NEW.kind='play'
BEGIN
    INSERT INTO event_changes(uid, play_id, op, source, track, artist, seconds, count, played_at, updated_at)
    VALUES(NEW.uid, NEW.id, 'upsert', NEW.source, NEW.track, NEW.artist, NEW.seconds, NEW.count, NEW.at,
           CAST(strftime('%s', 'now') AS REAL));
END;
CREATE TRIGGER IF NOT EXISTS trg_events_play_upd
AFTER UPDATE ON events WHEN NEW.kind='play'
BEGIN
    INSERT INTO event_changes(uid, play_id, op, source, track, artist, seconds, count, played_at, updated_at)
    VALUES(NEW.uid, NEW.id, 'upsert', NEW.source, NEW.track, NEW.artist, NEW.seconds, NEW.count, NEW.at,
           CAST(strftime('%s', 'now') AS REAL));
END;
CREATE TRIGGER IF NOT EXISTS trg_events_play_del
AFTER DELETE ON events WHEN OLD.kind='play'
BEGIN
    INSERT INTO event_changes(uid, play_id, op, source, track, artist, seconds, count, played_at, updated_at)
    VALUES(OLD.uid, OLD.id, 'delete', OLD.source, OLD.track, OLD.artist, OLD.seconds, OLD.count, OLD.at,
           CAST(strftime('%s', 'now') AS REAL));
END;
''')
            epoch_row = db.execute("SELECT value FROM journal WHERE id='sync_epoch'").fetchone()
            if not epoch_row or not str(epoch_row[0] or '').strip():
                db.execute(
                    "INSERT OR REPLACE INTO journal(id, value) VALUES('sync_epoch', ?)",
                    (secrets.token_hex(8),),
                )
            backfilled = db.execute("SELECT value FROM journal WHERE id='event_changes_backfilled_v1'").fetchone()
            if not backfilled:
                now_ts = time.time()
                db.execute(
                    """
                    INSERT INTO event_changes(uid, play_id, op, source, track, artist, seconds, count, played_at, updated_at)
                    SELECT e.uid, e.id, 'upsert', e.source, e.track, e.artist, e.seconds, e.count, e.at,
                           COALESCE(e.at, ?)
                    FROM events e
                    WHERE e.kind='play'
                      AND NOT EXISTS (SELECT 1 FROM event_changes c WHERE c.uid=e.uid AND c.play_id=e.id)
                    ORDER BY e.at ASC, e.id ASC
                    """,
                    (now_ts,),
                )
                db.execute("INSERT OR REPLACE INTO journal(id, value) VALUES('event_changes_backfilled_v1', '1')")
        return True
    except sqlite3.Error:
        return False
    finally:
        db.close()


class ListeningStore:
    def __init__(self, account_db, activity_db, nav_db=None, now=None, config=None):
        self.account_db = Path(account_db)
        self.activity_db = Path(activity_db)
        self.nav_db = Path(nav_db) if nav_db else None
        self.now = now or time.time
        self.config = dict(config or {})
        self._rates = {}
        self._rate_lock = threading.Lock()
        self._nav_cred_cache = (0.0, None)
        self._artwork_lock = threading.Lock()
        self._artwork_map = collections.OrderedDict()
        self._artwork_misses = collections.OrderedDict()
        self._catalog_lock = threading.Lock()
        self._catalog_cache = (0.0, None)
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self._schema_retry_after = 0.0
        self._last_used_lock = threading.Lock()
        self._last_used_written = {}
        self._ensure_schema_once()

    def _ensure_schema_once(self):
        if self._schema_ready:
            return
        now_m = time.monotonic()
        if now_m < self._schema_retry_after:
            return
        with self._schema_lock:
            if self._schema_ready or time.monotonic() < self._schema_retry_after:
                return
            if _ensure_activity_schema(self.activity_db):
                self._schema_ready = True
            else:
                self._schema_retry_after = time.monotonic() + 5.0

    def _connect(self, path, readonly=True):
        if not path.exists():
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        uri = f'file:{path}?mode=ro' if readonly else str(path)
        db = sqlite3.connect(uri, uri=readonly, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=5000')
        return db

    @contextlib.contextmanager
    def _open(self, path, readonly=True):
        db = self._connect(path, readonly=readonly)
        try:
            with db:
                yield db
        finally:
            db.close()

    def allow(self, user_key):
        now = self.now()
        with self._rate_lock:
            start, count = self._rates.get(user_key, (now, 0))
            if now - start >= RATE_WINDOW:
                start, count = now, 0
            count += 1
            self._rates[user_key] = (start, count)
            if count > RATE_MAX:
                return False, max(1, int(RATE_WINDOW - (now - start)) + 1)
            if len(self._rates) > 4096:
                self._rates = {k: v for k, v in self._rates.items() if now - v[0] < RATE_WINDOW}
            return True, 0

    def authenticate(self, token):
        token = (token or '').strip()
        if not token.startswith('mops_') or len(token) < 40:
            return None
        digest = hashlib.sha256(token.encode('utf-8')).hexdigest()
        # 鉴权主路径走只读连接，绝不与 Bot 写事务争抢 SQLite 写锁
        with self._open(self.account_db, readonly=True) as db:
            try:
                row = db.execute(
                    'SELECT tg_id,user_id,last_used_at,scopes FROM api_tokens WHERE token_hash=?',
                    (digest,),
                ).fetchone()
            except sqlite3.OperationalError:
                row = db.execute(
                    'SELECT tg_id,user_id,last_used_at FROM api_tokens WHERE token_hash=?',
                    (digest,),
                ).fetchone()
            if not row:
                return None
            row_dict = dict(row)
            raw_scopes = row_dict.get('scopes')
            if raw_scopes is not None and raw_scopes != '':
                try:
                    parsed_scopes = json.loads(raw_scopes) if isinstance(raw_scopes, str) else raw_scopes
                    allowed_scopes = {'track_requests:read', 'track_requests:write'}
                    if not isinstance(parsed_scopes, list) or not (set(parsed_scopes) & allowed_scopes):
                        return None
                except Exception:
                    return None
            acct = db.execute(
                'SELECT nav_id,plex_id,nav_username,plex_username FROM accounts WHERE tg_id=?',
                (row['tg_id'],),
            ).fetchone()
        if not acct:
            return None
        token_uid = str(row['user_id'] or '').strip()
        nav_id = str(acct['nav_id'] or '').strip()
        plex_id = str(acct['plex_id'] or '').strip()
        allowed_uids = set()
        if nav_id:
            allowed_uids.add(nav_id)
        if plex_id:
            allowed_uids.add('plex_' + plex_id)
        if not token_uid or token_uid not in allowed_uids:
            return None
        tg_id = row['tg_id']
        now = self.now()
        last_written = max(
            float(row['last_used_at'] or 0.0),
            float(self._last_used_written.get(tg_id, 0.0)),
        )
        # 节流更新 last_used_at（每 5 分钟至多写一次）；先锁内预占窗口再锁外短超时写入，绝不阻塞并发鉴权
        if now - last_written >= LAST_USED_THROTTLE_SECONDS:
            should_write = False
            with self._last_used_lock:
                prev = self._last_used_written.get(tg_id, 0.0)
                if now - prev >= LAST_USED_THROTTLE_SECONDS:
                    self._last_used_written[tg_id] = now
                    should_write = True
                    if len(self._last_used_written) > MAX_LAST_USED_ENTRIES:
                        cutoff = now - LAST_USED_THROTTLE_SECONDS
                        self._last_used_written = {
                            k: v for k, v in self._last_used_written.items() if v >= cutoff
                        }
                        if len(self._last_used_written) > MAX_LAST_USED_ENTRIES:
                            newest = sorted(self._last_used_written.items(), key=lambda kv: kv[1], reverse=True)
                            self._last_used_written = dict(newest[:MAX_LAST_USED_ENTRIES])
            if should_write:
                try:
                    wdb = sqlite3.connect(str(self.account_db), timeout=0.5)
                    try:
                        wdb.execute('PRAGMA busy_timeout=500')
                        with wdb:
                            wdb.execute('UPDATE api_tokens SET last_used_at=? WHERE token_hash=?', (now, digest))
                    finally:
                        wdb.close()
                except sqlite3.Error:
                    pass
        name = (dict(acct).get('nav_username') or dict(acct).get('plex_username') or '')
        return {
            'tg_id': tg_id,
            'user_id': row['user_id'],
            'username': name,
            'display_name': name,
        }

    def _remember_artwork(self, user_id, track_id):
        if not track_id:
            return
        cache_key = (str(user_id), _artwork_digest(track_id))
        with self._artwork_lock:
            self._artwork_misses.pop(cache_key, None)
            self._artwork_map[cache_key] = str(track_id)
            self._artwork_map.move_to_end(cache_key)
            while len(self._artwork_map) > MAX_ARTWORK_CACHE_ENTRIES:
                self._artwork_map.popitem(last=False)

    def _metadata(self, track_ids):
        if not self.nav_db or not self.nav_db.exists() or not track_ids:
            return {}
        unique_ids = list(dict.fromkeys(str(t) for t in track_ids if t))
        if not unique_ids:
            return {}
        placeholders = ','.join('?' for _ in unique_ids)
        try:
            with self._open(self.nav_db) as db:
                cols = {r[1] for r in db.execute('PRAGMA table_info(media_file)')}
                wanted = [c for c in ('id', 'title', 'artist', 'album', 'duration', 'album_id', 'has_cover_art', 'missing') if c in cols]
                if 'id' not in wanted:
                    return {}
                rows = db.execute(f"SELECT {','.join(wanted)} FROM media_file WHERE id IN ({placeholders})", unique_ids).fetchall()
            return {str(r['id']): dict(r) for r in rows}
        except sqlite3.Error:
            return {}

    def _load_catalog_map(self):
        state_dir = str(self.config.get('state_dir') or '').strip()
        if not state_dir:
            return None
        path = Path(state_dir) / 'catalog-map.json'
        if not path.exists():
            return None
        now = self.now()
        with self._catalog_lock:
            cached_at, cached = self._catalog_cache
            if cached is not None and now - cached_at < 300:
                return cached
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                return None
        except (OSError, ValueError):
            return None
        with self._catalog_lock:
            self._catalog_cache = (now, data)
        return data

    def _plex_thumb_for_track(self, track_id):
        """Resolve a Plex thumb path for a track id via catalog-map.json or numeric ratingKey."""
        tid = str(track_id or '').strip()
        if not tid:
            return None
        cmap = self._load_catalog_map()
        if isinstance(cmap, dict):
            nav_tracks = cmap.get('nav_tracks') or {}
            items = cmap.get('items') or {}
            plex_key = nav_tracks.get(tid) or (tid if tid in items else None)
            if plex_key:
                item = items.get(str(plex_key)) or {}
                thumb = str(item.get('thumb') or item.get('parentThumb') or '').strip()
                if thumb.startswith('/'):
                    return thumb
                if str(plex_key).isdigit():
                    return f'/library/metadata/{plex_key}/thumb'
        if tid.isdigit():
            return f'/library/metadata/{tid}/thumb'
        return None

    def _has_plex_artwork_source(self):
        plex_url = str(self.config.get('plex_url') or '').strip()
        plex_token = str(self.config.get('plex_token') or '').strip()
        return bool(plex_url and plex_token)

    def _artwork_url_for_item(self, user_id, track_ref, meta_info):
        """Return /v1/media/artwork/<sha256>.jpg when cover art may exist, or None when known absent."""
        if not track_ref:
            return None
        # 若 nav_db 中明确查到该曲目但 has_cover_art == 0（或 missing == 1）且无 Plex 封面兜底，直接返回 None
        if meta_info:
            has_nav_cover = bool(meta_info.get('has_cover_art', 1)) and not bool(meta_info.get('missing', 0))
            if not has_nav_cover and not (self._has_plex_artwork_source() and self._plex_thumb_for_track(track_ref)):
                return None
        self._remember_artwork(user_id, track_ref)
        return _artwork_key(track_ref)

    def artwork_track(self, user_id, key):
        """Return the user's track id whose sha256 matches the artwork key, else None."""
        cache_key = (str(user_id), str(key))
        now = self.now()
        with self._artwork_lock:
            cached = self._artwork_map.get(cache_key)
            if cached is not None:
                self._artwork_map.move_to_end(cache_key)
                return cached
            miss_until = self._artwork_misses.get(cache_key)
            if miss_until is not None:
                if now < miss_until:
                    self._artwork_misses.move_to_end(cache_key)
                    return None
                self._artwork_misses.pop(cache_key, None)
        with self._open(self.activity_db) as db:
            rows = db.execute(
                "SELECT DISTINCT COALESCE(NULLIF(track, ''), id) AS t FROM events WHERE uid=? AND kind='play'",
                (user_id,),
            ).fetchall()
        found = None
        for row in rows:
            track = str(row['t'] or '')
            if not track:
                continue
            self._remember_artwork(user_id, track)
            if _artwork_digest(track) == key:
                found = track
        if found is None:
            with self._artwork_lock:
                self._artwork_misses[cache_key] = self.now() + ARTWORK_MISS_TTL_SECONDS
                self._artwork_misses.move_to_end(cache_key)
                while len(self._artwork_misses) > MAX_ARTWORK_MISS_ENTRIES:
                    self._artwork_misses.popitem(last=False)
        return found

    def _nav_credentials(self):
        now = self.now()
        cached_at, cached = self._nav_cred_cache
        if cached and now - cached_at < 300:
            return cached
        config = self.config
        nav_db = self.nav_db or (Path(config['nav_db']) if config.get('nav_db') else None)
        if not nav_db or not Path(nav_db).exists():
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        try:
            from daily import _decrypt_nav_password
        except Exception:
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        key = hashlib.sha256(str(config.get('nav_password_key') or 'just for obfuscation').encode()).digest()
        with self._open(Path(nav_db)) as db:
            row = db.execute(
                'SELECT user_name,password FROM user WHERE is_admin=1 ORDER BY id LIMIT 1'
            ).fetchone()
            if row is None:
                row = db.execute('SELECT user_name,password FROM user ORDER BY id LIMIT 1').fetchone()
        if row is None:
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        try:
            password = _decrypt_nav_password(key, row['password'])
        except Exception:
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        creds = (str(row['user_name']), password)
        self._nav_cred_cache = (now, creds)
        return creds

    def _fetch_image_bytes(self, url, headers=None, timeout=ARTWORK_TIMEOUT_SECONDS):
        req = urllib.request.Request(url, headers=headers or {}, method='GET')
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                data = resp.read(MAX_ARTWORK_BYTES + 1)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
            return None
        if len(data) > MAX_ARTWORK_BYTES:
            return None
        if not data or (ctype and not ctype.startswith('image/')):
            return None
        if not ctype:
            ctype = 'image/jpeg'
        return data, ctype

    def _fetch_plex_artwork(self, track_id, timeout=ARTWORK_TIMEOUT_SECONDS):
        if not self._has_plex_artwork_source():
            return None
        thumb = self._plex_thumb_for_track(track_id)
        if not thumb:
            return None
        plex_url = str(self.config.get('plex_url') or '').rstrip('/')
        plex_token = str(self.config.get('plex_token') or '').strip()
        query = urlencode({
            'width': '600',
            'height': '600',
            'minSize': '1',
            'upscale': '1',
            'url': thumb,
        })
        url = f'{plex_url}/photo/:/transcode?{query}'
        return self._fetch_image_bytes(url, headers={'X-Plex-Token': plex_token}, timeout=timeout)

    def artwork(self, track_id):
        """Fetch cover art bytes for a track (Navidrome first, Plex fallback); shared 8s budget."""
        deadline = time.monotonic() + ARTWORK_TIMEOUT_SECONDS
        nav_db = self.nav_db or (Path(self.config['nav_db']) if self.config.get('nav_db') else None)
        album_id = None
        if nav_db and Path(nav_db).exists():
            try:
                with self._open(Path(nav_db)) as db:
                    row = db.execute(
                        'SELECT album_id FROM media_file WHERE id=? AND missing=0 AND has_cover_art=1',
                        (track_id,),
                    ).fetchone()
                if row is not None and row['album_id']:
                    album_id = str(row['album_id'])
            except sqlite3.Error:
                album_id = None
        if album_id:
            remaining = deadline - time.monotonic()
            if remaining > 0.5:
                try:
                    username, password = self._nav_credentials()
                    base = str(self.config.get('nav_url') or 'http://127.0.0.1:4533').rstrip('/')
                    salt = secrets.token_hex(12)
                    query = {
                        'u': username,
                        't': hashlib.md5((password + salt).encode('utf-8')).hexdigest(),
                        's': salt,
                        'v': '1.16.1',
                        'c': 'MusicOps-ListeningAPI',
                        'f': 'json',
                        'id': 'al-' + album_id,
                        'size': '600',
                    }
                    url = base + '/rest/getCoverArt.view?' + urlencode(query)
                    img = self._fetch_image_bytes(url, timeout=min(4.5, remaining))
                    if img:
                        return img
                except RuntimeError:
                    pass
        # Navidrome 无图或超时时用剩余预算快速回退 Plex 封面；总耗时严控在 8s 内
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            return None
        return self._fetch_plex_artwork(track_id, timeout=remaining)

    def profile(self, auth):
        self._ensure_schema_once()
        zone = _zone(DEFAULT_TZ)
        with self._open(self.activity_db) as db:
            agg = db.execute(
                "SELECT MIN(at) AS first_at, MAX(at) AS last_at FROM events WHERE uid=? AND kind='play' AND at IS NOT NULL",
                (auth['user_id'],),
            ).fetchone()
            src_rows = db.execute(
                "SELECT DISTINCT source FROM events WHERE uid=? AND kind='play' AND source IS NOT NULL AND source != '' ORDER BY source",
                (auth['user_id'],),
            ).fetchall()
        first_at = agg['first_at'] if agg else None
        last_at = agg['last_at'] if agg else None
        return {
            'user_id': auth['user_id'],
            'username': auth['username'],
            'display_name': auth['display_name'],
            'timezone': DEFAULT_TZ,
            'sources': [str(r['source']) for r in src_rows],
            'first_date': dt.datetime.fromtimestamp(float(first_at), zone).date().isoformat() if first_at is not None else None,
            'last_played_at': dt.datetime.fromtimestamp(float(last_at), zone).isoformat() if last_at is not None else None,
        }

    def days(self, auth, from_raw, to_raw, tz):
        self._ensure_schema_once()
        zone = _zone(tz)
        start, end = _parse_range(from_raw, to_raw, True)
        start_ts, end_ts = _date_bounds_ts(start, end, zone)
        with self._open(self.activity_db) as db:
            events = db.execute(
                "SELECT source,seconds,count,at FROM events WHERE uid=? AND kind='play' AND at >= ? AND at < ?",
                (auth['user_id'], start_ts, end_ts),
            ).fetchall()
        hourly = {}
        radio = {}
        counts = {}
        updated = {}
        for ev in events:
            at = ev['at']
            if at is None:
                continue
            at_f = float(at)
            day = dt.datetime.fromtimestamp(at_f, zone).date()
            if day < start or day > end:
                continue
            seconds = max(0.0, float(ev['seconds'] or 0))
            if ev['source'] == 'radio':
                radio[day] = radio.get(day, 0.0) + seconds
            else:
                hour = (day, int(at_f // 3600))
                hourly[hour] = hourly.get(hour, 0.0) + seconds
            counts[day] = counts.get(day, 0) + max(1, int(ev['count'] or 1))
            iso = dt.datetime.fromtimestamp(at_f, zone).isoformat()
            if iso > updated.get(day, ''):
                updated[day] = iso
        by_day = {}
        for (day, _), value in hourly.items():
            by_day[day] = by_day.get(day, 0.0) + min(3600.0, value)
        for day, value in radio.items():
            by_day[day] = by_day.get(day, 0.0) + value
        today = dt.datetime.fromtimestamp(self.now(), zone).date()
        now_iso = dt.datetime.fromtimestamp(self.now(), zone).isoformat()
        days = []
        current = start
        while current <= end:
            seconds = min(MAX_DAY_SECONDS, int(round(by_day.get(current, 0.0))))
            days.append({
                'date': current.isoformat(),
                'duration_seconds': seconds,
                'play_count': counts.get(current, 0),
                'finalized': current < today,
                'updated_at': updated.get(current, now_iso),
            })
            current += dt.timedelta(days=1)
        return {
            'ok': True,
            'timezone': zone.key,
            'from': start.isoformat(),
            'to': end.isoformat(),
            'total_duration_seconds': sum(d['duration_seconds'] for d in days),
            'total_play_count': sum(d['play_count'] for d in days),
            'days': days,
        }

    def history(self, auth, from_raw, to_raw, tz, limit_raw, cursor):
        self._ensure_schema_once()
        zone = _zone(tz)
        start, end = _parse_range(from_raw, to_raw, False)
        limit = DEFAULT_LIMIT
        if limit_raw:
            try:
                limit = int(limit_raw)
            except ValueError:
                raise ValueError('limit 必须为整数')
        if limit < 1 or limit > MAX_LIMIT:
            raise ValueError('limit 必须在 1..200 之间')
        after = _decode_cursor(cursor) if cursor else None
        start_ts, end_ts = _date_bounds_ts(start, end, zone)

        clauses = ["uid=?", "kind='play'", "at IS NOT NULL"]
        params = [auth['user_id']]
        if start_ts is not None:
            clauses.append('at >= ?')
            params.append(start_ts)
        if end_ts is not None:
            clauses.append('at < ?')
            params.append(end_ts)
        if after is not None:
            clauses.append('(at < ? OR (at = ? AND id < ?))')
            params.extend([after[0], after[0], after[1]])
        params.append(limit + 1)

        sql = (
            "SELECT id,source,kind,track,artist,seconds,count,at FROM events "
            f"WHERE {' AND '.join(clauses)} ORDER BY at DESC, id DESC LIMIT ?"
        )
        with self._open(self.activity_db) as db:
            rows = db.execute(sql, params).fetchall()

        has_more = len(rows) > limit
        rows = rows[:limit]
        selected = []
        for ev in rows:
            at = float(ev['at'])
            dt_obj = dt.datetime.fromtimestamp(at, zone)
            selected.append((dict(ev), at, dt_obj.isoformat(), dt_obj.date()))
        meta = self._metadata([str(e.get('track') or '') for e, _, _, _ in selected if e.get('track')])
        items = []
        for ev, at, iso, day in selected:
            track_ref = str(ev.get('track') or '') or str(ev['id'])
            info = meta.get(str(ev.get('track') or ''), {})
            sec = max(0, int(round(float(ev.get('seconds') or 0))))
            total = max(0, int(round(float(info.get('duration') or sec))))
            items.append({
                'play_id': str(ev['id']),
                'played_at': iso,
                'date': day.isoformat(),
                'title': str(info.get('title') or ev.get('track') or '未知曲目'),
                'artist': str(info.get('artist') or ev.get('artist') or ''),
                'album': str(info.get('album') or ''),
                'played_seconds': min(MAX_DAY_SECONDS, sec),
                'track_duration_seconds': min(MAX_DAY_SECONDS, total),
                'artwork_url': self._artwork_url_for_item(auth['user_id'], track_ref, info),
                'source': str(ev.get('source') or ''),
            })
        next_cursor = None
        if has_more and selected:
            last, at, _, _ = selected[-1]
            next_cursor = _encode_cursor(at, last['id'])
        return {
            'ok': True,
            'timezone': zone.key,
            'items': items,
            'pagination': {'limit': limit, 'next_cursor': next_cursor, 'has_more': has_more},
        }

    def sync(self, auth, tz, limit_raw, cursor):
        """Incremental change-log sync endpoint (/v1/open/listening/me/sync)."""
        self._ensure_schema_once()
        zone = _zone(tz)
        limit = SYNC_DEFAULT_LIMIT
        if limit_raw:
            try:
                limit = int(limit_raw)
            except ValueError:
                raise ValueError('limit 必须为整数')
        if limit < 1 or limit > SYNC_MAX_LIMIT:
            raise ValueError(f'limit 必须在 1..{SYNC_MAX_LIMIT} 之间')

        after_seq = 0
        req_epoch = None
        if cursor:
            req_epoch, after_seq = _decode_sync_cursor(cursor)

        with self._open(self.activity_db) as db:
            epoch_row = db.execute("SELECT value FROM journal WHERE id='sync_epoch'").fetchone()
            epoch = str(epoch_row['value']) if epoch_row and epoch_row['value'] else 'v1'
            min_row = db.execute("SELECT value FROM journal WHERE id='sync_min_seq'").fetchone()
            min_seq = int(min_row['value']) if min_row and str(min_row['value']).isdigit() else 0
            if req_epoch is not None:
                if req_epoch != epoch or after_seq < min_seq:
                    raise CursorExpiredError('同步游标已失效，请不带 cursor 重新全量同步')
            rows = db.execute(
                """
                SELECT seq, uid, play_id, op, source, track, artist, seconds, count, played_at, updated_at
                FROM event_changes
                WHERE uid=? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (auth['user_id'], after_seq, limit + 1),
            ).fetchall()

        has_more = len(rows) > limit
        rows = rows[:limit]
        meta = self._metadata([str(r['track'] or '') for r in rows if r['track']])
        items = []
        affected_dates = set()
        last_seq = after_seq
        for r in rows:
            last_seq = int(r['seq'])
            played_at_val = r['played_at']
            if played_at_val is not None:
                p_dt = dt.datetime.fromtimestamp(float(played_at_val), zone)
                played_iso = p_dt.isoformat()
                day_str = p_dt.date().isoformat()
                affected_dates.add(day_str)
            else:
                played_iso = None
                day_str = None
            upd_iso = dt.datetime.fromtimestamp(float(r['updated_at'] or self.now()), zone).isoformat()
            track_ref = str(r['track'] or '') or str(r['play_id'])
            info = meta.get(str(r['track'] or ''), {})
            sec = max(0, int(round(float(r['seconds'] or 0))))
            total = max(0, int(round(float(info.get('duration') or sec))))
            op = str(r['op'] or 'upsert')
            items.append({
                'play_id': str(r['play_id']),
                'op': op,
                'played_at': played_iso,
                'date': day_str,
                'title': str(info.get('title') or r['track'] or '未知曲目'),
                'artist': str(info.get('artist') or r['artist'] or ''),
                'album': str(info.get('album') or ''),
                'played_seconds': min(MAX_DAY_SECONDS, sec),
                'track_duration_seconds': min(MAX_DAY_SECONDS, total),
                'source': str(r['source'] or ''),
                'artwork_url': None if op == 'delete' else self._artwork_url_for_item(auth['user_id'], track_ref, info),
                'updated_at': upd_iso,
            })

        return {
            'ok': True,
            'timezone': zone.key,
            'items': items,
            'next_cursor': _encode_sync_cursor(epoch, last_seq),
            'has_more': has_more,
            'affected_dates': sorted(affected_dates),
        }


class ListeningHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, store):
        self.store = store
        super().__init__(addr, ListeningHandler)


class ListeningHandler(BaseHTTPRequestHandler):
    server_version = 'MusicOpsListening/1.1'

    def log_message(self, fmt, *args):
        return

    def _json(self, status, body, retry_after=None):
        raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(raw)))
            if retry_after is not None:
                self.send_header('Retry-After', str(retry_after))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _image(self, data, content_type):
        try:
            self.send_response(200)
            self.send_header('Content-Type', content_type or 'image/jpeg')
            self.send_header('Cache-Control', 'private, no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _error(self, status, code, field=None, message=None, retry_after=None):
        body = {'ok': False, 'code': code}
        if field:
            body['field'] = field
        if message:
            body['error'] = message
        self._json(status, body, retry_after=retry_after)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        artwork_match = _ARTWORK_RE.match(path)
        if not artwork_match and path not in (
            '/v1/open/listening/me',
            '/v1/open/listening/me/days',
            '/v1/open/listening/me/history',
            '/v1/open/listening/me/sync',
        ):
            self._error(404, 'NOT_FOUND')
            return
        auth_header = self.headers.get('Authorization', '').strip()
        if not auth_header.lower().startswith('bearer '):
            self._error(401, 'AUTH_REQUIRED', 'authorization')
            return
        token = auth_header[7:].strip()
        store = self.server.store
        try:
            auth = store.authenticate(token)
        except (sqlite3.Error, RuntimeError, OSError):
            self._error(503, 'UPSTREAM_UNAVAILABLE')
            return
        if not auth:
            self._error(401, 'AUTH_REQUIRED', 'authorization')
            return
        allowed, retry = store.allow(auth['user_id'])
        if not allowed:
            self._error(429, 'RATE_LIMITED', retry_after=retry)
            return
        if artwork_match:
            try:
                track_id = store.artwork_track(auth['user_id'], artwork_match.group(1))
            except (sqlite3.Error, RuntimeError, OSError):
                self._error(503, 'UPSTREAM_UNAVAILABLE')
                return
            if not track_id:
                self._error(404, 'ARTWORK_NOT_FOUND')
                return
            try:
                image = store.artwork(track_id)
            except (sqlite3.Error, RuntimeError, OSError):
                self._error(503, 'UPSTREAM_UNAVAILABLE')
                return
            if not image:
                self._error(404, 'ARTWORK_NOT_FOUND')
                return
            self._image(*image)
            return
        q = parse_qs(parsed.query)
        get = lambda key: (q.get(key) or [''])[0]
        try:
            if path == '/v1/open/listening/me':
                body = {'ok': True, 'profile': store.profile(auth)}
            elif path == '/v1/open/listening/me/days':
                body = store.days(auth, get('from'), get('to'), get('tz'))
            elif path == '/v1/open/listening/me/sync':
                body = store.sync(auth, get('tz'), get('limit'), get('cursor'))
            else:
                body = store.history(auth, get('from'), get('to'), get('tz'), get('limit'), get('cursor'))
        except CursorExpiredError as exc:
            self._error(410, 'CURSOR_EXPIRED', 'cursor', str(exc))
            return
        except ValueError as exc:
            field = 'cursor' if '游标' in str(exc) else ('limit' if 'limit' in str(exc) else ('tz' if '时区' in str(exc) else 'from/to'))
            self._error(400, 'INVALID_REQUEST', field, str(exc))
            return
        except (sqlite3.Error, RuntimeError, OSError):
            self._error(503, 'UPSTREAM_UNAVAILABLE')
            return
        self._json(200, body)


def start_listening_server(config):
    """Start the loopback-only personal statistics HTTP server if configured."""
    port = int(config.get('listening_api_port') or 0)
    if port <= 0:
        return None
    host = str(config.get('listening_api_host') or '127.0.0.1')
    if host not in ('127.0.0.1', '::1', 'localhost'):
        host = '127.0.0.1'
    store = ListeningStore(
        config['account_db'],
        Path(config['state_dir']) / 'activity.sqlite',
        config.get('nav_db'),
        config=config,
    )
    server = ListeningHTTPServer((host, port), store)
    thread = threading.Thread(target=server.serve_forever, name='listening-api', daemon=True)
    thread.start()
    return server
