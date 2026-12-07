"""外部歌单导入：网易云 / QQ 音乐 → 用户自己的 Navidrome（→ 现有同步引擎带到 Plex）。

分批协议（因为账号服务请求体 16KB、单请求 45 秒）：
  parse    → 解析歌单存入 session，返回 {key,name,total,platform,complete}
             小歌单（<= BATCH_SIZE）直接匹配完并返回完整预览
  match    → 取 session 的下一批（BATCH_SIZE 首）匹配，累积，返回本批统计
  finalize → 汇总匹配结果写入 _pending，返回供 bot 渲染的预览结构
  apply    → 按 key 写入 Navidrome（overwrite/new）

设计约束：
  * 只用标准库，不引第三方依赖
  * 所有写入走「用户自己的」Subsonic 凭据
  * Plex 侧不直接写 —— library_sync 每 5 分钟会把用户新歌单同步过去
"""
import json
import math
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'
NETEASE_RE = re.compile(r'music\.163\.com/(?:#/)?(?:playlist|my/m|discover/toplist)\D.*?\bid=(\d{3,})', re.I)
NETEASE_SHORT_RE = re.compile(r'163cn\.tv/([A-Za-z0-9]+)')
QQ_RE = re.compile(r'y\.qq\.com/n/ryqq/playlist/(\d{3,})', re.I)
QQ_SHORT_RE = re.compile(r'c\.y\.qq\.com/base/fcgi-bin/u\?__=([A-Za-z0-9]+)', re.I)

MAX_TRACKS = 20000         # 单次导入总上限（约 2 万首，200 批）
BATCH_SIZE = 200           # 每批匹配曲目数（约 10–15 秒，单请求不超时）
MAX_INGEST = 1000          # 单次提交 MusicOps 的缺失曲目上限
MATCH_WORKERS = 8
SESSION_TTL = 7200         # 未完成的导入会话保留 2 小时


class AccountError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def norm(value):
    text = unicodedata.normalize('NFKC', value or '').lower()
    text = re.sub(r'[\(\[\{（【].*?[\)\]\}）】]', ' ', text)
    return re.sub(r'[^\w\u4e00-\u9fff]+', '', text)


def http_json(url, data=None, headers=None, timeout=25):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8', 'replace'))


PLATFORM_HOSTS = [
    ('netease', ('music.163.com', '163cn.tv')),
    ('qqmusic', ('y.qq.com',)),
    ('qishui', ('qishui.douyin.com', 'music.douyin.com', 'v.douyin.com')),
    ('kugou', ('kugou.com',)),
    ('kuwo', ('kuwo.cn',)),
    ('migu', ('music.migu.cn',)),
    ('bilibili', ('bilibili.com', 'b23.tv')),
    ('applemusic', ('music.apple.com',)),
    ('spotify', ('open.spotify.com', 'spotify.link')),
    ('youtube', ('music.youtube.com', 'youtube.com', 'youtu.be')),
]
LOCAL_PLATFORMS = ('netease', 'qqmusic')


def platform_of(url):
    """识别链接属于哪个平台（与 MusicOps 的 PLATFORMS 对齐）。"""
    lowered = (url or '').lower()
    for platform, hosts in PLATFORM_HOSTS:
        if any(host in lowered for host in hosts):
            return platform
    return None


def normalize_targets(raw):
    """MusicOps targets → 统一的 {title, artist, album, target_id, source}。"""
    out = []
    for item in raw or []:
        title = item.get('raw_title') or item.get('title') or ''
        artists = item.get('artists') or []
        if isinstance(artists, str):
            artists = [artists]
        if not title:
            continue
        out.append({'title': title,
                    'artist': ' / '.join(a for a in artists if a),
                    'album': item.get('album') or '',
                    'target_id': item.get('target_id') or '',
                    'source': item.get('source') or ''})
    return out


def resolve_short(url):
    try:
        request = urllib.request.Request(url, headers={'User-Agent': UA}, method='HEAD')
        with urllib.request.urlopen(request, timeout=12) as response:
            return response.geturl()
    except Exception:
        return url


