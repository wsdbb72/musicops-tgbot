"""Read-only personal listening statistics API for bound MusicOps users.

Tokens are personal, read-only and stored in account_db as SHA-256 digests only.
The surface is /v1/open/listening/me, /me/days and /me/history. It reads the
de-duplicated activity.sqlite events and (optionally) Navidrome's media_file
table for metadata; no downstream tokens, passwords or internal URLs are
returned.
"""
from __future__ import annotations

import base64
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
RATE_MAX = 60
RATE_WINDOW = 60.0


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


def _artwork_key(track_id):
    digest = hashlib.sha256(str(track_id or '').encode('utf-8')).hexdigest()
    return '/v1/media/artwork/' + digest + '.jpg'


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

    def _connect(self, path, readonly=True):
        if not path.exists():
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        uri = f'file:{path}?mode=ro' if readonly else str(path)
        db = sqlite3.connect(uri, uri=readonly, timeout=5)
        db.row_factory = sqlite3.Row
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
        with self._open(self.account_db, readonly=False) as db:
            row = db.execute('SELECT tg_id,user_id FROM api_tokens WHERE token_hash=?', (digest,)).fetchone()
            if not row:
                return None
            acct = db.execute('SELECT nav_username,plex_username FROM accounts WHERE tg_id=?', (row['tg_id'],)).fetchone()
            db.execute('UPDATE api_tokens SET last_used_at=? WHERE tg_id=?', (self.now(), row['tg_id']))
        name = (dict(acct or {}).get('nav_username') or dict(acct or {}).get('plex_username') or '')
        return {
            'tg_id': row['tg_id'],
            'user_id': row['user_id'],
            'username': name,
            'display_name': name,
        }

    def _events(self, user_id):
        with self._open(self.activity_db) as db:
            rows = db.execute(
                "SELECT id,source,kind,track,artist,seconds,count,at FROM events WHERE uid=? AND kind='play' ORDER BY at DESC, id DESC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _metadata(self, track_ids):
        if not self.nav_db or not self.nav_db.exists() or not track_ids:
            return {}
        placeholders = ','.join('?' for _ in track_ids)
        try:
            with self._open(self.nav_db) as db:
                cols = {r[1] for r in db.execute('PRAGMA table_info(media_file)')}
                wanted = [c for c in ('id', 'title', 'artist', 'album', 'duration') if c in cols]
                if 'id' not in wanted:
                    return {}
                rows = db.execute(f"SELECT {','.join(wanted)} FROM media_file WHERE id IN ({placeholders})", list(track_ids)).fetchall()
            return {str(r['id']): dict(r) for r in rows}
        except sqlite3.Error:
            return {}

    def artwork_track(self, user_id, key):
        """Return the user's track id whose sha256 matches the artwork key, else None."""
        with self._open(self.activity_db) as db:
            rows = db.execute(
                "SELECT id,track FROM events WHERE uid=? AND kind='play'",
                (user_id,),
            ).fetchall()
        for row in rows:
            track = str(row['track'] or '') or str(row['id'])
            if hashlib.sha256(track.encode('utf-8')).hexdigest() == key:
                return track
        return None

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

    def artwork(self, track_id):
        """Fetch cover art bytes for a Navidrome track; returns (bytes, content_type) or None."""
        nav_db = self.nav_db or (Path(self.config['nav_db']) if self.config.get('nav_db') else None)
        if not nav_db or not Path(nav_db).exists():
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        with self._open(Path(nav_db)) as db:
            row = db.execute(
                'SELECT album_id FROM media_file WHERE id=? AND missing=0 AND has_cover_art=1',
                (track_id,),
            ).fetchone()
        if row is None or not row['album_id']:
            return None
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
            'id': 'al-' + str(row['album_id']),
            'size': '600',
        }
        url = base + '/rest/getCoverArt.view?' + urlencode(query)
        req = urllib.request.Request(url, method='GET')
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                ctype = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                data = resp.read(MAX_ARTWORK_BYTES + 1)
        except urllib.error.HTTPError:
            return None
        if len(data) > MAX_ARTWORK_BYTES:
            raise RuntimeError('UPSTREAM_UNAVAILABLE')
        if not data or (ctype and not ctype.startswith('image/')):
            return None
        if not ctype:
            ctype = 'image/jpeg'
        return data, ctype

    def profile(self, auth):
        events = self._events(auth['user_id'])
        sources = sorted({str(e.get('source') or '') for e in events if e.get('source')})
        zone = _zone(DEFAULT_TZ)
        dates = [dt.datetime.fromtimestamp(float(e['at']), zone).date().isoformat() for e in events if e.get('at')]
        return {
            'user_id': auth['user_id'],
            'username': auth['username'],
            'display_name': auth['display_name'],
            'timezone': DEFAULT_TZ,
            'sources': sources,
            'first_date': min(dates) if dates else None,
            'last_played_at': dt.datetime.fromtimestamp(float(events[0]['at']), zone).isoformat() if events and events[0].get('at') else None,
        }

    def days(self, auth, from_raw, to_raw, tz):
        zone = _zone(tz)
        start, end = _parse_range(from_raw, to_raw, True)
        events = self._events(auth['user_id'])
        hourly = {}
        radio = {}
        counts = {}
        updated = {}
        for ev in events:
            at = ev.get('at')
            if at is None:
                continue
            day = dt.datetime.fromtimestamp(float(at), zone).date()
            if day < start or day > end:
                continue
            seconds = max(0.0, float(ev.get('seconds') or 0))
            if ev.get('source') == 'radio':
                radio[day] = radio.get(day, 0.0) + seconds
            else:
                hour = (day, int(float(at) // 3600))
                hourly[hour] = hourly.get(hour, 0.0) + seconds
            counts[day] = counts.get(day, 0) + max(1, int(ev.get('count') or 1))
            iso = dt.datetime.fromtimestamp(float(at), zone).isoformat()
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
        events = self._events(auth['user_id'])
        selected = []
        for ev in events:
            if ev.get('at') is None:
                continue
            at = float(ev['at'])
            day = dt.datetime.fromtimestamp(at, zone).date()
            if (start and day < start) or (end and day > end):
                continue
            iso = dt.datetime.fromtimestamp(at, zone).isoformat()
            if after and (at > after[0] or (at == after[0] and str(ev['id']) >= after[1])):
                continue
            selected.append((ev, at, iso, day))
            if len(selected) > limit:
                break
        has_more = len(selected) > limit
        selected = selected[:limit]
        meta = self._metadata([str(e.get('track') or '') for e, _, _, _ in selected if e.get('track')])
        items = []
        for ev, at, iso, day in selected:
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
                'artwork_url': _artwork_key(ev.get('track') or ev['id']),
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


class ListeningHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, store):
        self.store = store
        super().__init__(addr, ListeningHandler)


class ListeningHandler(BaseHTTPRequestHandler):
    server_version = 'MusicOpsListening/1.0'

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
        if not artwork_match and path not in ('/v1/open/listening/me', '/v1/open/listening/me/days', '/v1/open/listening/me/history'):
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
        except sqlite3.Error:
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
            except sqlite3.Error:
                self._error(503, 'UPSTREAM_UNAVAILABLE')
                return
            if not track_id:
                self._error(404, 'NOT_FOUND')
                return
            try:
                image = store.artwork(track_id)
            except (sqlite3.Error, RuntimeError, OSError):
                self._error(503, 'UPSTREAM_UNAVAILABLE')
                return
            if not image:
                self._error(404, 'NOT_FOUND')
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
            else:
                body = store.history(auth, get('from'), get('to'), get('tz'), get('limit'), get('cursor'))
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
