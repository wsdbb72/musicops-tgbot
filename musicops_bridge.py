"""MusicOps Go 核心 v1 REST API 客户端（宿主机 127.0.0.1:8080）。

支持：
  - 全平台歌单（含汽水音乐短链展开 + HTML _ROUTER_DATA 兜底）：单次入库 & 周期订阅
  - 歌手搜索候选确认 + 单次入库 & 周期订阅
  - 专辑（歌手名 + 专辑名 + 可选年份）MusicBrainz 候选确认 + 单次入库 & 周期订阅
"""
import base64
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = 'http://127.0.0.1:8080'
PASSWORD_FILE = '/opt/stack/musicops/config/web-password'
ALBUM_SUBS_FILE = Path('/opt/navidrome-plex/state/album-subscriptions.json')
ARTIST_MB_SUBS_FILE = Path('/opt/navidrome-plex/state/artist-mb-subscriptions.json')
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'


class MusicOpsError(Exception):
    pass


def _auth():
    password = Path(PASSWORD_FILE).read_text(encoding='utf-8').strip()
    return 'Basic ' + base64.b64encode(('musicops:' + password).encode('utf-8')).decode('ascii')


def _v1(path, payload=None, method=None, timeout=60):
    data = None
    headers = {'Authorization': _auth(), 'Accept': 'application/json'}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method or ('POST' if data is not None else 'GET'))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', 'replace')
            body = json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', 'replace')
        try:
            body = json.loads(raw)
            msg = body.get('error') or body.get('message') or body.get('code') or f'HTTP {e.code}'
        except Exception:
            msg = f'HTTP {e.code}'
        raise MusicOpsError(f'MusicOps 返回错误：{msg}')
    except Exception as e:
        raise MusicOpsError(f'MusicOps 服务不可达：{e}')
    if isinstance(body, dict) and body.get('ok') is False:
        raise MusicOpsError(body.get('error') or body.get('message') or body.get('code') or 'MusicOps 返回失败')
    return body


def extract_url(raw: str) -> str:
    m = re.search(r'https?://[^\s<>"\'\u4e00-\u9fff\uff00-\uffef]+', raw or '')
    return m.group(0).rstrip('.,;!?)）]}】》') if m else (raw or '').strip()