def fetch_netease(url):
    match = NETEASE_RE.search(url)
    if not match:
        match = NETEASE_RE.search(resolve_short(url))
    if not match:
        raise AccountError('invalid_link', '这个网易云链接没有解析出歌单 id。请在网页版打开歌单后复制地址。')
    playlist_id = match.group(1)
    headers = {'Referer': 'https://music.163.com', 'User-Agent': UA}
    data = http_json(
        'https://music.163.com/api/v6/playlist/detail?id=%s' % playlist_id, headers=headers)
    playlist = data.get('playlist') or {}

    def parse_track(track):
        title = track.get('name') or ''
        if not title:
            return None
        artists = [a.get('name') for a in (track.get('ar') or []) if a.get('name')]
        return {'title': title, 'artist': ' / '.join(artists),
                'album': (track.get('al') or {}).get('name') or '',
                'id': str(track.get('id') or '')}

    # playlist/detail 的 tracks 只有首屏（实测 4089 首的歌单只返回 6 首），
    # 完整顺序在 trackIds；缺的用 /api/v3/song/detail?c=[{"id":..}] 分批补（每批 200，超限返回空）。
    known = {}
    for track in playlist.get('tracks') or []:
        item = parse_track(track)
        if item and item['id']:
            known[item['id']] = item
    ids = [str(x.get('id')) for x in (playlist.get('trackIds') or []) if x.get('id')]
    missing = [i for i in ids if i not in known]
    # 实测该接口单次最多 200 个 ID，超过返回空数组
    for start in range(0, len(missing), 200):
        chunk = missing[start:start + 200]
        payload = json.dumps([{'id': int(i)} for i in chunk if i.isdigit()])
        try:
            detail = http_json(
                'https://music.163.com/api/v3/song/detail?c='
                + urllib.parse.quote(payload), headers=headers)
        except Exception:
            continue
        for song in detail.get('songs') or []:
            item = parse_track(song)
            if item and item['id']:
                known[item['id']] = item

    tracks = [known[i] for i in ids if i in known] or list(known.values())
    if not tracks:
        raise AccountError('empty', '歌单是空的，或网易云拒绝了这次请求（可稍后重试）。')
    return {'platform': 'netease', 'source_id': str(playlist_id),
            'name': playlist.get('name') or ('网易云歌单 ' + str(playlist_id)),
            'tracks': tracks, 'declared': playlist.get('trackCount') or len(tracks)}


def fetch_qq(url):
    match = QQ_RE.search(url)
    if not match:
        match = QQ_RE.search(resolve_short(url))
    if not match:
        raise AccountError('invalid_link', '这个 QQ 音乐链接没有解析出歌单 id。请用 y.qq.com 歌单页地址。')
    playlist_id = match.group(1)
    tracks, declared, begin, title = [], 0, 0, ''
    while begin < MAX_TRACKS:
        body = json.dumps({'req_0': {'module': 'music.srfDissInfo.aiDissInfo',
                                     'method': 'uniform_get_Dissinfo',
                                     'param': {'disstid': int(playlist_id), 'enc_host_uin': '', 'tag': 1,
                                               'userinfo': 1, 'song_begin': begin, 'song_num': 30}}}).encode()
        data = http_json('https://u.y.qq.com/cgi-bin/musicu.fcg', data=body,
                         headers={'Referer': 'https://y.qq.com/', 'User-Agent': UA,
                                  'Content-Type': 'application/json'})
        result = ((data.get('req_0') or {}).get('data') or {})
        if result.get('code') not in (0, None):
            if begin == 0:
                raise AccountError('platform_error', 'QQ 音乐没有返回这个歌单（可能已删除或需要登录）。')
            break
        info = result.get('dirinfo') or {}
        declared = info.get('songnum') or declared
        title = title or (info.get('title') or '')
        songs = result.get('songlist') or []
        if not songs:
            break
        for song in songs:
            name = song.get('name') or ''
            artists = [a.get('name') for a in (song.get('singer') or []) if a.get('name')]
            album = (song.get('album') or {}).get('name') or ''
            if name:
                tracks.append({'title': name, 'artist': ' / '.join(artists), 'album': album})
        begin += len(songs)
        if declared and begin >= declared:
            break
    if not tracks:
        raise AccountError('empty', '歌单是空的，或 QQ 音乐拒绝了这次请求。')
    return {'platform': 'qq', 'source_id': str(playlist_id),
            'name': title or ('QQ 歌单 ' + str(playlist_id)),
            'tracks': tracks, 'declared': declared or len(tracks)}


