"""Deduplicated activity, radio credits, delivery outbox and per-user statistics."""
import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=8))
_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS = set()
LOG = logging.getLogger('activity')


class Activity:
    RADIO_WRITING_TIMEOUT = 600  # 10 分钟内未确认写入则转 uncertain，防止队头阻塞
    ALERT_COOLDOWN = 21600       # 持续故障首次重复的最小间隔（6 小时）
    ALERT_BACKOFF_MAX = 604800   # 持续故障重复通知上限（7 天）：首次 + 指数退避 + 恢复
    ALERT_MIN_DURATION = 1800    # 告警持续不足 30 分钟：静默恢复，杜绝短时抖动成对刷屏
    TRANSIENT_DEBOUNCE_COUNT = 3 # 可自愈瞬时故障（超时/定时任务偶发失败）连续 3 次才推 TG
    TRANSIENT_DEBOUNCE_WINDOW = 3600  # 瞬时故障计数时间窗口（1 小时未复发自动归零）
    WRITE_RETRY_DELAYS = (0.1, 0.25, 0.5, 1.0)

    # 告警/恢复没有用户上下文，需投递到管理员私聊/群组；未配置时明确跳过并记录日志，
    # 不再内置任何个人默认 chat_id。
    @staticmethod
    def _parse_chat_id(raw):
        if raw in (None, '', []):
            return 0
        if isinstance(raw, (list, tuple, set)):
            candidates = list(raw)
        else:
            candidates = str(raw or '').replace(',', ' ').replace(';', ' ').split()
        for item in candidates:
            try:
                value = int(str(item).strip())
            except (TypeError, ValueError):
                continue
            # Telegram 群组 chat_id 为合法负数，仅排除 0 与非法值。
            if value != 0:
                return value
        return 0

    def _telegram_env_admin(self):
        path = str(
            self.config.get('admin_env_file')
            or self.config.get('telegram_env_file')
            or '/opt/navidrome-plex/telegram.env'
        ).strip()
        if not path:
            return 0
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if line.startswith('export '):
                        line = line[7:].strip()
                    if '=' not in line:
                        continue
                    key, value = line.split('=', 1)
                    if key.strip() != 'ADMIN_TG_ID':
                        continue
                    value = value.strip()
                    # 支持引号包裹与行内注释（如 ADMIN_TG_ID="-100123" # prod）。
                    if value[:1] in ('"', "'"):
                        quote = value[0]
                        end = value.find(quote, 1)
                        value = value[1:end] if end > 0 else value[1:]
                    else:
                        value = value.split('#', 1)[0].strip()
                    chat = self._parse_chat_id(value)
                    if chat:
                        return chat
        except (OSError, UnicodeError):
            return 0
        return 0

    def admin_chat(self):
        # 每个来源把 0/空白/空串都视为未配置继续回退（包括 config admin_tg_id=0 不能屏蔽 env）。
        for raw in (
            self.config.get('admin_tg_ids'),
            self.config.get('admin_tg_id'),
            os.environ.get('ADMIN_TG_ID'),
        ):
            chat = self._parse_chat_id(raw)
            if chat:
                return chat
        return self._telegram_env_admin()

    def __init__(self, config):
        self.config = config
        self.path = Path(config['state_dir']) / 'activity.sqlite'
        resolved = str(self.path.resolve())
        if resolved not in _INITIALIZED_DBS or not self.path.exists():
            with _INIT_LOCK:
                if resolved not in _INITIALIZED_DBS or not self.path.exists():
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.db() as db:
                        db.executescript('''PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,uid TEXT NOT NULL,source TEXT,kind TEXT,track TEXT,artist TEXT,seconds REAL,count INT,at REAL);
CREATE INDEX IF NOT EXISTS event_time ON events(at,uid);
CREATE INDEX IF NOT EXISTS idx_events_uid_kind_at ON events(uid,kind,at DESC,id DESC);
CREATE TABLE IF NOT EXISTS event_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT,uid TEXT NOT NULL,play_id TEXT NOT NULL,op TEXT NOT NULL,source TEXT,track TEXT,artist TEXT,seconds REAL,count INT,played_at REAL,updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_event_changes_uid_seq ON event_changes(uid,seq);
CREATE TRIGGER IF NOT EXISTS trg_events_play_ins AFTER INSERT ON events WHEN NEW.kind='play' BEGIN INSERT INTO event_changes(uid,play_id,op,source,track,artist,seconds,count,played_at,updated_at) VALUES(NEW.uid,NEW.id,'upsert',NEW.source,NEW.track,NEW.artist,NEW.seconds,NEW.count,NEW.at,CAST(strftime('%s','now') AS REAL)); END;
CREATE TRIGGER IF NOT EXISTS trg_events_play_upd AFTER UPDATE ON events WHEN NEW.kind='play' BEGIN INSERT INTO event_changes(uid,play_id,op,source,track,artist,seconds,count,played_at,updated_at) VALUES(NEW.uid,NEW.id,'upsert',NEW.source,NEW.track,NEW.artist,NEW.seconds,NEW.count,NEW.at,CAST(strftime('%s','now') AS REAL)); END;
CREATE TRIGGER IF NOT EXISTS trg_events_play_del AFTER DELETE ON events WHEN OLD.kind='play' BEGIN INSERT INTO event_changes(uid,play_id,op,source,track,artist,seconds,count,played_at,updated_at) VALUES(OLD.uid,OLD.id,'delete',OLD.source,OLD.track,OLD.artist,OLD.seconds,OLD.count,OLD.at,CAST(strftime('%s','now') AS REAL)); END;
CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY,chat INTEGER,text TEXT,state TEXT,created REAL,updated REAL,keyboard TEXT);
CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY,opened REAL,last_sent REAL,message TEXT);
CREATE TABLE IF NOT EXISTS radio_links(hash TEXT PRIMARY KEY,tg INTEGER,uid TEXT,expires REAL);
CREATE TABLE IF NOT EXISTS radio_sessions(key TEXT PRIMARY KEY,uid TEXT,track TEXT,occurrence TEXT,last REAL,position REAL,seconds REAL,completed INT);
CREATE TABLE IF NOT EXISTS radio_plays(id TEXT PRIMARY KEY,uid TEXT,track TEXT,at REAL,state TEXT,before_count INT,writing_at REAL);
CREATE TABLE IF NOT EXISTS radio_credits(id TEXT PRIMARY KEY,uid TEXT,track TEXT,remaining INT,plex_remaining INT);
CREATE TABLE IF NOT EXISTS journal(id TEXT PRIMARY KEY,value TEXT);
''')
                        rp_cols = {r[1] for r in db.execute('PRAGMA table_info(radio_plays)')}
                        if 'writing_at' not in rp_cols:
                            db.execute('ALTER TABLE radio_plays ADD COLUMN writing_at REAL')
                        rc_cols = {r[1] for r in db.execute('PRAGMA table_info(radio_credits)')}
                        if 'plex_remaining' not in rc_cols:
                            db.execute('ALTER TABLE radio_credits ADD COLUMN plex_remaining INT')
                        d_cols = {r[1] for r in db.execute('PRAGMA table_info(deliveries)')}
                        if 'keyboard' not in d_cols:
                            db.execute('ALTER TABLE deliveries ADD COLUMN keyboard TEXT')
                    try:
                        self.path.chmod(0o600)
                    except OSError:
                        pass
                    _INITIALIZED_DBS.add(resolved)

    @contextlib.contextmanager
    def db(self, immediate=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=10000')
        db.execute('PRAGMA synchronous=NORMAL')
        try:
            with db:
                if immediate and not db.in_transaction:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def _write(self, operation):
        """显式 BEGIN IMMEDIATE 写事务，遇 SQLite 短暂锁竞争自动退避重试。"""
        total = len(self.WRITE_RETRY_DELAYS) + 1
        for attempt in range(total):
            try:
                with self.db(immediate=True) as db:
                    return operation(db)
            except sqlite3.OperationalError as err:
                msg = str(err).lower()
                if not any(tok in msg for tok in ('locked', 'busy')) or attempt + 1 >= total:
                    raise
                time.sleep(self.WRITE_RETRY_DELAYS[attempt])

    def event(self, key, uid, source, kind, track='', artist='', seconds=0, count=1, at=None):
        self._write(lambda db: db.execute(
            'INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?)',
            (key, uid, source, kind, track, artist, max(0, seconds), count, at or time.time()),
        ))

    def roon_listened(self, nav_id, when):
        """若能对上 Roon 的播放事件，返回真实收听秒数；否则 None。"""
        try:
            path = Path(self.config['state_dir']) / 'roon-sync.sqlite'
            if not path.exists():
                return None
            with contextlib.closing(sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True, timeout=5)) as db:
                best = None
                for (payload,) in db.execute('SELECT payload FROM events WHERE track=?', (nav_id,)):
                    try:
                        event = json.loads(payload)
                    except Exception:
                        continue
                    at = float(event.get('at') or 0)
                    if when and abs(at - when) > 8:
                        continue
                    listened = event.get('listened')
                    if listened is None:
                        continue
                    if best is None or abs(at - (when or at)) < abs(best[0] - (when or at)):
                        best = (at, float(listened))
                return best[1] if best else None
        except Exception:
            return None

    def track(self, nav_id):
        with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True, timeout=5)) as db:
            return db.execute('SELECT artist,duration FROM media_file WHERE id=? AND missing=0', (nav_id,)).fetchone()

    def playback(self, uid, identity, nav_id, old, nav_count, plex_count, nav_time, plex_time, aliases=()):
        """Persist intent before the existing sync writes. Idempotent event IDs exclude imported copies."""
        if old is None:
            return
        dn = max(0, nav_count - old['nav'])
        dp = max(0, plex_count - old['plex'])
        if dn > 100 or dp > 100:
            return
        track = self.track(nav_id) if dn or dp else None
        artist, duration = track if track else ('', 0)
        now = time.time()
        nav_when = nav_time or now
        # 在进入 activity.sqlite 写事务前查询 Roon 实际收听时长，缩小写锁持有时间
        roon_real = self.roon_listened(nav_id, nav_when) if dn > 0 else None
        key = hashlib.sha256(json.dumps([uid, identity, old['nav'], old['plex'], nav_count, plex_count]).encode()).hexdigest()

        def _record_playback(db):
            nonlocal dn, dp
            local_dn, local_dp = dn, dp
            if db.execute('SELECT 1 FROM journal WHERE id=?', ('play:' + key,)).fetchone():
                return
            ids = sorted(set([nav_id] + list(aliases)))
            placeholders = ','.join('?' for _ in ids)
            # Navidrome 与 Plex 两端分别抵扣电台播放额度（同一周期或跨周期同步到 Plex 均不重复计数）
            if local_dn > 0:
                nav_credits = db.execute(
                    'SELECT id,remaining,plex_remaining FROM radio_credits WHERE uid=? AND track IN (' + placeholders + ') AND remaining>0 ORDER BY id',
                    (uid, *ids),
                ).fetchall()
                for credit in nav_credits:
                    if local_dn <= 0:
                        break
                    used = min(local_dn, credit['remaining'])
                    local_dn -= used
                    # 兼容旧数据（plex_remaining 为 NULL 时先继承 remaining，避免跨周期同步到 Plex 时丢额度）
                    plex_rem = credit['remaining'] if credit['plex_remaining'] is None else credit['plex_remaining']
                    db.execute(
                        'UPDATE radio_credits SET remaining=remaining-?, plex_remaining=? WHERE id=?',
                        (used, plex_rem, credit['id']),
                    )
            if local_dp > 0:
                plex_credits = db.execute(
                    'SELECT id,remaining,plex_remaining FROM radio_credits WHERE uid=? AND track IN (' + placeholders + ') AND COALESCE(plex_remaining, remaining)>0 ORDER BY id',
                    (uid, *ids),
                ).fetchall()
                for credit in plex_credits:
                    if local_dp <= 0:
                        break
                    avail = credit['remaining'] if credit['plex_remaining'] is None else credit['plex_remaining']
                    used = min(local_dp, avail)
                    local_dp -= used
                    db.execute(
                        'UPDATE radio_credits SET plex_remaining=? WHERE id=?',
                        (avail - used, credit['id']),
                    )
            # 同一次播放会同时体现在 Navi 与 Plex 两侧计数上（同步会互推），
            # 只记一条事件，避免排行榜把一次播放算两遍。
            total = max(local_dn, local_dp)
            if total:
                source = 'navi' if local_dn >= local_dp else 'plex'
                when = nav_when if source == 'navi' else (plex_time or now)
                seconds = float(duration or 0) * total
                if source == 'navi' and roon_real is not None:
                    # Roon 上报的是实际收听秒数，比整曲时长更准
                    seconds = roon_real * total
                db.execute(
                    'INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?)',
                    (key + source, uid, source, 'play', nav_id, artist, seconds, total, when),
                )
            db.execute('INSERT INTO journal VALUES(?,?)', ('play:' + key, 'recorded'))

        self._write(_record_playback)

    def radio_pending(self, uid, client):
        """Radio completion is scrobbled once into Navi; existing sync forwards it into Plex."""
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM radio_plays WHERE uid=? AND state NOT IN ('done','uncertain') ORDER BY at LIMIT 20",
                (uid,),
            ).fetchall()
        uncertain_count = 0
        for row in rows:
            with contextlib.closing(sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True)) as n:
                found = n.execute("SELECT play_count FROM annotation WHERE user_id=? AND item_id=? AND item_type='media_file'", (uid, row['track'])).fetchone()
                count = int(found[0] or 0) if found else 0
            if row['state'] == 'writing':
                if count < (row['before_count'] or 0) + 1:
                    started = row['writing_at'] if row['writing_at'] is not None else (row['at'] or 0)
                    if time.time() - started >= self.RADIO_WRITING_TIMEOUT:
                        self._write(lambda db, rid=row['id']: db.execute(
                            "UPDATE radio_plays SET state='uncertain' WHERE id=? AND state='writing'", (rid,)
                        ))
                        uncertain_count += 1
                    continue
            else:
                self._write(lambda db, c=count, rid=row['id']: db.execute(
                    "UPDATE radio_plays SET state='writing',before_count=?,writing_at=? WHERE id=?", (c, time.time(), rid)
                ))
                client.call('scrobble', id=row['track'], time=int(row['at'] * 1000), submission='true')

            def _mark_done(db, rid=row['id'], trk=row['track']):
                db.execute(
                    'INSERT OR IGNORE INTO radio_credits(id,uid,track,remaining,plex_remaining) VALUES(?,?,?,1,1)',
                    (rid, uid, trk),
                )
                db.execute("UPDATE radio_plays SET state='done' WHERE id=?", (rid,))

            self._write(_mark_done)
        if uncertain_count > 0:
            self.alert(
                'radio-uncertain:' + str(uid),
                f'用户 {uid} 有 {uncertain_count} 条电台播放记录写入结果不确定，已转入异常状态并保留恢复记录，避免重复累计或阻塞后续记录。',
            )

    @staticmethod
    def apple_music_alert_buttons(key, text):
        combined = (str(key or '') + ' ' + str(text or '')).lower()
        has_am = any(tok in combined for tok in (
            'apple music', 'applemusic', 'apple_music', 'music.apple.com', 'alac', 'wrapper',
        ))
        if not has_am:
            return None
        failure = any(tok in combined for tok in (
            'cookie 失效', 'cookie失效', 'cookie expired', 'cookie invalid', 'invalid cookie', 'expired cookie',
            'wrapper 失效', 'wrapper失效', 'wrapper expired', 'wrapper invalid',
            '登录失效', '登录已失效', '未登录', 'not logged', 'not_logged', 'login required', 'login expired',
            'unauthenticated', 'authentication failed', 'auth expired',
            '失效', '过期', 'expired', 'invalid', 'unauthorized', 'needs login', 'login required',
        ))
        if not failure:
            return None
        return [[
            {'text': '🔐 刷新 Apple Music 授权（2FA）', 'callback_data': 'acct:amauth:refresh'},
        ]]

    @staticmethod
    def netease_alert_buttons(key, text):
        combined = (str(key or '') + ' ' + str(text or '')).lower()
        if 'netease-cookie' in combined or '/ncm_auth' in combined:
            return [[
                {'text': '📱 扫码刷新网易云登录', 'callback_data': 'acct:ncmauth:start'},
            ]]
        return None

    def queue(self, key, chat, text, keyboard=None):
        kb_json = json.dumps(keyboard, ensure_ascii=False) if keyboard else None
        self._write(lambda db: db.execute(
            "INSERT OR IGNORE INTO deliveries(id,chat,text,state,created,updated,keyboard) VALUES(?,?,?,'pending',?,?,?)",
            (key, chat, text, time.time(), time.time(), kb_json),
        ))

    def alert(self, key, text):
        now = time.time()

        def _do_alert(db):
            row = db.execute('SELECT * FROM alerts WHERE key=?', (key,)).fetchone()
            # last_sent 持久化在 journal，recovered() 删掉 alerts 行后冷却期仍然有效
            prior = db.execute('SELECT value FROM journal WHERE id=?', ('alert-last:' + key,)).fetchone()
            last = max(float(prior[0]) if prior else 0, row['last_sent'] if row else 0)
            # 可自愈瞬时故障防抖：单/批量同步瞬态超时或周期性 oneshot 任务偶发失败，
            # 连续触发 >= 3 次（且在 1 小时窗口内）才真正推送 TG，避免跨天零星超时累积误报。
            is_transient_library = (
                key.startswith(('library:', 'library-batch:'))
                and any(tok in str(text or '') for tok in ('TimeoutError', 'URLError', 'ConnectionError', 'RemoteDisconnected'))
            )
            is_retryable_unit = key.startswith(('failed-unit:', 'job:')) and key.endswith('.service')
            if is_transient_library or is_retryable_unit:
                cnt_row = db.execute('SELECT value FROM journal WHERE id=?', ('alert-timeout-cnt:' + key,)).fetchone()
                prev_cnt = 0
                prev_at = None
                if cnt_row and cnt_row[0] is not None:
                    raw_val = str(cnt_row[0]).strip()
                    if raw_val.startswith('{'):
                        try:
                            parsed = json.loads(raw_val)
                            prev_cnt = int(parsed.get('cnt') or 0)
                            prev_at = float(parsed.get('at')) if parsed.get('at') is not None else None
                        except (ValueError, TypeError):
                            prev_cnt, prev_at = 0, None
                    else:
                        try:
                            prev_cnt = int(raw_val)
                        except (ValueError, TypeError):
                            prev_cnt = 0
                if prev_at is not None and (now - prev_at) > self.TRANSIENT_DEBOUNCE_WINDOW:
                    prev_cnt = 0
                cnt = prev_cnt + 1
                db.execute(
                    'INSERT OR REPLACE INTO journal VALUES(?,?)',
                    ('alert-timeout-cnt:' + key, json.dumps({'cnt': cnt, 'at': now})),
                )
                if cnt < self.TRANSIENT_DEBOUNCE_COUNT:
                    if not row:
                        db.execute('INSERT INTO alerts VALUES(?,?,?,?)', (key, now, last, text))
                    return
            # 持续故障采用指数退避（6h -> 12h -> 24h -> 48h -> 96h -> 7d），
            # 同一故障只发首次与逐次退避提醒，恢复时发一次恢复通知，不再每 6 小时刷屏。
            cnt_row = db.execute('SELECT value FROM journal WHERE id=?', ('alert-repeat:' + key,)).fetchone()
            repeat = int(cnt_row[0]) if cnt_row else 0
            gap = min(self.ALERT_COOLDOWN * (2 ** min(repeat, 6)), self.ALERT_BACKOFF_MAX)
            if last and now - last < gap:
                if not row:
                    # 冷却期内仍保留状态，避免后续判断丢失上下文
                    db.execute('INSERT INTO alerts VALUES(?,?,?,?)', (key, now, last, text))
                return
            db.execute('INSERT OR REPLACE INTO alerts VALUES(?,?,?,?)', (key, row['opened'] if row else now, now, text))
            db.execute('INSERT OR REPLACE INTO journal VALUES(?,?)', ('alert-last:' + key, str(now)))
            db.execute('INSERT OR REPLACE INTO journal VALUES(?,?)', ('alert-repeat:' + key, str(repeat + 1)))
            incident = row['opened'] if row else now
            delivery = 'alert:' + key + ':' + str(int(incident * 1000)) + ':' + str(int(now))
            chat_id = self.admin_chat()
            if chat_id:
                keyboard = self.apple_music_alert_buttons(key, text) or self.netease_alert_buttons(key, text)
                kb_json = json.dumps(keyboard, ensure_ascii=False) if keyboard else None
                db.execute(
                    "INSERT OR IGNORE INTO deliveries(id,chat,text,state,created,updated,keyboard) VALUES(?,?,?,'pending',?,?,?)",
                    (delivery, chat_id, '⚠️ 音乐服务告警\n' + text, now, now, kb_json),
                )
            else:
                LOG.warning('未配置管理员 Telegram chat_id，跳过告警投递 key=%s', key)

        self._write(_do_alert)

    def recovered(self, key, text, notify=True):
        def _do_recover(db):
            row = db.execute('SELECT * FROM alerts WHERE key=?', (key,)).fetchone()
            if not row:
                return None
            now = time.time()
            duration = max(0.0, now - row['opened'])
            prior = db.execute('SELECT value FROM journal WHERE id=?', ('alert-last:' + key,)).fetchone()
            last = max(row['last_sent'], float(prior[0]) if prior else 0)
            db.execute('INSERT OR REPLACE INTO journal VALUES(?,?)', ('alert-last:' + key, str(last)))
            db.execute('DELETE FROM alerts WHERE key=?', (key,))
            db.execute('DELETE FROM journal WHERE id=?', ('alert-timeout-cnt:' + key,))
            db.execute('DELETE FROM journal WHERE id=?', ('alert-repeat:' + key,))
            return (duration, row['opened'], row['last_sent'])

        res = self._write(_do_recover)
        if not res:
            return
        duration, opened, last_sent = res
        if key == 'host-pressure':
            notify = False
        # 抖动恢复（<30 分钟）不通知，避免「告警→恢复」成对刷屏
        if notify and duration >= self.ALERT_MIN_DURATION and last_sent >= opened:
            chat_id = self.admin_chat()
            if chat_id:
                self.queue('recovery:' + key + ':' + str(int(time.time())), chat_id, '✅ 音乐服务已恢复\n' + text)
            else:
                LOG.warning('未配置管理员 Telegram chat_id，跳过恢复通知 key=%s', key)


