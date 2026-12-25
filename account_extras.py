"""User-scoped bridge commands; no owner tokens or global private data in responses."""
import hashlib
import inspect
import json
import logging
import os
import re
import urllib.parse
from pathlib import Path
from activity import Activity
from daily import Client, account_for, accounts, save_state
from playlist_import import load_catalog_map_cached


LOG = logging.getLogger('account_extras')
ACTIONS = {'radio', 'find', 'track_links', 'request_event', 'sync_status', 'sync_resolve', 'health', 'my_stats', 'lastfm', 'playlist_import', 'musicops_sub'}


def _parse_tg_ids(raw):
    """与 musicops_bridge._parse_admin_ids 保持完全一致的管理员 ID 解析实现。"""
    try:
        import musicops_bridge
        return musicops_bridge._parse_admin_ids(raw)
    except Exception:
        pass
    ids = set()
    if raw is None:
        return ids
    if isinstance(raw, int):
        if raw > 0:
            ids.add(raw)
        return ids
    if isinstance(raw, (list, tuple, set)):
        items = raw
    elif isinstance(raw, str):
        items = re.split(r'[\s,;]+', raw.strip())
    else:
        return ids
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        try:
            uid = int(text)
        except (ValueError, TypeError):
            continue
        if uid > 0:
            ids.add(uid)
    return ids


def _admin_ids(service):
    cfg = getattr(service, 'config', None) or {}
    ids = set()
    ids |= _parse_tg_ids(cfg.get('admin_tg_ids'))
    ids |= _parse_tg_ids(cfg.get('admin_tg_id'))
    ids |= _parse_tg_ids(os.environ.get('ADMIN_TG_ID', ''))
    return ids


def _call_bridge(fn, *args, config=None, **kwargs):
    """兼容透传可选参数给 musicops_bridge，按目标函数签名过滤不被接受的可选参数。"""
    extra = dict(kwargs)
    if config is not None:
        extra['config'] = config
    if extra:
        try:
            params = inspect.signature(fn).parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if not has_var_kw:
                for opt_key in ('config', 'is_admin', 'tg_id'):
                    if opt_key in extra and opt_key not in params:
                        extra.pop(opt_key, None)
        except (TypeError, ValueError):
            pass
    return fn(*args, **extra)


