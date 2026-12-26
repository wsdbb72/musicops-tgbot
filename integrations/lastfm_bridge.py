"""User-authorized Last.fm integration. One scrobble source: Navi's merged ledger."""
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from bindings import encrypt_token, decrypt_token, load
from daily import account_for, accounts, Client, save_state


LOG = logging.getLogger('lastfm-bridge')
_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS = set()
_API_RATE_LOCK = threading.Lock()
_API_LAST_REQUEST = 0.0
_API_MIN_INTERVAL = 0.4


class APIError(Exception):
    def __init__(self, code, message=''):
        self.code = int(code)
        self.message = str(message or '')
        super().__init__('Last.fm error ' + str(code) + (': ' + self.message if self.message else ''))


def norm(s):
    return ' '.join(unicodedata.normalize('NFKC', str(s or '')).casefold().split())


def signature(params, secret):
    return hashlib.md5((''.join(k + str(params[k]) for k in sorted(params) if k not in ('format', 'callback')) + secret).encode()).hexdigest()


def items(value):
    return [value] if isinstance(value, dict) else value or []


def plex_users(bindings, allowed):
    choices = {}
    for uid, b in bindings.items():
        if uid not in allowed:
            continue
        identifiers = {str(b['plex_id'])}
        local = b.get('local_account_id', 1 if b.get('provenance') == 'owner' else None)
        if local is not None:
            identifiers.add(str(local))
        for ident in identifiers:
            choices.setdefault(ident, set()).add(uid)
    return {ident: next(iter(uids)) for ident, uids in choices.items() if len(uids) == 1}


def native_active(song):
    if song.get('state'):
        return song['state'] == 'playing'
    # Subsonic clients may report now-playing only at track start. minutesAgo
    # must be interpreted against track length, not a fixed one-minute cutoff.
    return max(0, int(song.get('minutesAgo', 0))) * 60 <= max(30, float(song.get('duration') or 0)) + 60