def expand_short_url(url: str) -> str:
    u = extract_url(url)
    if not u.startswith(('http://', 'https://')):
        return u
    low = u.lower()
    short_hosts = ('qishui.douyin.com/s/', 'v.douyin.com/', '163cn.tv/', 'b23.tv/', 'spotify.link/', 'c6.y.qq.com/', 't1.kugou.com/', 't2.kugou.com/', 'deezer.page.link/', 'link.deezer.com/')
    if not any(h in low for h in short_hosts):
        return u
    req = urllib.request.Request(u, headers={'User-Agent': UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            final_url = resp.geturl() or u
            return final_url
    except Exception:
        return u


def detect_platform(raw_url: str) -> str:
    low = (raw_url or '').lower()
    if 'music.163.com' in low or '163cn.tv' in low:
        return 'netease'
    if 'y.qq.com' in low or 'qq.com' in low:
        return 'qqmusic'
    if 'music.apple.com' in low:
        return 'applemusic'
    if 'open.spotify.com' in low or 'spotify.com' in low or 'spotify.link' in low:
        return 'spotify'
    if 'youtube.com' in low or 'youtu.be' in low:
        return 'youtube'
    if 'kugou.com' in low:
        return 'kugou'
    if 'kuwo.cn' in low:
        return 'kuwo'
    if 'migu.cn' in low:
        return 'migu'
    if 'qishui' in low or 'douyin' in low or 'luna.music' in low:
        return 'qishui'
    if 'bilibili.com' in low or 'b23.tv' in low:
        return 'bilibili'
    if 'qobuz.com' in low:
        return 'qobuz'
    if 'deezer.com' in low or 'deezer.page.link' in low:
        return 'deezer'
    return 'netease'


def _fetch_qishui_fallback(url: str):
    """当 MusicOps 直接拉取汽水接口失败时，解析分享页 HTML 中的 _ROUTER_DATA 提取曲目。"""
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9'})
    with urllib.request.urlopen(req, timeout=20) as resp:
        final_url = resp.geturl() or url
        html = resp.read().decode('utf-8', 'replace')
    pid = ''
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(final_url).query)
    for k in ('playlist_id', 'playlistId', 'id'):
        if qs.get(k):
            pid = qs[k][0]
            break
    if not pid:
        m_id = re.search(r'/(?:playlist|share/playlist)/([A-Za-z0-9_-]+)', final_url)
        if m_id:
            pid = m_id.group(1)
    m = re.search(r'_ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>', html, re.S)
    if not m:
        raise MusicOpsError('汽水歌单页面未返回公开曲目数据（可能为私密歌单或链接已失效）')
    data = json.loads(m.group(1))
    tracks = []
    name = ''

    def walk(obj):
        nonlocal name
        if isinstance(obj, dict):
            if not name and isinstance(obj.get('playlist'), dict) and obj['playlist'].get('title'):
                name = str(obj['playlist']['title'])
            if isinstance(obj.get('track'), dict):
                t = obj['track']
                title = str(t.get('name') or t.get('title') or '').strip()
                arts = t.get('artists') or []
                artist = ' / '.join(str(a.get('name') or '') for a in arts if isinstance(a, dict) and a.get('name'))
                if title:
                    tracks.append((artist or 'Unknown', title))
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for it in obj:
                walk(it)

    walk(data)
    # 去重保序
    seen = set()
    uniq = []
    for a, t in tracks:
        key = (a.lower(), t.lower())
        if key not in seen:
            seen.add(key)
            uniq.append(f'{a} - {t}')
    if not uniq:
        raise MusicOpsError('未能从汽水歌单页面解析到曲目，请确认歌单已设为公开')
    return {
        'name': name or f'汽水歌单-{pid or int(time.time())}',
        'playlist_id': pid,
        'lines': uniq,
    }


def _load_album_subs():
    if not ALBUM_SUBS_FILE.exists():
        return []
    try:
        return json.loads(ALBUM_SUBS_FILE.read_text(encoding='utf-8'))
    except Exception:
        return []


def _save_album_subs(rows):
    ALBUM_SUBS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ALBUM_SUBS_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')



def _load_mb_artist_subs():
    if not ARTIST_MB_SUBS_FILE.exists():
        return []
    try:
        return json.loads(ARTIST_MB_SUBS_FILE.read_text(encoding='utf-8'))
    except Exception:
        return []


def _save_mb_artist_subs(rows):
    ARTIST_MB_SUBS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARTIST_MB_SUBS_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')


def _mb_get(path, params):
    url = 'https://musicbrainz.org/ws/2/' + path + '?' + urllib.parse.urlencode({**params, 'fmt': 'json'})
    req = urllib.request.Request(url, headers={'User-Agent': 'MusicOpsBot/1.0 (https://github.com/wsdbb72/MusicOps)'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode('utf-8', 'replace'))


def _itunes_countries_for(text: str):
    """按语种选择海外无审查 iTunes 区域：日文用 JP+US，中文用 TW+HK+US（绕过大陆平台屏蔽），其余 US。"""
    s = text or ''
    if re.search(r'[\u3040-\u30ff]', s):
        return ['JP', 'US']
    if re.search(r'[\u4e00-\u9fff]', s):
        return ['TW', 'HK', 'US']
    return ['US']


def _fetch_itunes_artist_releases(artist_name: str = '', itunes_artist_id: str = ''):
    """从海外 iTunes（港台/日/美区）补充拉取歌手专辑/EP/单曲，避免被大陆音乐软件屏蔽导致漏歌。"""
    out = []
    seen = set()
    countries = _itunes_countries_for(artist_name or '中文') if not itunes_artist_id else ['TW', 'HK', 'US']
    for ccode in countries[:2]:
        try:
            if itunes_artist_id:
                url = f'https://itunes.apple.com/lookup?id={urllib.parse.quote(itunes_artist_id)}&entity=album&country={ccode}&limit=40'
            else:
                params = urllib.parse.urlencode({'term': artist_name, 'entity': 'album', 'country': ccode, 'limit': '25'})
                url = 'https://itunes.apple.com/search?' + params
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for it in (data.get('results') or []):
                if it.get('wrapperType') != 'collection':
                    continue
                aname = str(it.get('artistName') or '').strip()
                if artist_name and not itunes_artist_id:
                    # 仅保留真正匹配该歌手名（忽略简繁/大小写偏差时靠包含或前两字校验）
                    if aname.lower() != artist_name.lower() and artist_name[:2] not in aname and aname[:2] not in artist_name:
                        continue
                title = str(it.get('collectionName') or '').strip()
                if not title:
                    continue
                key = title.lower()
                if key in seen:
                    continue
                seen.add(key)
                yr = str(it.get('releaseDate') or '')[:4]
                ptype = 'Single' if 'single' in title.lower() else ('EP' if ' - ep' in title.lower() else 'Album')
                out.append({'rgid': f"itunes-{it.get('collectionId','')}", 'title': title, 'year': yr, 'type': ptype})
        except Exception:
            continue
    return out


def fetch_mb_artist_discography(mbid: str, artist_name: str = ''):
    """拉取歌手权威发行目录：优先 MusicBrainz Album/EP；若不足 3 张自动补齐 Single 及海外 iTunes 港台区发行。"""
    if str(mbid).startswith('itunes-artist:'):
        aid = str(mbid).split(':', 1)[1]
        out = _fetch_itunes_artist_releases(artist_name=artist_name, itunes_artist_id=aid)
        out.sort(key=lambda x: (x['year'] or '9999', x['title'].lower()))
        return out

    bad_sec = {'Compilation', 'DJ-mix', 'Mixtape/Street', 'Remix', 'Interview', 'Spokenword', 'Live', 'Audio drama', 'Audiobook'}
    out = []
    seen = set()

    def _collect(rtypes: str):
        try:
            data = _mb_get('release-group', {'artist': mbid, 'type': rtypes, 'limit': '100'})
        except Exception:
            return
        for g in (data.get('release-groups') or []):
            sec = set(g.get('secondary-types') or [])
            if sec & bad_sec:
                continue
            title = str(g.get('title') or '').strip()
            year = str(g.get('first-release-date') or '')[:4]
            rgid = str(g.get('id') or '').strip()
            ptype = str(g.get('primary-type') or 'Album')
            key = title.lower()
            if not title or key in seen:
                continue
            seen.add(key)
            out.append({'rgid': rgid, 'title': title, 'year': year, 'type': ptype})

    _collect('album|ep')
    # 若正规专辑/EP 不足 3 张（例如网络/独立/被封禁歌手以单曲为主），自动补充 Single + 海外 iTunes 港台区发行
    if len(out) < 3:
        _collect('single')
        if artist_name:
            for it in _fetch_itunes_artist_releases(artist_name=artist_name):
                key = it['title'].lower()
                if key not in seen:
                    seen.add(key)
                    out.append(it)
    out.sort(key=lambda x: (x['year'] or '9999', x['title'].lower()))
    return out

def list_subscriptions():
    body = _v1('/v1/subscriptions', timeout=20)
    rows = list(body.get('subscriptions') or [])
    for alb in _load_album_subs():
        rows.append({
            'playlist_id': alb.get('id', ''),
            'name': f"{alb.get('artist', '')} - {alb.get('album', '')}" + (f" ({alb.get('year')})" if alb.get('year') else ''),
            'artist_id': '',
            'album_sub': True,
            'platform': 'album',
            'interval_hours': alb.get('interval_hours', 24),
            'paused': bool(alb.get('paused')),
            'last_result': alb.get('last_result', '已入库/追踪中'),
        })
    for art in _load_mb_artist_subs():
        rows.append({
            'playlist_id': art.get('id', ''),
            'name': art.get('name', ''),
            'artist_id': art.get('mbid', ''),
            'platform': 'musicbrainz',
            'interval_hours': art.get('interval_hours', 24),
            'paused': bool(art.get('paused')),
            'last_result': art.get('last_result', ''),
        })
    return rows



def _fetch_deezer_playlist(url: str):
    m = re.search(r'/playlist/(\d+)', url)
    if not m:
        raise MusicOpsError('未能从 Deezer 链接提取歌单 ID')
    pid = m.group(1)
    req = urllib.request.Request(f'https://api.deezer.com/playlist/{pid}', headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode('utf-8', 'replace'))
    if data.get('error'):
        raise MusicOpsError(f"Deezer 接口错误：{data['error'].get('message', '无法读取')}")
    name = str(data.get('title') or f'Deezer-{pid}')
    tracks = (data.get('tracks') or {}).get('data') or []
    lines = []
    for t in tracks:
        title = str(t.get('title') or '').strip()
        artist = str((t.get('artist') or {}).get('name') or 'Unknown').strip()
        if title:
            lines.append(f'{artist} - {title}')
    if not lines:
        raise MusicOpsError('Deezer 歌单为空或未公开')
    return {'name': name, 'playlist_id': f'deezer-{pid}', 'lines': lines}


def _fetch_qobuz_playlist(url: str):
    m = re.search(r'/playlist/(\d+)', url)
    if not m:
        raise MusicOpsError('未能从 Qobuz 链接提取歌单 ID')
    pid = m.group(1)
    open_url = f'https://open.qobuz.com/playlist/{pid}'
    req = urllib.request.Request(open_url, headers={'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.9'})
    with urllib.request.urlopen(req, timeout=20) as resp:
        html_txt = resp.read().decode('utf-8', 'replace')
    name = f'Qobuz-{pid}'
    m_t = re.search(r'<title>([^<]+)</title>', html_txt, re.I)
    if m_t:
        name = m_t.group(1).split('|')[0].strip() or name
    lines = []
    for m_ld in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_txt, re.S | re.I):
        try:
            obj = json.loads(m_ld.group(1))
        except Exception:
            continue
        items = obj if isinstance(obj, list) else [obj]
        for it in items:
            if not isinstance(it, dict):
                continue
            if it.get('name') and it.get('@type') in ('MusicPlaylist', 'MusicAlbum'):
                name = str(it['name']).strip() or name
            for tr in (it.get('track') or []):
                if not isinstance(tr, dict):
                    continue
                title = str(tr.get('name') or '').strip()
                by = tr.get('byArtist') or {}
                artist = str(by.get('name') if isinstance(by, dict) else (by[0].get('name') if isinstance(by, list) and by and isinstance(by[0], dict) else '') or 'Unknown').strip()
                if title:
                    lines.append(f'{artist} - {title}')
    if not lines:
        raise MusicOpsError('Qobuz 歌单页面未返回公开曲目（可能为私密歌单）')
    return {'name': name, 'playlist_id': f'qobuz-{pid}', 'lines': lines}


def _save_and_enqueue_lines(name: str, lines: list, plat: str, subscribe: bool, interval_hours: int):
    saved = _v1('/v1/playlists', {
        'name': name,
        'content': '\n'.join(lines),
        'text_order': 'artist-title',
    }, timeout=60)
    pl = saved.get('playlist') or {}
    pid = pl.get('id') or ''
    enq = _v1('/v1/playlists/enqueue', {'job_id': pid, 'album_completion': bool(complete_album)}, timeout=120) if pid else {}
    if subscribe and pid:
        try:
            _v1('/v1/subscriptions', {'playlist_id': pid, 'interval_hours': interval_hours, 'include_existing': False}, timeout=30)
        except MusicOpsError:
            pass
    return {
        'playlist_id': pid,
        'platform': plat,
        'name': pl.get('name') or name,
        'track_count': len(lines),
        'queued': enq.get('queued') or len(lines),
        'subscribed': bool(subscribe),
    }

def process_playlist(url_or_id: str, subscribe: bool = True, platform: str = '', interval_hours: int = 6, complete_album: bool = False):
    raw = extract_url(url_or_id)
    if not raw:
        raise MusicOpsError('请提供歌单链接或 ID')
    expanded = expand_short_url(raw)
    plat = platform or detect_platform(expanded)
    if plat == 'deezer':
        fb = _fetch_deezer_playlist(expanded)
        return _save_and_enqueue_lines(fb['name'], fb['lines'], 'deezer', subscribe, interval_hours)
    if plat == 'qobuz':
        fb = _fetch_qobuz_playlist(expanded)
        return _save_and_enqueue_lines(fb['name'], fb['lines'], 'qobuz', subscribe, interval_hours)
    try:
        body = _v1('/v1/playlists/fetch', {
            'platform': plat,
            'playlist_id': expanded,
            'save': True,
            'subscribe': bool(subscribe),
            'enqueue': True,
            'mode': 'all',
        }, timeout=120)
    except MusicOpsError:
        if plat != 'qishui':
            raise
        # 汽水音乐 HTML _ROUTER_DATA 兜底：保存为歌单并触发入库
        fb = _fetch_qishui_fallback(expanded)
        saved = _v1('/v1/playlists', {
            'name': fb['name'],
            'content': '\n'.join(fb['lines']),
            'text_order': 'artist-title',
        }, timeout=60)
        pl = saved.get('playlist') or {}
        pid = pl.get('id') or ''
        enq = _v1('/v1/playlists/enqueue', {'job_id': pid, 'album_completion': bool(complete_album)}, timeout=120) if pid else {}
        if subscribe and pid:
            try:
                _v1('/v1/subscriptions', {'playlist_id': pid, 'interval_hours': interval_hours, 'include_existing': False}, timeout=30)
            except MusicOpsError:
                pass
        return {
            'playlist_id': pid,
            'platform': 'qishui',
            'name': pl.get('name') or fb['name'],
            'track_count': len(fb['lines']),
            'queued': enq.get('queued') or len(fb['lines']),
            'subscribed': bool(subscribe),
        }

    playlist_id = body.get('id') or body.get('playlist_id') or ''
    if not playlist_id and isinstance(body.get('playlist'), dict):
        playlist_id = body['playlist'].get('id') or ''
    check_res = None
    if subscribe and playlist_id:
        threading.Thread(target=lambda pid=playlist_id: _safe_check(pid), daemon=True).start()
    return {
        'playlist_id': playlist_id,
        'platform': plat,
        'name': body.get('name') or (body.get('playlist') or {}).get('name') or playlist_id or raw,
        'track_count': body.get('track_count') or body.get('count') or 0,
        'queued': body.get('queued') or (check_res or {}).get('queued') or 0,
        'subscribed': bool(subscribe),
    }


def subscribe_playlist(url_or_id: str, platform: str = '', interval_hours: int = 6):
    return process_playlist(url_or_id, subscribe=True, platform=platform, interval_hours=interval_hours)


def search_artists(query: str, limit: int = 6):
    """海外无审查歌手搜索：MusicBrainz（支持简繁别名）+ iTunes 港台/日/美区，彻底绕开大陆平台屏蔽。"""
    raw = (query or '').strip()
    if not raw:
        return []
    out = []
    seen = set()

    # 1. MusicBrainz（不用死板引号，允许简繁与别名命中）
    try:
        data = _mb_get('artist', {'query': raw, 'limit': str(limit)})
        for a in (data.get('artists') or [])[:limit]:
            aid = str(a.get('id') or '').strip()
            name = str(a.get('name') or '').strip()
            if not aid or not name:
                continue
            key = ('mb', aid)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                'id': aid,
                'name': name,
                'country': str(a.get('country') or ''),
                'disambiguation': str(a.get('disambiguation') or ''),
                'album_size': 0,
                'source': 'musicbrainz',
            })
    except Exception:
        pass

    # 2. 海外 iTunes（中文自动查 TW/HK 港台区，收录被大陆屏蔽的华语独立歌手如陈一发儿）
    for ccode in _itunes_countries_for(raw)[:2]:
        try:
            params = urllib.parse.urlencode({'term': raw, 'entity': 'musicArtist', 'country': ccode, 'limit': '5'})
            req = urllib.request.Request('https://itunes.apple.com/search?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for a in (data.get('results') or []):
                aid = str(a.get('artistId') or '').strip()
                name = str(a.get('artistName') or '').strip()
                if not aid or not name:
                    continue
                if any(x['name'].lower() == name.lower() and x['source'] == 'itunes' for x in out):
                    continue
                out.append({
                    'id': f'itunes-artist:{aid}',
                    'name': name,
                    'country': ccode,
                    'disambiguation': str(a.get('primaryGenreName') or f'Apple Music {ccode}'),
                    'album_size': 0,
                    'source': 'itunes',
                })
        except Exception:
            continue

    return out[:limit]

def process_artist(artist_input: str, subscribe: bool = True, interval_hours: int = 24, display_name: str = ''):
    raw = (artist_input or '').strip()
    if not raw:
        raise MusicOpsError('请提供歌手名称或链接')
    is_mbid = bool(re.fullmatch(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', raw)) or raw.startswith('itunes-artist:')
    if not is_mbid and not re.fullmatch(r'\d{2,15}', raw) and 'music.163.com' not in raw.lower():
        cands = search_artists(raw, limit=5)
        if not cands:
            raise MusicOpsError(f'未找到歌手「{raw}」')
        raw = cands[0]['id']
        display_name = display_name or cands[0]['name']
        is_mbid = (cands[0].get('source') in ('musicbrainz', 'itunes'))

    if is_mbid:
        art_name = display_name
        if not art_name:
            try:
                info = _mb_get('artist/' + raw, {})
                art_name = str(info.get('name') or raw)
            except Exception:
                art_name = raw
        albums = fetch_mb_artist_discography(raw, artist_name=art_name)
        if not albums:
            trks = search_tracks(art_name, limit=8)
            seen_a = set()
            for tr in trks:
                alb_t = (tr.get('album') or tr.get('title') or '').strip()
                if alb_t and alb_t.lower() not in seen_a:
                    seen_a.add(alb_t.lower())
                    albums.append({'rgid': '', 'title': alb_t, 'year': tr.get('year') or '', 'type': 'Single'})
        if not albums:
            raise MusicOpsError(f'暂未在海外目录找到歌手「{art_name}」的发行记录')
        queued = 0
        seen_rgids = []
        for alb in albums:
            try:
                process_album(art_name, alb['title'], alb['year'], '', subscribe=False)
                queued += 1
                if alb['rgid']:
                    seen_rgids.append(alb['rgid'])
            except Exception:
                continue
        sub_id = 'mbartist-' + hashlib.sha1(raw.encode()).hexdigest()[:12]
        if subscribe:
            rows = _load_mb_artist_subs()
            rows = [r for r in rows if r.get('id') != sub_id]
            rows.append({
                'id': sub_id,
                'mbid': raw,
                'name': art_name,
                'interval_hours': max(6, min(168, int(interval_hours or 24))),
                'paused': False,
                'seen_rgids': seen_rgids,
                'last_result': f'MusicBrainz 正规专辑/EP 共 {len(albums)} 张，已入队 {queued} 张',
            })
            _save_mb_artist_subs(rows)
        return {
            'playlist_id': sub_id if subscribe else ('once-' + sub_id),
            'artist_id': raw,
            'name': art_name,
            'track_count': len(albums),
            'queued': queued,
            'subscribed': bool(subscribe),
            'source': 'musicbrainz',
            'albums': [f"{a['title']} ({a['year']})" if a['year'] else a['title'] for a in albums[:10]],
        }

    if not subscribe:
        job_id = 'tg-artist-' + hashlib.sha1(f'{raw}:{time.time()}'.encode()).hexdigest()[:10]
        _v1('/v1/search', {'job_id': job_id, 'batch_id': job_id, 'scene': 'upgrade', 'query': display_name or raw, 'expected_artist': display_name or raw, 'expected_title': display_name or raw, 'synthetic': False}, timeout=60)
        return {'playlist_id': job_id, 'artist_id': raw, 'name': display_name or raw, 'queued': 1, 'subscribed': False}
    body = _v1('/v1/subscriptions', {'artist': raw, 'interval_hours': max(1, min(168, int(interval_hours or 12))), 'include_existing': True}, timeout=60)
    sub = body.get('subscription') or {}
    pid = sub.get('playlist_id') or ''
    if pid:
        threading.Thread(target=lambda p=pid: _safe_check(p), daemon=True).start()
    return {'playlist_id': pid, 'artist_id': sub.get('artist_id') or raw, 'name': sub.get('name') or display_name or raw, 'queued': 0, 'subscribed': True}

def subscribe_artist(artist_input: str, interval_hours: int = 12):
    return process_artist(artist_input, subscribe=True, interval_hours=interval_hours)


def search_albums(artist: str, album: str, year: str = '', limit: int = 6):
    """多源（iTunes 优先 + Deezer + MusicBrainz）搜索专辑发行候选，支持“歌手 专辑”自然空格输入。"""
    artist = (artist or '').strip()
    album = (album or '').strip()
    year = (year or '').strip()
    # 自动拆分「歌手 - 专辑」格式，确保 MusicBrainz 与去重能准确拿到 artist 与 album
    if not artist and album:
        m_sep = re.split(r'\s+[-—–]\s+', album, maxsplit=1)
        if len(m_sep) == 2 and m_sep[0].strip() and m_sep[1].strip():
            artist, album = m_sep[0].strip(), m_sep[1].strip()
    full_q = ' '.join(x for x in (artist, album, year) if x).strip()
    if not full_q:
        return []

    import unicodedata
    seen_map = {}
    out = []

    def _norm(s: str) -> str:
        s = unicodedata.normalize('NFKC', (s or '')).lower().strip()
        return re.sub(r'\s+', ' ', s)

    def _add(mbid, art_name, title, yr, tcount=0, country=''):
        art_name = (art_name or artist or '').strip()
        title = (title or '').strip()
        yr = str(yr or '')[:4]
        tcount = int(tcount or 0)
        if not title:
            return
        if year and re.fullmatch(r'\d{4}', year) and yr and yr != year:
            return
        # 按「规范化艺人 + 规范化专辑名 + 曲目数」合并不同地区的同内容版本；
        # 曲目数不同（如普通版 vs 豪华版）则保留给用户区分选择。
        # 若用户已指定歌手，按「规范化专辑名 + 年份 + 曲目数」合并罗马音/外文别名与跨地区同内容版本
        key = (_norm(title), yr, tcount) if artist else (_norm(art_name), _norm(title), tcount)
        item = {
            'mbid': str(mbid or ''),
            'artist': art_name,
            'album': title,
            'year': yr,
            'track_count': tcount,
            'country': str(country or ''),
        }
        if key in seen_map:
            idx = seen_map[key]
            prev = out[idx]
            # 优先保留：与用户输入歌手原文更一致 > 有准确年份
            exact_new = artist and _norm(art_name) == _norm(artist)
            exact_old = artist and _norm(prev.get('artist', '')) == _norm(artist)
            if (exact_new and not exact_old) or (yr and not prev.get('year') and not exact_old):
                out[idx] = item
            return
        seen_map[key] = len(out)
        out.append(item)

    # 1. iTunes Search API 优先（含日文假名自动查 JP 区，避免只出 USA 罗马音版）
    itunes_countries = _itunes_countries_for(full_q)
    for ccode in itunes_countries:
        try:
            params = urllib.parse.urlencode({'term': full_q, 'entity': 'album', 'limit': '8', 'country': ccode})
            req = urllib.request.Request('https://itunes.apple.com/search?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for item in (data.get('results') or []):
                _add(f"itunes-{item.get('collectionId','')}", item.get('artistName'), item.get('collectionName'), item.get('releaseDate'), item.get('trackCount'), item.get('country'))
        except Exception:
            pass

    # 2. Deezer Search API 补充
    if len(out) < limit:
        try:
            params = urllib.parse.urlencode({'q': full_q, 'limit': '8'})
            req = urllib.request.Request('https://api.deezer.com/search/album?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for item in (data.get('data') or [])[:limit]:
                did = item.get('id', '')
                yr = ''
                if did:
                    try:
                        dreq = urllib.request.Request(f'https://api.deezer.com/album/{did}', headers={'User-Agent': UA})
                        with urllib.request.urlopen(dreq, timeout=4) as dresp:
                            dd = json.loads(dresp.read().decode('utf-8', 'replace'))
                            yr = str(dd.get('release_date') or '')[:4]
                    except Exception:
                        pass
                _add(f"deezer-{did}", (item.get('artist') or {}).get('name'), item.get('title'), yr, item.get('nb_tracks'), '')
        except Exception:
            pass

    # 3. MusicBrainz 补充（始终查询以保留日/中区原版与初回限定版）
    if True:
        parts = []
        if artist and album:
            parts.append(f'release:"{album}"')
            parts.append(f'artist:"{artist}"')
        else:
            parts.append(full_q)
        if year and re.fullmatch(r'\d{4}', year):
            parts.append(f'date:{year}*')
        try:
            params = urllib.parse.urlencode({'query': ' AND '.join(parts), 'fmt': 'json', 'limit': '8'})
            req = urllib.request.Request(
                'https://musicbrainz.org/ws/2/release/?' + params,
                headers={'User-Agent': 'MusicOpsBot/1.0 (https://github.com/wsdbb72/MusicOps)'},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for rel in (data.get('releases') or []):
                credits = rel.get('artist-credit') or []
                art_name = ''.join(
                    (c.get('name') or (c.get('artist') or {}).get('name') or '') + (c.get('joinphrase') or '')
                    for c in credits if isinstance(c, dict)
                ).strip()
                _add(rel.get('id'), art_name, rel.get('title'), rel.get('date'), rel.get('track-count'), rel.get('country'))
        except Exception:
            pass

    # 优先排序：歌手名与用户输入原文一致 > 非纯罗马音 > 有准确年份 > 曲目数多
    if artist:
        na = _norm(artist)
        out.sort(key=lambda x: (
            0 if _norm(x.get('artist', '')) == na else 1,
            0 if x.get('year') else 1,
            -int(x.get('track_count') or 0),
        ))
    return out[:limit]

def process_album(artist: str, album: str, year: str = '', mbid: str = '', subscribe: bool = False):
    artist = (artist or '').strip()
    album = (album or '').strip()
    year = (year or '').strip()
    if not album:
        raise MusicOpsError('请提供专辑名称')
    query = f'{artist} {album}'.strip()
    job_id = 'tg-album-' + hashlib.sha1(f'{artist}:{album}:{year}:{time.time()}'.encode()).hexdigest()[:10]
    payload = {
        'job_id': job_id,
        'batch_id': job_id,
        'scene': 'upgrade',
        'query': query,
        'expected_artist': artist,
        'expected_title': album,
        'synthetic': False,
    }
    payload['identity'] = {
        'evidence_id': 'tg-mb-' + job_id,
        'kind': 'catalog',
        'source': 'musicbrainz',
        'subject_id': mbid or '',
        'tracklist_verified': False,
        'identity_confirmed': False,
        'payload': year or '',
    }
    _v1('/v1/search', payload, timeout=60)
    sub_id = ''
    if subscribe:
        rows = _load_album_subs()
        sub_id = 'album-' + hashlib.sha1(f'{artist.lower()}:{album.lower()}:{year}'.encode()).hexdigest()[:10]
        if not any(r.get('id') == sub_id for r in rows):
            rows.append({
                'id': sub_id,
                'artist': artist,
                'album': album,
                'year': year,
                'mbid': mbid,
                'interval_hours': 24,
                'paused': False,
                'last_job_id': job_id,
                'last_result': f'已提交任务 {job_id}',
            })
            _save_album_subs(rows)
    return {
        'playlist_id': sub_id or job_id,
        'name': f'{artist} - {album}' + (f' ({year})' if year else ''),
        'queued': 1,
        'subscribed': bool(subscribe),
    }


def check_subscription(playlist_id: str):
    pid = str(playlist_id).strip()
    if pid.startswith('mbartist-'):
        rows = _load_mb_artist_subs()
        for r in rows:
            if r.get('id') == pid:
                seen_set = set(r.get('seen_rgids') or [])
                albums = fetch_mb_artist_discography(r['mbid'])
                added_n = 0
                for alb in albums:
                    if alb['rgid'] and alb['rgid'] in seen_set:
                        continue
                    try:
                        process_album(r['name'], alb['title'], alb['year'], '', subscribe=False)
                        added_n += 1
                        if alb['rgid']:
                            seen_set.add(alb['rgid'])
                    except Exception:
                        continue
                r['seen_rgids'] = list(seen_set)
                r['last_result'] = f'已核查 MusicBrainz（正规共 {len(albums)} 张，新增入队 {added_n} 张）'
                _save_mb_artist_subs(rows)
                return {'ok': True, 'queued': added_n}
        raise MusicOpsError('未找到该歌手订阅')
    if pid.startswith('mbartist-'):
        rows = _load_mb_artist_subs()
        _save_mb_artist_subs([r for r in rows if r.get('id') != pid])
        return {'ok': True}
    if pid.startswith('album-'):
        rows = _load_album_subs()
        for r in rows:
            if r.get('id') == pid:
                res = process_album(r.get('artist', ''), r.get('album', ''), r.get('year', ''), r.get('mbid', ''), subscribe=False)
                r['last_result'] = f"已重新检查入库（{res['playlist_id']}）"
                _save_album_subs(rows)
                return {'ok': True, 'queued': 1}
        raise MusicOpsError('未找到该专辑订阅')
    return _v1('/v1/subscriptions/check', {'playlist_id': pid}, timeout=120)


def delete_subscription(playlist_id: str):
    pid = str(playlist_id).strip()
    if pid.startswith('album-'):
        rows = _load_album_subs()
        new_rows = [r for r in rows if r.get('id') != pid]
        _save_album_subs(new_rows)
        return {'ok': True}
    return _v1('/v1/subscriptions/delete', {'playlist_id': pid}, timeout=30)


def resolve_playlist(url, platform='auto', poll_seconds=240):
    """兼容旧 playlist_import 调用：使用 Go 核心 /v1/playlists/fetch 解析歌单。"""
    expanded = expand_short_url(url)
    plat = detect_platform(expanded) if platform in ('', 'auto', None) else platform
    body = _v1('/v1/playlists/fetch', {
        'platform': plat,
        'playlist_id': expanded,
        'save': True,
        'subscribe': False,
        'enqueue': False,
    }, timeout=min(180, poll_seconds))
    tracks = body.get('tracks') or []
    targets = []
    for t in tracks:
        targets.append({
            'title': t.get('title') or '',
            'artist': t.get('artist') or '',
            'album': t.get('album') or '',
            'duration': t.get('duration') or 0,
        })
    return {
        'state': 'completed',
        'complete': True,
        'reason': '',
        'track_count': body.get('track_count') or len(targets),
        'name': body.get('name') or '',
        'playlist_id': body.get('id') or body.get('playlist_id') or '',
        'targets': targets,
    }


def submit_workflow(target_ids, prefer_24bit=False, prefer_full_album=False):
    raise MusicOpsError('请使用 /sub 命令触发 MusicOps 自动入库或订阅')

def _safe_check(pid):
    try:
        check_subscription(pid)
    except Exception:
        pass


ADMIN_TG_ID = int(os.environ.get('ADMIN_TG_ID', '0'))
SUB_OWNERS_FILE = Path('/opt/navidrome-plex/state/sub-owners.json')


def _load_sub_owners():
    if not SUB_OWNERS_FILE.exists():
        return {}
    try:
        return json.loads(SUB_OWNERS_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _save_sub_owners(mapping):
    SUB_OWNERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SUB_OWNERS_FILE.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding='utf-8')


def record_sub_owner(pid: str, tg_id: int):
    if not pid or not tg_id:
        return
    m = _load_sub_owners()
    m[str(pid)] = int(tg_id)
    _save_sub_owners(m)


def list_subscriptions_for_user(tg_id: int):
    rows = list_subscriptions()
    if int(tg_id or 0) == ADMIN_TG_ID:
        return rows
    owners = _load_sub_owners()
    return [r for r in rows if int(owners.get(str(r.get('playlist_id', '')), 0)) == int(tg_id)]


def can_manage_sub(tg_id: int, pid: str) -> bool:
    if int(tg_id or 0) == ADMIN_TG_ID:
        return True
    owners = _load_sub_owners()
    return int(owners.get(str(pid), 0)) == int(tg_id)


def _fetch_html_meta(url: str):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'})
    with urllib.request.urlopen(req, timeout=15) as r:
        html_txt = r.read().decode('utf-8', 'replace')
    og_t = ''
    og_d = ''
    m1 = re.search(r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)["']""", html_txt, re.I)
    if m1:
        og_t = m1.group(1).strip()
    m2 = re.search(r"""<meta[^>]+property=["']og:description["'][^>]+content=["']([^"']+)["']""", html_txt, re.I)
    if m2:
        og_d = m2.group(1).strip()
    if not og_t:
        mt = re.search(r'<title[^>]*>([^<]+)</title>', html_txt, re.I)
        if mt:
            og_t = mt.group(1).strip()
    return og_t, og_d


def detect_url_kind(url: str) -> str:
    low = (url or '').lower()
    if any(k in low for k in ('/playlist', 'playlist_id=', 'playlist?id=', '/songlist/', '/special/single/', 'list=pl', 'disstid=')):
        return 'playlist'
    if any(k in low for k in ('/album/', '/album?', 'albumdetail', 'album_id=')):
        return 'album'
    if any(k in low for k in ('/track/', '/song?', '/song/', 'songdetail', 'track_id=', 'watch?v=', 'youtu.be/')):
        return 'track'
    return 'playlist'


def _resolve_album_or_track_url(url: str, kind: str, plat: str):
    """解析各平台专辑/单曲链接，返回 (artist, title, year)。"""
    artist, title, year = '', '', ''
    if plat == 'deezer':
        m = re.search(r'/(album|track)/(\d+)', url)
        if m:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(f'https://api.deezer.com/{m.group(1)}/{m.group(2)}', headers={'User-Agent': UA}), timeout=12).read().decode('utf-8', 'replace'))
            title = str(d.get('title') or '').strip()
            artist = str((d.get('artist') or {}).get('name') or '').strip()
            year = str(d.get('release_date') or '')[:4]
            if title:
                return artist, title, year
    elif plat == 'applemusic':
        ids = re.findall(r'(\d{6,15})', url)
        if ids:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(f'https://itunes.apple.com/lookup?id={ids[-1]}', headers={'User-Agent': UA}), timeout=12).read().decode('utf-8', 'replace'))
            res = (d.get('results') or [{}])[0]
            artist = str(res.get('artistName') or '').strip()
            title = str(res.get('trackName') if kind == 'track' else (res.get('collectionName') or res.get('trackName')) or '').strip()
            year = str(res.get('releaseDate') or '')[:4]
            if title:
                return artist, title, year
    elif plat == 'netease':
        m = re.search(r'id=(\d+)', url)
        if m:
            nid = m.group(1)
            if kind == 'album':
                d = json.loads(urllib.request.urlopen(urllib.request.Request(f'https://music.163.com/api/v1/album/{nid}', headers={'User-Agent': UA, 'Referer': 'https://music.163.com/'}), timeout=12).read().decode('utf-8', 'replace'))
                alb = d.get('album') or {}
                title = str(alb.get('name') or '').strip()
                artist = str((alb.get('artist') or {}).get('name') or '').strip()
                pub = int(alb.get('publishTime') or 0)
                year = time.strftime('%Y', time.gmtime(pub / 1000)) if pub > 0 else ''
            else:
                d = json.loads(urllib.request.urlopen(urllib.request.Request(f'https://music.163.com/api/song/detail/?ids=[{nid}]', headers={'User-Agent': UA, 'Referer': 'https://music.163.com/'}), timeout=12).read().decode('utf-8', 'replace'))
                s = (d.get('songs') or [{}])[0]
                title = str(s.get('name') or '').strip()
                arts = s.get('artists') or []
                artist = str(arts[0].get('name') if arts else '').strip()
            if title:
                return artist, title, year
    elif plat == 'spotify':
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request('https://open.spotify.com/oembed?' + urllib.parse.urlencode({'url': url}), headers={'User-Agent': UA}), timeout=12).read().decode('utf-8', 'replace'))
            title = str(d.get('title') or '').strip()
            og_t, og_d = _fetch_html_meta(url)
            if ' · ' in og_d:
                artist = og_d.split(' · ')[0].strip()
            if title:
                return artist, title, year
        except Exception:
            pass
    elif plat == 'qobuz':
        # 优先尝试 MusicOps 本地已保存的 Qobuz 鉴权或从公开 oEmbed/网页解析
        m = re.search(r'/(album|track)/([A-Za-z0-9_-]+)', url)
        if m:
            qtype, qid = m.group(1), m.group(2)
            try:
                # 借用 MusicOps 内置 /v1/sources/lookup 或直接给 MusicOps 按 Qobuz ID/URL 检索
                og_t, og_d = _fetch_html_meta(url)
                if og_t and og_t.lower() != 'open qobuz':
                    title = og_t
            except Exception:
                pass
            if not title:
                # 直接用 Qobuz album/track ID 作为检索关键词交给 MusicOps（MusicOps Qobuz 最高优先级支持精确匹配）
                return '', qid, ''
    # 通用 HTML OG 兜底（覆盖 QQ / 汽水 / 酷狗 / 酷我 / YouTube 等）
    try:
        og_t, og_d = _fetch_html_meta(url)
        if og_t:
            clean_t = re.sub(r'\s*[-|_·]\s*(QQ音乐|网易云音乐|汽水音乐|酷狗音乐|酷我音乐|Spotify|Apple Music|YouTube.*|Qobuz).*$', '', og_t, flags=re.I).strip()
            for sep in (' - ', ' — ', ' – ', ' by '):
                if sep in clean_t:
                    p1, p2 = clean_t.split(sep, 1)
                    return p2.strip() if sep == ' by ' else p1.strip(), p1.strip() if sep == ' by ' else p2.strip(), year
            return artist, clean_t, year
    except Exception:
        pass
    raise MusicOpsError(f'未能从该 {plat} 链接解析出专辑或歌曲信息，请直接发送「歌手名 - 专辑名」')