def dispatch(service, tg, action, data):
    from account_service import AccountError
    cfg = service.config
    if action == 'lastfm':
        from lastfm_bridge import Bridge, APIError
        status = service.status(tg, validate=False)
        if not status.get('navi', {}).get('bound'):
            raise AccountError('binding_required', '先 /login navi 绑定自己的 Navidrome 账号。')
        uid = service.row(tg)['nav_id']
        bridge = Bridge(cfg)
        operation = data.get('operation', 'status')
        try:
            if operation == 'start':
                return {'url': bridge.start(uid), 'text': '在 Last.fm 官方页面授权后，回到这里检查绑定。请只授权自己的账号。'}
            if operation == 'check':
                bridge.complete(uid)
                return {'text': bridge.dashboard(uid)}
            if operation == 'backfill':
                return {'text': bridge.backfill(uid)}
            if operation == 'unlink':
                bridge.unlink(uid)
                return {'text': '已解除 Last.fm 绑定，历史记录会保留。'}
            if operation in ('info', 'artist', 'album', 'similar', 'search', 'tag', 'untag'):
                return {'text': bridge.music(uid, operation, str(data.get('query', ''))[:500])}
            return {'text': bridge.dashboard(uid, operation), 'bound': bool(bridge.user(uid))}
        except APIError as error:
            message = {
                14: '请先打开授权链接，在 Last.fm 页面确认允许，再回来检查。',
                15: '授权已过期，请重新生成授权链接。',
                9: 'Last.fm 授权已失效，请重新绑定。',
                1001: '这个 Last.fm 账号已绑定其他音乐用户，请使用自己的独立账号。',
            }.get(error.code, 'Last.fm 暂时未完成请求，请稍后再试。')
            raise AccountError('lastfm', message)
    if action == 'musicops_sub':
        import musicops_bridge
        is_admin = int(tg) in _admin_ids(service)
        status = service.status(tg, validate=False)
        if not is_admin and not status.get('navi', {}).get('bound'):
            raise AccountError('binding_required', '请先 /login navi 绑定账号后再管理 MusicOps 订阅。')
        op = str(data.get('op', 'list')).strip().lower()
        try:
            if op == 'list':
                rows = _call_bridge(musicops_bridge.list_subscriptions_for_user, tg, config=cfg, is_admin=is_admin)
                items = []
                for r in rows:
                    static_flag = bool(r.get('static_subscription'))
                    plat = str(r.get('platform') or '').strip()
                    remote_id = str(r.get('remote_id') or '').strip()
                    # 真实 MusicOps /v1/subscriptions 行：带 platform+remote_id 才会远端追新；
                    # 本地 artist/album 订阅（platform=musicbrainz/album 或 artist_id/album_sub）不属于静态降级。
                    is_local_tracked = bool(r.get('artist_id') or r.get('album_sub') or plat.lower() in ('album', 'musicbrainz', 'apple_chart'))
                    if not static_flag and not is_local_tracked and not (plat and remote_id):
                        static_flag = True
                    items.append({
                        'playlist_id': r.get('playlist_id', ''),
                        'name': r.get('name') or r.get('playlist_id', ''),
                        'artist_id': r.get('artist_id', ''),
                        'platform': r.get('platform', ''),
                        'interval_hours': r.get('interval_hours', 6),
                        'paused': bool(r.get('paused')),
                        'last_result': r.get('last_result', ''),
                        'static_subscription': static_flag,
                        'static_subscription_reason': r.get('static_subscription_reason', ''),
                    })
                return {'subscriptions': items, 'count': len(items), 'is_admin': is_admin}
            if op == 'add_playlist':
                target = str(data.get('target', '')).strip()
                sub = bool(data.get('subscribe', True))
                res = _call_bridge(
                    musicops_bridge.process_media_url,
                    target,
                    subscribe=sub,
                    tg_id=tg,
                    complete_album=bool(data.get('complete_album', False)),
                    config=cfg,
                )
                return {'added': res, 'kind': 'playlist', 'subscribe': sub}
            if op == 'search_artist':
                query = str(data.get('target', '')).strip()
                return {'candidates': _call_bridge(musicops_bridge.search_artists, query, limit=5, config=cfg), 'query': query}
            if op == 'add_artist':
                target = str(data.get('target', '')).strip()
                sub = bool(data.get('subscribe', True))
                res = _call_bridge(
                    musicops_bridge.process_artist,
                    target,
                    subscribe=sub,
                    display_name=str(data.get('display_name', '')).strip(),
                    tg_id=tg,
                    config=cfg,
                )
                if sub and res.get('playlist_id'):
                    _call_bridge(musicops_bridge.record_sub_owner, res['playlist_id'], tg, config=cfg)
                return {'added': res, 'kind': 'artist', 'subscribe': sub}
            if op == 'search_album':
                artist = str(data.get('artist', '')).strip()
                album = str(data.get('album', '')).strip()
                year = str(data.get('year', '')).strip()
                return {'candidates': _call_bridge(musicops_bridge.search_albums, artist, album, year, limit=5, config=cfg), 'artist': artist, 'album': album, 'year': year}
            if op == 'add_album':
                artist = str(data.get('artist', '')).strip()
                album = str(data.get('album', '')).strip()
                year = str(data.get('year', '')).strip()
                mbid = str(data.get('mbid', '')).strip()
                sub = bool(data.get('subscribe', False))
                res = _call_bridge(musicops_bridge.process_album, artist, album, year, mbid, subscribe=sub, tg_id=tg, config=cfg)
                if sub and res.get('playlist_id'):
                    _call_bridge(musicops_bridge.record_sub_owner, res['playlist_id'], tg, config=cfg)
                return {'added': res, 'kind': 'album', 'subscribe': sub}
            if op == 'add_chart':
                region = str(data.get('region', '')).strip().lower()
                try:
                    top = int(data.get('top', 25) or 25)
                except (TypeError, ValueError):
                    top = 25
                sub = bool(data.get('subscribe', True))
                res = _call_bridge(
                    musicops_bridge.process_apple_chart,
                    region, top=top, subscribe=sub, tg_id=tg, config=cfg,
                )
                if sub and res.get('playlist_id'):
                    _call_bridge(musicops_bridge.record_sub_owner, res['playlist_id'], tg, config=cfg)
                return {'added': res, 'kind': 'chart', 'subscribe': sub}
            if op == 'check':
                pid = str(data.get('playlist_id', '')).strip()
                if not pid:
                    raise AccountError('invalid', '缺少订阅 ID。')
                if not (is_admin or _call_bridge(musicops_bridge.can_manage_sub, tg, pid, config=cfg, is_admin=is_admin)):
                    raise AccountError('forbidden', '只能操作你自己的订阅。')
                res = _call_bridge(musicops_bridge.check_subscription, pid, config=cfg)
                return {'checked': res, 'playlist_id': pid}
            if op == 'qobuz_search':
                q = str(data.get('query', '')).strip()
                if not q:
                    raise AccountError('invalid', '请输入歌名或歌手 歌名。')
                return {'items': _call_bridge(musicops_bridge.qobuz_direct_search, q, limit=6, config=cfg)}
            if op == 'qobuz_dl':
                tid = str(data.get('track_id', '')).strip()
                if not tid:
                    raise AccountError('invalid', '缺少 Qobuz 音轨 ID。')
                return _call_bridge(
                    musicops_bridge.qobuz_direct_send_async,
                    tg,
                    tid,
                    str(data.get('title', '')),
                    str(data.get('artist', '')),
                    config=cfg,
                )
            if op == 'search_track':
                q = str(data.get('query', '')).strip()
                if not q:
                    raise AccountError('invalid', '请输入歌名（可带歌手名）。')
                return {'tracks': _call_bridge(musicops_bridge.search_tracks, q, config=cfg)}
            if op == 'add_track':
                return _call_bridge(
                    musicops_bridge.process_track,
                    str(data.get('artist', '')).strip(),
                    str(data.get('title', '')).strip(),
                    str(data.get('album', '')).strip(),
                    str(data.get('year', '')).strip(),
                    bool(data.get('full_album', False)),
                    tg_id=tg,
                    config=cfg,
                )
            if op == 'check_all':
                return _call_bridge(musicops_bridge.check_all_subscriptions_for_user, tg, config=cfg, is_admin=is_admin)
            if op == 'pause':
                pid = str(data.get('playlist_id', '')).strip()
                if not pid:
                    raise AccountError('invalid', '缺少订阅 ID。')
                if not (is_admin or _call_bridge(musicops_bridge.can_manage_sub, tg, pid, config=cfg, is_admin=is_admin)):
                    raise AccountError('forbidden', '只能操作你自己的订阅。')
                paused = bool(data.get('paused', True))
                res = _call_bridge(musicops_bridge.pause_subscription, pid, paused=paused, tg_id=tg, is_admin=is_admin, config=cfg)
                return {'paused': bool(res.get('paused', paused)), 'playlist_id': pid}
            if op == 'delete':
                pid = str(data.get('playlist_id', '')).strip()
                if not pid:
                    raise AccountError('invalid', '缺少订阅 ID。')
                if not (is_admin or _call_bridge(musicops_bridge.can_manage_sub, tg, pid, config=cfg, is_admin=is_admin)):
                    raise AccountError('forbidden', '只能取消你自己的订阅。')
                _call_bridge(musicops_bridge.delete_subscription, pid, tg_id=tg, is_admin=is_admin, config=cfg)
                return {'deleted': True, 'playlist_id': pid}
            raise AccountError('invalid', '不支持的订阅操作。')
        except musicops_bridge.MusicOpsError as error:
            raise AccountError('musicops', str(error))
    if action == 'health':
        if int(tg) not in _admin_ids(service):
            raise AccountError('admin_required', '此命令仅供管理员使用。')
        path = Path(cfg['state_dir']) / 'health-status.json'
        return {'health': json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'message': '健康检查正在准备。'}}
    if action in ('find', 'track_links'):
        status = service.status(tg, validate=False)
        if not status.get('navi', {}).get('bound'):
            raise AccountError('binding_required', '先 /login navi 绑定自己的 Navidrome 账号。')
        row = service.row(tg)
        uid = row['nav_id']
        user = account_for(cfg, uid)
        if not user:
            raise AccountError('invalid', '音乐账号不存在。')
        client = Client(cfg.get('nav_url', 'http://127.0.0.1:4533'), user[1], user[2])
        if action == 'track_links':
            song_id = str(data.get('track', ''))
            if not song_id or len(song_id) > 128:
                return {'songs': []}
            songs = [client.call('getSong', id=song_id)['song']]
        else:
            query = str(data.get('query', '')).strip()[:160]
            if not query:
                raise AccountError('invalid', '用法：/find 歌名或歌手，只查找，不会点歌。')
            songs = client.call('search3', query=query, songCount=5, artistCount=0, albumCount=0).get('searchResult3', {}).get('song', [])
        projection = load_catalog_map_cached(cfg.get('state_dir', ''))
        nav_tracks = projection.get('nav_tracks') if isinstance(projection, dict) else {}
        if not isinstance(nav_tracks, dict):
            nav_tracks = {}
        machine = None
        try:
            machine = service.gateway.machine()
        except Exception:
            LOG.warning('Plex machine id unavailable during %s; returning Navidrome links only', action)
        nav_base = str(cfg.get('nav_public_url') or cfg.get('nav_url') or 'http://127.0.0.1:4533').strip().rstrip('/')
        plex_base = str(cfg.get('plex_public_url') or cfg.get('plex_url') or '').strip().rstrip('/')
        results = []
        for song in songs:
            n = song['id']
            p = nav_tracks.get(n)
            album = song.get('albumId')
            links = {}
            if album:
                links['navi'] = nav_base + '/app/#/album/' + urllib.parse.quote(album, safe='') + '/show'
            if p and machine and plex_base:
                links['plex'] = plex_base + '/web/index.html#!/server/' + urllib.parse.quote(str(machine), safe='') + '/details?key=' + urllib.parse.quote('/library/metadata/' + str(p), safe='')
            results.append({'title': song.get('title', ''), 'artist': song.get('artist', ''), 'album': song.get('album', ''), 'links': links})
        return {'songs': results}
    if not service.status(tg, validate=True)['ready']:
        raise AccountError('binding_required', '先 /login 完成两端绑定。')
    row = service.row(tg)
    uid = row['nav_id']
    if action == 'playlist_import':
        import playlist_import
        try:
            return playlist_import.handle(service, tg, data)
        except AccountError:
            raise
        except Exception as error:
            if type(error).__name__ == 'AccountError' and hasattr(error, 'code') and hasattr(error, 'message'):
                raise AccountError(error.code, error.message)
            LOG.exception('playlist_import failed')
            raise AccountError('temporary', '歌单导入暂时未完成，请稍后重试。')
    if action == 'my_stats':
        import time
        from activity import report_text
        now = time.time()
        activity = Activity(cfg)
        with activity.db() as db:
            rows = [dict(r) for r in db.execute('SELECT * FROM events WHERE uid=? AND at>=? AND at<?', (uid, now - 86400, now))]
        return {'text': report_text(rows, {uid: row['nav_username']}, now - 86400, now).replace('音乐日报', '你的过去24小时', 1)}
    if action == 'radio':
        from listening import issue_link
        return {'url': issue_link(cfg, tg, uid)}
    if action == 'request_event':
        rid = str(data.get('request_id', ''))
        if not rid or len(rid) > 128:
            raise AccountError('invalid', '点歌记录无效。')
        Activity(cfg).event('request:' + str(tg) + ':' + rid, uid, 'bot', 'request', str(data.get('track', ''))[:128], str(data.get('artist', ''))[:200], count=1)
        return {'recorded': True}
    path = Path(cfg['state_dir']) / ('library-sync-' + hashlib.sha256(uid.encode()).hexdigest()[:20] + '.json')
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'pairs': []}
    if action == 'sync_resolve':
        try:
            index = int(data.get('index', -1))
        except (ValueError, TypeError):
            index = -1
        choice = data.get('choice')
        pairs_preview = state.get('pairs', [])
        if choice not in ('nav', 'plex', 'both') or index < 0 or index >= len(pairs_preview):
            raise AccountError('invalid', '选择无效，请重新 /sync。')
        with service.integration_lock() as acquired:
            if not acquired:
                raise AccountError('busy', '正在同步，请稍后再选择；两边歌单都会保留。')
            if not path.exists():
                raise AccountError('conflict_stale', '该冲突记录已更新，请重新 /sync 查看。')
            state = json.loads(path.read_text(encoding='utf-8'))
            pairs = state.get('pairs', [])
            if not isinstance(pairs, list) or not (0 <= index < len(pairs)):
                raise AccountError('conflict_stale', '该冲突记录已更新，请重新 /sync 查看。')
            pair = pairs[index]
            if not pair.get('conflict'):
                raise AccountError('invalid', '此冲突已处理，请重新 /sync。')
            if str(pair['conflict']['time']) != str(data.get('version')):
                raise AccountError('changed', '歌单又有更新，请重新 /sync 查看。')
            pair['resolution'] = choice
            save_state(path, state)
        return {'queued': True}
    conflicts = [
        {
            'index': i,
            'version': str(p['conflict']['time']),
            'name': p['conflict']['nav']['name'],
            'nav_count': len(p['conflict']['nav']['songs']),
            'plex_count': len(p['conflict']['plex']['songs']),
        }
        for i, p in enumerate(state.get('pairs', []))
        if p.get('conflict')
    ]
    status = Path(cfg['state_dir']) / 'library-sync-status.json'
    summary = json.loads(status.read_text(encoding='utf-8')).get('users', {}).get(uid, {}) if status.exists() else {}
    return {
        'conflicts': conflicts,
        'unsupported': list(state.get('unsupported', {}).values()),
        'summary': summary,
        'pairs': len(state.get('pairs', [])),
        'archived': sum(bool(p.get('deleted')) for p in state.get('pairs', [])),
    }