class Bridge:
    MAX_DELIVERY_ATTEMPTS = 15
    OUTBOX_RETENTION_SECONDS = 30 * 86400

    def __init__(self, config):
        self.config = config
        self.path = Path(config['state_dir']) / 'lastfm.sqlite'
        resolved = str(self.path.resolve())
        if resolved not in _INITIALIZED_DBS or not self.path.exists():
            with _INIT_LOCK:
                if resolved not in _INITIALIZED_DBS or not self.path.exists():
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.db() as db:
                        db.executescript('''PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(uid TEXT PRIMARY KEY,name TEXT NOT NULL COLLATE NOCASE UNIQUE,session TEXT NOT NULL,since REAL NOT NULL,cursor INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pending(uid TEXT PRIMARY KEY,token TEXT NOT NULL,expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,uid TEXT NOT NULL,track TEXT NOT NULL,stamp INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,next REAL NOT NULL DEFAULT 0,error TEXT);
CREATE INDEX IF NOT EXISTS delivery_due ON outbox(state,next);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS api_rate(key TEXT PRIMARY KEY, ts REAL NOT NULL);
''')
                    try:
                        self.path.chmod(0o600)
                    except OSError:
                        pass
                    _INITIALIZED_DBS.add(resolved)

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=10000')
        db.execute('PRAGMA synchronous=NORMAL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def _reserve_shared_rate_slot(self, min_delay: float = 0.0) -> float:
        """在 lastfm.sqlite 中原子预留下次请求时间，供跨进程限流；失败时回退进程内限流。"""
        path = getattr(self, 'path', None)
        if path is None:
            cfg = getattr(self, 'config', None) or {}
            state_dir = str(cfg.get('state_dir') or '').strip()
            if not state_dir:
                return 0.0
            path = Path(state_dir) / 'lastfm.sqlite'
        resolved = str(Path(path).resolve())
        db = None
        try:
            db = sqlite3.connect(path, timeout=10, isolation_level=None)
            db.execute('PRAGMA busy_timeout=10000')
            if resolved not in _INITIALIZED_DBS:
                db.execute('CREATE TABLE IF NOT EXISTS api_rate(key TEXT PRIMARY KEY, ts REAL NOT NULL)')
                with _INIT_LOCK:
                    _INITIALIZED_DBS.add(resolved)
            for attempt in range(2):
                try:
                    db.execute('BEGIN IMMEDIATE')
                    row = db.execute("SELECT ts FROM api_rate WHERE key='lastfm_api'").fetchone()
                    now = time.time()
                    last = float(row[0]) if row and row[0] is not None else 0.0
                    if last <= 0 or last > now + 1.0:
                        last = 0.0
                    earliest = max(now, last + _API_MIN_INTERVAL, now + max(0.0, float(min_delay or 0.0)))
                    db.execute("INSERT OR REPLACE INTO api_rate(key,ts) VALUES('lastfm_api',?)", (earliest,))
                    db.execute('COMMIT')
                    return max(0.0, earliest - now)
                except sqlite3.OperationalError as exc:
                    try:
                        db.execute('ROLLBACK')
                    except Exception:
                        pass
                    if attempt == 0 and 'no such table' in str(exc).lower():
                        db.execute('CREATE TABLE IF NOT EXISTS api_rate(key TEXT PRIMARY KEY, ts REAL NOT NULL)')
                        with _INIT_LOCK:
                            _INITIALIZED_DBS.add(resolved)
                        continue
                    raise
        except Exception as exc:
            if db is not None:
                try:
                    db.execute('ROLLBACK')
                except Exception:
                    pass
            LOG.warning('Last.fm 跨进程限流状态不可用，回退保守 %.1fs 限流: %s', _API_MIN_INTERVAL, exc)
            return _API_MIN_INTERVAL
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass

    def api(self, method, session=None, **params):
        global _API_LAST_REQUEST
        # 模块级锁内仅预占下次允许时间戳，time.sleep 移至锁外执行，避免阻塞并发线程计算配额。
        with _API_RATE_LOCK:
            now_m = time.monotonic()
            local_delay = max(0.0, _API_MIN_INTERVAL - (now_m - _API_LAST_REQUEST))
            shared_delay = self._reserve_shared_rate_slot(local_delay)
            delay = max(local_delay, shared_delay)
            _API_LAST_REQUEST = now_m + delay
        if delay > 0:
            time.sleep(delay)
        values = {'method': method, 'api_key': self.config['lastfm_api_key'], **params}
        if session:
            values['sk'] = session
        if session or method.startswith('auth.'):
            values['api_sig'] = signature(values, self.config['lastfm_shared_secret'])
        values['format'] = 'json'
        # Authentication and personal data stay out of URL/access logs.
        req = urllib.request.Request(
            'https://ws.audioscrobbler.com/2.0/',
            data=urllib.parse.urlencode(values).encode(),
            headers={'User-Agent': 'MusicOps-LastFM/1.0'},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            body = None
            try:
                raw = exc.read(1024 * 1024)
                if raw:
                    parsed = json.loads(raw.decode('utf-8', 'replace'))
                    if isinstance(parsed, dict) and parsed.get('error') is not None:
                        body = parsed
            except Exception:
                body = None
            if body is not None:
                raise APIError(int(body['error']), body.get('message', '')) from None
            raise
        if data.get('error'):
            raise APIError(int(data['error']), data.get('message', ''))
        return data

    def user(self, uid):
        with self.db() as db:
            row = db.execute('SELECT * FROM users WHERE uid=?', (uid,)).fetchone()
            return dict(row) if row else None

    def status(self, uid):
        user = self.user(uid)
        with self.db() as db:
            states = {r[0]: r[1] for r in db.execute('SELECT state,COUNT(*) FROM outbox WHERE uid=? GROUP BY state', (uid,))}
        return {'bound': bool(user), 'username': user['name'] if user else '', 'deliveries': states}

    def start(self, uid):
        token = self.api('auth.getToken')['token']
        with self.db() as db:
            db.execute(
                'INSERT OR REPLACE INTO pending VALUES(?,?,?)',
                (uid, encrypt_token(self.config, 'lastfm-pending:' + uid, token), time.time() + 3600),
            )
        return 'https://www.last.fm/api/auth/?' + urllib.parse.urlencode({'api_key': self.config['lastfm_api_key'], 'token': token})

    def complete(self, uid):
        with self.db() as db:
            row = db.execute('SELECT * FROM pending WHERE uid=?', (uid,)).fetchone()
        if not row or row['expires'] < time.time():
            raise APIError(15)
        token = decrypt_token(self.config, 'lastfm-pending:' + uid, row['token'])
        session = self.api('auth.getSession', token=token)['session']
        # A session belongs to this consented user; never bind by matching a name.
        with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True)) as nav:
            cursor = nav.execute('SELECT COALESCE(MAX(id),0) FROM scrobbles').fetchone()[0]
        with self.db() as db:
            old = db.execute('SELECT uid FROM users WHERE name=? COLLATE NOCASE', (session['name'],)).fetchone()
            if old and old['uid'] != uid:
                raise APIError(1001)
            db.execute(
                'INSERT OR REPLACE INTO users VALUES(?,?,?,?,?)',
                (uid, session['name'], encrypt_token(self.config, 'lastfm:' + uid, session['key']), time.time(), cursor),
            )
            db.execute('DELETE FROM pending WHERE uid=?', (uid,))
            db.execute('DELETE FROM outbox WHERE uid=?', (uid,))
            db.execute('DELETE FROM kv WHERE key LIKE ?', ('favorites:' + uid + ':%',))
        return self.status(uid)

    def unlink(self, uid):
        with self.db() as db:
            db.execute('DELETE FROM users WHERE uid=?', (uid,))
            db.execute('DELETE FROM pending WHERE uid=?', (uid,))
            db.execute('DELETE FROM outbox WHERE uid=?', (uid,))
            db.execute('DELETE FROM kv WHERE key LIKE ?', ('favorites:' + uid + ':%',))

    def backfill(self, uid):
        if not self.user(uid):
            raise APIError(9)
        since = time.time() - 14 * 86400 + 60
        with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True)) as nav:
            first = nav.execute('SELECT MIN(id) FROM scrobbles WHERE user_id=? AND submission_time>=?', (uid, since)).fetchone()[0]
        if first is None:
            return '近 14 天没有可补传的新播放记录。'
        with self.db() as db:
            key = 'backfill:' + uid
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
            if previous and time.time() - float(previous[0]) < 900:
                return '补传请求已经受理，后台正在分批核对，无需重复提交。'
            db.execute('UPDATE users SET since=?,cursor=? WHERE uid=?', (since, max(0, first - 1), uid))
            db.execute('INSERT OR REPLACE INTO kv VALUES(?,?)', (key, str(time.time())))
        return '已登记近14天真实听歌记录补传，后台分批处理并核对已有记录。没有准确时间戳的历史播放次数不会补造。'

    def session(self, user):
        return decrypt_token(self.config, 'lastfm:' + user['uid'], user['session'])

    def collect(self):
        # Roon records some short/partial listens that do not qualify for Last.fm.
        # Keep those real plays in Navi/Plex, without inflating Last.fm history.
        partial_roon = set()
        roon_path = Path(self.config['state_dir']) / 'roon-sync.sqlite'
        if roon_path.exists():
            owner = None
            preferred_admin = str(self.config.get('admin_username') or '').strip()
            with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as native:
                if preferred_admin:
                    owner = native.execute('SELECT id FROM user WHERE user_name=? LIMIT 1', (preferred_admin,)).fetchone()
                if owner is None:
                    try:
                        owner = native.execute('SELECT id FROM user WHERE is_admin=1 ORDER BY id LIMIT 1').fetchone()
                    except sqlite3.OperationalError:
                        owner = native.execute('SELECT id FROM user ORDER BY id LIMIT 1').fetchone()
            with contextlib.closing(sqlite3.connect('file:' + str(roon_path) + '?mode=ro', uri=True, timeout=5)) as source:
                for track, payload in source.execute("SELECT track,payload FROM events WHERE track IS NOT NULL AND state IN ('writing','sent','uncertain')"):
                    try:
                        event = json.loads(payload)
                        if not isinstance(event, dict):
                            continue
                        raw_duration = event['duration']
                        raw_listened = event['listened']
                        if isinstance(raw_duration, bool) or isinstance(raw_listened, bool):
                            raise TypeError('boolean duration/listened')
                        duration = float(raw_duration)
                        listened = float(raw_listened)
                        at_ts = int(event['at'])
                    except (ValueError, TypeError, KeyError) as exc:
                        print('LASTFM_ROON_PAYLOAD_SKIP', type(exc).__name__, flush=True)
                        continue
                    if owner and (duration <= 30 or listened < min(240, duration / 2)):
                        partial_roon.add((owner[0], track, at_ts))
        with self.db() as db:
            users = [dict(r) for r in db.execute('SELECT * FROM users')]
        for user in users:
            with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as nav:
                rows = nav.execute(
                    'SELECT s.id,s.media_file_id,s.submission_time,m.title,m.artist,m.album,m.duration FROM scrobbles s JOIN media_file m ON m.id=s.media_file_id WHERE s.user_id=? AND s.id>? ORDER BY s.id LIMIT 500',
                    (user['uid'], user['cursor']),
                ).fetchall()
            with self.db() as db:
                for ident, track, stamp, title, artist, album, duration in rows:
                    if (user['uid'], track, int(stamp)) in partial_roon:
                        continue
                    if stamp < user['since'] or stamp > time.time() + 60 or duration <= 30 or not title or not artist:
                        continue
                    key = hashlib.sha256(json.dumps([user['uid'], norm(title), norm(artist), stamp]).encode()).hexdigest()
                    db.execute(
                        'INSERT OR IGNORE INTO outbox(id,uid,track,stamp) VALUES(?,?,?,?)',
                        (key, user['uid'], json.dumps({'artist': artist, 'track': title, 'album': album, 'duration': int(duration)}), stamp),
                    )
                if rows:
                    db.execute('UPDATE users SET cursor=? WHERE uid=? AND cursor=?', (rows[-1][0], user['uid'], user['cursor']))

    def native_linked(self, uid):
        with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as nav:
            if not nav.execute("SELECT 1 FROM sqlite_master WHERE name='user_props'").fetchone():
                return False
            return bool(nav.execute("SELECT 1 FROM user_props WHERE user_id=? AND key='LastFMSessionKey' AND value!=''", (uid,)).fetchone())

    def native_uids(self):
        with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as nav:
            if not nav.execute("SELECT 1 FROM sqlite_master WHERE name='user_props'").fetchone():
                return set()
            return {r[0] for r in nav.execute("SELECT DISTINCT user_id FROM user_props WHERE key='LastFMSessionKey' AND value!=''")}

    def deliver(self):
        # Navidrome 原生 scrobbler 已接管的账号不能由桥接重复提交；旧记录若每 15 分钟回到队列，
        # 会占满每批 20 条名额，把其他账号真实待提交的听歌日志永久饿死。
        natives = sorted(self.native_uids())
        if natives:
            with self.db() as db:
                # SQLite 变量上限（常见 999）以下分批更新，避免 native 用户较多时 SQL 报错。
                for offset in range(0, len(natives), 400):
                    chunk = natives[offset:offset + 400]
                    db.execute(
                        "UPDATE outbox SET state='native',error='native_scrobbler_active',next=0 "
                        "WHERE state IN ('pending','uncertain') AND uid IN (" + ','.join('?' for _ in chunk) + ")",
                        tuple(chunk),
                    )
        with self.db() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM outbox WHERE state IN ('pending','uncertain') AND next<=? ORDER BY stamp LIMIT 20",
                (time.time(),),
            )]
        native_cache = {}
        for row in rows:
            user = self.user(row['uid'])
            if not user:
                with self.db() as db:
                    db.execute('DELETE FROM outbox WHERE id=?', (row['id'],))
                continue
            if row['uid'] not in native_cache:
                native_cache[row['uid']] = self.native_linked(row['uid'])
            if native_cache[row['uid']]:
                with self.db() as db:
                    db.execute("UPDATE outbox SET state='native',error='native_scrobbler_active' WHERE id=?", (row['id'],))
                continue
            with self.db() as db:
                claimed = db.execute(
                    "UPDATE outbox SET state='uncertain',next=? WHERE id=? AND state IN ('pending','uncertain') AND next<=?",
                    (time.time() + 300, row['id'], time.time()),
                ).rowcount
            if not claimed:
                continue
            song = json.loads(row['track'])
            try:
                # Also prevents a client/native scrobbler from double submitting.
                recent = None
                try:
                    recent = self.api(
                        'user.getRecentTracks',
                        user=user['name'],
                        limit=50,
                        **{'from': row['stamp'] - 2, 'to': row['stamp'] + 2},
                    )
                except APIError as error:
                    # Last.fm 已将 user.getRecentTracks 改为 Pro 专属(错误 33)；查重不可用时直接提交，
                    # 不能让一个可选的查重步骤把全部听歌日志永久卡在队列里。
                    if error.code != 33:
                        raise
                exists = False
                if recent is not None:
                    exists = any(
                        int(t.get('date', {}).get('uts', 0)) == row['stamp']
                        and norm(t.get('name')) == norm(song['track'])
                        and norm(t.get('artist', {}).get('#text')) == norm(song['artist'])
                        for t in items(recent.get('recenttracks', {}).get('track'))
                    )
                if exists:
                    state = 'already_present'
                else:
                    with self.db() as db:
                        db.execute("UPDATE outbox SET state='uncertain',next=? WHERE id=?", (time.time() + 300, row['id']))
                    result = self.api('track.scrobble', session=self.session(user), timestamp=row['stamp'], **song)
                    attr = result.get('scrobbles', {}).get('@attr', {})
                    state = 'sent' if int(attr.get('accepted', 0)) == 1 else 'ignored'
                with self.db() as db:
                    db.execute('UPDATE outbox SET state=?,error=NULL WHERE id=?', (state, row['id']))
            except Exception as error:
                code = error.code if isinstance(error, APIError) else type(error).__name__
                next_attempts = int(row.get('attempts') or 0) + 1
                if code in (4, 9):
                    state = 'reauthorize'
                elif next_attempts >= self.MAX_DELIVERY_ATTEMPTS:
                    state = 'failed'
                else:
                    state = 'pending'
                with self.db() as db:
                    db.execute(
                        'UPDATE outbox SET state=?,attempts=?,next=?,error=? WHERE id=?',
                        (state, next_attempts, time.time() + min(21600, 60 * 2 ** min(row['attempts'], 8)), str(code), row['id']),
                    )
        # 定期清理超过 30 天的已完成/已放弃记录，防止 outbox 表无限膨胀
        cutoff = time.time() - self.OUTBOX_RETENTION_SECONDS
        with self.db() as db:
            db.execute(
                "DELETE FROM outbox WHERE state IN ('done','sent','already_present','ignored','failed','native') AND stamp<?",
                (cutoff,),
            )

    def now_playing(self):
        import xml.etree.ElementTree as ET
        users = {}
        with self.db() as db:
            for row in db.execute('SELECT * FROM users'):
                users[row['uid']] = dict(row)
        self.now_playing_error = None
        if not users:
            return
        active = {}
        started = {}
        try:
            credentials = list(accounts(self.config))
            lookup = {c[1]: c[0] for c in credentials}
            admin_cred = None
            if credentials:
                admin_ids = set()
                try:
                    with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as nav:
                        admin_ids = {r[0] for r in nav.execute('SELECT id FROM user WHERE is_admin=1')}
                except Exception as exc:
                    LOG.warning('Navidrome admin lookup failed: %s', type(exc).__name__)
                preferred_admin = str(self.config.get('admin_username') or '').strip()
                if preferred_admin:
                    admin_cred = next(
                        (c for c in credentials if c[1] == preferred_admin and (not admin_ids or c[0] in admin_ids)),
                        None,
                    )
                if admin_cred is None and admin_ids:
                    admin_cred = next((c for c in credentials if c[0] in admin_ids), None)
                if admin_cred is None:
                    self.now_playing_error = 'missing_admin_credential'
                    LOG.warning('No Navidrome admin credential available for now_playing; skipping')
            if admin_cred is not None:
                # Native now-playing includes all users; filter strictly to authorized IDs.
                entries = Client(self.config.get('nav_url', 'http://127.0.0.1:4533'), admin_cred[1], admin_cred[2]).call('getNowPlaying').get('nowPlaying', {}).get('entry')
                for song in items(entries):
                    uid = lookup.get(song.get('username'))
                    if uid in users and native_active(song):
                        when = time.time() - max(0, int(song.get('minutesAgo', 0))) * 60
                        if when >= started.get(uid, 0):
                            active[uid] = {k: song.get(k) for k in ('artist', 'title', 'album', 'duration')}
                            started[uid] = when
        except Exception as exc:
            LOG.warning('Navidrome now_playing fetch failed: %s', type(exc).__name__)
        try:
            from plex_sync import plex
            token = ET.parse(self.config['plex_preferences']).getroot().get('PlexOnlineToken')
            mapping = plex_users(load(self.config), users)
            for song in plex(self.config, token, '/status/sessions').get('Metadata', []):
                uid = mapping.get(str(song.get('User', {}).get('id')))
                if uid and song.get('type') == 'track' and song.get('Player', {}).get('state') == 'playing':
                    when = time.time() - max(0, float(song.get('viewOffset') or 0)) / 1000
                    if when >= started.get(uid, 0):
                        active[uid] = {
                            'artist': song.get('originalTitle') or song.get('grandparentTitle'),
                            'title': song.get('title'),
                            'album': song.get('parentTitle'),
                            'duration': int(song.get('duration', 0)) // 1000,
                        }
                        started[uid] = when
        except Exception as exc:
            LOG.warning('Plex now_playing fetch failed: %s', type(exc).__name__)
        for uid, song in active.items():
            if not song.get('artist') or not song.get('title'):
                continue
            key = 'now:' + uid
            fingerprint = json.dumps(song, sort_keys=True)
            with self.db() as db:
                previous = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
            if previous:
                old = json.loads(previous[0])
                if old['song'] == fingerprint and time.time() - old['time'] < 120:
                    continue
            try:
                self.api(
                    'track.updateNowPlaying',
                    session=self.session(users[uid]),
                    artist=song['artist'],
                    track=song['title'],
                    album=song.get('album') or '',
                    duration=int(song.get('duration') or 0),
                )
            except Exception:
                pass  # Do not queue or replay stale now-playing requests.
            with self.db() as db:
                db.execute('INSERT OR REPLACE INTO kv VALUES(?,?)', (key, json.dumps({'song': fingerprint, 'time': time.time()})))

    def _favorites_catalog(self, nav):
        """Incrementally cache media_file id -> [hash, artist, title, library_id].

        A full scan of the large navidrome.db media_file table performs ~94k random
        page reads, saturating disk IO every 15 minutes. Bootstrap once, then read
        only rows whose updated_at advanced via the media_file_updated_at index.
        """
        cache_path = Path(self.config['state_dir']) / 'lastfm-catalog-cache.json'
        max_age = float(self.config.get('lastfm_catalog_cache_max_age_sec', 6 * 3600))
        cache = None
        try:
            if cache_path.exists() and time.time() - cache_path.stat().st_mtime <= max_age:
                cache = json.loads(cache_path.read_text(encoding='utf-8'))
        except Exception:
            cache = None
        since = cache.get('since') if isinstance(cache, dict) else None
        entries = cache.get('entries') if isinstance(cache, dict) and isinstance(cache.get('entries'), dict) else {}

        def pack(ident, artist, title, library_id):
            if not artist or not title:
                return None
            key = hashlib.sha256(json.dumps([norm(artist), norm(title)]).encode()).hexdigest()
            return [key, artist, title, library_id]

        if since and entries:
            next_since = since
            for ident, artist, title, library_id, missing, updated_at in nav.execute(
                    'SELECT id,artist,title,library_id,missing,updated_at FROM media_file '
                    'WHERE updated_at > ? ORDER BY updated_at', (since,)):
                packed = None if missing else pack(ident, artist, title, library_id)
                if packed is None:
                    entries.pop(str(ident), None)
                else:
                    entries[str(ident)] = packed
                if updated_at and updated_at > next_since:
                    next_since = updated_at
        else:
            next_since = ''
            entries = {}
            for ident, artist, title, library_id, updated_at in nav.execute(
                    'SELECT id,artist,title,library_id,updated_at FROM media_file '
                    'WHERE missing=0 ORDER BY updated_at'):
                packed = pack(ident, artist, title, library_id)
                if packed is not None:
                    entries[str(ident)] = packed
                if updated_at and updated_at > next_since:
                    next_since = updated_at
        try:
            temporary = cache_path.with_name(cache_path.name + f'.{os.getpid()}.tmp')
            temporary.write_text(json.dumps({'since': next_since, 'entries': entries},
                                            ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
            temporary.chmod(0o600)
            os.replace(temporary, cache_path)
        except Exception:
            pass
        return entries

    def favorites(self, uid):
        user = self.user(uid)
        if not user:
            return
        prefix = 'favorites:' + uid + ':'
        with self.db() as db:
            baseline = {r[0]: json.loads(r[1]) for r in db.execute('SELECT key,value FROM kv WHERE key LIKE ?', (prefix + '%',))}
        # Fetch the complete loved list within a bounded time budget; never unlove based on a truncated page.
        remote = {}
        page = 1
        fetch_budget = float(self.config.get('lastfm_loved_fetch_budget_sec', 45))
        fetch_began = time.monotonic()
        while True:
            if time.monotonic() - fetch_began > fetch_budget:
                raise TimeoutError('Loved-list pagination exceeded time budget; preserve favorites')
            data = self.api('user.getLovedTracks', user=user['name'], limit=200, page=page)['lovedtracks']
            if 'totalPages' not in data.get('@attr', {}):
                raise RuntimeError('Incomplete loved-list response; preserve favorites')
            for t in items(data.get('track')):
                key = hashlib.sha256(json.dumps([norm(t.get('artist', {}).get('name')), norm(t.get('name'))]).encode()).hexdigest()
                remote[key] = True
            if page >= int(data.get('@attr', {}).get('totalPages', 0)):
                break
            page += 1
            if page > 100:
                raise RuntimeError('Loved-list pagination exceeds safe limit')
        c = account_for(self.config, uid)
        if not c:
            return
        current = {}
        with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as nav:
            starred = {str(r[0]) for r in nav.execute("SELECT item_id FROM annotation WHERE user_id=? AND item_type='media_file' AND starred=1", (uid,))}
            row = nav.execute('SELECT is_admin FROM user WHERE id=?', (uid,)).fetchone()
            if not row:
                return
            admin = bool(row[0])
            allowed_libraries = None if admin else {r[0] for r in nav.execute('SELECT library_id FROM user_library WHERE user_id=?', (uid,))}
            entries = getattr(self, '_favorites_entries', None)
            if entries is None:
                try:
                    entries = self._favorites_catalog(nav)
                    self._favorites_entries = entries
                except Exception:
                    entries = None
            if entries is not None:
                relevant = set(remote)
                relevant.update(k[len(prefix):] for k in baseline if k.startswith(prefix))
                for ident in starred:
                    packed = entries.get(ident)
                    if packed is not None:
                        relevant.add(packed[0])
                for ident, packed in entries.items():
                    if allowed_libraries is not None and packed[3] not in allowed_libraries:
                        continue
                    key = packed[0]
                    if key not in relevant:
                        continue
                    entry = current.setdefault(key, {'artist': packed[1], 'track': packed[2], 'starred': False, 'ids': []})
                    entry['starred'] |= ident in starred
                    entry['ids'].append(ident)
            else:
                rights = '' if admin else ' AND library_id IN (SELECT library_id FROM user_library WHERE user_id=?)'
                cur = nav.execute('SELECT id,artist,title FROM media_file WHERE missing=0' + rights, () if admin else (uid,))
                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    for ident, artist, title in batch:
                        if artist and title:
                            key = hashlib.sha256(json.dumps([norm(artist), norm(title)]).encode()).hexdigest()
                            entry = current.setdefault(key, {'artist': artist, 'track': title, 'starred': False, 'ids': []})
                            entry['starred'] |= str(ident) in starred
                            entry['ids'].append(ident)
        client = Client(self.config.get('nav_url', 'http://127.0.0.1:4533'), c[1], c[2])
        # The mutation budget starts after catalog preparation. A slow disk must
        # not repeatedly consume the entire budget before the first favorite.
        began = time.monotonic()
        changed = 0
        for key, song in current.items():
            if time.monotonic() - began > 60 or changed >= 20:
                return
            storage = prefix + key
            left, right = song['starred'], key in remote
            before = baseline.get(storage)
            if before is None and not left and not right:
                continue
            if before and before['remote'] and left and not right:
                # Last.fm can canonicalize spelling after a love operation. Verify
                # the individual track before interpreting list absence as unlove.
                try:
                    info = self.api('track.getInfo', artist=song['artist'], track=song['track'], username=user['name'], autocorrect=1)['track']
                    if 'userloved' not in info:
                        continue
                    right = str(info['userloved']) == '1'
                except Exception:
                    continue
            if before is None:
                target = left or right  # First connection merges; never clears favorites.
            elif left != before['local']:
                target = left
            elif right != before['remote']:
                target = right
            else:
                continue
            if right != target:
                self.api('track.love' if target else 'track.unlove', session=self.session(user), artist=song['artist'], track=song['track'])
            if left != target:
                for ident in song['ids']:
                    client.call('star' if target else 'unstar', id=ident)
            with self.db() as db:
                db.execute('INSERT OR REPLACE INTO kv VALUES(?,?)', (storage, json.dumps({'local': target, 'remote': target})))
            changed += 1

    def local_recent(self, uid, name, limit=10):
        # Last.fm 的 user.getRecentTracks 已要求 Pro，最近播放改用本地 Navidrome 听歌记录。
        try:
            with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as nav:
                rows = nav.execute(
                    'SELECT m.title, m.artist FROM scrobbles s JOIN media_file m ON m.id=s.media_file_id '
                    'WHERE s.user_id=? ORDER BY s.submission_time DESC, s.id DESC LIMIT ?',
                    (uid, limit),
                ).fetchall()
        except Exception:
            return None
        lines = ['Last.fm · ' + name + ' · 最近播放（本地听歌记录）']
        for i, (title, artist) in enumerate(rows, 1):
            lines.append(str(i) + '. ' + str(title or '') + (' · ' + str(artist) if artist else ''))
        return '\n'.join(lines) if len(lines) > 1 else lines[0] + '\n暂无记录。'

    def dashboard(self, uid, view='status'):
        user = self.user(uid)
        if not user:
            return '尚未绑定 Last.fm。请点“授权绑定”，在 Last.fm 官方网站确认，再点“已授权，检查绑定”。'
        if view == 'profile':
            data = self.api('user.getInfo', user=user['name'])['user']
            return 'Last.fm：' + str(data.get('name', '')) + '\n累计播放：' + str(data.get('playcount', 0)) + '\n艺人：' + str(data.get('artist_count', 0)) + '；专辑：' + str(data.get('album_count', 0)) + '；歌曲：' + str(data.get('track_count', 0)) + '\n' + str(data.get('url', ''))
        if view == 'status':
            s = self.status(uid)
            labels = {
                'pending': '等待提交',
                'uncertain': '等待核实结果',
                'sent': '已提交',
                'already_present': '已存在，避免重复',
                'ignored': 'Last.fm 未接受',
                'reauthorize': '需要重新授权',
                'failed': '重试超限已放弃',
                'native': '原生已接管，已跳过',
            }
            warning = '\n检测到 Navidrome 自带 Last.fm 授权，本桥已暂停重复提交；请只保留一条记录提交路径。' if self.native_linked(uid) else ''
            return 'Last.fm：' + user['name'] + '\n正在播放约30秒检查；听歌记录通过现有 Plex → Navidrome 同步后提交。\n喜欢每15分钟分批双向同步，首次合并。\n提交状态：' + ('；'.join(labels.get(k, k) + ' ' + str(v) for k, v in s['deliveries'].items()) or '等待授权后的新增播放') + '\n只同步授权后的真实新增记录，不按历史播放次数补造记录。' + warning
        if view == 'recent':
            local = self.local_recent(uid, user['name'])
            if local is not None:
                return local
        methods = {
            'recent': ('user.getRecentTracks', 'recenttracks', 'track'),
            'tracks': ('user.getTopTracks', 'toptracks', 'track'),
            'artists': ('user.getTopArtists', 'topartists', 'artist'),
            'albums': ('user.getTopAlbums', 'topalbums', 'album'),
            'tags': ('user.getTopTags', 'toptags', 'tag'),
            'friends': ('user.getFriends', 'friends', 'user'),
            'weekly': ('user.getWeeklyTrackChart', 'weeklytrackchart', 'track'),
        }
        if view not in methods:
            raise ValueError('Unknown Last.fm view')
        method, container, field = methods[view]
        parameters = {'user': user['name'], 'limit': 10}
        if view in ('tracks', 'artists', 'albums'):
            parameters['period'] = '7day'
        data = self.api(method, **parameters)
        lines = ['Last.fm · ' + user['name'] + ' · ' + {'recent': '最近播放', 'tracks': '近7天歌曲', 'artists': '近7天艺人', 'albums': '近7天专辑', 'tags': '个人风格', 'friends': '好友', 'weekly': '最近完整周榜'}[view]]
        for i, t in enumerate(items(data.get(container, {}).get(field))[:10], 1):
            artist = t.get('artist', {})
            artist = artist.get('name') or artist.get('#text') or '' if isinstance(artist, dict) else artist
            lines.append(str(i) + '. ' + str(t.get('name', '')) + (' · ' + artist if artist else '') + (' · ' + str(t.get('playcount')) + '次' if t.get('playcount') else ''))
        return '\n'.join(lines) if len(lines) > 1 else lines[0] + '\n暂无记录。'

    def music(self, uid, operation, query):
        import re
        user = self.user(uid)
        if not user:
            return self.dashboard(uid)
        query = str(query or '').strip()
        parts = [p.strip() for p in query.split('|')]
        if operation == 'artist':
            if not query or '|' in query or not parts[0]:
                return '用法：/lastfm artist 歌手（直接输入歌手名，无需使用 | 分隔）。'
            data = self.api('artist.getInfo', artist=parts[0], username=user['name'], lang='zh', autocorrect=1).get('artist')
            if not isinstance(data, dict):
                data = {}
            bio = data.get('bio') if isinstance(data.get('bio'), dict) else {}
            return str(data.get('name', parts[0])) + '\n' + re.sub('<[^>]+>', '', str(bio.get('summary', '') or ''))[:2000]
        if operation == 'search':
            if not query:
                return '用法：/lastfm search 搜索词。'
            data = self.api('track.search', track=query, limit=10)
            results = data.get('results') if isinstance(data.get('results'), dict) else {}
            trackmatches = results.get('trackmatches') if isinstance(results.get('trackmatches'), dict) else {}
            return '\n'.join(str(t.get('artist', '')) + ' · ' + str(t.get('name', '')) for t in items(trackmatches.get('track')) if isinstance(t, dict)) or '没有找到匹配歌曲。'
        if len(parts) < 2 or not all(parts[:2]):
            return '用法：/lastfm info 歌手 | 歌名；album 歌手 | 专辑；artist 歌手；similar 歌手 | 歌名；search 搜索词；tag 或 untag 歌手 | 歌名 | 标签。'
        artist, title = parts[:2]
        if operation in ('tag', 'untag'):
            if len(parts) != 3 or not parts[2]:
                return '需要标签：/lastfm tag 歌手 | 歌名 | 标签1,标签2（最多10个）；untag 每次移除一个标签。'
            tags = [t.strip() for t in parts[2].split(',') if t.strip()]
            if not tags or len(tags) > 10 or any(len(t) > 100 for t in tags) or (operation == 'untag' and len(tags) != 1):
                return '添加最多10个标签；移除每次一个，每个标签最多100字。'
            self.api(
                'track.addTags' if operation == 'tag' else 'track.removeTag',
                session=self.session(user),
                artist=artist,
                track=title,
                **({'tags': ','.join(tags)} if operation == 'tag' else {'tag': tags[0]}),
            )
            return '已更新你在 Last.fm 的歌曲标签。'
        if operation == 'similar':
            sim = self.api('track.getSimilar', artist=artist, track=title, limit=10, autocorrect=1).get('similartracks')
            rows = sim.get('track') if isinstance(sim, dict) else []
            out = []
            for t in items(rows):
                if not isinstance(t, dict):
                    continue
                art = t.get('artist')
                art_name = art.get('name', '') if isinstance(art, dict) else str(art or '')
                out.append(str(art_name) + ' · ' + str(t.get('name', '')))
            return '\n'.join(out) or '暂无相似歌曲。'
        method = 'album.getInfo' if operation == 'album' else 'track.getInfo'
        data = self.api(
            method,
            artist=artist,
            **({'album': title} if operation == 'album' else {'track': title}),
            username=user['name'],
            lang='zh',
            autocorrect=1,
        )
        entry = data.get('album' if operation == 'album' else 'track')
        if not isinstance(entry, dict):
            entry = {}
        raw_tags = entry.get('tags')
        if not isinstance(raw_tags, dict):
            raw_tags = entry.get('toptags') if isinstance(entry.get('toptags'), dict) else {}
        tags = raw_tags.get('tag', [])
        wiki = entry.get('wiki') if isinstance(entry.get('wiki'), dict) else {}
        return '\n'.join([
            str(entry.get('name', title)) + ' · ' + artist,
            '听众：' + str(entry.get('listeners', 0)) + '；播放：' + str(entry.get('playcount', 0)),
            '你的播放：' + str(entry.get('userplaycount', 0)) + '；喜欢：' + str(entry.get('userloved', '0')),
            '风格：' + '、'.join(str(t.get('name', '')) for t in items(tags) if isinstance(t, dict)),
            re.sub('<[^>]+>', '', str(wiki.get('summary', '') or ''))[:1800],
        ])


def run(config):
    bridge = Bridge(config)
    errors = {}
    try:
        bridge.now_playing()
        if getattr(bridge, 'now_playing_error', None):
            errors['now_playing'] = bridge.now_playing_error
    except Exception as error:
        errors['now_playing'] = type(error).__name__
        print('LASTFM_NOW_PLAYING', type(error).__name__, flush=True)
    try:
        bridge.collect()
    except Exception as error:
        errors['collect'] = type(error).__name__
        print('LASTFM_COLLECT', type(error).__name__, flush=True)
    try:
        bridge.deliver()
    except Exception as error:
        errors['deliver'] = type(error).__name__
        print('LASTFM_DELIVER', type(error).__name__, flush=True)
    with bridge.db() as db:
        users = [r[0] for r in db.execute('SELECT uid FROM users')]
    status_payload = {'time': time.time(), 'bound': len(users)}
    if errors:
        status_payload['errors'] = errors
    save_state(Path(config['state_dir']) / 'lastfm-status.json', status_payload)


if __name__ == '__main__':
    import sys
    cfg = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    if len(sys.argv) > 2 and sys.argv[2] == 'favorites':
        b = Bridge(cfg)
        with b.db() as db:
            uids = [r[0] for r in db.execute('SELECT uid FROM users')]
        for uid in uids:
            try:
                b.favorites(uid)
            except Exception as error:
                print('LASTFM_FAVORITES', type(error).__name__, flush=True)
    else:
        run(cfg)