def peak_slot(rows):
    slots = {}
    for row in rows:
        seconds = float(row['seconds'] or 0)
        if row['kind'] != 'play' or seconds <= 0:
            continue
        hour = dt.datetime.fromtimestamp(row['at'], TZ).hour // 2 * 2
        slots[hour] = slots.get(hour, 0) + seconds
    if not slots:
        return '暂无足够记录'
    hour = max(sorted(slots), key=lambda x: slots[x])
    return f'{hour:02d}:00–{hour+2:02d}:00'


def report_text(rows, names, start, end, weekly=False):
    music, radio, requests, artists = {}, {}, {}, {}
    per_user = {}
    hourly = {}
    for r in rows:
        uid = r['uid']
        if uid not in names:
            continue
        per_user.setdefault(uid, []).append(r)
        kind = r['kind']
        seconds = float(r['seconds'] or 0)
        count = int(r['count'] or 0)
        if kind == 'request':
            requests[uid] = requests.get(uid, 0) + count
        elif kind == 'play':
            if r['source'] == 'radio':
                radio[uid] = radio.get(uid, 0) + seconds
            else:
                key = (uid, int((r['at'] or 0) // 3600))
                hourly[key] = hourly.get(key, 0) + seconds
            if r['artist'] and count:
                artists[r['artist']] = artists.get(r['artist'], 0) + count
    # 单人单小时最多计 60 分钟：跳歌、同步副本或时钟抖动都不会产生「一小时听 136 分钟」
    for (uid, _), value in hourly.items():
        music[uid] = music.get(uid, 0) + min(3600.0, value)

    def name(uid):
        return str(names[uid]).replace('\n', ' ').replace('\r', ' ')[:40]

    lines = [
        '🎵 音乐周榜' if weekly else '🎵 音乐日报',
        dt.datetime.fromtimestamp(start, TZ).strftime('%m-%d %H:%M') + ' → ' + dt.datetime.fromtimestamp(end, TZ).strftime('%m-%d %H:%M') + '（北京时间）',
    ]
    for title, data, unit in [('两端听歌时长', music, '分钟'), ('电台实际收听', radio, '分钟'), ('成功点歌榜', requests, '次')]:
        lines += ['', title]
        ranking = sorted(((u, v) for u, v in data.items() if v > 0), key=lambda x: (-x[1], name(x[0])))
        lines += [f'{i}. {name(u)} · {v/60:.0f} 分钟' if unit == '分钟' else f'{i}. {name(u)} · {int(v)} 次' for i, (u, v) in enumerate(ranking, 1)] or ['本期暂无记录']
    if artists:
        lines += ['', '最常听的艺人'] + [f'{i}. {artist[:60]} · {count} 次' for i, (artist, count) in enumerate(sorted(artists.items(), key=lambda x: (-x[1], x[0]))[:5], 1)]
    if weekly:
        active = [u for u, rs in per_user.items() if any(r['kind'] == 'play' and (r['seconds'] or 0) > 0 for r in rs)]
        lines += ['', '本周各位最常听歌的时段（两小时一档）'] + [name(u) + ' · ' + peak_slot(per_user[u]) for u in sorted(active, key=lambda u: -(music.get(u, 0) + radio.get(u, 0)))]
    return '\n'.join(lines)