def pick(songs, title, artist):
    """标题精确 + 歌手互相包含 > 标题精确。"""
    want_title, want_artist = norm(title), norm(artist)
    titles = [norm(s.get('title')) for s in songs]
    artists = [norm(s.get('artist')) for s in songs]
    for index, value in enumerate(titles):
        if value and value == want_title:
            other = artists[index]
            if not want_artist or not other or want_artist in other or other in want_artist:
                return songs[index]
    for index, value in enumerate(titles):
        if value and value == want_title:
            return songs[index]
    return None


def search_one(client, track):
    title, artist = track['title'], track.get('artist', '')
    first = artist.split(' / ')[0].strip()
    for query in ('%s %s' % (title, first), title):
        try:
            result = client.call('search3', query=query, songCount=10, artistCount=0, albumCount=0)
        except Exception:
            continue
        songs = (result.get('searchResult3') or {}).get('song') or []
        hit = pick(songs, title, artist)
        if hit:
            return hit
    return None


def client_for(service, uid):
    """用该用户自己的 Navidrome 凭据建 Subsonic 客户端（密码在库内可逆加密，仅内存解密）。"""
    from daily import Client, accounts
    user = next((u for u in accounts(service.config) if u[0] == uid), None)
    if not user:
        raise AccountError('credential', '没有找到你的 Navidrome 账号，请重新 /login navi。')
    return Client(service.config.get('nav_url', 'http://127.0.0.1:4533'), user[1], user[2])


def store_path(service):
    return Path(service.config['state_dir']) / 'playlist-imports.json'


def load_store(service):
    path = store_path(service)
    return path, (json.loads(path.read_text()) if path.exists() else {})


def save_store(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False))
    temp.chmod(0o600)
    temp.replace(path)


def session_key(uid, key):
    return str(uid) + ':' + key


def prune(data):
    """清掉过期会话与过量 pending，避免文件无限增长。"""
    now = time.time()
    sessions = data.get('_sessions') or {}
    for key in [k for k, v in sessions.items() if now - v.get('at', 0) > SESSION_TTL]:
        sessions.pop(key, None)
    bucket = data.get('_pending') or {}
    if len(bucket) > 40:
        for stale in sorted(bucket, key=lambda k: bucket[k].get('at', 0))[:-20]:
            bucket.pop(stale, None)


def parse_via_musicops(url, platform):
    """让 MusicOps 解析（它原生支持 10 个平台）。失败返回 None 交给本地兜底。"""
    try:
        import musicops_bridge
        result = musicops_bridge.resolve_playlist(url, platform='auto')
    except Exception:
        return None
    tracks = normalize_targets(result.get('targets'))
    if not tracks:
        return None
    source_id = result.get('playlist_id') or ''
    if not source_id:
        for item in result.get('targets') or []:
            source_id = str(item.get('source_song_id') or item.get('target_id') or '')
            if source_id:
                break
    return {'name': result.get('name') or None, 'tracks': tracks,
            'declared': result.get('track_count'), 'complete': result.get('complete'),
            'state': result.get('state'),
            'reason': result.get('reason') or '',
            'source_id': source_id or str(int(time.time()))}


def parse_stage(service, uid, url):
    """解析歌单并建立会话；小歌单直接一次算完。

    解析优先级：MusicOps（10 平台）→ 本地（网易云 / QQ）。
    MusicOps 返回 blocked 时仍保留已拿到的曲目，并标记 incomplete 提示用户。
    """
    platform = platform_of(url)
    if not platform:
        raise AccountError('unsupported',
                           '暂不支持这个平台的链接。支持：网易云、QQ 音乐、酷狗、酷我、汽水、咪咕、'
                           'bilibili、Apple Music、Spotify、YouTube Music。')

    # 网易云 / QQ 本地解析（秒级，不占 MusicOps 串行队列）；其余平台走 MusicOps。
    playlist = None
    origin = 'local'
    if platform == 'netease':
        try:
            playlist = fetch_netease(url)
        except Exception:
            playlist = None
    elif platform == 'qqmusic':
        try:
            playlist = fetch_qq(url)
        except Exception:
            playlist = None
    if not playlist:
        playlist = parse_via_musicops(url, platform)
        origin = 'musicops'
    if not playlist:
        import musicops_bridge
        if platform in musicops_bridge.ENGINE_SOURCE:
            raise AccountError('need_login:' + platform,
                               '这个歌单需要先登录平台账号，登录后可继续解析。')
        raise AccountError('parse_failed',
                           'MusicOps 暂时没能解析这个歌单（可能正在处理入库任务，队列被占用）。'
                           '请稍后重试。')
    tracks = playlist['tracks'][:MAX_TRACKS]
    if not playlist.get('name'):
        # MusicOps 的 targets 不含歌单名，用 ID 兜底
        playlist['name'] = ('%s 歌单 %s' % (platform, playlist.get('source_id', ''))).strip()
    key = platform + ':' + str(playlist.get('source_id') or int(time.time()))
    path, data = load_store(service)
    session = {
        'name': playlist['name'], 'platform': platform, 'source_id': playlist.get('source_id'),
        'tracks': tracks, 'matched': [], 'missing_targets': [], 'cursor': 0,
        'at': time.time(), 'origin': origin,
    }
    data.setdefault('_sessions', {})[session_key(uid, key)] = session
    prune(data)
    save_store(path, data)

    info = {'key': key, 'name': playlist['name'], 'platform': platform,
            'total': len(tracks), 'declared': playlist.get('declared'),
            'truncated': len(playlist['tracks']) > MAX_TRACKS,
            'incomplete': bool(playlist.get('complete') is False),
            'reason': playlist.get('reason') or '', 'origin': origin,
            'batches': max(1, math.ceil(len(tracks) / BATCH_SIZE)), 'complete': False}
    if len(tracks) <= BATCH_SIZE:
        batch = match_stage(service, uid, key)
        result = finalize_stage(service, uid, key, info)
        result['missing'] = batch.get('missing') or []
        return result
    return info


