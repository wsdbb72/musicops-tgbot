"""Bounded, fair scheduling, separate from the two-minute playback timer."""
import json
import sys
import time
import datetime as dt
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from daily import Client, accounts, save_state
from bindings import load, decrypt_token
from job_lock import acquire
from plex_sync import plex
from library_sync import Sync, SyncBudgetExceeded


def permissions(config):
    with closing(sqlite3.connect('file:'+config['nav_db']+'?mode=ro',uri=True,timeout=5)) as db:
        admins={x[0] for x in db.execute('SELECT id FROM user WHERE is_admin=1')}
        libraries={}
        for uid,library in db.execute('SELECT user_id,library_id FROM user_library'):libraries.setdefault(uid,set()).add(library)
        library_ids={x[0] for x in db.execute('SELECT id FROM library')}
        users=[x[0] for x in db.execute('SELECT id FROM user')]
        unrestricted = len(library_ids) <= 1 and all(
            uid in admins or library_ids.issubset(libraries.get(uid,set())) for uid in users)
        if unrestricted:
            # Single-library installs grant the whole catalog to every user; avoid a full
            # media_file/album scan that would pin the WAL and compete with Navidrome I/O.
            return admins,libraries,None,library_ids
        tracks={row[0]:row[1:] for row in db.execute('SELECT m.id,m.library_id,m.album_id,a.album_artist_id FROM media_file m JOIN album a ON a.id=m.album_id WHERE m.missing=0')}
    return admins,libraries,tracks,library_ids


def scoped_catalog(catalog,uid,rights):
    admins,libraries,tracks=rights[0],rights[1],rights[2]
    if tracks is None:
        return catalog
    allowed={n:meta for n,meta in tracks.items() if uid in admins or meta[0] in libraries.get(uid,set())}
    albums={meta[1] for meta in allowed.values()};artists={meta[2] for meta in allowed.values()}
    return SimpleNamespace(nav_tracks={n:p for n,p in catalog.nav_tracks.items() if n in allowed},items=catalog.items,
                           nav_albums={n:p for n,p in catalog.nav_albums.items() if n in albums},
                           nav_artists={n:p for n,p in catalog.nav_artists.items() if n in artists})


def run(config):
    state = Path(config['state_dir'])
    now=dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    if 355 <= now.hour*60+now.minute < 375:
        print('Yielding the 05:55–06:15 window to daily recommendations.',flush=True)
        return {'deferred':'daily_refresh_window'}
    projection = json.loads((state/'catalog-map.json').read_text())
    if time.time()-projection['updated_at'] > 1800:
        raise RuntimeError('Stale catalog; no writes attempted')
    catalog = SimpleNamespace(nav_tracks=projection['nav_tracks'], items=projection['items'],
                              nav_albums=projection.get('nav_albums', {}), nav_artists=projection.get('nav_artists', {}))
    credentials = {x[0]: x for x in accounts(config)}
    rights=permissions(config)
    bindings = load(config)
    daily = json.loads((state/'daily-playlists.json').read_text())
    status_path = state/'library-sync-status.json'
    status = json.loads(status_path.read_text()) if status_path.exists() else {'users': {}, 'cursor': 0}
    users = sorted(set(credentials) & set(bindings))
    # A removed/reassigned account must not leave a permanent stale failure.
    status['users']={uid:row for uid,row in status['users'].items() if uid in users}
    start, began = status.get('cursor', 0) % max(1,len(users)), time.monotonic()
    for offset in range(len(users)):
        if time.monotonic()-began > 180:
            break
        index = (start+offset) % len(users);uid = users[index];user = credentials[uid]
        runner=None
        try:
            token = decrypt_token(config, uid, bindings[uid]['token_enc'])
            client = Client(config.get('nav_url','http://127.0.0.1:4533'),user[1],user[2],timeout=45,read_attempts=2)
            runner=Sync(config,uid,user[1],client,token,scoped_catalog(catalog,uid,rights),plex)
            report = runner.run(daily.get(uid,{}))
            status['users'][uid] = {'ok': True, 'time': time.time(),'username':user[1], **report}
        except SyncBudgetExceeded:
            status['users'][uid] = {'ok':True,'pending':True,'time':time.time(),'username':user[1]}
        except Exception as error:
            status['users'][uid] = {'ok': False, 'time': time.time(),'username':user[1], 'error': type(error).__name__,'stage':getattr(runner,'stage','prepare_account')}
        status['cursor'] = index+1;save_state(status_path,status)
    print(json.dumps({'accounts':len(users),'ok':sum(x.get('ok',False) for x in status['users'].values())}),flush=True)
    return status


if __name__ == '__main__':
    cfg=json.loads(Path(sys.argv[1]).read_text())
    # 整轮同步耗时可达数分钟，只用独立任务锁防自我重叠；共享 integration.lock 改在真正写入临界区短时获取
    with open(Path(cfg['state_dir'])/'library-sync.lock','w') as lock:
        if not acquire(lock,45):
            print('Library sync already running; retry at next timer',flush=True)
        else:
            run(cfg)
