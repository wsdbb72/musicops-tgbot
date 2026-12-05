"""Deduplicated activity, radio credits, delivery outbox and per-user statistics."""
import contextlib
import datetime as dt
import hashlib
import json
import sqlite3
import time
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=8))


class Activity:
    def __init__(self, config):
        self.config = config
        self.path = Path(config['state_dir'])/'activity.sqlite'
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,uid TEXT NOT NULL,source TEXT,kind TEXT,track TEXT,artist TEXT,seconds REAL,count INT,at REAL);
CREATE INDEX IF NOT EXISTS event_time ON events(at,uid);
CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY,chat INTEGER,text TEXT,state TEXT,created REAL,updated REAL);
CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY,opened REAL,last_sent REAL,message TEXT);
CREATE TABLE IF NOT EXISTS radio_links(hash TEXT PRIMARY KEY,tg INTEGER,uid TEXT,expires REAL);
CREATE TABLE IF NOT EXISTS radio_sessions(key TEXT PRIMARY KEY,uid TEXT,track TEXT,occurrence TEXT,last REAL,position REAL,seconds REAL,completed INT);
CREATE TABLE IF NOT EXISTS radio_plays(id TEXT PRIMARY KEY,uid TEXT,track TEXT,at REAL,state TEXT,before_count INT);
CREATE TABLE IF NOT EXISTS radio_credits(id TEXT PRIMARY KEY,uid TEXT,track TEXT,remaining INT);
CREATE TABLE IF NOT EXISTS journal(id TEXT PRIMARY KEY,value TEXT);
''')
        self.path.chmod(0o600)

    @contextlib.contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10);db.row_factory=sqlite3.Row
        db.execute('PRAGMA synchronous=NORMAL')
        try:
            with db:yield db
        finally:db.close()

    def event(self, key, uid, source, kind, track='', artist='', seconds=0, count=1, at=None):
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?)',
                       (key,uid,source,kind,track,artist,max(0,seconds),count,at or time.time()))

    def roon_listened(self, nav_id, when):
        """若能对上 Roon 的播放事件，返回真实收听秒数；否则 None。"""
        try:
            path = Path(self.config['state_dir'])/'roon-sync.sqlite'
            if not path.exists():
                return None
            with contextlib.closing(sqlite3.connect('file:'+str(path)+'?mode=ro', uri=True, timeout=5)) as db:
                best = None
                for (payload,) in db.execute('SELECT payload FROM events WHERE track=?', (nav_id,)):
                    try:
                        event = json.loads(payload)
                    except Exception:
                        continue
                    at = float(event.get('at') or 0)
                    if when and abs(at-when) > 8:
                        continue
                    listened = event.get('listened')
                    if listened is None:
                        continue
                    if best is None or abs(at-(when or at)) < abs(best[0]-(when or at)):
                        best = (at, float(listened))
                return best[1] if best else None
        except Exception:
            return None

    def track(self, nav_id):
        with contextlib.closing(sqlite3.connect('file:'+self.config['nav_db']+'?mode=ro',uri=True,timeout=5)) as db:
            return db.execute('SELECT artist,duration FROM media_file WHERE id=? AND missing=0',(nav_id,)).fetchone()

    def playback(self, uid, identity, nav_id, old, nav_count, plex_count, nav_time, plex_time, aliases=()):
        """Persist intent before the existing sync writes. Idempotent event IDs exclude imported copies."""
        if old is None:return
        dn=max(0,nav_count-old['nav']);dp=max(0,plex_count-old['plex'])
        if dn>100 or dp>100:return
        track=self.track(nav_id) if dn or dp else None
        artist,duration=track if track else ('',0)
        key=hashlib.sha256(json.dumps([uid,identity,old['nav'],old['plex'],nav_count,plex_count]).encode()).hexdigest()
        with self.db() as db:
            if db.execute('SELECT 1 FROM journal WHERE id=?',('play:'+key,)).fetchone():return
            ids=sorted(set([nav_id]+list(aliases)))
            credits=db.execute('SELECT id,remaining FROM radio_credits WHERE uid=? AND track IN ('+','.join('?' for _ in ids)+') AND remaining>0 ORDER BY id',(uid,*ids)).fetchall()
            for credit in credits:
                used=min(dn,credit['remaining']);dn-=used
                db.execute('UPDATE radio_credits SET remaining=remaining-? WHERE id=?',(used,credit['id']))
            # 同一次播放会同时体现在 Navi 与 Plex 两侧计数上（同步会互推），
            # 只记一条事件，避免排行榜把一次播放算两遍。
            total=max(dn,dp)
            if total:
                source='navi' if dn>=dp else 'plex'
                when=(nav_time if source=='navi' else plex_time) or time.time()
                seconds=float(duration or 0)*total
                if source=='navi':
                    real=self.roon_listened(nav_id,when)
                    if real is not None:
                        # Roon 上报的是实际收听秒数，比整曲时长更准
                        seconds=real*total
                db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?)',
                           (key+source,uid,source,'play',nav_id,artist,seconds,total,when))
            db.execute('INSERT INTO journal VALUES(?,?)',('play:'+key,'recorded'))

    def radio_pending(self, uid, client):
        """Radio completion is scrobbled once into Navi; existing sync forwards it into Plex."""
        with self.db() as db:rows=db.execute("SELECT * FROM radio_plays WHERE uid=? AND state!='done' ORDER BY at LIMIT 20",(uid,)).fetchall()
        for row in rows:
            with contextlib.closing(sqlite3.connect('file:'+self.config['nav_db']+'?mode=ro',uri=True)) as n:
                found=n.execute("SELECT play_count FROM annotation WHERE user_id=? AND item_id=? AND item_type='media_file'",(uid,row['track'])).fetchone()
                count=int(found[0] or 0) if found else 0
            if row['state']=='writing':
                if count<row['before_count']+1:
                    self.alert('radio-uncertain-'+row['id'],'电台播放记录写入结果不确定，已保留恢复记录，避免重复累计。')
                    continue
            else:
                with self.db() as db:
                    db.execute("UPDATE radio_plays SET state='writing',before_count=? WHERE id=?",(count,row['id']))
                client.call('scrobble',id=row['track'],time=int(row['at']*1000),submission='true')
            with self.db() as db:
                db.execute('INSERT OR IGNORE INTO radio_credits VALUES(?,?,?,1)',(row['id'],uid,row['track']))
                db.execute("UPDATE radio_plays SET state='done' WHERE id=?",(row['id'],))

    def queue(self, key, chat, text):
        with self.db() as db:db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?,?,'pending',?,?)",(key,chat,text,time.time(),time.time()))

    ALERT_COOLDOWN = 21600     # 同一告警 6 小时内最多发一次（原 30 分钟过于频繁）
    ALERT_MIN_DURATION = 600   # 告警持续不足 10 分钟：静默恢复，不发「已恢复」

    def alert(self, key, text):
        now=time.time()
        with self.db() as db:
            row=db.execute('SELECT * FROM alerts WHERE key=?',(key,)).fetchone()
            # last_sent 持久化在 journal，recovered() 删掉 alerts 行后冷却期仍然有效
            prior=db.execute('SELECT value FROM journal WHERE id=?',('alert-last:'+key,)).fetchone()
            last=max(float(prior[0]) if prior else 0, row['last_sent'] if row else 0)
            # 瞬时单用户同步超时（TimeoutError）防抖：连续超时 3 次以上才推 TG，避免高负载抖动刷屏
            if key.startswith('library:') and 'TimeoutError' in text:
                cnt_row = db.execute('SELECT value FROM journal WHERE id=?', ('alert-timeout-cnt:' + key,)).fetchone()
                cnt = (int(cnt_row[0]) if cnt_row else 0) + 1
                db.execute('INSERT OR REPLACE INTO journal VALUES(?,?)', ('alert-timeout-cnt:' + key, str(cnt)))
                if cnt < 3:
                    if not row:
                        db.execute('INSERT INTO alerts VALUES(?,?,?,?)', (key, now, last, text))
                    return
            # 所有告警统一受 ALERT_COOLDOWN（6 小时）冷却限制，恢复后短时间复发不再刷屏
            if last and now-last<self.ALERT_COOLDOWN and (row or key=='host-pressure' or key.startswith('job:') or key.startswith('library:')):
                if not row:
                    # 冷却期内仍保留状态，避免后续判断丢失上下文
                    db.execute('INSERT INTO alerts VALUES(?,?,?,?)',(key,now,last,text))
                return
            db.execute('INSERT OR REPLACE INTO alerts VALUES(?,?,?,?)',(key,row['opened'] if row else now,now,text))
            db.execute('INSERT OR REPLACE INTO journal VALUES(?,?)',('alert-last:'+key,str(now)))
            slot=int(now//self.ALERT_COOLDOWN)
            incident=row['opened'] if row else now
            delivery='alert:'+key+':'+str(int(incident*1000))+':'+str(slot)
            db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?,?,'pending',?,?)",(delivery,0,'⚠️ 音乐服务告警\n'+text,now,now))

    def recovered(self,key,text,notify=True):
        duration=0.0
        with self.db() as db:
            row=db.execute('SELECT * FROM alerts WHERE key=?',(key,)).fetchone()
            if not row:return
            duration=max(0.0, time.time()-row['opened'])
            prior=db.execute('SELECT value FROM journal WHERE id=?',('alert-last:'+key,)).fetchone()
            last=max(row['last_sent'],float(prior[0]) if prior else 0)
            db.execute('INSERT OR REPLACE INTO journal VALUES(?,?)',('alert-last:'+key,str(last)))
            if key=='host-pressure':
                notify=False
            db.execute('DELETE FROM alerts WHERE key=?',(key,))
            db.execute('DELETE FROM journal WHERE id=?',('alert-timeout-cnt:'+key,))
        # 抖动恢复（<10 分钟）不通知，避免「告警→恢复」成对刷屏
        if notify and duration>=self.ALERT_MIN_DURATION and row['last_sent']>=row['opened']:
            self.queue('recovery:'+key+':'+str(int(time.time())),0,'✅ 音乐服务已恢复\n'+text)


def peak_slot(rows):
    slots={}
    for row in rows:
        if row['kind']!='play' or row['seconds']<=0:continue
        hour=dt.datetime.fromtimestamp(row['at'],TZ).hour//2*2
        slots[hour]=slots.get(hour,0)+row['seconds']
    if not slots:return '暂无足够记录'
    hour=max(sorted(slots),key=lambda x:slots[x])
    return f'{hour:02d}:00–{hour+2:02d}:00'


def report_text(rows,names,start,end,weekly=False):
    music,radio,requests,artists={}, {}, {}, {}
    per_user={}
    hourly={}
    for r in rows:
        uid=r['uid']
        if uid not in names:continue
        per_user.setdefault(uid,[]).append(r)
        if r['kind']=='request':
            requests[uid]=requests.get(uid,0)+r['count']
        elif r['source']=='radio':
            radio[uid]=radio.get(uid,0)+r['seconds']
        else:
            key=(uid,int(r['at']//3600))
            hourly[key]=hourly.get(key,0)+r['seconds']
        if r['kind']=='play' and r['artist'] and r['count']:
            artists[r['artist']]=artists.get(r['artist'],0)+r['count']
    # 单人单小时最多计 60 分钟：跳歌、同步副本或时钟抖动都不会产生「一小时听 136 分钟」
    for (uid,_),value in hourly.items():
        music[uid]=music.get(uid,0)+min(3600.0,value)
    def name(uid):return str(names[uid]).replace('\n',' ').replace('\r',' ')[:40]
    lines=['🎵 音乐周榜' if weekly else '🎵 音乐日报',
           dt.datetime.fromtimestamp(start,TZ).strftime('%m-%d %H:%M')+' → '+dt.datetime.fromtimestamp(end,TZ).strftime('%m-%d %H:%M')+'（北京时间）']
    for title,data,unit in [('两端听歌时长',music,'分钟'),('电台实际收听',radio,'分钟'),('成功点歌榜',requests,'次')]:
        lines+=['',title]
        ranking=sorted(((u,v) for u,v in data.items() if v>0),key=lambda x:(-x[1],name(x[0])))
        lines += [f'{i}. {name(u)} · {v/60:.0f} 分钟' if unit=='分钟' else f'{i}. {name(u)} · {int(v)} 次' for i,(u,v) in enumerate(ranking,1)] or ['本期暂无记录']
    if artists:
        lines+=['','最常听的艺人']+[f'{i}. {artist[:60]} · {count} 次' for i,(artist,count) in enumerate(sorted(artists.items(),key=lambda x:(-x[1],x[0]))[:5],1)]
    if weekly:
        active=[u for u,rs in per_user.items() if any(r['kind']=='play' and r['seconds']>0 for r in rs)]
        lines+=['','本周各位最常听歌的时段（两小时一档）']+[name(u)+' · '+peak_slot(per_user[u]) for u in sorted(active,key=lambda u:-(music.get(u,0)+radio.get(u,0)))]
    lines+=['','口径：两端按完成播放的曲目时长估算（Roon 来源优先用实际收听秒数），已排除同步副本，单人单小时最多计 60 分钟。统计自本功能上线开始。']
    return '\n'.join(lines)