def match_stage(service, uid, key, batch=BATCH_SIZE):
    """匹配下一批，累积到会话，返回本批统计。"""
    path, data = load_store(service)
    session = (data.get('_sessions') or {}).get(session_key(uid, key))
    if not session:
        raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')
    tracks = session['tracks']
    start, end = session['cursor'], min(session['cursor'] + batch, len(tracks))
    client = client_for(service, uid)
    chunk = tracks[start:end]
    with ThreadPoolExecutor(max_workers=MATCH_WORKERS) as pool:
        results = list(pool.map(lambda t: search_one(client, t), chunk))
    matched, missing = [], []
    for track, hit in zip(chunk, results):
        if hit:
            matched.append({'id': hit['id'], 'title': hit.get('title', ''),
                            'artist': hit.get('artist', ''), 'album': hit.get('album', '')})
        else:
            missing.append(track)
    session['matched'].extend(matched)
    session.setdefault('missing_targets', []).extend(
        [t for t in missing if t.get('target_id')])
    session.setdefault('missing_all', []).extend(missing)
    session['cursor'] = end
    session['at'] = time.time()
    save_store(path, data)
    index = int(math.ceil(end / float(batch)))
    return {'key': key, 'index': index, 'batches': max(1, math.ceil(len(tracks) / float(batch))),
            'processed': len(chunk), 'matched': len(matched), 'missing': missing,
            'cursor': end, 'total': len(tracks),
            'cumulative_matched': len(session['matched'])}


def finalize_stage(service, uid, key, info=None):
    """把会话里的匹配结果落到 pending，返回给 bot 渲染的预览。"""
    path, data = load_store(service)
    sessions = data.get('_sessions') or {}
    session = sessions.get(session_key(uid, key))
    if not session:
        raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')
    matched = session['matched']
    missing_targets = session.get('missing_targets') or []
    data.setdefault('_pending', {})[session_key(uid, key)] = {
        'name': session['name'], 'matched': [m['id'] for m in matched],
        'missing_targets': [t.get('target_id') for t in missing_targets if t.get('target_id')],
        'missing_tracks': missing_targets[:200],
        'missing_all': (session.get('missing_all') or [])[:500],
        'total': len(session['tracks']), 'at': time.time()}
    sessions.pop(session_key(uid, key), None)
    mine = data.get(uid) or {}
    previous = mine.get(key)
    total = len(session['tracks'])
    missing_total = max(0, total - len(matched))
    prune(data)
    save_store(path, data)
    missing_all_list = (session.get('missing_all') or [])[:500]
    target_id_count = len([x for x in missing_targets if x.get('target_id')])
    result = {'key': key, 'name': session['name'], 'platform': session['platform'],
              'origin': session.get('origin') or '',
              'total': total, 'matched_count': len(matched), 'missing_count': missing_total,
              'missing': [], 'complete': True,
              'ingestible': min(MAX_INGEST, target_id_count or len(missing_all_list)),
              'existing': ({'name': previous.get('name'), 'count': previous.get('count'),
                            'at': previous.get('at')} if previous else None)}
    if info:
        result['truncated'] = info.get('truncated', False)
        result['incomplete'] = info.get('incomplete', False)
        result['reason'] = info.get('reason', '')
    return result


