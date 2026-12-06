"""User-scoped bridge commands; no owner tokens or global private data in responses."""
import hashlib
import json
import urllib.parse
from pathlib import Path
from activity import Activity
from daily import Client, accounts, save_state


ACTIONS={'radio','find','track_links','request_event','sync_status','sync_resolve','health','my_stats','lastfm','playlist_import','musicops_sub'}


def dispatch(service,tg,action,data):
    from account_service import AccountError
    if action=='lastfm':
        from lastfm_bridge import Bridge, APIError
        status=service.status(tg,validate=True)
        if not status.get('navi',{}).get('bound'):raise AccountError('binding_required','先 /login navi 绑定自己的 Navidrome 账号。')
        uid=service.row(tg)['nav_id'];bridge=Bridge(service.config);operation=data.get('operation','status')
        try:
            if operation=='start':return {'url':bridge.start(uid),'text':'在 Last.fm 官方页面授权后，回到这里检查绑定。请只授权自己的账号。'}
            if operation=='check':bridge.complete(uid);return {'text':bridge.dashboard(uid)}
            if operation=='backfill':return {'text':bridge.backfill(uid)}
            if operation=='unlink':
                bridge.unlink(uid)
                return {'text':'已解除本系统的 Last.fm 绑定并清理待提交记录。Last.fm 现有历史保留；可在 Last.fm 应用设置撤销 MusicOps 授权。'}
            if operation in ('info','artist','album','similar','search','tag','untag'):
                return {'text':bridge.music(uid,operation,str(data.get('query',''))[:500])}
            return {'text':bridge.dashboard(uid,operation),'bound':bool(bridge.user(uid))}
        except APIError as error:
            message={14:'请先打开授权链接，在 Last.fm 页面确认允许，再回来检查。',15:'授权已过期，请重新生成授权链接。',9:'Last.fm 授权已失效，请重新绑定。',1001:'这个 Last.fm 账号已绑定其他音乐用户，请使用自己的独立账号。'}.get(error.code,'Last.fm 暂时未完成请求，请稍后再试。')
            raise AccountError('lastfm',message)
    if action=='musicops_sub':
        import musicops_bridge
        status=service.status(tg,validate=False)
        if tg!=0 and not status.get('navi',{}).get('bound'):
            raise AccountError('binding_required','请先 /login navi 绑定账号后再管理 MusicOps 订阅。')
        op=str(data.get('op','list')).strip().lower()
        try:
            if op=='list':
                rows=musicops_bridge.list_subscriptions_for_user(tg)
                items=[]
                for r in rows:
                    items.append({
                        'playlist_id': r.get('playlist_id',''),
                        'name': r.get('name') or r.get('playlist_id',''),
                        'artist_id': r.get('artist_id',''),
                        'platform': r.get('platform',''),
                        'interval_hours': r.get('interval_hours',6),
                        'paused': bool(r.get('paused')),
                        'last_result': r.get('last_result',''),
                    })
                return {'subscriptions':items,'count':len(items)}
            if op=='add_playlist':
                target=str(data.get('target','')).strip()
                sub=bool(data.get('subscribe', True))
                res=musicops_bridge.process_media_url(target, subscribe=sub, tg_id=tg, complete_album=bool(data.get('complete_album', False)))
                return {'added':res,'kind':'playlist','subscribe':sub}
            if op=='search_artist':
                query=str(data.get('target','')).strip()
                return {'candidates': musicops_bridge.search_artists(query, limit=5), 'query': query}
            if op=='add_artist':
                target=str(data.get('target','')).strip()
                sub=bool(data.get('subscribe', True))
                res=musicops_bridge.process_artist(target, subscribe=sub, display_name=str(data.get('display_name','')).strip())
                if sub and res.get('playlist_id'): musicops_bridge.record_sub_owner(res['playlist_id'], tg)
                return {'added':res,'kind':'artist','subscribe':sub}
            if op=='search_album':
                artist=str(data.get('artist','')).strip()
                album=str(data.get('album','')).strip()
                year=str(data.get('year','')).strip()
                return {'candidates': musicops_bridge.search_albums(artist, album, year, limit=5), 'artist': artist, 'album': album, 'year': year}
            if op=='add_album':
                artist=str(data.get('artist','')).strip()
                album=str(data.get('album','')).strip()
                year=str(data.get('year','')).strip()
                mbid=str(data.get('mbid','')).strip()
                sub=bool(data.get('subscribe', False))
                res=musicops_bridge.process_album(artist, album, year, mbid, subscribe=sub)
                if sub and res.get('playlist_id'): musicops_bridge.record_sub_owner(res['playlist_id'], tg)
                return {'added':res,'kind':'album','subscribe':sub}
            if op=='check':
                pid=str(data.get('playlist_id','')).strip()
                if not pid: raise AccountError('invalid','缺少订阅 ID。')
                if not musicops_bridge.can_manage_sub(tg, pid): raise AccountError('forbidden','只能操作你自己的订阅。')
                res=musicops_bridge.check_subscription(pid)
                return {'checked':res,'playlist_id':pid}
            if op=='qobuz_search':
                q=str(data.get('query','')).strip()
                if not q: raise AccountError('invalid','请输入歌名或歌手 歌名。')
                return {'items': musicops_bridge.qobuz_direct_search(q, limit=6)}
            if op=='qobuz_dl':
                tid=str(data.get('track_id','')).strip()
                if not tid: raise AccountError('invalid','缺少 Qobuz 音轨 ID。')
                return musicops_bridge.qobuz_direct_send_async(tg, tid, str(data.get('title','')), str(data.get('artist','')))
            if op=='search_track':
                q=str(data.get('query','')).strip()
                if not q: raise AccountError('invalid','请输入歌名（可带歌手名）。')
                return {'tracks':musicops_bridge.search_tracks(q)}
            if op=='add_track':
                return musicops_bridge.process_track(
                    str(data.get('artist','')).strip(),
                    str(data.get('title','')).strip(),
                    str(data.get('album','')).strip(),
                    str(data.get('year','')).strip(),
                    bool(data.get('full_album',False)),
                    tg_id=tg,
                )
            if op=='check_all':
                return musicops_bridge.check_all_subscriptions_for_user(tg)
            if op=='delete':
                pid=str(data.get('playlist_id','')).strip()
                if not pid: raise AccountError('invalid','缺少订阅 ID。')
                if not musicops_bridge.can_manage_sub(tg, pid): raise AccountError('forbidden','只能取消你自己的订阅。')
                musicops_bridge.delete_subscription(pid)
                return {'deleted':True,'playlist_id':pid}
            raise AccountError('invalid','不支持的订阅操作。')
        except musicops_bridge.MusicOpsError as error:
            raise AccountError('musicops',str(error))
    if action=='health':
        if tg!=0:raise AccountError('admin_required','此命令仅供管理员使用。')
        path=Path(service.config['state_dir'])/'health-status.json'
        return {'health':json.loads(path.read_text()) if path.exists() else {'message':'健康检查正在准备。'}}
    if not service.status(tg,validate=True)['ready']:raise AccountError('binding_required','先 /login 完成两端绑定。')
    row=service.row(tg);uid=row['nav_id'];cfg=service.config
    if action=='playlist_import':
        import playlist_import
        try:return playlist_import.handle(service,tg,data)
        except playlist_import.AccountError as error:raise AccountError(error.code,error.message)
        except Exception:raise AccountError('temporary','歌单导入暂时未完成，请稍后重试。')
    if action=='my_stats':
        import time
        from activity import report_text
        now=time.time();activity=Activity(cfg)
        with activity.db() as db:rows=[dict(r) for r in db.execute('SELECT * FROM events WHERE uid=? AND at>=? AND at<?',(uid,now-86400,now))]
        return {'text':report_text(rows,{uid:row['nav_username']},now-86400,now).replace('音乐日报','你的过去24小时',1)}
    if action=='radio':
        from listening import issue_link
        return {'url':issue_link(cfg,tg,uid)}
    if action=='request_event':
        rid=str(data.get('request_id',''))
        if not rid or len(rid)>128:raise AccountError('invalid','点歌记录无效。')
        Activity(cfg).event('request:'+str(tg)+':'+rid,uid,'bot','request',str(data.get('track',''))[:128],str(data.get('artist',''))[:200],count=1)
        return {'recorded':True}
    if action in ('find','track_links'):
        user=next((u for u in accounts(cfg) if u[0]==uid),None)
        if not user:raise AccountError('invalid','音乐账号不存在。')
        client=Client(cfg.get('nav_url','http://127.0.0.1:4533'),user[1],user[2])
        if action=='track_links':
            song_id=str(data.get('track',''))
            if not song_id or len(song_id)>128:return {'songs':[]}
            songs=[client.call('getSong',id=song_id)['song']]
        else:
            query=str(data.get('query','')).strip()[:160]
            if not query:raise AccountError('invalid','用法：/find 歌名或歌手，只查找，不会点歌。')
            songs=client.call('search3',query=query,songCount=5,artistCount=0,albumCount=0).get('searchResult3',{}).get('song',[])
        projection=json.loads((Path(cfg['state_dir'])/'catalog-map.json').read_text())
        machine=service.gateway.machine()
        results=[]
        for song in songs:
            n=song['id'];p=projection['nav_tracks'].get(n)
            album=song.get('albumId');links={}
            if album:links['navi']='https://mnavi.julao.de/app/#/album/'+urllib.parse.quote(album,safe='')+'/show'
            if p:links['plex']='https://mplex.julao.de/web/index.html#!/server/'+urllib.parse.quote(machine,safe='')+'/details?key='+urllib.parse.quote('/library/metadata/'+str(p),safe='')
            results.append({'title':song.get('title',''),'artist':song.get('artist',''),'album':song.get('album',''),'links':links})
        return {'songs':results}
    path=Path(cfg['state_dir'])/('library-sync-'+hashlib.sha256(uid.encode()).hexdigest()[:20]+'.json')
    state=json.loads(path.read_text()) if path.exists() else {'pairs':[]}
    if action=='sync_resolve':
        index=int(data.get('index',-1));choice=data.get('choice')
        if choice not in ('nav','plex','both') or index<0 or index>=len(state['pairs']):raise AccountError('invalid','选择无效，请重新 /sync。')
        with service.integration_lock() as acquired:
            if not acquired:raise AccountError('busy','正在同步，请稍后再选择；两边歌单都会保留。')
            state=json.loads(path.read_text());pair=state['pairs'][index]
            if not pair.get('conflict'):raise AccountError('invalid','此冲突已处理，请重新 /sync。')
            if str(pair['conflict']['time'])!=str(data.get('version')):raise AccountError('changed','歌单又有更新，请重新 /sync 查看。')
            pair['resolution']=choice;save_state(path,state)
        return {'queued':True}
    conflicts=[{'index':i,'version':str(p['conflict']['time']),'name':p['conflict']['nav']['name'],
                'nav_count':len(p['conflict']['nav']['songs']),'plex_count':len(p['conflict']['plex']['songs'])}
               for i,p in enumerate(state.get('pairs',[])) if p.get('conflict')]
    status=Path(cfg['state_dir'])/'library-sync-status.json'
    summary=json.loads(status.read_text()).get('users',{}).get(uid,{}) if status.exists() else {}
    return {'conflicts':conflicts,'unsupported':list(state.get('unsupported',{}).values()),'summary':summary,'pairs':len(state.get('pairs',[])),
            'archived':sum(bool(p.get('deleted')) for p in state.get('pairs',[]))}