def process_media_url(raw_url: str, subscribe: bool = True, tg_id: int = 0, complete_album: bool = False):
    url = expand_short_url(extract_url(raw_url))
    plat = detect_platform(url)
    kind = detect_url_kind(url)
    if kind == 'playlist':
        res = process_playlist(url, subscribe=subscribe, platform=plat)
        if subscribe and res.get('playlist_id'):
            record_sub_owner(res['playlist_id'], tg_id)
        res['media_kind'] = 'playlist'
        return res
    artist, title, year = _resolve_album_or_track_url(url, kind, plat)
    if kind == 'album':
        res = process_album(artist, title, year, '', subscribe=subscribe)
        if subscribe and res.get('playlist_id'):
            record_sub_owner(res['playlist_id'], tg_id)
        res['media_kind'] = 'album'
        return res
    # 单曲链接：单次入库（不订阅）
    job_id = 'tg-trk-' + hashlib.sha1(f'{artist}:{title}:{time.time()}'.encode()).hexdigest()[:10]
    query = f'{artist} {title}'.strip()
    _v1('/v1/search', {
        'job_id': job_id,
        'batch_id': job_id,
        'scene': 'upgrade',
        'query': query,
        'expected_artist': artist,
        'expected_title': title,
        'identity': {
            'evidence_id': 'tg-trk-' + job_id,
            'kind': 'catalog',
            'source': 'musicbrainz',
            'subject_id': '',
            'tracklist_verified': False,
            'identity_confirmed': False,
            'payload': url,
        },
        'synthetic': False,
    }, timeout=60)
    return {
        'playlist_id': job_id,
        'name': f'{artist} - {title}' if artist else title,
        'queued': 1,
        'subscribed': False,
        'media_kind': 'track',
    }