def dedupe_by_plex(config, song_ids):
    """Plex 不允许同一曲目在歌单里重复，按 Plex guid 去重（保留首次出现）。"""
    path = Path(config.get('state_dir', '')) / 'catalog-map.json'
    if not path.exists():
        return song_ids, 0
    try:
        projection = json.loads(path.read_text())
    except Exception:
        return song_ids, 0
    nav_tracks = projection.get('nav_tracks') or {}
    items = projection.get('items') or {}
    seen, out = set(), []
    for song_id in song_ids:
        plex_id = str(nav_tracks.get(song_id) or '')
        if plex_id:
            identity = (items.get(plex_id) or {}).get('guid') or ('key:' + plex_id)
        else:
            identity = 'nav:' + song_id
        if identity in seen:
            continue
        seen.add(identity)
        out.append(song_id)
    return out, len(song_ids) - len(out)


def apply_stage(service, uid, key, mode):
    """按用户选择写入。mode=overwrite 覆盖原歌单，mode=new 新建。"""
    key = str(key or '')
    path, data = load_store(service)
    pending = (data.get('_pending') or {}).get(session_key(uid, key))
    if not pending:
        raise AccountError('expired', '这次匹配结果已过期，请重新发送歌单链接。')
    songs = [str(x) for x in (pending.get('matched') or []) if x]
    name = str(pending.get('name') or '导入歌单')[:120]
    if not songs:
        raise AccountError('empty', '没有可写入的歌曲：库里一首都没匹配上。')
    songs, removed = dedupe_by_plex(service.config, songs)
    if not songs:
        raise AccountError('empty', '去重后没有可写入的歌曲。')
    mine = data.get(uid) or {}
    previous = mine.get(key) or {}
    client = client_for(service, uid)
    args = {'name': name, 'songId': songs, 'public': 'false'}
    playlist_id = previous.get('nav_id') if mode == 'overwrite' else None
    if playlist_id:
        args['playlistId'] = playlist_id
    result = client.call('createPlaylist', **args)
    playlist = (result or {}).get('playlist') or {}
    new_id = playlist.get('id')
    if not new_id:
        raise AccountError('write_failed', 'Navidrome 没有确认歌单写入，请稍后重试。')
    # 显式锁定为「仅创建者可见」：既符合用户预期，也是 library_sync 同步到 Plex 的前提。
    try:
        client.call('updatePlaylist', playlistId=new_id, public='false')
    except Exception:
        pass
    actual = client.call('getPlaylist', id=new_id).get('playlist') or {}
    entries = [x.get('id') for x in (actual.get('entry') or [])]
    mine[key] = {'nav_id': new_id, 'name': actual.get('name') or name, 'count': len(entries),
                 'source_name': name, 'at': time.time(), 'mode': mode, 'deduped': removed}
    data[uid] = mine
    save_store(path, data)
    # 若该迁移歌单有缺失曲目，自动在后台提交给 MusicOps 下载补齐（Qobuz 优先 → 流媒体回退 → 全量刮削）
    auto_queued = 0
    miss_all = (pending.get('missing_all') or [])[:200]
    if miss_all and not pending.get('auto_enqueued') and not pending.get('ingested'):
        lines = []
        for tr in miss_all:
            art = str(tr.get('artist') or '').strip()
            ttl = str(tr.get('title') or '').strip()
            if ttl:
                lines.append(f'{art} - {ttl}' if art else ttl)
        if lines:
            pending['auto_enqueued'] = True
            save_store(path, data)
            auto_queued = len(lines)
            def _bg_fill(pl_name=name, track_lines=lines):
                try:
                    import musicops_bridge
                    musicops_bridge._save_and_enqueue_lines(f'[补齐]{pl_name}', track_lines, 'import', subscribe=False, interval_hours=24)
                except Exception:
                    pass
            import threading
            threading.Thread(target=_bg_fill, daemon=True).start()
    return {'nav_id': new_id, 'name': actual.get('name') or name, 'count': len(entries),
            'mode': mode, 'deduped': removed, 'verified': entries[:5] == songs[:5],
            'auto_queued_missing': auto_queued}


def ingest_stage(service, uid, key):
    """把本次缺失的曲目提交到 MusicOps 的 playlist 入库流程。"""
    import musicops_bridge
    path, data = load_store(service)
    pending = (data.get('_pending') or {}).get(session_key(uid, key))
    if not pending:
        raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')
    ids = [x for x in (pending.get('missing_targets') or []) if x]
    if ids:
        if len(ids) > MAX_INGEST:
            ids = ids[:MAX_INGEST]
        try:
            result = musicops_bridge.submit_workflow(ids)
        except Exception as error:
            raise AccountError('musicops', '提交 MusicOps 失败：%s' % str(error)[:160])
        submitted_count = len(ids)
    else:
        miss_all = (pending.get('missing_all') or [])[:MAX_INGEST]
        lines = []
        for tr in miss_all:
            art = str(tr.get('artist') or '').strip()
            ttl = str(tr.get('title') or '').strip()
            if ttl:
                lines.append(f'{art} - {ttl}' if art else ttl)
        if not lines:
            raise AccountError('empty', '这次没有可提交的缺失曲目。')
        pl_name = str(pending.get('name') or '导入歌单')[:120]
        try:
            result = musicops_bridge._save_and_enqueue_lines(f'[补齐]{pl_name}', lines, 'import', subscribe=False, interval_hours=24)
        except Exception as error:
            raise AccountError('musicops', '提交 MusicOps 失败：%s' % str(error)[:160])
        submitted_count = len(lines)
    pending['ingested'] = {'count': submitted_count, 'at': time.time()}
    save_store(path, data)
    return {'submitted': submitted_count,
            'scene': 'playlist',
            'detail': str(result)[:300]}


def qr_create_stage(platform):
    """转发生成平台登录二维码。"""
    import musicops_bridge
    try:
        result = musicops_bridge.engine_qr_create(platform)
    except Exception as error:
        raise AccountError('qr_failed', str(error)[:160])
    return {'image': result.get('image') or '', 'session_id': result.get('session_id') or '',
            'url': result.get('url') or '', 'platform': platform}


def qr_poll_stage(platform, session_id):
    """转发扫码状态查询。"""
    import musicops_bridge
    try:
        result = musicops_bridge.engine_qr_poll(platform, session_id)
    except Exception as error:
        raise AccountError('poll_failed', str(error)[:160])
    return {'status': result.get('status') or '', 'saved': bool(result.get('saved')),
            'message': result.get('message') or ''}


def cookie_stage(platform, cookie):
    """粘贴 Cookie 登录（仅扫码不可用的平台，如 Apple Music）。"""
    import musicops_bridge
    if not cookie or len(cookie) > 50000:
        raise AccountError('invalid', 'Cookie 内容为空或过长。')
    try:
        result = musicops_bridge.engine_save_cookie(platform, cookie)
    except Exception as error:
        raise AccountError('cookie_failed', str(error)[:160])
    return {'saved': bool(result.get('saved')), 'message': result.get('message') or '已保存'}


def handle(service, tg, data):
    stage = str(data.get('stage') or 'parse')
    row = service.row(tg)
    uid, username = row['nav_id'], row['nav_username']
    if stage == 'parse':
        return parse_stage(service, uid, str(data.get('url', '')))
    if stage == 'match':
        return match_stage(service, uid, str(data.get('key', '')))
    if stage == 'finalize':
        return finalize_stage(service, uid, str(data.get('key', '')))
    if stage == 'apply':
        mode = 'overwrite' if str(data.get('mode')) in ('over', 'overwrite') else 'new'
        return apply_stage(service, uid, str(data.get('key', '')), mode)
    if stage == 'ingest':
        return ingest_stage(service, uid, str(data.get('key', '')))
    if stage == 'qr_create':
        return qr_create_stage(str(data.get('platform', '')))
    if stage == 'qr_poll':
        return qr_poll_stage(str(data.get('platform', '')), str(data.get('session', '')))
    if stage == 'save_cookie':
        return cookie_stage(str(data.get('platform', '')), str(data.get('cookie', '')))
    if stage == 'history':
        _, store = load_store(service)
        items = sorted((store.get(uid) or {}).values(), key=lambda x: -x.get('at', 0))[:10]
        return {'items': [{'name': i.get('name'), 'count': i.get('count'), 'at': i.get('at')} for i in items]}
    raise AccountError('invalid', '未知的导入操作。')