def check_all_subscriptions_for_user(tg_id: int) -> dict:
    """后台异步一键刷新当前用户有权限的全部订阅（管理员刷新全部）。"""
    import threading
    items = list_subscriptions_for_user(tg_id)
    pids = [str(it.get('playlist_id') or '') for it in items if it.get('playlist_id')]
    def _worker():
        for pid in pids:
            try:
                check_subscription(pid)
            except Exception:
                pass
    if pids:
        threading.Thread(target=_worker, daemon=True).start()
    return {'ok': True, 'count': len(pids)}


def search_tracks(query: str, limit: int = 6):
    """海外多区（iTunes 港台/日/美区 + Deezer + MusicBrainz）搜索单曲版本，绕开大陆平台屏蔽。"""
    q = (query or '').strip()
    if not q:
        return []
    import unicodedata
    seen = set()
    out = []

    def _norm(s: str) -> str:
        return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', s or '').lower().strip())

    def _add(artist, title, album, yr):
        artist = (artist or '').strip()
        title = (title or '').strip()
        album = (album or '').strip()
        yr = str(yr or '')[:4]
        if not title:
            return
        key = (_norm(artist), _norm(title), _norm(album))
        if key in seen:
            return
        seen.add(key)
        out.append({'artist': artist, 'title': title, 'album': album, 'year': yr})

    # 1. iTunes 多区（中文优先 TW + HK 港台区，日文优先 JP，绕过大陆封禁）
    for ccode in _itunes_countries_for(q):
        try:
            params = urllib.parse.urlencode({'term': q, 'entity': 'song', 'country': ccode, 'limit': '8'})
            req = urllib.request.Request('https://itunes.apple.com/search?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for item in (data.get('results') or []):
                _add(item.get('artistName'), item.get('trackName'), item.get('collectionName'), item.get('releaseDate'))
        except Exception:
            pass
        if len(out) >= limit:
            break

    # 2. Deezer 补充
    if len(out) < limit:
        try:
            params = urllib.parse.urlencode({'q': q, 'limit': '8'})
            req = urllib.request.Request('https://api.deezer.com/search/track?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for item in (data.get('data') or []):
                alb = item.get('album') or {}
                _add((item.get('artist') or {}).get('name'), item.get('title'), alb.get('title'), '')
        except Exception:
            pass

    # 3. MusicBrainz recording 兜底
    if len(out) < limit:
        try:
            data = _mb_get('recording', {'query': q, 'limit': '6'})
            for rec in (data.get('recordings') or []):
                credits = rec.get('artist-credit') or []
                aname = ''.join((c.get('name') or (c.get('artist') or {}).get('name') or '') + (c.get('joinphrase') or '') for c in credits if isinstance(c, dict)).strip()
                rels = rec.get('releases') or []
                alb = str(rels[0].get('title') or '') if rels else ''
                yr = str(rels[0].get('date') or '')[:4] if rels else ''
                _add(aname, rec.get('title'), alb, yr)
        except Exception:
            pass

    return out[:limit]

def process_track(artist: str, title: str, album: str = '', year: str = '', full_album: bool = False, tg_id: int = 0) -> dict:
    """单曲或所属全专辑入库。"""
    if full_album and album:
        return process_album(artist, album, year=year, subscribe=False)
    label = f'{artist} - {title}' if artist else title
    if album:
        label = f'{label} ({album})'
    q = f'{artist} {title} {album}'.strip()
    body = {
        'query': q,
        'scene': 'upgrade',
        'expected_artist': artist,
        'expected_title': title,
        'identity': {
            'artist': artist,
            'album': album or title,
            'title': title,
            'year': year,
        },
    }
    res = _v1('/v1/search', body, method='POST', timeout=30)
    return {'ok': True, 'name': label, 'queued': 1, 'job_id': (res or {}).get('job_id', ''), 'full_album': False}


def qobuz_direct_search(query: str, limit: int = 6) -> list:
    """调用 MusicOps 的 /v1/qobuz/search 检索直下候选（不走入库流程）。"""
    q = (query or '').strip()
    if not q:
        return []
    path = '/v1/qobuz/search?' + urllib.parse.urlencode({'q': q, 'limit': str(limit)})
    body = _v1(path, timeout=25)
    return list((body or {}).get('items') or [])


def _send_tg_audio_file(chat_id: int, file_path: str, title: str, performer: str, caption: str = ''):
    """直接通过 Telegram sendAudio 接口向用户发送音频文件本体（multipart/form-data）。"""
    import subprocess
    token = ''
    env_p = '/opt/navidrome-plex/telegram.env'
    if os.path.isfile(env_p):
        for line in open(env_p, encoding='utf-8'):
            line = line.strip()
            if line.startswith('MUSIC_TELEGRAM_TOKEN='):
                token = line.split('=', 1)[1].strip().strip('"').strip("'")
                break
    if not token:
        raise RuntimeError('missing MUSIC_TELEGRAM_TOKEN')
    cmd = [
        'curl', '-sS', '--max-time', '120',
        '-F', f'chat_id={int(chat_id)}',
        '-F', f'title={title or "Track"}',
        '-F', f'performer={performer or "Unknown"}',
        '-F', f'caption={caption}',
        '-F', f'audio=@{file_path}',
        f'https://api.telegram.org/bot{token}/sendAudio',
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=130)
    res = json.loads(r.stdout or '{}')
    if not res.get('ok'):
        raise RuntimeError(res.get('description') or 'Telegram sendAudio failed')
    return True


def _send_tg_text(chat_id: int, text: str):
    token = ''
    env_p = '/opt/navidrome-plex/telegram.env'
    if os.path.isfile(env_p):
        for line in open(env_p, encoding='utf-8'):
            line = line.strip()
            if line.startswith('MUSIC_TELEGRAM_TOKEN='):
                token = line.split('=', 1)[1].strip().strip('"').strip("'")
                break
    if not token:
        return
    payload = json.dumps({'chat_id': int(chat_id), 'text': text, 'parse_mode': 'HTML'}).encode('utf-8')
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage', data=payload, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception:
        pass


def qobuz_direct_send_async(chat_id: int, track_id: str, title: str = '', artist: str = ''):
    """后台通过 MusicOps /v1/qobuz/direct-download 拉取无损文件并直接发送到 TG（不走入库流程）。"""
    import threading, tempfile

    def _worker():
        tmp_path = None
        try:
            # 优先 Hi-Res (27)，若超过 TG 50MB 限制自动回退 16bit FLAC (6)
            chosen_fmt = 27
            raw = b''
            hdrs = {}
            for fmt_id in (27, 6):
                url = MUSICOPS_URL.rstrip('/') + '/v1/qobuz/direct-download?' + urllib.parse.urlencode({'track_id': track_id, 'format_id': str(fmt_id)})
                req = urllib.request.Request(url, headers={'Authorization': _auth()})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    raw = resp.read()
                    hdrs = dict(resp.headers.items())
                chosen_fmt = fmt_id
                if len(raw) <= 48 * 1024 * 1024:
                    break
            if not raw:
                _send_tg_text(chat_id, '❌ Qobuz 下载返回空文件，请稍后重试。')
                return
            if len(raw) > 49 * 1024 * 1024:
                _send_tg_text(chat_id, f'⚠️ <b>{artist} - {title}</b> 无损文件体积 {len(raw)/1024/1024:.1f} MB 超过 Telegram Bot 50MB 单文件上限，请改用 curl 接口直下。')
                return
            safe_name = re.sub(r'[\\/:*?"<>|]+', '_', f'{artist} - {title}'.strip(' -') or f'qobuz-{track_id}')[:100]
            ext = '.mp3' if 'mpeg' in str(hdrs.get('Content-Type', '')).lower() else '.flac'
            fd, tmp_path = tempfile.mkstemp(prefix='qdl_', suffix=ext)
            os.close(fd)
            named_path = os.path.join(os.path.dirname(tmp_path), safe_name + ext)
            with open(named_path, 'wb') as f:
                f.write(raw)
            os.remove(tmp_path)
            tmp_path = named_path
            bd = hdrs.get('X-MusicOps-Bit-Depth') or ('24' if chosen_fmt == 27 else '16')
            sr = hdrs.get('X-MusicOps-Sample-Rate') or '44.1'
            cap = f'⬇️ Qobuz 直下（未入库） · {bd}bit/{sr}kHz · {len(raw)/1024/1024:.1f} MB'
            _send_tg_audio_file(chat_id, tmp_path, title or safe_name, artist or 'Qobuz', caption=cap)
        except Exception as e:
            _send_tg_text(chat_id, f'❌ Qobuz 直下失败：{e}')
        finally:
            if tmp_path and os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True).start()
    return {'ok': True, 'queued': True}
