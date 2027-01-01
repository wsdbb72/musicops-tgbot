"""外部歌单导入：网易云 / QQ 音乐及 MusicOps 支持平台 → 用户自己的 Navidrome（→ 现有同步引擎带到 Plex）。

分批协议（因为账号服务请求体限制、单请求超时保护）：
  parse    → 解析歌单存入用户独立 session，返回 {key,name,total,platform,complete}
             小歌单（<= BATCH_SIZE）直接匹配完并返回完整预览
  match    → 取 session 的下一批（BATCH_SIZE 首）匹配，累积，返回本批统计
  finalize → 汇总匹配结果写入 _pending，返回供 bot 渲染的预览结构
  apply    → 按 key 分批写入 Navidrome（overwrite/new），并异步提交缺失曲目到 MusicOps

设计约束：
  * 只用标准库，不引第三方依赖
  * 所有写入走「用户自己的」Subsonic 凭据
  * Plex 侧不直接写 —— library_sync 每 5 分钟会把用户新歌单同步过去
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import inspect
import ipaddress
import json
import logging
import math
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path

import write_intent

try:
    import fcntl
except ImportError:
    fcntl = None

logger = logging.getLogger(__name__)

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'
NETEASE_RE = re.compile(
    r'(?:[a-z0-9-]+\.)?music\.163\.com/(?:(?:#|m)/)*(?:playlist|my/m(?:/music)?/playlist|my/m|discover/toplist)(?:[^#/\s]*?[?&]id=|/)(\d{3,})',
    re.I,
)
NETEASE_SHORT_RE = re.compile(r'163cn\.tv/([A-Za-z0-9]+)')
QQ_RE = re.compile(
    r'y\.qq\.com/(?:n/(?:ryqq|ryqq_v2)/playlist/|n/m/detail/taoge/index\.html[^#\s]*?[?&](?:id|disstid)=|w/taoge\.html[^#\s]*?[?&](?:id|disstid)=|(?:[^#\s]*/)?playsquare/|[^#\s]*?[?&](?:id|disstid)=)(\d{3,})',
    re.I,
)
QQ_SHORT_RE = re.compile(r'c6?\.y\.qq\.com/(?:base/fcgi-bin/u\?__=|base/fcgi-bin/u\?.*?__=)([A-Za-z0-9]+)', re.I)
APPLEMUSIC_RE = re.compile(r'(?:^|/)pl\.(?:[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*)', re.I)

MAX_TRACKS = 20000         # 单次导入总上限（约 2 万首）
BATCH_SIZE = 200           # 每批匹配曲目数（约 10–15 秒，单请求不超时）
WRITE_BATCH_SIZE = 200     # 单次写入 Navidrome 歌单的曲目批大小
TRUNCATION_GUARD_MIN_FLOOR = 50      # 现有歌单很小时的最小保护阈值
TRUNCATION_GUARD_RATIO = 0.7         # 待写入曲目数低于现有数量的 70% 即视为明显截断


def is_pure_tail_append_intent(desired_ids, existing_ids):
    """待写入序列是现有歌单的纯尾部追加时不会截断任何已有曲目，无需防截断保护。"""
    return (bool(existing_ids) and len(desired_ids) > len(existing_ids)
            and desired_ids[:len(existing_ids)] == existing_ids)


def truncation_guard_block(existing_ids, desired_ids, order_changed, allow_truncate, playlist_exists):
    """防截断保护判定：返回拒绝重写的说明文案，None 表示放行。

    只有「确认在缩减」(待写入数量少于现有数量) 且降幅明显低于阈值、又不是纯尾部追加时才拦截；
    歌单增长或小幅重排永远放行，避免小歌单因 MIN_FLOOR 误伤正常增改。
    """
    if not (playlist_exists and existing_ids and order_changed
            and len(desired_ids) < len(existing_ids)):
        return None
    if is_pure_tail_append_intent(desired_ids, existing_ids) or allow_truncate:
        return None
    guard_floor = max(TRUNCATION_GUARD_MIN_FLOOR, int(len(existing_ids) * TRUNCATION_GUARD_RATIO))
    if len(desired_ids) < guard_floor:
        return (f'防截断保护中止订阅歌单写入: 现有 {len(existing_ids)} 首, 待写入仅 {len(desired_ids)} 首 '
                f'(阈值 {guard_floor}), 远程歌单疑似部分拉取。可设置 allow_truncate 显式放行。')
    return None

MAX_INGEST = 1000          # 手动单次提交 MusicOps 的缺失曲目上限
AUTO_FILL_LIMIT = 500      # 创建/覆盖歌单后后台自动补齐提交上限（最多 500 首）
QQ_PAGE_SIZE = 100         # QQ 音乐每页拉取曲目数
QQ_FETCH_DEADLINE_SEC = 35 # QQ 音乐单歌单分页总超时保护（秒）
MATCH_WORKERS = 2
SESSION_TTL = 7200         # 未完成的导入会话保留 2 小时

_CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')
_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS = {}
_AUTO_FILL_GUARD = threading.Lock()
_AUTO_FILL_INFLIGHT = set()
_NAV_DB_INDEX_GUARD = threading.Lock()
_NAV_DB_INDEX_CACHE = {}  # (nav_db, uid) -> (expire_monotonic, index)
_NAV_DB_INDEX_TTL = 300.0
_CATALOG_MAP_GUARD = threading.Lock()
_CATALOG_MAP_CACHE = {}  # resolved path -> (mtime_ns, size, parsed dict)


class AccountError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def norm(value):
    text = unicodedata.normalize('NFKC', value or '').lower()
    text = re.sub(r'[\(\[\{（【].*?[\)\]\}）】]', ' ', text)
    return re.sub(r'[^\w\u4e00-\u9fff]+', '', text)


_ASCII_L = r'(?<![a-z0-9])'
_ASCII_R = r'(?![a-z0-9])'


def _rx(body):
    return re.compile(body, re.IGNORECASE)


# 与 Go 侧 internal/songversion 保持一致：版本限定词按词边界识别，避免
# Alive/Demons/Discover 之类的子串误判为 Live/Demo/Cover。
_VERSION_PATTERNS = (
    ('live', _rx(_ASCII_L + r'live' + _ASCII_R + r'|现场|現場|演唱会|演唱會')),
    ('remix', _rx(_ASCII_L + r'remix(?:ed|es)?' + _ASCII_R + r'|' + _ASCII_L + r'mix' + _ASCII_R + r'|混音')),
    ('instrumental', _rx(_ASCII_L + r'instrumental' + _ASCII_R + r'|' + _ASCII_L + r'off[- ]?vocal' + _ASCII_R + r'|伴奏|纯音乐|純音樂|无人声|無人聲')),
    ('karaoke', _rx(_ASCII_L + r'karaoke' + _ASCII_R + r'|卡拉\s*ok')),
    ('acoustic', _rx(_ASCII_L + r'acoustic' + _ASCII_R + r'|' + _ASCII_L + r'unplugged' + _ASCII_R + r'|不插电|不插電')),
    ('cover', _rx(_ASCII_L + r'cover' + _ASCII_R + r'|翻唱|翻自')),
    ('demo', _rx(_ASCII_L + r'demo' + _ASCII_R + r'|小样|小樣')),
    ('spedup', _rx(_ASCII_L + r'sped[- ]?up' + _ASCII_R + r'|' + _ASCII_L + r'speed[- ]?up' + _ASCII_R + r'|加速')),
    ('slowed', _rx(_ASCII_L + r'slowed' + _ASCII_R + r'|降速|慢速|减速|減速')),
    ('pitch', _rx(_ASCII_L + r'down\s*pitch' + _ASCII_R + r'|' + _ASCII_L + r'up\s*pitch' + _ASCII_R + r'|降调|降調|升调|升調')),
    ('nightcore', _rx(_ASCII_L + r'nightcore' + _ASCII_R)),
    ('extended', _rx(_ASCII_L + r'extended' + _ASCII_R)),
    ('radioedit', _rx(_ASCII_L + r'radio\s*(?:edit|version|mix)' + _ASCII_R + r'|电台版|電台版')),
    ('edit', _rx(_ASCII_L + r'edit' + _ASCII_R)),
    ('remaster', _rx(_ASCII_L + r'remaster(?:ed)?' + _ASCII_R + r'|重制|重製')),
    ('tv', _rx(_ASCII_L + r'tv' + _ASCII_R + r'|电视版|電視版')),
    ('anime', _rx(_ASCII_L + r'anime' + _ASCII_R + r'|动画版|動畫版|动漫版|動漫版')),
    ('game', _rx(_ASCII_L + r'game' + _ASCII_R + r'|游戏版|遊戲版')),
    ('piano', _rx(_ASCII_L + r'piano' + _ASCII_R + r'|钢琴版|鋼琴版|钢琴曲|鋼琴曲')),
    ('guitar', _rx(_ASCII_L + r'guitar' + _ASCII_R + r'|吉他版')),
    ('short', _rx(_ASCII_L + r'short' + _ASCII_R + r'|短版|片段')),
    ('ringtone', _rx(_ASCII_L + r'ringtone' + _ASCII_R + r'|铃声|鈴聲')),
    ('lang-en', _rx(_ASCII_L + r'english' + _ASCII_R + r'|英文版|英语版|英語版')),
    ('lang-zh', _rx(_ASCII_L + r'mandarin' + _ASCII_R + r'|' + _ASCII_L + r'chinese' + _ASCII_R + r'|中文版|国语版|國語版|华语版|華語版')),
    ('lang-yue', _rx(_ASCII_L + r'cantonese' + _ASCII_R + r'|粤语版|粵語版')),
    ('lang-ja', _rx(_ASCII_L + r'japanese' + _ASCII_R + r'|日语版|日語版|日文版')),
    ('lang-ko', _rx(_ASCII_L + r'korean' + _ASCII_R + r'|韩语版|韓語版|韩文版|韓文版')),
)
_SPEED_MULTIPLIER = _rx(_ASCII_L + r'(\d+(?:\.\d+)?)\s*x' + _ASCII_R)


def version_tokens(title):
    """提取标题中的版本限定词集合（live/remix/acoustic/伴奏/0.8x 等），用于严格版本比对。"""
    text = unicodedata.normalize('NFKC', title or '').casefold()
    if not text.strip():
        return frozenset()
    text = ' '.join(text.split())
    tokens = set()
    for name, pattern in _VERSION_PATTERNS:
        if pattern.search(text):
            tokens.add(name)
    for match in _SPEED_MULTIPLIER.finditer(text):
        try:
            value = float(match.group(1))
        except ValueError:
            continue
        if value.is_integer():
            tokens.add('speed:%dx' % int(value))
        else:
            tokens.add('speed:%sx' % format(value, 'g'))
    return frozenset(tokens)


def _as_duration(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


def _artist_tokens(artist: str) -> list:
    raw = (artist or '').strip()
    if not raw:
        return []
    # feat/ft 仅在词边界匹配，避免把 Daft Punk、Feather 等艺人名从中间切开。
    marked = re.sub(r'(?i)(?<![a-z0-9])(?:feat|ft)\.?(?![a-z0-9])', '\x00', raw)
    parts = re.split(r'\s*(?:/|、|,|，|&|\x00)\s*', marked)
    out = []
    for p in parts:
        n = norm(p)
        if n and n not in out:
            out.append(n)
    whole = norm(raw)
    if whole and whole not in out:
        out.insert(0, whole)
    return out


_COMPILATION_LABELS = {'variousartists', 'variousartist', 'va', '群星', '合辑', '合集'}


def _is_compilation_label(value) -> bool:
    return norm(value or '') in _COMPILATION_LABELS


def _is_compilation_song(song) -> bool:
    """识别合辑候选，避免原专辑行被群星/Various Artists 合辑副本抢占。"""
    if not isinstance(song, dict):
        return False
    if str(song.get('compilation') or '').strip().lower() in ('1', 'true', 'yes'):
        return True
    if _is_compilation_label(song.get('album_artist')):
        return True
    # catalog-map 对 Plex 合辑条目输出的是专辑艺人（群星 / Various Artists）。
    return _is_compilation_label(song.get('artist'))


def http_json(url, data=None, headers=None, timeout=25):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8', 'replace'))


PLATFORM_HOSTS = [
    ('netease', ('music.163.com', 'y.music.163.com', '163cn.tv', '163cn.link')),
    ('qqmusic', ('y.qq.com', 'c.y.qq.com', 'c6.y.qq.com', 'i.y.qq.com')),
    ('qishui', ('qishui.douyin.com', 'music.douyin.com', 'v.douyin.com', 'douyin.com', 'luna.music.douyin.com')),
    ('kugou', ('kugou.com', 't1.kugou.com', 't2.kugou.com')),
    ('kuwo', ('kuwo.cn', 'm.kuwo.cn')),
    ('migu', ('music.migu.cn', 'migu.cn')),
    ('bilibili', ('bilibili.com', 'b23.tv')),
    ('applemusic', ('music.apple.com', 'itunes.apple.com')),
    ('spotify', ('open.spotify.com', 'spotify.com', 'spotify.link')),
    ('youtube', ('music.youtube.com', 'youtube.com', 'youtu.be')),
    ('deezer', ('deezer.com', 'deezer.page.link', 'link.deezer.com')),
    ('qobuz', ('qobuz.com', 'open.qobuz.com')),
]
LOCAL_PLATFORMS = ('netease', 'qqmusic')
ALLOWED_IMPORT_HOSTS = tuple(h for _, hosts in PLATFORM_HOSTS for h in hosts)


def _host_matches(host: str, allowed_hosts) -> bool:
    h = (host or '').strip().lower().rstrip('.')
    if not h:
        return False
    for allowed in allowed_hosts:
        a = (allowed or '').strip().lower().rstrip('.')
        if a and (h == a or h.endswith('.' + a)):
            return True
    return False


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(ip_str).split('%', 1)[0])
    except ValueError:
        return False
    if getattr(ip, 'ipv4_mapped', None) is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False
    return True


_DNS_LOOKUP_TIMEOUT = 5.0
_DNS_CACHE_TTL = 60.0
_DNS_CACHE_MAX_SIZE = 512
_DNS_CACHE_LOCK = threading.Lock()
_DNS_SAFETY_CACHE = {}
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix='pi-dns-check')


def _clear_dns_safety_cache():
    """清空公网 URL 校验的 DNS 缓存（同时同步清空 musicops_bridge 侧缓存）。"""
    with _DNS_CACHE_LOCK:
        _DNS_SAFETY_CACHE.clear()
    try:
        import musicops_bridge
        if hasattr(musicops_bridge, '_clear_dns_safety_cache'):
            musicops_bridge._clear_dns_safety_cache()
    except Exception:
        pass


def _resolve_host_is_public(host: str, target_port: int, timeout: float = None) -> bool:
    """带超时与短期缓存的 DNS 解析校验：所有解析结果必须为公网 IP。"""
    cache_key = (host, int(target_port))
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_SAFETY_CACHE.get(cache_key)
        if cached is not None and now < cached[0]:
            return cached[1]

    tmo = _DNS_LOOKUP_TIMEOUT if timeout is None else float(timeout)
    try:
        future = _DNS_EXECUTOR.submit(socket.getaddrinfo, host, target_port, type=socket.SOCK_STREAM)
        infos = future.result(timeout=tmo)
    except (FuturesTimeoutError, Exception):
        return False

    if not infos:
        is_safe = False
    else:
        is_safe = True
        for info in infos:
            sockaddr = info[4]
            if not sockaddr or not _is_public_ip(sockaddr[0]):
                is_safe = False
                break

    with _DNS_CACHE_LOCK:
        if len(_DNS_SAFETY_CACHE) >= _DNS_CACHE_MAX_SIZE:
            expired = [k for k, v in _DNS_SAFETY_CACHE.items() if now >= v[0]]
            for k in expired:
                _DNS_SAFETY_CACHE.pop(k, None)
            if len(_DNS_SAFETY_CACHE) >= _DNS_CACHE_MAX_SIZE:
                for k in sorted(_DNS_SAFETY_CACHE, key=lambda item: _DNS_SAFETY_CACHE[item][0])[:64]:
                    _DNS_SAFETY_CACHE.pop(k, None)
        _DNS_SAFETY_CACHE[cache_key] = (now + _DNS_CACHE_TTL, is_safe)
    return is_safe


def _is_safe_public_url(url: str, allowed_hosts=ALLOWED_IMPORT_HOSTS) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u or any(ch in u for ch in ('\r', '\n', '\x00')):
        return False
    try:
        parsed = urllib.parse.urlparse(u)
    except Exception:
        return False
    if parsed.scheme.lower() not in ('http', 'https'):
        return False
    if parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host or host in ('localhost', 'localhost.localdomain'):
        return False
    if allowed_hosts is not None and not _host_matches(host, allowed_hosts):
        return False
    try:
        ipaddress.ip_address(host.split('%', 1)[0])
        return _is_public_ip(host)
    except ValueError:
        pass
    target_port = port or (443 if parsed.scheme.lower() == 'https' else 80)
    return _resolve_host_is_public(host, target_port)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, allowed_hosts=ALLOWED_IMPORT_HOSTS):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_safe_public_url(target, allowed_hosts=self.allowed_hosts):
            raise urllib.error.URLError('blocked unsafe redirect target')
        return super().redirect_request(req, fp, code, msg, headers, target)


def platform_of(url):
    """识别链接属于哪个平台（严格基于 URL hostname 白名单）。"""
    u = (url or '').strip()
    if not u:
        return None
    m = re.search(r'https?://[^\s<>"\'\u4e00-\u9fff\uff00-\uffef]+', u)
    if m:
        u = m.group(0)
    if not re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', u) and re.match(r'^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?=[/?#:]|$)', u):
        # 用户常直接粘贴不带 https:// 的链接，补全后才能解析出 hostname
        u = 'https://' + u
    host = (urllib.parse.urlparse(u).hostname or '').lower().rstrip('.')
    if not host:
        # 裸数字是网易云歌单 ID 的旧式写法；保留该缺省，其他无法识别的内容返回 None
        return 'netease' if re.fullmatch(r'\d+', u or '') else None
    for platform, hosts in PLATFORM_HOSTS:
        if _host_matches(host, hosts):
            return platform
    return None


def normalize_targets(raw):
    """MusicOps targets → 统一的 {title, artist, album, target_id, source}，兼容 artist 单数与 artists 复数。"""
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get('raw_title') or item.get('title') or '').strip()
        if not title:
            continue
        artists = item.get('artists') or ([item['artist']] if item.get('artist') else [])
        if isinstance(artists, str):
            artists = [artists]
        norm_artists = []
        for a in artists:
            if isinstance(a, dict):
                name = str(a.get('name') or '').strip()
            else:
                name = str(a or '').strip()
            if name:
                norm_artists.append(name)
        out.append({
            'title': title,
            'artist': ' / '.join(norm_artists),
            'album': str(item.get('album') or '').strip(),
            'target_id': str(item.get('target_id') or '').strip(),
            'source': str(item.get('source') or '').strip(),
        })
    return out


def resolve_short(url):
    """安全展开已知音乐平台短链：白名单 + 非内网 IP 校验 + GET(Range: bytes=0-1023) 防 HEAD 被拒。"""
    u = (url or '').strip()
    if not _is_safe_public_url(u, allowed_hosts=ALLOWED_IMPORT_HOSTS):
        return u
    try:
        request = urllib.request.Request(
            u,
            headers={'User-Agent': UA, 'Range': 'bytes=0-1023'},
            method='GET',
        )
        opener = urllib.request.build_opener(_SafeRedirectHandler(allowed_hosts=ALLOWED_IMPORT_HOSTS))
        with opener.open(request, timeout=12) as response:
            response.read(1024)
            final_url = response.geturl() or u
            if _is_safe_public_url(final_url, allowed_hosts=ALLOWED_IMPORT_HOSTS):
                return final_url
            return u
    except Exception as e:
        logger.warning('短链展开失败 %s: %s', u, e)
        return u


def _extract_netease_playlist_id(url: str) -> str:
    raw = (url or '').strip()
    if not raw:
        return ''
    match = NETEASE_RE.search(raw)
    if match:
        return match.group(1)
    candidate = raw
    if not re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', candidate) and re.match(r'^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?=[/?#:]|$)', candidate):
        candidate = 'https://' + candidate
    try:
        parsed = urllib.parse.urlparse(candidate)
    except Exception:
        return ''
    host = (parsed.hostname or '').lower().rstrip('.')
    if not _host_matches(host, ('music.163.com',)):
        return ''
    parts = [parsed]
    if parsed.fragment:
        frag = parsed.fragment
        if not frag.startswith('/'):
            frag = '/' + frag
        parts.append(urllib.parse.urlparse(frag))
    for part in parts:
        path = (part.path or '').lower().strip()
        qs = urllib.parse.parse_qs(part.query or '')
        m_path = re.search(r'(?:^|/)playlist/(\d{3,})(?:/|$)', path)
        if m_path:
            return m_path.group(1)
        if (
            re.search(r'(?:^|/)(?:playlist|discover/toplist)(?:/|$)', path)
            or re.search(r'(?:^|/)my/m(?:/music)?/playlist(?:/|$)', path)
            or re.search(r'(?:^|/)my/m/?$', path)
        ):
            for val in (qs.get('id') or []):
                cand = str(val).strip()
                if re.fullmatch(r'\d{3,}', cand):
                    return cand
    return ''


def fetch_netease(url):
    playlist_id = _extract_netease_playlist_id(url)
    if not playlist_id:
        expanded = resolve_short(url)
        playlist_id = _extract_netease_playlist_id(expanded)
    if not playlist_id:
        raise AccountError('invalid_link', '这个网易云链接没有解析出歌单 id。请在网页版或 App 分享歌单链接。')
    headers = {'Referer': 'https://music.163.com', 'User-Agent': UA}
    data = http_json(
        'https://music.163.com/api/v6/playlist/detail?id=%s' % playlist_id,
        headers=headers,
    )
    playlist = data.get('playlist') or {}

    def parse_track(track):
        title = track.get('name') or ''
        if not title:
            return None
        artists = [a.get('name') for a in (track.get('ar') or []) if a.get('name')]
        raw_duration = track.get('dt') or track.get('duration') or 0
        try:
            duration = round(float(raw_duration) / 1000.0, 1) if raw_duration else 0
        except (TypeError, ValueError):
            duration = 0
        item = {
            'title': title,
            'artist': ' / '.join(artists),
            'album': (track.get('al') or {}).get('name') or '',
            'id': str(track.get('id') or ''),
        }
        if duration > 0:
            item['duration'] = duration
        return item

    # playlist/detail 的 tracks 只有首屏，完整顺序在 trackIds；
    # 缺的用 /api/v3/song/detail?c=[{"id":..}] 分批补（每批 200）。
    known = {}
    for track in playlist.get('tracks') or []:
        item = parse_track(track)
        if item and item['id']:
            known[item['id']] = item
    ids = [str(x.get('id')) for x in (playlist.get('trackIds') or []) if x.get('id')]
    missing = [i for i in ids if i not in known]
    failed_chunks = 0

    def _fetch_chunk(chunk_idx, chunk):
        payload = json.dumps([{'id': int(i)} for i in chunk if i.isdigit()])
        try:
            detail = http_json(
                'https://music.163.com/api/v3/song/detail?c=' + urllib.parse.quote(payload),
                headers=headers,
            )
        except Exception as e:
            logger.warning('网易云歌单 %s 第 %d 批详情拉取失败: %s', playlist_id, chunk_idx, e)
            return False, []
        songs = detail.get('songs') or []
        if not songs and chunk:
            return False, []
        parsed = []
        for song in songs:
            item = parse_track(song)
            if item and item['id']:
                parsed.append(item)
        return True, parsed

    chunks = [(start // 200 + 1, missing[start:start + 200]) for start in range(0, len(missing), 200)]
    if len(missing) > 200:
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix='ncm-detail') as pool:
            futures = [pool.submit(_fetch_chunk, chunk_idx, chunk) for chunk_idx, chunk in chunks]
            for fut in futures:
                ok, items = fut.result()
                if not ok:
                    failed_chunks += 1
                    continue
                for item in items:
                    known[item['id']] = item
    else:
        for chunk_idx, chunk in chunks:
            ok, items = _fetch_chunk(chunk_idx, chunk)
            if not ok:
                failed_chunks += 1
                continue
            for item in items:
                known[item['id']] = item

    tracks = [known[i] for i in ids if i in known] or list(known.values())
    if not tracks:
        raise AccountError('empty', '歌单是空的，或网易云拒绝了这次请求（可稍后重试）。')
    declared = playlist.get('trackCount') or len(tracks)
    short_fetch = bool(declared and len(tracks) < int(declared))
    incomplete = (failed_chunks > 0) or short_fetch
    if failed_chunks > 0:
        reason = f'网易云有 {failed_chunks} 批曲目详情拉取失败，结果可能不完整'
    elif short_fetch:
        reason = f'网易云声明 {declared} 首，实际仅拉取到 {len(tracks)} 首（可能因未登录或接口限流仅返回首屏），结果可能不完整'
    else:
        reason = ''
    return {
        'platform': 'netease',
        'source_id': str(playlist_id),
        'name': playlist.get('name') or ('网易云歌单 ' + str(playlist_id)),
        'tracks': tracks,
        'declared': declared,
        'complete': not incomplete,
        'incomplete': incomplete,
        'reason': reason,
    }


def _extract_qq_playlist_id(url: str) -> str:
    m = QQ_RE.search(url or '')
    if m:
        return m.group(1)
    parsed = urllib.parse.urlparse(url or '')
    if _host_matches(parsed.hostname or '', ('y.qq.com', 'c.y.qq.com', 'i.y.qq.com')):
        qs = urllib.parse.parse_qs(parsed.query)
        for k in ('id', 'disstid', 'tid'):
            vals = qs.get(k)
            if vals and re.fullmatch(r'\d{3,}', vals[0]):
                return vals[0]
    return ''


def fetch_qq(url):
    playlist_id = _extract_qq_playlist_id(url)
    if not playlist_id:
        expanded = resolve_short(url)
        playlist_id = _extract_qq_playlist_id(expanded)
    if not playlist_id:
        raise AccountError('invalid_link', '这个 QQ 音乐链接没有解析出歌单 id。请用 QQ 音乐歌单分享链接或 y.qq.com 地址。')
    tracks, declared, begin, title = [], 0, 0, ''
    incomplete = False
    truncated = False
    reason = ''
    deadline = time.monotonic() + QQ_FETCH_DEADLINE_SEC
    while begin < MAX_TRACKS:
        if time.monotonic() >= deadline:
            incomplete = True
            reason = f'QQ 音乐歌单分页拉取达到超时保护（已获取 {len(tracks)} 首）'
            break
        body = json.dumps({
            'req_0': {
                'module': 'music.srfDissInfo.aiDissInfo',
                'method': 'uniform_get_Dissinfo',
                'param': {
                    'disstid': int(playlist_id),
                    'enc_host_uin': '',
                    'tag': 1,
                    'userinfo': 1,
                    'song_begin': begin,
                    'song_num': QQ_PAGE_SIZE,
                },
            }
        }).encode('utf-8')
        try:
            data = http_json(
                'https://u.y.qq.com/cgi-bin/musicu.fcg',
                data=body,
                headers={
                    'Referer': 'https://y.qq.com/',
                    'User-Agent': UA,
                    'Content-Type': 'application/json',
                },
                timeout=15,
            )
        except Exception as e:
            if begin == 0:
                raise AccountError('platform_error', f'QQ 音乐请求失败：{e}')
            incomplete = True
            reason = f'QQ 音乐后续分页拉取失败（已获取 {len(tracks)} 首）'
            break
        result = ((data.get('req_0') or {}).get('data') or {})
        if result.get('code') not in (0, None):
            if begin == 0:
                raise AccountError('platform_error', 'QQ 音乐没有返回这个歌单（可能已删除或需要登录）。')
            incomplete = True
            reason = f'QQ 音乐后续分页返回错误（已获取 {len(tracks)} 首）'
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
                item = {'title': name, 'artist': ' / '.join(artists), 'album': album}
                try:
                    interval = float(song.get('interval') or 0)
                except (TypeError, ValueError):
                    interval = 0
                if interval > 0:
                    item['duration'] = interval
                tracks.append(item)
        begin += len(songs)
        if declared and begin >= declared:
            break
    if not incomplete and begin >= MAX_TRACKS and (not declared or begin < declared):
        incomplete = True
        truncated = True
        reason = f'QQ 音乐歌单超过单次上限（{MAX_TRACKS} 首），已截断'
    if not incomplete and declared and len(tracks) < int(declared):
        incomplete = True
        reason = f'QQ 音乐歌单声明 {declared} 首，实际只取到 {len(tracks)} 首，结果可能不完整'
    if not tracks:
        raise AccountError('empty', '歌单是空的，或 QQ 音乐拒绝了这次请求。')
    return {
        'platform': 'qqmusic',
        'source_id': str(playlist_id),
        'name': title or ('QQ 歌单 ' + str(playlist_id)),
        'tracks': tracks,
        'declared': declared or len(tracks),
        'complete': not incomplete,
        'incomplete': incomplete,
        'truncated': truncated,
        'reason': reason,
    }


def _applemusic_safe_url(url):
    allowed_hosts = ('music.apple.com', 'itunes.apple.com')
    if _is_safe_public_url(url, allowed_hosts=allowed_hosts):
        return True
    # 透明代理（如 Clash fake-ip）会把公开域名解析到 RFC2544 198.18.0.0/15；
    # 仅对白名单 music.apple.com 且解析结果全在该保留段时放行，真实内网地址仍拦截。
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() not in ('http', 'https') or parsed.username or parsed.password:
            return False
        port = parsed.port
        if port not in (None, 80, 443):
            return False
        host = (parsed.hostname or '').strip().lower().rstrip('.')
        if not _host_matches(host, allowed_hosts):
            return False
        infos = socket.getaddrinfo(host, port or (443 if parsed.scheme.lower() == 'https' else 80), type=socket.SOCK_STREAM)
        fake_net = ipaddress.ip_network('198.18.0.0/15')
        ips = [ipaddress.ip_address(info[4][0].split('%', 1)[0]) for info in infos if info[4]]
        return bool(ips) and all(isinstance(ip, ipaddress.IPv4Address) and ip in fake_net for ip in ips)
    except Exception:
        return False


class _AppleMusicRedirectHandler(_SafeRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _applemusic_safe_url(target):
            raise urllib.error.URLError('blocked unsafe redirect target')
        return urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, target)


def _apple_link_titles(value):
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for link in value:
        if isinstance(link, dict):
            title = str(link.get('title') or link.get('name') or '').strip()
        elif isinstance(link, str):
            title = link.strip()
        else:
            title = ''
        if title:
            out.append(title)
    return out


def _apple_sections(payload):
    entries = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return []
    fallback = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        inner = entry.get('data')
        sections = inner.get('sections') if isinstance(inner, dict) else None
        if not isinstance(sections, list) or not sections:
            continue
        if fallback is None:
            fallback = sections
        kinds = {
            str(section.get('kind') or section.get('itemKind') or '')
            for section in sections if isinstance(section, dict)
        }
        if kinds & {'containerDetailHeaderLockup', 'trackLockup'}:
            return sections
    return fallback or []


def _extract_apple_playlist_id(raw):
    # Apple 歌单 ID 是独立的 URL path segment；不要从 slug（如 my-pl.foo）中误截。
    parsed = urllib.parse.urlparse((raw or '').strip())
    for segment in (parsed.path or '').split('/'):
        m = APPLEMUSIC_RE.fullmatch('/' + segment) if segment else None
        if m:
            return m.group(0).lstrip('/')
    m = APPLEMUSIC_RE.search(raw or '')
    return m.group(0).lstrip('/') if m else ''


def fetch_applemusic(url):
    raw = (url or '').strip()
    playlist_id = _extract_apple_playlist_id(raw)
    if not playlist_id:
        raise AccountError('invalid_link', '这个 Apple Music 链接没有解析出歌单 id（需要 pl. 开头的公开歌单链接）。')
    request_url = raw
    if not re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', request_url):
        request_url = 'https://' + request_url
    if not _applemusic_safe_url(request_url):
        raise AccountError('invalid_link', '这个 Apple Music 链接不安全或不是 music.apple.com 的公开页面。')
    try:
        request = urllib.request.Request(
            request_url,
            headers={
                'User-Agent': UA,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
            },
        )
        opener = urllib.request.build_opener(_AppleMusicRedirectHandler(allowed_hosts=('music.apple.com', 'itunes.apple.com')))
        with opener.open(request, timeout=30) as response:
            html = response.read().decode('utf-8', 'replace')
    except Exception as e:
        raise AccountError('platform_error', f'Apple Music 页面请求失败：{e}')
    script = re.search(
        r'<script[^>]*id=["\']serialized-server-data["\'][^>]*>(.*?)</script>',
        html,
        re.S,
    )
    if not script:
        raise AccountError('platform_error', 'Apple Music 页面中没有找到歌单数据（serialized-server-data），可能页面结构已变化或歌单未公开。')
    try:
        payload = json.loads(script.group(1))
        sections = _apple_sections(payload)
    except Exception as e:
        raise AccountError('platform_error', f'Apple Music 歌单数据解析失败：{e}')
    if not sections:
        raise AccountError('platform_error', 'Apple Music 页面中没有找到歌单曲目数据。')

    name = ''
    declared = 0
    tracks = []
    tracks_started = False
    for section in sections:
        if not isinstance(section, dict):
            continue
        kind = section.get('kind') or section.get('itemKind')
        items = section.get('items')
        if kind == 'containerDetailHeaderLockup':
            if tracks_started:
                # 后续推荐歌单/推荐曲目的头部，停止以免把相关推荐混入主歌单。
                break
            if not name and isinstance(items, list) and items and isinstance(items[0], dict):
                header = items[0]
                name = str(header.get('title') or '').strip()
                try:
                    declared = int(header.get('trackCount') or 0)
                except (TypeError, ValueError):
                    declared = 0
            continue
        if kind == 'trackLockup':
            if declared > 0 and len(tracks) >= declared:
                break
            tracks_started = True
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get('type') or item.get('itemKind') or '').strip().lower()
                if item_type in ('playlist', 'album', 'musicvideo', 'music_video', 'station', 'artist'):
                    continue
                title = str(item.get('title') or '').strip()
                if not title:
                    continue
                artist = str(item.get('artistName') or '').strip()
                if not artist:
                    artist = ' / '.join(_apple_link_titles(item.get('subtitleLinks')))
                tertiary = _apple_link_titles(item.get('tertiaryLinks'))
                album = tertiary[0] if tertiary else str(item.get('albumName') or '').strip()
                entry = {'title': title, 'artist': artist, 'album': album}
                raw_duration = item.get('duration')
                if isinstance(raw_duration, bool):
                    raw_duration = None
                try:
                    duration = _as_duration(float(raw_duration) / 1000.0)
                except (TypeError, ValueError):
                    duration = 0.0
                if duration > 0:
                    entry['duration'] = round(duration, 1)
                tracks.append(entry)
                if declared > 0 and len(tracks) >= declared:
                    break
            if declared > 0 and len(tracks) >= declared:
                break
            continue
        if tracks_started:
            # 主曲目区之后的非曲目区块（相关推荐/页脚等），不再继续搜集后续 trackLockup。
            break

    if not tracks:
        raise AccountError('empty', '这个 Apple Music 歌单没有解析出曲目（歌单可能为空、已下架或页面结构已变化）。')
    declared = declared or len(tracks)
    incomplete = len(tracks) < declared
    reason = ''
    if incomplete:
        reason = f'Apple Music 声明 {declared} 首，实际仅解析到 {len(tracks)} 首，结果可能不完整'
    return {
        'platform': 'applemusic',
        'source_id': playlist_id,
        'name': name or ('Apple Music 歌单 ' + playlist_id),
        'tracks': tracks,
        'declared': declared,
        'complete': not incomplete,
        'incomplete': incomplete,
        'reason': reason,
    }


def pick(songs, title, artist, album='', duration=None):
    """标题 + 版本限定词 + 歌手匹配，并优先选择专辑/时长一致的候选。

    norm() 会去掉括号内容，因此必须在原始标题上额外比对版本词，避免
    (Live)/(Acoustic)/伴奏 等版本与录音室版互相误配。
    """
    want_title = norm(title)
    if not want_title:
        return None
    want_artist = norm(artist)
    want_tokens = _artist_tokens(artist)
    want_versions = version_tokens(title)
    want_album = norm(album) if album else ''
    want_duration = _as_duration(duration)
    ranked = []
    for index, song in enumerate(songs):
        if not isinstance(song, dict):
            continue
        if norm(song.get('title')) != want_title:
            continue
        if version_tokens(song.get('title')) != want_versions:
            continue
        other_tokens = _artist_tokens(song.get('artist') or '')
        artist_score = 1
        if want_artist and other_tokens:
            if not any((wt in ot or ot in wt) for wt in want_tokens for ot in other_tokens):
                continue
            artist_score = 3 if any(wt == ot for wt in want_tokens for ot in other_tokens) else 2
        elif want_artist:
            # 候选缺少歌手信息时降级保留，但优先选择明确匹配的候选。
            artist_score = 0
        cand_album = norm(song.get('album')) if song.get('album') else ''
        album_score = 0
        if want_album and cand_album:
            if want_album == cand_album:
                album_score = 2
            elif want_album in cand_album or cand_album in want_album:
                album_score = 1
        cand_duration = _as_duration(song.get('duration'))
        dur_diff = None
        if want_duration and cand_duration:
            dur_diff = abs(want_duration - cand_duration)
        # 目标行明确指定原专辑时，群星/Various Artists 合辑副本排在普通候选之后。
        compilation_penalty = 0
        if want_album and cand_album != want_album and _is_compilation_song(song):
            compilation_penalty = 1
        ranked.append((index, artist_score, album_score, dur_diff, compilation_penalty, song))
    if not ranked:
        return None
    if want_duration:
        known = [item for item in ranked if item[3] is not None]
        if known:
            close = [item for item in known if item[3] <= 15.0]
            if not close:
                return None
            ranked = close + [item for item in ranked if item[3] is None]

    def _rank(item):
        index, artist_score, album_score, dur_diff, compilation_penalty, _ = item
        return (
            -artist_score,
            -album_score,
            compilation_penalty,
            0 if dur_diff is not None else 1,
            dur_diff if dur_diff is not None else 0.0,
            index,
        )

    ranked.sort(key=_rank)
    return ranked[0][5]


def search_one(client, track, raise_on_error=False):
    title, artist = track['title'], track.get('artist', '')
    album, duration = track.get('album', ''), track.get('duration')
    first = artist.split(' / ')[0].strip()
    queries = ('%s %s' % (title, first), title) if first else (title,)
    last_error = None
    succeeded = False
    for query in queries:
        try:
            result = client.call('search3', query=query, songCount=20, artistCount=0, albumCount=0)
            succeeded = True
        except Exception as err:
            last_error = err
            continue
        songs = (result.get('searchResult3') or {}).get('song') or []
        hit = pick(songs, title, artist, album=album, duration=duration)
        if hit:
            return hit
    if raise_on_error and not succeeded and last_error is not None:
        raise last_error
    return None


class _NavIndex(dict):
    """内存曲库标题索引；complete=False 表示可能缺少未投影/未映射曲目，未命中时仍需回退检索。"""

    def __init__(self, *args, complete=False, source='unknown', unmapped=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.complete = bool(complete)
        self.source = source
        self.unmapped = int(unmapped or 0)


def load_catalog_map_cached(state_dir):
    """共享缓存 catalog-map.json 解析结果（按 mtime_ns/size 失效，锁保护），返回浅拷贝。
    注意：缓存的嵌套字典/列表仍是共享只读数据，调用方禁止原地修改，只能读取。"""
    if not state_dir:
        return {}
    path = Path(state_dir) / 'catalog-map.json'
    key = str(path.resolve())
    try:
        st = path.stat()
    except OSError:
        # 文件被删除时同步清理缓存，避免继续返回陈旧的 catalog-map。
        with _CATALOG_MAP_GUARD:
            _CATALOG_MAP_CACHE.pop(key, None)
        return {}
    signature = (st.st_mtime_ns, st.st_size)
    with _CATALOG_MAP_GUARD:
        cached = _CATALOG_MAP_CACHE.get(key)
        if cached and cached[0] == signature[0] and cached[1] == signature[1]:
            return dict(cached[2])
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        with _CATALOG_MAP_GUARD:
            _CATALOG_MAP_CACHE.pop(key, None)
        return {}
    if not isinstance(data, dict):
        data = {}
    with _CATALOG_MAP_GUARD:
        if len(_CATALOG_MAP_CACHE) >= 8 and key not in _CATALOG_MAP_CACHE:
            _CATALOG_MAP_CACHE.pop(next(iter(_CATALOG_MAP_CACHE)))
        _CATALOG_MAP_CACHE[key] = (signature[0], signature[1], data)
    return dict(data)


def _load_nav_db_delta_tracks(db, is_admin: bool, libs, since_epoch: float):
    """按 updated_at / created_at 单列索引分别拉取 catalog-map 之后的新增/变更曲目，
    避免 OR 条件触发 SQLite 全表扫描大体积 navidrome.db。"""
    if db is None or not since_epoch or since_epoch <= 0:
        return None
    since_dt = datetime.fromtimestamp(max(0.0, float(since_epoch) - 3600.0), tz=timezone.utc)
    since_iso = since_dt.strftime('%Y-%m-%d %H:%M:%S')
    allowed_libs = None if is_admin else set(libs or ())
    modes = (
        ('id, title, artist, album, album_artist, compilation, duration, missing, library_id', True, True, True),
        ('id, title, artist, album, album_artist, compilation, duration, missing', True, True, False),
        ('id, title, artist, album, duration, missing', True, False, False),
        ('id, title, artist, album, missing', False, False, False),
    )
    for query_cols, with_duration, with_compilation, with_lib in modes:
        try:
            seen = {}
            for ts_col in ('updated_at', 'created_at'):
                for row in db.execute(
                    f'SELECT {query_cols} FROM media_file WHERE {ts_col} >= ?',
                    (since_iso,),
                ).fetchall():
                    seen[str(row[0])] = row
            out = []
            for row in seen.values():
                album_artist = ''
                compilation = 0
                lib_id = None
                if with_lib:
                    sid, title, artist, album, album_artist, compilation, duration, missing, lib_id = row
                elif with_compilation:
                    sid, title, artist, album, album_artist, compilation, duration, missing = row
                elif with_duration:
                    sid, title, artist, album, duration, missing = row
                else:
                    sid, title, artist, album, missing = row
                    duration = 0
                if missing:
                    continue
                if allowed_libs is not None and with_lib and lib_id not in allowed_libs:
                    continue
                out.append({
                    'id': str(sid),
                    'title': title or '',
                    'artist': artist or '',
                    'album': album or '',
                    'album_artist': album_artist or '',
                    'compilation': compilation or 0,
                    'duration': _as_duration(duration),
                })
            return out
        except sqlite3.Error:
            continue
    return None


def _hydrate_candidates_from_nav_db(service, candidates):
    """按主键 IN (...) 批量补全少量候选曲目的 album_artist / compilation，避免重匹配时全表扫 nav_db。"""
    if not candidates:
        return candidates
    need_ids = [
        str(c['id']) for c in candidates
        if isinstance(c, dict) and c.get('id') and ('album_artist' not in c or 'compilation' not in c)
    ]
    if not need_ids:
        return candidates
    cfg = getattr(service, 'config', None) or {}
    nav_db = cfg.get('nav_db')
    if not nav_db or not Path(nav_db).exists():
        return candidates
    meta_by_id = {}
    try:
        db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
            for start in range(0, len(need_ids), 200):
                chunk = need_ids[start:start + 200]
                ph = ','.join('?' for _ in chunk)
                for row in db.execute(
                    f'SELECT id, album_artist, compilation FROM media_file WHERE id IN ({ph})',
                    chunk,
                ).fetchall():
                    meta_by_id[str(row[0])] = (row[1] or '', row[2] or 0)
    except Exception:
        return candidates
    if not meta_by_id:
        return candidates
    enriched = []
    for c in candidates:
        if isinstance(c, dict) and str(c.get('id') or '') in meta_by_id:
            aa, comp = meta_by_id[str(c['id'])]
            nc = dict(c)
            nc.setdefault('album_artist', aa)
            nc.setdefault('compilation', comp)
            enriched.append(nc)
        else:
            enriched.append(c)
    return enriched


def _load_catalog_map_index(state_dir: str, db=None, is_admin: bool = True, libs=None):
    """优先从轻量 state_dir/catalog-map.json 构建全库标题索引，并在提供只读 db 时按 updated_at 索引合并增量曲目，
    避免扫描数百万字歌词的大体积 navidrome.db。"""
    if not state_dir:
        return None
    catalog_path = Path(state_dir) / 'catalog-map.json'
    if not catalog_path.exists():
        return None
    try:
        data = load_catalog_map_cached(state_dir)
        if not data:
            return None
        nav_tracks = data.get('nav_tracks') or {}
        items = data.get('items') or {}
        if not isinstance(nav_tracks, dict) or not isinstance(items, dict):
            return None
        index = _NavIndex(complete=False, source='catalog-map')
        unmapped = 0
        seen_ids = set()
        for nav_id, plex_id in nav_tracks.items():
            item = items.get(str(plex_id)) if plex_id is not None else None
            if not isinstance(item, dict):
                unmapped += 1
                continue
            title = item.get('title') or ''
            t_norm = norm(title)
            if not t_norm:
                continue
            sid = str(nav_id)
            seen_ids.add(sid)
            index.setdefault(t_norm, []).append({
                'id': sid,
                'title': title,
                'artist': item.get('artist') or '',
                'album': item.get('album') or '',
                'duration': _as_duration(item.get('duration')),
            })
        index.unmapped = unmapped
        # 只有投影显式声明完整且不存在未映射项时，才能把“未命中”当成“确定不在库中”。
        explicit_complete = data.get('complete') is True or data.get('index_complete') is True
        index.complete = bool(explicit_complete and unmapped == 0)

        # 若 catalog-map.json 带近期 updated_at（<=48h）且提供了只读 db，通过索引拉取增量变更合并，
        # 合并后即可作为完整索引使用，避免机械盘上全表扫描 800MB+ navidrome.db 导致 30 分钟超时。
        updated_at = data.get('updated_at')
        if db is not None and isinstance(updated_at, (int, float)) and updated_at > 0:
            age_sec = time.time() - float(updated_at)
            if -3600 <= age_sec <= 48 * 3600 and len(nav_tracks) > 0:
                delta = _load_nav_db_delta_tracks(db, is_admin, libs, float(updated_at))
                if delta is not None:
                    for item in delta:
                        t_norm = norm(item.get('title') or '')
                        if not t_norm:
                            continue
                        sid = item['id']
                        bucket = index.setdefault(t_norm, [])
                        if sid in seen_ids:
                            for idx_pos, existing in enumerate(bucket):
                                if existing.get('id') == sid:
                                    bucket[idx_pos] = item
                                    break
                        else:
                            seen_ids.add(sid)
                            bucket.append(item)
                    if unmapped <= max(50, int(len(nav_tracks) * 0.02)):
                        index.complete = True
                        index.source = 'catalog-map+delta'
        return index or None
    except Exception as err:
        logger.debug('读取 catalog-map.json 建索引失败，将回退 nav_db: %s', err)
        return None


def _load_nav_db_index(service, uid, prefer_catalog_map: bool = True):
    """按用户权限构建内存标题索引（30 秒缓存）；全库权限优先直读 15MB catalog-map.json，受限用户回退只读 nav_db。
    prefer_catalog_map=False 时强制读取只读 nav_db（重匹配需要 album_artist/compilation 元数据时使用）。"""
    cfg = getattr(service, 'config', None) or {}
    nav_db = cfg.get('nav_db')
    if not nav_db or not Path(nav_db).exists():
        return None
    now_mono = time.monotonic()
    try:
        db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
        has_all_libs = False
        with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
            row = db.execute('SELECT is_admin FROM user WHERE id=?', (str(uid),)).fetchone()
            if row is None:
                return None
            is_admin = bool(row[0])
            if is_admin:
                scope_key = 'admin'
                libs = None
            else:
                libs = sorted(r[0] for r in db.execute(
                    'SELECT library_id FROM user_library WHERE user_id=?', (str(uid),)
                ).fetchall())
                if not libs:
                    return None
                scope_key = tuple(libs)
                try:
                    all_lib_ids = {r[0] for r in db.execute('SELECT id FROM library').fetchall()}
                    has_all_libs = bool(all_lib_ids) and set(libs) >= all_lib_ids
                except sqlite3.Error:
                    has_all_libs = False

            cache_key = (str(nav_db), scope_key, bool(prefer_catalog_map))
            with _NAV_DB_INDEX_GUARD:
                cached = _NAV_DB_INDEX_CACHE.get(cache_key)
                if cached and cached[0] > now_mono:
                    return cached[1]

            index = None
            if prefer_catalog_map and (is_admin or has_all_libs):
                index = _load_catalog_map_index(
                    str(cfg.get('state_dir') or '').strip(),
                    db=db,
                    is_admin=is_admin,
                    libs=libs,
                )

            if index is None:
                with_duration = True
                with_compilation = True
                rows = None
                modes = (
                    ('id, title, artist, album, album_artist, compilation, duration', True, True),
                    ('id, title, artist, album, duration', True, False),
                    ('id, title, artist, album', False, False),
                )
                for query_cols, with_duration, with_compilation in modes:
                    try:
                        if is_admin:
                            rows = db.execute(
                                'SELECT %s FROM media_file WHERE missing=0' % query_cols
                            ).fetchall()
                        else:
                            placeholders = ','.join('?' for _ in libs)
                            rows = db.execute(
                                'SELECT %s FROM media_file WHERE missing=0 AND library_id IN (%s)' % (query_cols, placeholders),
                                libs,
                            ).fetchall()
                        break
                    except sqlite3.Error:
                        rows = None
                        continue
                if rows is None:
                    raise sqlite3.Error('media_file 缺少可用字段')
                index = _NavIndex(complete=True, source='nav_db')
                for row in rows:
                    album_artist = ''
                    compilation = 0
                    if with_compilation:
                        sid, title, artist, album, album_artist, compilation, duration = row
                    elif with_duration:
                        sid, title, artist, album, duration = row
                    else:
                        sid, title, artist, album = row
                        duration = 0
                    t_norm = norm(title)
                    if not t_norm:
                        continue
                    index.setdefault(t_norm, []).append({
                        'id': str(sid),
                        'title': title or '',
                        'artist': artist or '',
                        'album': album or '',
                        'album_artist': album_artist or '',
                        'compilation': compilation or 0,
                        'duration': _as_duration(duration),
                    })
        if not index:
            return None
        with _NAV_DB_INDEX_GUARD:
            now_put = time.monotonic()
            expired = [k for k, v in _NAV_DB_INDEX_CACHE.items() if v[0] <= now_put]
            for k in expired:
                _NAV_DB_INDEX_CACHE.pop(k, None)
            while len(_NAV_DB_INDEX_CACHE) >= 8:
                oldest_key = min(_NAV_DB_INDEX_CACHE.items(), key=lambda kv: kv[1][0])[0]
                _NAV_DB_INDEX_CACHE.pop(oldest_key, None)
            _NAV_DB_INDEX_CACHE[cache_key] = (now_put + _NAV_DB_INDEX_TTL, index)
        return index
    except Exception as err:
        logger.warning('只读加载 nav_db 内存索引失败，回退 Subsonic search3: %s', err)
        return None


def _search_in_index(index, track):
    t_norm = norm(track.get('title'))
    if not t_norm:
        return None
    songs = index.get(t_norm)
    if not songs:
        return None
    return pick(
        songs,
        track.get('title') or '',
        track.get('artist') or '',
        album=track.get('album') or '',
        duration=track.get('duration'),
    )


MAX_SEARCH3_FALLBACK_TRACKS = 50
SEARCH3_FALLBACK_BUDGET_SECONDS = 60.0
SEARCH3_MAX_CONSECUTIVE_ERRORS = 3


def _fallback_search_tracks(client, tracks, *, max_tracks=MAX_SEARCH3_FALLBACK_TRACKS):
    """受控回退到 Subsonic search3：超过阈值拒绝批量回退，带总时间预算与连续异常熔断。"""
    items = list(tracks)
    if not items:
        return []
    if len(items) > max_tracks:
        raise AccountError(
            'temp_unavailable',
            f'本地曲库索引暂不可用，已中止 {len(items)} 首批量检索以避免过载，请稍后重试。',
        )
    deadline = time.monotonic() + SEARCH3_FALLBACK_BUDGET_SECONDS
    results = [None] * len(items)
    consecutive_errors = 0
    try:
        supports_raise = 'raise_on_error' in inspect.signature(search_one).parameters
    except (TypeError, ValueError):
        supports_raise = False
    has_timeout = hasattr(client, 'timeout')
    has_attempts = hasattr(client, 'read_attempts')
    old_timeout = getattr(client, 'timeout', None) if has_timeout else None
    old_attempts = getattr(client, 'read_attempts', None) if has_attempts else None
    try:
        if has_timeout:
            try:
                client.timeout = min(float(old_timeout or 90), 15.0)
            except Exception:
                pass
        if has_attempts:
            try:
                client.read_attempts = 1
            except Exception:
                pass
        for idx, track in enumerate(items):
            if time.monotonic() >= deadline:
                raise AccountError('temp_unavailable', '批量检索超出时间预算，请稍后重试。')
            try:
                if supports_raise:
                    results[idx] = search_one(client, track, raise_on_error=True)
                else:
                    results[idx] = search_one(client, track)
                consecutive_errors = 0
            except Exception:
                consecutive_errors += 1
                if consecutive_errors >= SEARCH3_MAX_CONSECUTIVE_ERRORS:
                    raise AccountError('temp_unavailable', 'Navidrome 检索连续超时，已熔断本轮同步，请稍后重试。')
    finally:
        if has_timeout:
            try:
                client.timeout = old_timeout
            except Exception:
                pass
        if has_attempts:
            try:
                client.read_attempts = old_attempts
            except Exception:
                pass
    return results


def _match_tracks_with_index(client, local_index, tracks, service=None, uid=None):
    """先用内存索引批量匹配；不完整索引出现大批量未命中（>20）时优先升级为只读 nav_db 完整索引，
    避免数千首缺歌并发打爆 Subsonic search3。"""
    if local_index is None:
        return _fallback_search_tracks(client, tracks)
    hits = [_search_in_index(local_index, t) for t in tracks]
    if not getattr(local_index, 'complete', True):
        miss_idx = [i for i, hit in enumerate(hits) if not (hit and hit.get('id'))]
        if miss_idx:
            if len(miss_idx) > 20 and service is not None and uid is not None:
                full_index = _load_nav_db_index(service, uid, prefer_catalog_map=False)
                if full_index is not None and getattr(full_index, 'complete', False):
                    for i in miss_idx:
                        hit = _search_in_index(full_index, tracks[i])
                        if hit and hit.get('id'):
                            hits[i] = hit
                    return hits
            fallback = _fallback_search_tracks(client, [tracks[i] for i in miss_idx])
            for i, hit in zip(miss_idx, fallback):
                if hit and hit.get('id'):
                    hits[i] = hit
    return hits


def client_for(service, uid):
    """用该用户自己的 Navidrome 凭据建 Subsonic 客户端（仅按单用户解密，避免全服遍历解密）。"""
    from daily import Client, account_for
    user = account_for(service.config, uid)
    if not user:
        raise AccountError('credential', '没有找到你的 Navidrome 账号，请重新 /login navi。')
    return Client(service.config.get('nav_url', 'http://127.0.0.1:4533'), user[1], user[2])


def _get_store_lock(path: Path) -> threading.RLock:
    key = str(Path(path).resolve())
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[key] = lock
        return lock


@contextmanager
def _locked_store(path: Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rlock = _get_store_lock(path)
    lock_file = path.with_name(path.name + '.lock')
    with rlock:
        lock_fp = None
        try:
            if fcntl is not None:
                lock_fp = open(lock_file, 'a+', encoding='utf-8')
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if lock_fp is not None:
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    lock_fp.close()
                except Exception:
                    pass


def legacy_store_path(service):
    return Path(service.config['state_dir']) / 'playlist-imports.json'


def store_path(service, uid=None):
    base = Path(service.config['state_dir'])
    if uid is None or str(uid) == '':
        return base / 'playlist-imports.json'
    digest = hashlib.sha256(str(uid).encode('utf-8')).hexdigest()[:16]
    return base / f'playlist-imports-{digest}.json'


def _read_store_unlocked(path: Path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning('读取导入状态文件失败 %s: %s', path, e)
        return {}


def _write_store_atomic_unlocked(path: Path, data, sync: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=str(path.parent),
            prefix=path.name + '.',
            suffix='.tmp',
            delete=False,
        ) as tf:
            tmp_path = tf.name
            json.dump(data, tf, ensure_ascii=False)
            tf.flush()
            if sync:
                try:
                    os.fsync(tf.fileno())
                except OSError:
                    pass
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _migrate_from_legacy(service, uid, user_path: Path):
    legacy = legacy_store_path(service)
    if not legacy.exists() or legacy == user_path:
        return {}
    with _locked_store(legacy):
        raw = _read_store_unlocked(legacy)
    if not isinstance(raw, dict) or not raw:
        return {}
    uid_str = str(uid)
    prefix = uid_str + ':'
    migrated = {}
    if isinstance(raw.get(uid_str), dict):
        migrated[uid_str] = dict(raw[uid_str])
    sessions = {
        k: v for k, v in (raw.get('_sessions') or {}).items()
        if isinstance(k, str) and k.startswith(prefix)
    }
    pending = {
        k: v for k, v in (raw.get('_pending') or {}).items()
        if isinstance(k, str) and k.startswith(prefix)
    }
    if sessions:
        migrated['_sessions'] = sessions
    if pending:
        migrated['_pending'] = pending
    if migrated:
        _write_store_atomic_unlocked(user_path, migrated)
    return migrated


def load_store(service, uid=None):
    path = store_path(service, uid=uid)
    with _locked_store(path):
        if path.exists():
            return path, _read_store_unlocked(path)
        if uid is not None and str(uid) != '':
            return path, _migrate_from_legacy(service, uid, path)
        return path, {}


def save_store(path, data):
    path = Path(path)
    with _locked_store(path):
        _write_store_atomic_unlocked(path, data)


def session_key(uid, key):
    return str(uid) + ':' + key


def _make_import_key(platform: str, source_id) -> str:
    sid = str(source_id or int(time.time()))
    key = f'{platform}:{sid}'
    # 确保回调 acct:pl|ingest|<key> 永远不超过 Telegram 64 字节上限
    if len(key.encode('utf-8')) > 36:
        short_hash = hashlib.sha1(sid.encode('utf-8')).hexdigest()[:16]
        key = f'{platform}:{short_hash}'
    return key


MAX_SESSIONS = 5


def prune(data):
    """清掉过期会话、超量会话与过量 pending，避免文件无限增长。"""
    now = time.time()
    sessions = data.get('_sessions') or {}
    for key in [k for k, v in sessions.items() if now - v.get('at', 0) > SESSION_TTL]:
        sessions.pop(key, None)
    if len(sessions) > MAX_SESSIONS:
        for stale in sorted(sessions, key=lambda k: sessions[k].get('at', 0))[:-MAX_SESSIONS]:
            sessions.pop(stale, None)
    bucket = data.get('_pending') or {}
    if len(bucket) > 40:
        for stale in sorted(bucket, key=lambda k: bucket[k].get('at', 0))[:-20]:
            bucket.pop(stale, None)


_LOGIN_REQUIRED_PATTERNS = (
    'need_login',
    'login',
    '登录',
    'cookie',
    '401',
    '403',
    'unauthorized',
    'forbidden',
    'private',
    '未公开',
    '隐私',
    '权限',
)


def _error_indicates_login_required(err) -> bool:
    msg = str(err or '').lower()
    return any(tok in msg for tok in _LOGIN_REQUIRED_PATTERNS)


def parse_via_musicops(url, platform, error_holder=None):
    """让 MusicOps 解析（它原生支持多平台）。失败返回 None 交给本地兜底，并在 error_holder 记录错误原因。"""
    try:
        import musicops_bridge
        result = musicops_bridge.resolve_playlist(url, platform='auto')
    except Exception as exc:
        if isinstance(error_holder, list):
            error_holder.append(str(exc))
        return None
    tracks = normalize_targets(result.get('targets'))
    declared = result.get('track_count')
    reason = str(result.get('reason') or '')
    incomplete = bool(result.get('complete') is False or result.get('incomplete') or result.get('truncated'))
    if not incomplete and declared and len(tracks) < int(declared):
        incomplete = True
        reason = f'MusicOps 歌单声明 {declared} 首，实际只取到 {len(tracks)} 首，结果可能不完整'
    if not tracks:
        if isinstance(error_holder, list) and reason:
            error_holder.append(reason)
        return None
    source_id = result.get('playlist_id') or ''
    if not source_id:
        for item in result.get('targets') or []:
            source_id = str(item.get('source_song_id') or item.get('target_id') or '')
            if source_id:
                break
    return {
        'name': result.get('name') or None,
        'tracks': tracks,
        'declared': declared,
        'complete': not incomplete,
        'incomplete': incomplete,
        'truncated': bool(result.get('truncated')) or incomplete,
        'state': result.get('state'),
        'reason': reason,
        'source_id': source_id or str(int(time.time())),
    }


def sub_sync_store_path(service):
    return Path(service.config['state_dir']) / 'sub-playlist-sync.json'


def _sub_sync_key(tg, playlist_id='', url=''):
    pid = str(playlist_id or '').strip()
    if pid:
        return f'{int(tg)}:{pid}'
    digest = hashlib.sha1(str(url or '').strip().encode('utf-8')).hexdigest()[:12]
    return f'{int(tg)}:url:{digest}'


def _fetch_remote_playlist(url, error_holder=None):
    """拉取远端歌单最新曲目（网易云/QQ 走本地接口，其余走 MusicOps）。"""
    u = str(url or '').strip()
    platform = platform_of(u)
    if not platform:
        raise AccountError(
            'unsupported',
            '暂不支持这个平台的链接。支持：网易云、QQ 音乐、酷狗、酷我、汽水、咪咕、'
            'bilibili、Apple Music、Spotify、YouTube Music、Deezer、Qobuz。',
        )
    playlist = None
    origin = 'local'
    if platform == 'netease':
        try:
            playlist = fetch_netease(u)
        except Exception as e:
            logger.warning('本地解析网易云歌单失败，回退 MusicOps: %s', e)
            if isinstance(error_holder, list):
                error_holder.append(str(e))
            playlist = None
    elif platform == 'qqmusic':
        try:
            playlist = fetch_qq(u)
        except Exception as e:
            logger.warning('本地解析 QQ 音乐歌单失败，回退 MusicOps: %s', e)
            if isinstance(error_holder, list):
                error_holder.append(str(e))
            playlist = None
    elif platform == 'applemusic':
        try:
            playlist = fetch_applemusic(u)
        except Exception as e:
            logger.warning('本地解析 Apple Music 歌单失败，回退 MusicOps: %s', e)
            if isinstance(error_holder, list):
                error_holder.append(str(e))
            playlist = None
        if playlist and playlist.get('incomplete'):
            # Apple 页面 SSR 偶尔只暴露部分曲目；若本地结果不完整，再让 MusicOps 解析一次，
            # 只有更完整/更全时才采用，避免把缺曲结果当成完整导入/同步来源。
            fallback = parse_via_musicops(u, platform, error_holder=error_holder)
            if fallback and (not fallback.get('incomplete')
                             or len(fallback.get('tracks') or []) > len(playlist.get('tracks') or [])):
                playlist = fallback
                origin = 'musicops'
    if not playlist:
        playlist = parse_via_musicops(u, platform, error_holder=error_holder)
        origin = 'musicops'
    return platform, origin, playlist


def _build_entry_index(entries):
    """构建已有 Navidrome 歌单曲目的标题→候选索引，避免重复 search3 并支持保序对齐。"""
    index = {}
    for entry in entries or []:
        t_norm = norm(entry.get('title'))
        sid = str(entry.get('id') or '').strip()
        if not t_norm or not sid:
            continue
        index.setdefault(t_norm, []).append({
            'id': sid,
            'title': entry.get('title') or '',
            'artist': entry.get('artist') or '',
            'album': entry.get('album') or '',
            'duration': _as_duration(entry.get('duration')),
        })
    return index


def _find_matching_entry_id(track, entry_index):
    t_norm = norm(track.get('title'))
    if not t_norm or t_norm not in entry_index:
        return None
    candidates = entry_index[t_norm]
    if candidates and not isinstance(candidates[0], dict):
        # 兼容旧格式：(artist_tokens, sid)
        candidates = [
            {'id': sid, 'title': '', 'artist': '', 'album': '', 'duration': 0.0}
            for _, sid in candidates
        ]
    hit = pick(
        candidates,
        track.get('title') or '',
        track.get('artist') or '',
        album=track.get('album') or '',
        duration=track.get('duration'),
    )
    return str(hit['id']) if hit else None


def _track_already_in_playlist(track, entry_index):
    return _find_matching_entry_id(track, entry_index) is not None


def register_sync_stage(service, tg, uid, url, playlist_id='', name='', nav_pl_id='', backfill_once=False):
    """登记一条订阅歌单与用户私有歌单的长期增量同步关系。"""
    u = str(url or '').strip()
    pid = str(playlist_id or '').strip()
    if not u and not pid:
        raise AccountError('invalid', '缺少歌单链接或订阅 ID，无法登记自动同步。')
    nav_pl_id = str(nav_pl_id or '').strip()
    clean_name = str(name or '').strip()[:120]

    # 若未显式传入 nav_pl_id，尝试从该用户最近导入记录里关联同名或同来源歌单
    if not nav_pl_id:
        _, user_store = load_store(service, uid=uid)
        mine = user_store.get(str(uid)) or {}
        if isinstance(mine, dict):
            candidates = sorted(mine.values(), key=lambda x: -float((x or {}).get('at') or 0))
            for rec in candidates:
                if not isinstance(rec, dict) or not rec.get('nav_id'):
                    continue
                rec_name = str(rec.get('name') or rec.get('source_name') or '').strip()
                if clean_name and rec_name == clean_name:
                    nav_pl_id = str(rec['nav_id'])
                    break

    sync_path = sub_sync_store_path(service)
    skey = _sub_sync_key(tg, playlist_id=pid, url=u)
    now = time.time()
    with _locked_store(sync_path):
        store = _read_store_unlocked(sync_path)
        items = store.get('items')
        if not isinstance(items, dict):
            items = {}
        existing = items.get(skey) if isinstance(items.get(skey), dict) else {}
        record = {
            'tg_id': int(tg),
            'nav_uid': str(uid),
            'playlist_id': pid or existing.get('playlist_id', ''),
            'url': u or existing.get('url', ''),
            'name': clean_name or existing.get('name', ''),
            'nav_pl_id': nav_pl_id or existing.get('nav_pl_id', ''),
            'created_at': existing.get('created_at') or now,
            'updated_at': now,
            'last_sync_at': existing.get('last_sync_at') or 0,
            'last_remote_count': existing.get('last_remote_count') or 0,
            'last_nav_count': existing.get('last_nav_count') or 0,
            'last_added': existing.get('last_added') or 0,
        }
        if backfill_once:
            record['backfill_once'] = True
        items[skey] = record
        store['items'] = items
        _write_store_atomic_unlocked(sync_path, store)
    return {'registered': True, 'key': skey, 'item': record}


def unregister_sync_stage(service, tg, playlist_id='', url=''):
    """取消订阅时移除对应的用户歌单自动同步绑定。"""
    pid = str(playlist_id or '').strip()
    u = str(url or '').strip()
    sync_path = sub_sync_store_path(service)
    removed = 0
    with _locked_store(sync_path):
        store = _read_store_unlocked(sync_path)
        items = store.get('items')
        if isinstance(items, dict):
            to_del = []
            for k, v in items.items():
                if not isinstance(v, dict):
                    continue
                if tg is not None and int(v.get('tg_id') or 0) != int(tg):
                    continue
                if pid and str(v.get('playlist_id') or '').strip() == pid:
                    to_del.append(k)
                elif u and str(v.get('url') or '').strip() == u:
                    to_del.append(k)
            for k in to_del:
                items.pop(k, None)
                removed += 1
            if removed:
                store['items'] = items
                _write_store_atomic_unlocked(sync_path, store)
    return {'unregistered': removed}


def unregister_all_syncs_for_user(service_or_config, tg_id):
    """解绑 Navidrome 时级联清理该用户的全部订阅歌单自动同步记录。"""
    if isinstance(service_or_config, dict):
        state_dir = service_or_config.get('state_dir') or ''
        sync_path = Path(state_dir) / 'sub-playlist-sync.json' if state_dir else Path('/tmp/sub-playlist-sync.json')
    else:
        sync_path = sub_sync_store_path(service_or_config)
    removed = 0
    if not sync_path.exists():
        return 0
    with _locked_store(sync_path):
        store = _read_store_unlocked(sync_path)
        items = store.get('items')
        if isinstance(items, dict):
            to_del = [
                k for k, v in items.items()
                if isinstance(v, dict) and int(v.get('tg_id') or 0) == int(tg_id)
            ]
            for k in to_del:
                items.pop(k, None)
                removed += 1
            if removed:
                store['items'] = items
                _write_store_atomic_unlocked(sync_path, store)
    return removed


def _extract_source_id_from_import_url(url: str) -> str:
    u = str(url or '').strip()
    if not u:
        return ''
    m = NETEASE_RE.search(u)
    if m:
        return m.group(1)
    try:
        parsed = urllib.parse.urlparse(u)
        qs = urllib.parse.parse_qs(parsed.query)
        for k in ('id', 'playlist_id', 'disstid', 'list'):
            vals = qs.get(k) or []
            if vals and vals[0].strip():
                return vals[0].strip()
        segs = [s for s in (parsed.path or '').split('/') if s]
        if segs:
            return segs[-1]
    except Exception:
        pass
    return ''


def _sync_nav_id_to_sync_store(service, uid, old_nav_id='', new_nav_id='', new_name='', url='', import_key=''):
    """导入侧重建/覆盖歌单后，同步更新 sub-playlist-sync.json 中匹配的 nav_pl_id。"""
    if not new_nav_id:
        return
    sync_path = sub_sync_store_path(service)
    if not sync_path.exists():
        return
    uid_str = str(uid)
    old_id = str(old_nav_id or '').strip()
    u = str(url or '').strip()
    imp_key = str(import_key or '').strip()
    want_sid = _extract_source_id_from_import_url(u)
    with _locked_store(sync_path):
        store = _read_store_unlocked(sync_path)
        items = store.get('items')
        if not isinstance(items, dict):
            return
        changed = False
        for rec in items.values():
            if not isinstance(rec, dict):
                continue
            rec_nav_uid = str(rec.get('nav_uid') or '').strip()
            if rec_nav_uid:
                if rec_nav_uid != uid_str:
                    continue
            elif str(rec.get('tg_id') or '').strip() != uid_str:
                continue
            matched = False
            rec_url = str(rec.get('url') or '').strip()
            if old_id and str(rec.get('nav_pl_id') or '').strip() == old_id:
                matched = True
            elif u and rec_url == u:
                matched = True
            elif imp_key and rec_url:
                rec_plat = platform_of(rec_url)
                rec_sid = _extract_source_id_from_import_url(rec_url)
                if rec_plat and rec_sid and _make_import_key(rec_plat, rec_sid) == imp_key:
                    matched = True
            elif want_sid and rec_url and _extract_source_id_from_import_url(rec_url) == want_sid:
                # 不同平台的歌单可能使用相同的纯数字 ID（如网易云 playlist?id=123 与 QQ 歌单 123），
                # 必须同时比对平台，避免把另一条订阅的 nav_pl_id 误改到本次重建的歌单上。
                rec_plat = platform_of(rec_url)
                want_plat = platform_of(u) if u else ''
                if not rec_plat or not want_plat or rec_plat == want_plat:
                    matched = True
            if matched and str(rec.get('nav_pl_id') or '') != str(new_nav_id):
                rec['nav_pl_id'] = str(new_nav_id)
                if new_name:
                    rec['name'] = new_name
                rec['updated_at'] = time.time()
                changed = True
        if changed:
            store['items'] = items
            _write_store_atomic_unlocked(sync_path, store)


def _sync_nav_id_to_import_store(service, uid, old_nav_id='', new_nav_id='', new_name=''):
    """同步侧重建歌单后，同步更新按用户隔离的导入历史里的 nav_id，防止两套 ID 漂移。"""
    if not uid or not new_nav_id or str(old_nav_id or '') == str(new_nav_id):
        return
    path = store_path(service, uid=uid)
    if not path.exists():
        legacy = legacy_store_path(service)
        if not legacy.exists():
            return
        path = legacy
    uid_str = str(uid)
    old_id = str(old_nav_id or '').strip()
    with _locked_store(path):
        latest = _read_store_unlocked(path)
        mine = latest.get(uid_str)
        if not isinstance(mine, dict):
            return
        changed = False
        for entry in mine.values():
            if not isinstance(entry, dict):
                continue
            if (old_id and str(entry.get('nav_id') or '').strip() == old_id) or (
                not old_id and new_name and str(entry.get('name') or '').strip() == str(new_name).strip()
            ):
                entry['nav_id'] = str(new_nav_id)
                if new_name:
                    entry['name'] = new_name
                changed = True
        if changed:
            latest[uid_str] = mine
            _write_store_atomic_unlocked(path, latest)


def list_sync_stage(service, tg):
    sync_path = sub_sync_store_path(service)
    with _locked_store(sync_path):
        store = _read_store_unlocked(sync_path)
    items = store.get('items') if isinstance(store.get('items'), dict) else {}
    mine = [
        v for v in items.values()
        if isinstance(v, dict) and int(v.get('tg_id') or 0) == int(tg)
    ]
    mine.sort(key=lambda x: -float(x.get('updated_at') or x.get('created_at') or 0))
    return {'items': mine, 'count': len(mine)}


def _nav_username(service, uid):
    """从只读 nav_db 查 Navidrome 用户名；Subsonic 返回的 playlist.owner 是用户名而非 user.id。
    nav_db 不可用时回退只读账户库 accounts.nav_username，避免覆盖校验误拒当前用户歌单。"""
    cfg = getattr(service, 'config', None) or {}
    nav_db = cfg.get('nav_db')
    if nav_db and Path(nav_db).exists():
        try:
            db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
                row = db.execute('SELECT user_name FROM user WHERE id=?', (str(uid),)).fetchone()
            if row and str(row[0] or '').strip():
                return str(row[0]).strip()
        except Exception as exc:
            logger.debug('只读 nav_db 查询用户名失败，尝试账户库回退: %s', exc)
    candidates = []
    db_path = getattr(service, 'db_path', None)
    if db_path:
        candidates.append(Path(db_path))
    if cfg.get('account_db'):
        candidates.append(Path(cfg['account_db']))
    for path in candidates:
        try:
            if not path.exists():
                continue
            db_uri = path.resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone():
                    continue
                row = db.execute('SELECT nav_username FROM accounts WHERE nav_id=?', (str(uid),)).fetchone()
            if row and str(row[0] or '').strip():
                return str(row[0]).strip()
        except Exception as exc:
            logger.debug('只读账户库查询 nav_username 失败: %s', exc)
    return None


def _nav_playlist_meta(service, playlist_id):
    """只读 nav_db 查歌单 publicity/rules/owner_id；返回 None 表示数据库不可用或查询失败。"""
    nav_db = (getattr(service, 'config', None) or {}).get('nav_db')
    target_id = str(playlist_id or '').strip()
    if not nav_db or not Path(nav_db).exists() or not target_id:
        return None
    try:
        db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
            row = db.execute(
                'SELECT id, name, public, owner_id, rules FROM playlist WHERE id = ?',
                (target_id,),
            ).fetchone()
        if not row:
            return {'found': False}
        rules = str(row[4] or '').strip()
        return {
            'found': True,
            'id': str(row[0]),
            'name': str(row[1] or ''),
            'public': bool(row[2]),
            'owner_id': str(row[3] or ''),
            'rules': rules,
            'is_smart': bool(rules),
        }
    except Exception as exc:
        logger.debug('只读 nav_db 查询歌单元数据失败: %s', exc)
        return None


def _owner_matches(owner, uid, nav_username=None):
    """比对 Subsonic playlist.owner（用户名）与当前 Navidrome user.id/用户名；无法解析时仅按明确匹配放行。"""
    owner = str(owner or '').strip()
    if not owner:
        return True
    if owner == str(uid):
        return True
    if nav_username and owner.casefold() == str(nav_username).strip().casefold():
        return True
    return False


def _is_explicit_playlist_missing(err) -> bool:
    """仅 Subsonic 明确的 code=70（歌单不存在）视为不存在；代理 404/502 的 not found 不算。"""
    msg = str(err or '')
    return bool(re.search(r'["\']?code["\']?\s*[=:]\s*70\b', msg)) or bool(re.search(r'\bcode=70\b', msg, re.I))


def _apply_presented_signature(value):
    try:
        from pin_chart_playlists import apply_presented_signature
    except Exception:
        import sys
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        from pin_chart_playlists import apply_presented_signature
    return apply_presented_signature(value)


def _ensure_nav_playlist_signature(client, playlist_id, existing_comment=None):
    """写入/更新歌单后补齐统一署名；existing_comment 为 None 时读取当前歌单注释。"""
    if not playlist_id:
        return
    try:
        if existing_comment is None:
            pl = (client.call('getPlaylist', id=playlist_id) or {}).get('playlist') or {}
            existing_comment = pl.get('comment') or ''
        desired = _apply_presented_signature(existing_comment)
        if desired != (existing_comment or ''):
            client.call('updatePlaylist', playlistId=playlist_id, comment=desired)
    except Exception as err:
        logger.warning('歌单署名更新失败 %s: %s', playlist_id, str(err)[:120])


def _load_nav_playlist_via_db(service, uid, nav_pl_id='', name=''):
    """若本机可只读访问 nav_db，直接读取私有歌单与严格保序的曲目序列，避免大歌单 getPlaylist HTTP 超时。"""
    nav_db = (getattr(service, 'config', None) or {}).get('nav_db')
    if not nav_db or not Path(nav_db).exists():
        return None
    target_id = str(nav_pl_id or '').strip()
    target_name = str(name or '').strip()
    if not target_id and not target_name:
        return None
    try:
        db_uri = Path(nav_db).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(db_uri, uri=True, timeout=5)) as db:
            pl_row = None
            miss_reason = 'missing'
            if target_id:
                row = db.execute(
                    'SELECT id, name, public, owner_id, rules FROM playlist WHERE id = ?',
                    (target_id,),
                ).fetchone()
                if row:
                    if bool(row[2]):
                        miss_reason = 'public'
                    elif str(row[3] or '') != str(uid):
                        miss_reason = 'not_owned'
                    elif str(row[4] or '').strip():
                        miss_reason = 'smart'
                    else:
                        pl_row = row
            else:
                rows = db.execute(
                    'SELECT id, name, public, owner_id, rules FROM playlist '
                    "WHERE owner_id = ? AND public = 0 AND (rules IS NULL OR rules = '')",
                    (str(uid),),
                ).fetchall()
                for row in rows:
                    if str(row[1] or '').strip() == target_name:
                        pl_row = row
                        break
            if not pl_row:
                return {'found': False, 'playlist': None, 'reason': miss_reason}
            pid, pname, pub, _, _ = pl_row
            comment = ''
            try:
                crow = db.execute('SELECT comment FROM playlist WHERE id = ?', (str(pid),)).fetchone()
                if crow:
                    comment = str(crow[0] or '')
            except Exception:
                comment = ''
            track_rows = db.execute(
                'SELECT m.id, m.title, m.artist, m.album, m.duration, m.missing '
                'FROM playlist_tracks pt '
                'JOIN media_file m ON m.id = pt.media_file_id '
                'WHERE pt.playlist_id = ? '
                'ORDER BY pt.id ASC',
                (str(pid),),
            ).fetchall()
            total_tracks = int(db.execute(
                'SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ?',
                (str(pid),),
            ).fetchone()[0] or 0)
            return {
                'found': True,
                'playlist': {
                    'id': str(pid),
                    'name': str(pname or ''),
                    'comment': comment,
                    'public': bool(pub),
                    'songCount': total_tracks,
                    'entry': [
                        {
                            'id': str(sid), 'title': title or '', 'artist': artist or '',
                            'album': album or '', 'duration': duration or 0,
                        }
                        for sid, title, artist, album, duration, missing in track_rows
                        if sid and not missing
                    ],
                },
            }
    except Exception as exc:
        logger.debug('只读 nav_db 读取歌单失败，将回退 Subsonic HTTP: %s', exc)
        return None


def _sync_single_subscription(service, record, prefetched_playlist=None):
    """增量同步单个已登记的订阅歌单到该用户的 Navidrome 私有歌单。"""
    nav_uid = str(record.get('nav_uid') or '').strip()
    url = str(record.get('url') or '').strip()
    if not nav_uid or not url:
        return {'status': 'skipped', 'reason': 'missing_uid_or_url', 'added': 0}

    if prefetched_playlist is not None:
        playlist = prefetched_playlist
    else:
        _, _, playlist = _fetch_remote_playlist(url)
    if not playlist or not playlist.get('tracks'):
        return {'status': 'fetch_failed', 'reason': 'empty_remote', 'added': 0}

    remote_tracks = playlist['tracks'][:MAX_TRACKS]
    pl_name = str(record.get('name') or playlist.get('name') or '订阅歌单').strip()[:120]

    client = client_for(service, nav_uid)
    nav_username = _nav_username(service, nav_uid)
    nav_pl_id = str(record.get('nav_pl_id') or '').strip()
    existing_entries = []
    playlist_exists = False
    allow_name_lookup = False
    pl_obj = None

    def _validate_pl(pl_obj):
        if not pl_obj or not pl_obj.get('id'):
            return False
        if pl_obj.get('public'):
            return False
        if pl_obj.get('isSmart') or str(pl_obj.get('rules') or '').strip():
            return False
        owner = str(pl_obj.get('owner') or '').strip()
        if owner and not _owner_matches(owner, nav_uid, nav_username):
            return False
        return True

    # 1. 查找已有私有歌单（优先只读 nav_db；数据库明确不可用/过滤时区分处理）
    if nav_pl_id:
        db_lookup = _load_nav_playlist_via_db(service, nav_uid, nav_pl_id=nav_pl_id)
        if db_lookup is not None and db_lookup.get('found') and db_lookup.get('playlist'):
            pl_obj = db_lookup['playlist']
            playlist_exists = True
            existing_entries = pl_obj.get('entry') or []
            pl_name = str(pl_obj.get('name') or pl_name)[:120]
        elif db_lookup is not None and db_lookup.get('reason') in ('public', 'not_owned', 'smart'):
            # 该 ID 确实存在但不是本用户的普通私有歌单，禁止回退 HTTP 后覆盖。
            logger.warning('订阅歌单 %s 指向不可覆盖的歌单(%s)，改为新建私有歌单', nav_pl_id, db_lookup.get('reason'))
            nav_pl_id = ''
        else:
            try:
                pl_obj = (client.call('getPlaylist', id=nav_pl_id) or {}).get('playlist') or {}
                # Subsonic 不一定返回 rules/isSmart，优先用只读 nav_db 元数据补充校验。
                meta = _nav_playlist_meta(service, nav_pl_id)
                if meta and meta.get('found'):
                    if meta.get('public') or meta.get('is_smart') or str(meta.get('owner_id') or '') != nav_uid:
                        logger.warning('订阅歌单 %s 为公开/智能/他人歌单(nav_db)，改为新建私有歌单', nav_pl_id)
                        nav_pl_id = ''
                        pl_obj = {}
                    else:
                        pl_obj = dict(pl_obj)
                        pl_obj['public'] = bool(pl_obj.get('public') or meta.get('public'))
                        if not pl_obj.get('owner'):
                            pl_obj['owner'] = nav_username or ''
                        if meta.get('is_smart'):
                            pl_obj['isSmart'] = True
                if pl_obj and _validate_pl(pl_obj):
                    playlist_exists = True
                    existing_entries = pl_obj.get('entry') or []
                    pl_name = str(pl_obj.get('name') or pl_name)[:120]
                elif pl_obj.get('id'):
                    logger.warning('订阅歌单 %s 为公开/智能/他人歌单，改为新建私有歌单', nav_pl_id)
                    nav_pl_id = ''
            except Exception as e:
                # 只有明确确认不存在（Subsonic code=70）时才继续；超时/连接/服务端临时错误直接中止本轮，绝不重复建单
                if not _is_explicit_playlist_missing(e):
                    raise RuntimeError(f'读取已有歌单 {nav_pl_id} 临时失败，跳过本轮防止重复建单: {e}') from e
                # 绑定 ID 已确认不存在：同名歌单可能是用户自建，不能按名称认领覆盖，直接新建。
                nav_pl_id = ''
    else:
        # 绑定 ID 丢失后只有显式标记才允许按名称认领旧歌单
        allow_name_lookup = bool(record.get('nav_claim_by_name'))

    if not playlist_exists and allow_name_lookup:
        db_name_lookup = _load_nav_playlist_via_db(service, nav_uid, name=pl_name)
        if db_name_lookup is not None and db_name_lookup.get('found') and db_name_lookup.get('playlist'):
            pl_obj = db_name_lookup['playlist']
            nav_pl_id = str(pl_obj.get('id') or '')
            if nav_pl_id:
                existing_entries = pl_obj.get('entry') or []
                playlist_exists = True
        else:
            # 枚举已有歌单若失败，直接抛错中止本轮，绝不允许盲目 createPlaylist 造成重复歌单
            all_pls = ((client.call('getPlaylists') or {}).get('playlists') or {}).get('playlist') or []
            for row in all_pls:
                if row.get('public') or row.get('readonly') or row.get('isSmart'):
                    continue
                owner = str(row.get('owner') or '').strip()
                if owner and not _owner_matches(owner, nav_uid, nav_username):
                    continue
                if str(row.get('name') or '').strip() == pl_name:
                    cand_id = str(row.get('id') or '')
                    if cand_id:
                        pl_obj = (client.call('getPlaylist', id=cand_id) or {}).get('playlist') or {}
                        if _validate_pl(pl_obj):
                            nav_pl_id = str(pl_obj.get('id') or cand_id)
                            existing_entries = pl_obj.get('entry') or []
                            playlist_exists = True
                            break

    base_comment = None
    if playlist_exists and isinstance(pl_obj, dict) and 'comment' in pl_obj:
        base_comment = pl_obj.get('comment') or ''

    existing_ids = [str(x.get('id')) for x in existing_entries if x.get('id')]
    existing_id_set = set(existing_ids)
    entry_index = _build_entry_index(existing_entries)
    existing_meta_by_id = {}
    for entry in existing_entries or []:
        sid = str(entry.get('id') or '').strip()
        if not sid:
            continue
        existing_meta_by_id[sid] = {
            'id': sid,
            'title': entry.get('title') or '',
            'artist': entry.get('artist') or '',
            'album': entry.get('album') or '',
            'album_artist': entry.get('album_artist') or '',
            'compilation': entry.get('compilation') or 0,
            'duration': _as_duration(entry.get('duration')),
        }

    # 2. 按原歌单严格顺序构造目标序列：已有条目优先复用原 song_id，未命中条目再检索曲库并按原索引回填。
    #    若已有条目专辑与远端目标不一致（例如先入库了群星合辑版、之后原专辑到库），
    #    重新在曲库中挑选更合适的原专辑版本，避免旧匹配永久冻结。
    local_index = None

    def _local_library_index():
        nonlocal local_index
        if local_index is None:
            local_index = _load_nav_db_index(service, nav_uid)
        return local_index

    def _rematch_library_index():
        index = _local_library_index()
        # catalog-map+delta 已具备增量完整性，候选条目可通过主键按需补全 album_artist/compilation，
        # 无需全表扫描 800MB+ navidrome.db；仅当 catalog-map 未合并增量（complete=False）时才回退 nav_db。
        if (
            index is not None
            and getattr(index, 'source', '') == 'catalog-map'
            and not getattr(index, 'complete', False)
        ):
            fallback = _load_nav_db_index(service, nav_uid, prefer_catalog_map=False)
            if fallback is not None:
                return fallback
        return index

    ordered_slots = [None] * len(remote_tracks)
    missing_indices = []
    missing_tracks = []
    replaced_existing_ids = set()
    for idx, t in enumerate(remote_tracks):
        matched_sid = _find_matching_entry_id(t, entry_index)
        if matched_sid:
            want_album = norm(t.get('album') or '')
            existing_meta = existing_meta_by_id.get(str(matched_sid)) or {}
            if want_album and norm(existing_meta.get('album') or '') != want_album:
                library_index = _rematch_library_index()
                if library_index is not None:
                    candidates = [existing_meta] if existing_meta else []
                    for candidate in library_index.get(norm(t.get('title') or ''), []) or []:
                        if str(candidate.get('id') or '') != str(matched_sid):
                            candidates.append(candidate)
                    if candidates:
                        candidates = _hydrate_candidates_from_nav_db(service, candidates)
                        better = pick(
                            candidates,
                            t.get('title') or '',
                            t.get('artist') or '',
                            album=t.get('album') or '',
                            duration=t.get('duration'),
                        )
                        if better and better.get('id') and str(better.get('id')) != str(matched_sid):
                            replaced_existing_ids.add(str(matched_sid))
                            matched_sid = str(better['id'])
        if matched_sid:
            ordered_slots[idx] = matched_sid
        else:
            missing_indices.append(idx)
            missing_tracks.append(t)

    if missing_tracks:
        hits = _match_tracks_with_index(client, _local_library_index(), missing_tracks, service=service, uid=nav_uid)
        for idx, hit in zip(missing_indices, hits):
            if hit and hit.get('id'):
                ordered_slots[idx] = str(hit['id'])

    ordered_remote_ids = [sid for sid in ordered_slots if sid]
    remote_id_set = set(ordered_remote_ids)
    # 保留用户手动添加到私有歌单但不在原远程歌单匹配结果中的曲目（附加在末尾，不误删）；
    # 被重新匹配替换掉的旧版本不算手动附加，否则同一首歌会同时保留错误版本。
    extra_user_ids = [sid for sid in existing_ids if sid not in remote_id_set and sid not in replaced_existing_ids]

    # 3. 按原顺序结合已有条目按 Plex guid 去重，保证严格保序且无重复条目。
    desired_ids = []
    if ordered_remote_ids or extra_user_ids:
        desired_ids, _ = dedupe_by_plex(service.config, ordered_remote_ids + extra_user_ids)

    added_count = len([sid for sid in desired_ids if sid not in existing_id_set])
    order_changed = bool(desired_ids) and (desired_ids != existing_ids)
    reordered = False

    # 防截断保护：待写入曲目数明显低于现有歌单（且非显式清空/归档）时拒绝重写，防止远程歌单
    # 部分拉取（如接口超时只返回几百首）被误当成用户大幅删歌，把 2500+ 首歌单覆盖成 800 首。
    guard_message = truncation_guard_block(
        existing_ids, desired_ids, order_changed, record.get('allow_truncate'), playlist_exists)
    if guard_message:
        raise AccountError('temporary', guard_message)

    # 4. 写入 Navidrome 私有歌单：纯尾部追加用 updatePlaylist，中间插入或乱序时用 createPlaylist(playlistId=...) 原地保序重写。
    comment_sent = False
    if desired_ids and order_changed:
        is_pure_tail_append = (
            playlist_exists
            and nav_pl_id
            and len(desired_ids) > len(existing_ids)
            and desired_ids[:len(existing_ids)] == existing_ids
        )
        if is_pure_tail_append:
            tail_ids = desired_ids[len(existing_ids):]
            base_len = len(existing_ids)
            for offset in range(0, len(tail_ids), WRITE_BATCH_SIZE):
                chunk = tail_ids[offset:offset + WRITE_BATCH_SIZE]
                if chunk:
                    _append_chunk_with_retry(client, nav_pl_id, chunk, desired_ids, base_len + offset)
        else:
            reordered = playlist_exists and bool(existing_ids)
            rewrite_existing_id = nav_pl_id if (playlist_exists and nav_pl_id) else ''
            intent_key = None
            if rewrite_existing_id and write_intent is not None:
                # 写入前持久化恢复意图：中途被杀（如 systemd 超时 SIGTERM）时下轮启动自愈补全
                intent_key = str(record.get('playlist_id') or rewrite_existing_id)
                write_intent.save_intent(service.config, intent_key, {
                    'nav_pl_id': rewrite_existing_id,
                    'name': pl_name,
                    'expected_ids': list(desired_ids),
                    'previous_ids': list(existing_ids),
                    'owner_uid': nav_uid,
                    'source': 'subscription-sync',
                })
            try:
                if rewrite_existing_id:
                    if not _rewrite_playlist_inplace(client, rewrite_existing_id, pl_name, desired_ids):
                        raise AccountError('temporary', '歌单重写后回读校验未通过 %s（恢复意图已保留）' % rewrite_existing_id)
                else:
                    first_chunk = desired_ids[:WRITE_BATCH_SIZE]
                    res = client.call('createPlaylist', name=pl_name, songId=list(first_chunk), public='false')
                    created_pl = (res or {}).get('playlist') or {}
                    returned_id = str(created_pl.get('id') or '')
                    if not returned_id:
                        raise AccountError('write_failed', 'Navidrome 未确认歌单创建或重写。')
                    nav_pl_id = returned_id
                    for offset in range(WRITE_BATCH_SIZE, len(desired_ids), WRITE_BATCH_SIZE):
                        chunk = desired_ids[offset:offset + WRITE_BATCH_SIZE]
                        if chunk:
                            _append_chunk_with_retry(client, nav_pl_id, chunk, desired_ids, offset)
                    # 新建歌单没有旧内容可破坏：回读校验尽力而为（失败仅告警），
                    # 万一残缺由下一轮增量同步的重写路径（带恢复意图）自动补齐
                    try:
                        actual_ids = _nav_playlist_ids(client, nav_pl_id)
                        if actual_ids is not None and actual_ids != list(desired_ids):
                            logger.warning('歌单新建后回读校验不一致 %s: 实际 %d 首, 期望 %d 首',
                                           nav_pl_id, len(actual_ids), len(desired_ids))
                    except Exception as verify_err:
                        logger.warning('歌单新建后回读校验异常 %s: %s（下一轮增量同步自动补齐）',
                                       nav_pl_id, verify_err)
            except Exception:
                # 首块 createPlaylist(playlistId=...) 已清空旧内容时，分批追加失败不能留下被截断的歌单。
                if rewrite_existing_id:
                    restored = False
                    try:
                        restored = _rewrite_playlist_inplace(client, rewrite_existing_id, pl_name, list(existing_ids))
                    except Exception as err:
                        logger.warning('歌单重写失败后恢复原曲目失败 %s: %s', rewrite_existing_id, err)
                    if restored and intent_key:
                        # 即时恢复成功才清除意图；恢复也失败时保留意图等待下轮自愈
                        write_intent.clear_intent(service.config, intent_key)
                raise
            if intent_key:
                write_intent.clear_intent(service.config, intent_key)
            comment_sent = False
            try:
                update_kwargs = {'playlistId': nav_pl_id, 'public': 'false'}
                if base_comment is not None:
                    desired_comment = _apply_presented_signature(base_comment)
                    if desired_comment != base_comment:
                        update_kwargs['comment'] = desired_comment
                        comment_sent = True
                elif not playlist_exists:
                    update_kwargs['comment'] = _apply_presented_signature('')
                    comment_sent = True
                client.call('updatePlaylist', **update_kwargs)
            except Exception:
                pass
            playlist_exists = True

    if nav_pl_id and not comment_sent and base_comment is not None:
        desired_comment = _apply_presented_signature(base_comment)
        if desired_comment != base_comment:
            _ensure_nav_playlist_signature(client, nav_pl_id, base_comment)
    final_nav_count = len(desired_ids) if order_changed else len(existing_ids)
    missing_after = sum(1 for sid in ordered_slots if not sid)
    return {
        'status': 'ok',
        'nav_pl_id': nav_pl_id,
        'name': pl_name,
        'remote_count': len(remote_tracks),
        'checked_candidates': len(missing_tracks),
        'added': added_count,
        'reordered': reordered,
        'nav_count': final_nav_count,
        'missing_after': missing_after,
    }


def _entry_ids_from_backup(entries):
    if not isinstance(entries, list):
        return None
    ids = []
    for item in entries:
        if not isinstance(item, dict) or not item.get('id'):
            return None
        ids.append(str(item.get('id')))
    return ids


def _parse_song_count(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


# ── 写入意图（recovery journal）+ 幂等重写 + 超时自愈 ──
# 与 daily.Client.call 一致的瞬态网络错误集合；Subsonic 业务失败（status=failed）除
# 明确 code=70 外同样按瞬态处理（服务端高负载下常表现为 5xx/内部超时）。
_TRANSIENT_WRITE_ERRORS = (TimeoutError, urllib.error.URLError, ConnectionError, OSError)
WRITE_RETRY_MAX_ATTEMPTS = 4    # 分批写入整轮重试上限（每轮之间指数退避）
WRITE_RETRY_BASE_DELAY = 2.0


def _is_transient_write_error(err):
    if isinstance(err, _TRANSIENT_WRITE_ERRORS):
        return True
    if isinstance(err, RuntimeError) and not _is_explicit_playlist_missing(err):
        return True
    return False


def _nav_playlist_ids(client, playlist_id):
    """回读歌单当前完整曲目顺序（读请求自带重试）。歌单明确不存在返回 None。"""
    try:
        pl = (client.call('getPlaylist', id=playlist_id) or {}).get('playlist') or {}
    except Exception as err:
        if _is_explicit_playlist_missing(err):
            return None
        raise
    return [str(x.get('id')) for x in (pl.get('entry') or []) if x.get('id')]


def _append_chunk_with_retry(client, playlist_id, chunk, desired_ids, base_len):
    """追加一个分块。瞬时失败先回读实际内容确认上一请求是否已在服务端生效，
    未生效才退避重试（幂等）；已生效则直接继续，绝不盲目重试造成重复追加。"""
    target_len = base_len + len(chunk)
    delay = WRITE_RETRY_BASE_DELAY
    last_err = None
    for attempt in range(WRITE_RETRY_MAX_ATTEMPTS):
        try:
            client.call('updatePlaylist', playlistId=playlist_id, songIdToAdd=list(chunk))
            return True
        except Exception as err:
            if not _is_transient_write_error(err):
                raise
            last_err = err
            actual = _nav_playlist_ids(client, playlist_id) or []
            if actual and actual == [str(x) for x in desired_ids[:len(actual)]] and len(actual) >= target_len:
                return True  # 客户端超时但服务端实际已写入完整块
            if attempt + 1 < WRITE_RETRY_MAX_ATTEMPTS:
                time.sleep(delay)
                delay *= 2
    if last_err is not None:
        raise last_err
    return False


def _rewrite_playlist_inplace(client, playlist_id, name, desired_ids):
    """原地重写歌单为 desired_ids：首块 createPlaylist(playlistId=...) 覆盖式替换 +
    分批追加；瞬时网络错误按指数退避重试，任何一轮失败都从头重写（首块替换保证幂等），
    全部写入后回读校验完整顺序。返回 True=校验通过；False=重试耗尽仍未通过。

    首块替换是破坏性操作：调用方必须在调用前持久化恢复意图（write_intent.save_intent）。
    """
    desired_ids = [str(x) for x in desired_ids]
    if not playlist_id or not desired_ids:
        return False
    last_error = None
    for attempt in range(WRITE_RETRY_MAX_ATTEMPTS):
        try:
            client.call('createPlaylist', playlistId=playlist_id, name=name or 'playlist',
                        songId=list(desired_ids[:WRITE_BATCH_SIZE]), public='false')
            base = WRITE_BATCH_SIZE
            while base < len(desired_ids):
                chunk = desired_ids[base:base + WRITE_BATCH_SIZE]
                _append_chunk_with_retry(client, playlist_id, chunk, desired_ids, base)
                base += len(chunk)
            if _nav_playlist_ids(client, playlist_id) == desired_ids:
                return True
            last_error = RuntimeError('重写后回读校验不一致')
        except Exception as err:
            if not _is_transient_write_error(err):
                raise
            last_error = err
        if attempt + 1 < WRITE_RETRY_MAX_ATTEMPTS:
            time.sleep(WRITE_RETRY_BASE_DELAY * (2 ** attempt))
    if last_error is not None:
        logger.error('歌单原地重写重试 %d 次后仍未通过校验 %s: %s',
                     WRITE_RETRY_MAX_ATTEMPTS, playlist_id, last_error)
    return False


def _restore_playlist_after_failure(client, playlist_id, name, original_ids):
    """歌单被原地重写后，后续分块追加失败时尽量恢复原曲目，避免留下被截断的歌单。

    带分批退避重试与写后校验；恢复失败时由调用方保留写入意图，等待下轮启动自愈。
    """
    if not playlist_id or not original_ids:
        return False
    try:
        restored = _rewrite_playlist_inplace(client, playlist_id, name, list(original_ids))
        if restored:
            _ensure_nav_playlist_signature(client, playlist_id)
        return restored
    except Exception as err:
        logger.warning('歌单重写失败后恢复原曲目失败 %s: %s', playlist_id, err)
        return False


def heal_pending_write_intents(service, lock_wait_seconds: float = 0.0):
    """启动时自愈：扫描未完成写入意图，把残缺歌单补全/恢复到 expected_ids。

    歌单已等于 expected_ids（上次其实写完但没来得及校验/清意图）时直接清除意图；
    重写成功并通过回读校验后清除意图；失败保留意图等待下一轮，绝不静默删除意图。
    """
    config = getattr(service, 'config', None) or {}
    if write_intent is None:
        return {'checked': 0, 'healed': 0, 'failed': 0, 'details': [], 'skipped': True}
    intents = write_intent.load_intents(config)
    summary = {'checked': 0, 'healed': 0, 'failed': 0, 'details': []}
    if not intents:
        return summary
    state_dir = config.get('state_dir') or '.'
    with _integration_lock(state_dir, wait_seconds=lock_wait_seconds) as acquired:
        if not acquired:
            logger.info('integration.lock 占用，跳过本轮写入意图自愈，下一轮重试')
            summary['skipped'] = True
            return summary
        for key, intent in sorted(intents.items()):
            summary['checked'] += 1
            detail = {'key': key}
            nav_pl_id = str(intent.get('nav_pl_id') or '').strip()
            expected = [str(x) for x in (intent.get('expected_ids') or []) if x]
            name = str(intent.get('name') or 'playlist')
            owner_uid = str(intent.get('owner_uid') or '').strip()
            try:
                if not nav_pl_id or not expected or not owner_uid:
                    raise RuntimeError('意图缺少 nav_pl_id/expected_ids/owner_uid，无法自愈')
                client = client_for(service, owner_uid)
                current = _nav_playlist_ids(client, nav_pl_id)
                if current is not None and current == expected:
                    write_intent.clear_intent(config, key)
                    summary['healed'] += 1
                    detail.update(status='already_ok')
                elif current is None:
                    # 歌单已不存在（如被手动删除）：保留意图并暴露，不做破坏性重建
                    summary['failed'] += 1
                    detail.update(status='nav_missing')
                else:
                    if _rewrite_playlist_inplace(client, nav_pl_id, name, expected):
                        write_intent.clear_intent(config, key)
                        summary['healed'] += 1
                        detail.update(status='healed', nav_count=len(expected))
                    else:
                        summary['failed'] += 1
                        detail.update(status='rewrite_unverified')
            except Exception as err:
                summary['failed'] += 1
                detail.update(status='error', error=str(err)[:120])
            summary['details'].append(detail)
            if detail.get('status') in ('healed', 'already_ok'):
                logger.info('写入意图自愈完成 %s: %s', key, detail['status'])
            else:
                logger.warning('写入意图自愈未完成 %s: %s', key, detail)
    return summary


@contextmanager
def _integration_lock(state_dir, wait_seconds: float = 0.0):
    """获取与其他集成定时任务共享的 integration.lock，防止定时与在线触发并发写同一歌单。"""
    lock_dir = Path(state_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / 'integration.lock'
    lock_fp = open(lock_path, 'a', encoding='utf-8')
    acquired = False
    try:
        try:
            from job_lock import acquire as _job_acquire
        except ImportError:
            _job_acquire = None

        if _job_acquire is not None:
            acquired = bool(_job_acquire(lock_fp, wait_seconds))
        elif fcntl is not None:
            deadline = time.monotonic() + max(0.0, float(wait_seconds or 0.0))
            while True:
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
        else:
            # Windows 等无 fcntl 环境下的进程内互斥兜底。
            # threading 锁不允许在非阻塞调用上带 timeout（会抛 ValueError），
            # 所以两种语义必须分开调用：有等待时间就阻塞等待，没有就纯非阻塞。
            rlock = _get_store_lock(lock_path)
            wait = max(0.0, float(wait_seconds or 0.0))
            if wait > 0:
                acquired = bool(rlock.acquire(timeout=wait))
            else:
                acquired = bool(rlock.acquire(blocking=False))
            if acquired:
                try:
                    yield True
                finally:
                    rlock.release()
                return
            yield False
            return
        yield acquired
    finally:
        if acquired and fcntl is not None:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            lock_fp.close()
        except Exception:
            pass


def sync_subscribed_playlists(service, only_tg_id=None, only_playlist_id=None, lock_wait_seconds: float = 0.0):
    """同步所有（或指定用户/订阅 ID 的）已登记订阅歌单到对应用户的 Navidrome 私有歌单。

    远端歌单网络拉取在 integration.lock 之外执行，仅在写 Navidrome 与状态文件时短时持锁，
    避免慢网/大歌单拉取长时间阻塞解绑/配对/其他同步任务。
    """
    state_dir = (getattr(service, 'config', None) or {}).get('state_dir')
    sync_path = sub_sync_store_path(service)
    lock_root = state_dir or str(sync_path.parent)
    # 启动时优先自愈上一轮写入中断留下的残缺歌单（恢复意图持久化在 playlist-write-intents/）
    try:
        heal = heal_pending_write_intents(service, lock_wait_seconds=lock_wait_seconds)
    except Exception as err:
        heal = {'checked': 0, 'healed': 0, 'failed': 0, 'error': str(err)[:160]}
        logger.warning('写入意图自愈异常 %s', err)
    with _locked_store(sync_path):
        store = _read_store_unlocked(sync_path)
    items = store.get('items') if isinstance(store.get('items'), dict) else {}
    targets = []
    for key, rec in items.items():
        if not isinstance(rec, dict):
            continue
        if only_tg_id is not None and int(rec.get('tg_id') or 0) != int(only_tg_id):
            continue
        if only_playlist_id and str(rec.get('playlist_id') or '').strip() != str(only_playlist_id).strip():
            continue
        targets.append((key, dict(rec)))

    if not targets:
        with _integration_lock(lock_root, wait_seconds=lock_wait_seconds) as acquired:
            if not acquired:
                logger.info('integration.lock 已被其他任务占用，跳过本轮订阅歌单同步')
                return {
                    'checked': 0,
                    'updated': 0,
                    'total_added': 0,
                    'errors': 0,
                    'skipped': True,
                    'reason': 'busy',
                    'write_intent_heal': heal,
                    'details': [],
                }
        return {'checked': 0, 'updated': 0, 'total_added': 0, 'errors': 0, 'write_intent_heal': heal, 'details': []}

    try:
        supports_prefetch = 'prefetched_playlist' in inspect.signature(_sync_single_subscription).parameters
    except (TypeError, ValueError):
        supports_prefetch = False

    summary = {'checked': 0, 'updated': 0, 'total_added': 0, 'errors': 0,
               'write_intent_heal': heal, 'details': []}
    for key, rec in targets:
        prefetched = None
        prefetch_failed = False
        if supports_prefetch and str(rec.get('nav_uid') or '').strip() and str(rec.get('url') or '').strip():
            try:
                _, _, prefetched = _fetch_remote_playlist(str(rec.get('url') or '').strip())
            except Exception as err:
                logger.warning('订阅歌单远端拉取失败 %s: %s', key, err)
                summary['checked'] += 1
                summary['errors'] += 1
                summary['details'].append({'key': key, 'status': 'error', 'error': str(err)[:160]})
                continue
            if not prefetched or not prefetched.get('tracks'):
                prefetch_failed = True

        # 预热曲库索引（优先 catalog-map + 索引增量，毫秒级）在拿 integration.lock 之前完成，
        # 避免全表扫描大体积 navidrome.db 拖慢磁盘或占锁超时。
        nav_uid_prewarm = str(rec.get('nav_uid') or '').strip()
        if nav_uid_prewarm:
            try:
                _load_nav_db_index(service, nav_uid_prewarm)
            except Exception as err:
                logger.warning('订阅歌单索引预热失败 %s: %s', key, str(err)[:120])
        with _integration_lock(lock_root, wait_seconds=lock_wait_seconds) as acquired:
            if not acquired:
                logger.info('integration.lock 已被其他任务占用，跳过本轮订阅歌单同步')
                if summary['checked'] == 0:
                    return {
                        'checked': 0,
                        'updated': 0,
                        'total_added': 0,
                        'errors': 0,
                        'skipped': True,
                        'reason': 'busy',
                        'write_intent_heal': heal,
                        'details': [],
                    }
                summary['skipped'] = True
                summary['reason'] = 'busy'
                return summary

            with _locked_store(sync_path):
                latest_check = _read_store_unlocked(sync_path)
                latest_check_items = latest_check.get('items')
                still_registered = isinstance(latest_check_items, dict) and isinstance(latest_check_items.get(key), dict)
            if not still_registered:
                logger.info('订阅歌单 %s 在拉取期间已被取消同步，跳过写入', key)
                continue

            summary['checked'] += 1
            if prefetch_failed:
                res = {'status': 'fetch_failed', 'reason': 'empty_remote', 'added': 0}
            else:
                try:
                    if supports_prefetch:
                        res = _sync_single_subscription(service, rec, prefetched_playlist=prefetched)
                    else:
                        res = _sync_single_subscription(service, rec)
                except Exception as err:
                    logger.warning('订阅歌单增量同步失败 %s: %s', key, err)
                    summary['errors'] += 1
                    summary['details'].append({'key': key, 'status': 'error', 'error': str(err)[:160]})
                    continue

            now = time.time()
            old_nav_pl_id = str(rec.get('nav_pl_id') or '')
            with _locked_store(sync_path):
                latest = _read_store_unlocked(sync_path)
                latest_items = latest.get('items')
                if isinstance(latest_items, dict) and isinstance(latest_items.get(key), dict):
                    cur = latest_items[key]
                    cur['last_sync_at'] = now
                    if res.get('nav_pl_id'):
                        cur['nav_pl_id'] = res['nav_pl_id']
                    if res.get('name'):
                        cur['name'] = res['name']
                    if res.get('status') == 'ok':
                        cur['last_remote_count'] = res.get('remote_count', 0)
                        cur['last_nav_count'] = res.get('nav_count', 0)
                        cur['last_added'] = res.get('added', 0)
                    _write_store_atomic_unlocked(sync_path, latest)
            if res.get('nav_pl_id') and str(res['nav_pl_id']) != old_nav_pl_id:
                try:
                    _sync_nav_id_to_import_store(
                        service,
                        rec.get('nav_uid'),
                        old_nav_id=old_nav_pl_id,
                        new_nav_id=str(res['nav_pl_id']),
                        new_name=res.get('name') or '',
                    )
                except Exception as err:
                    logger.warning('同步 nav_id 到导入历史失败 %s: %s', key, err)

            added = int(res.get('added') or 0)
            if added > 0 or res.get('reordered'):
                summary['updated'] += 1
                summary['total_added'] += added
            summary['details'].append({'key': key, **res})
            # 一次性导入登记的后台回填：全部曲目已按原顺序补齐后自动结束追踪。
            if rec.get('backfill_once') and res.get('status') == 'ok' and int(res.get('missing_after') or 0) == 0:
                with _locked_store(sync_path):
                    latest = _read_store_unlocked(sync_path)
                    latest_items = latest.get('items')
                    if isinstance(latest_items, dict):
                        cur = latest_items.get(key)
                        if isinstance(cur, dict) and cur.get('backfill_once'):
                            latest_items.pop(key, None)
                            _write_store_atomic_unlocked(sync_path, latest)
    return summary


def parse_stage(service, uid, url):
    """解析歌单并建立会话；小歌单直接一次算完。"""
    errors = []
    platform, origin, playlist = _fetch_remote_playlist(url, error_holder=errors)
    if not playlist:
        # 仓库内未接入 MusicOps 扫码/Cookie 底层接口，统一引导用户在网页端完成平台登录。
        if any(_error_indicates_login_required(e) for e in errors):
            raise AccountError(
                'login_required',
                '该歌单需要平台登录权限或为私有歌单，请先在 MusicOps 网页端登录对应平台，或将歌单设为公开后重试。',
            )
        raise AccountError(
            'parse_failed',
            '暂未能读取该歌单（可能未公开或服务繁忙），请稍后重试。',
        )
    tracks = playlist['tracks'][:MAX_TRACKS]
    if not playlist.get('name'):
        playlist['name'] = ('%s 歌单 %s' % (platform, playlist.get('source_id', ''))).strip()
    key = _make_import_key(platform, playlist.get('source_id'))
    path = store_path(service, uid=uid)
    with _locked_store(path):
        data = _read_store_unlocked(path) if path.exists() else _migrate_from_legacy(service, uid, path)
        session = {
            'name': playlist['name'],
            'platform': platform,
            'source_id': playlist.get('source_id'),
            'url': str(url or '').strip(),
            'tracks': tracks,
            'matched': [],
            'missing_targets': [],
            'missing_all': [],
            'cursor': 0,
            'at': time.time(),
            'origin': origin,
            'incomplete': bool(playlist.get('complete') is False or playlist.get('incomplete')),
            'reason': playlist.get('reason') or '',
        }
        data.setdefault('_sessions', {})[session_key(uid, key)] = session
        prune(data)
        _write_store_atomic_unlocked(path, data)

    info = {
        'key': key,
        'name': playlist['name'],
        'platform': platform,
        'total': len(tracks),
        'declared': playlist.get('declared'),
        'truncated': bool(playlist.get('truncated')) or len(playlist['tracks']) > MAX_TRACKS,
        'incomplete': bool(playlist.get('complete') is False or playlist.get('incomplete')),
        'reason': playlist.get('reason') or '',
        'origin': origin,
        'batches': max(1, math.ceil(len(tracks) / BATCH_SIZE)),
        'complete': False,
    }
    if len(tracks) <= BATCH_SIZE:
        batch = match_stage(service, uid, key)
        result = finalize_stage(service, uid, key, info)
        if batch.get('missing'):
            result['missing'] = (batch.get('missing') or [])[:20]
        return result
    return info


def match_stage(service, uid, key, batch=BATCH_SIZE):
    """匹配下一批，累积到会话，返回本批统计。采用短临界区读/合并写避免覆盖并发更新。"""
    skey = session_key(uid, key)
    path, data = load_store(service, uid=uid)
    session = (data.get('_sessions') or {}).get(skey)
    if not session:
        raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')
    tracks = list(session.get('tracks') or [])
    start = int(session.get('cursor') or 0)
    end = min(start + batch, len(tracks))
    chunk = tracks[start:end]

    local_index = _load_nav_db_index(service, uid)
    if local_index is not None:
        results = [_search_in_index(local_index, t) for t in chunk]
        if not getattr(local_index, 'complete', True):
            miss_idx = [i for i, hit in enumerate(results) if not (hit and hit.get('id'))]
            if miss_idx:
                upgraded = False
                if len(miss_idx) > 20:
                    full_index = _load_nav_db_index(service, uid, prefer_catalog_map=False)
                    if full_index is not None and getattr(full_index, 'complete', False):
                        for i in miss_idx:
                            hit = _search_in_index(full_index, chunk[i])
                            if hit and hit.get('id'):
                                results[i] = hit
                        upgraded = True
                if not upgraded:
                    client = client_for(service, uid)
                    fallback = _fallback_search_tracks(client, [chunk[i] for i in miss_idx])
                    for i, hit in zip(miss_idx, fallback):
                        if hit and hit.get('id'):
                            results[i] = hit
    else:
        client = client_for(service, uid)
        results = _fallback_search_tracks(client, chunk)

    matched, missing = [], []
    for track, hit in zip(chunk, results):
        if hit:
            matched.append({
                'id': hit['id'],
                'title': hit.get('title', ''),
                'artist': hit.get('artist', ''),
                'album': hit.get('album', ''),
            })
        else:
            missing.append(track)

    # 耗时匹配结束后重新持锁读取最新状态再合并保存，绝不拿旧快照覆盖并发写入
    with _locked_store(path):
        latest = _read_store_unlocked(path)
        cur_session = (latest.get('_sessions') or {}).get(skey)
        if not cur_session:
            raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')
        cur_session.setdefault('matched', []).extend(matched)
        cur_session.setdefault('missing_targets', []).extend(
            [t for t in missing if t.get('target_id')]
        )
        cur_session.setdefault('missing_all', []).extend(missing)
        cur_session['cursor'] = max(int(cur_session.get('cursor') or 0), end)
        cur_session['at'] = time.time()
        cumulative_matched = len(cur_session['matched'])
        final_cursor = cur_session['cursor']
        prune(latest)
        _write_store_atomic_unlocked(path, latest, sync=(final_cursor >= len(tracks)))

    index = int(math.ceil(final_cursor / float(batch))) if batch else 1
    return {
        'key': key,
        'index': index,
        'batches': max(1, math.ceil(len(tracks) / float(batch))),
        'processed': len(chunk),
        'matched': len(matched),
        'missing': missing,
        'cursor': final_cursor,
        'total': len(tracks),
        'cumulative_matched': cumulative_matched,
    }


def finalize_stage(service, uid, key, info=None):
    """把会话里的匹配结果落到 pending，返回给 bot 渲染的预览（始终保留前 20 首缺失示例）。"""
    skey = session_key(uid, key)
    uid_str = str(uid)
    path = store_path(service, uid=uid)
    with _locked_store(path):
        data = _read_store_unlocked(path) if path.exists() else _migrate_from_legacy(service, uid, path)
        sessions = data.get('_sessions') or {}
        session = sessions.get(skey)
        if not session:
            raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')
        matched = session.get('matched') or []
        missing_targets = session.get('missing_targets') or []
        missing_all_list = (session.get('missing_all') or [])[:MAX_INGEST]
        total = len(session.get('tracks') or [])
        data.setdefault('_pending', {})[skey] = {
            'name': session['name'],
            'platform': session.get('platform') or '',
            'source_id': session.get('source_id') or '',
            'url': session.get('url') or '',
            'matched': [m['id'] for m in matched],
            'missing_targets': [t.get('target_id') for t in missing_targets if t.get('target_id')],
            'missing_tracks': missing_targets[:200],
            'missing_all': missing_all_list,
            'total': total,
            'at': time.time(),
        }
        sessions.pop(skey, None)
        mine = data.get(uid_str) or {}
        previous = mine.get(key)
        prune(data)
        _write_store_atomic_unlocked(path, data)

    missing_total = max(0, total - len(matched))
    target_id_count = len([x for x in missing_targets if x.get('target_id')])
    result = {
        'key': key,
        'name': session['name'],
        'platform': session['platform'],
        'origin': session.get('origin') or '',
        'total': total,
        'matched_count': len(matched),
        'missing_count': missing_total,
        'missing': missing_all_list[:20],
        'complete': True,
        'ingestible': min(MAX_INGEST, len(missing_all_list) or target_id_count),
        'existing': (
            {'name': previous.get('name'), 'count': previous.get('count'), 'at': previous.get('at')}
            if previous else None
        ),
    }
    if info:
        result['truncated'] = info.get('truncated', False)
        result['incomplete'] = info.get('incomplete', False)
        result['reason'] = info.get('reason', '')
    elif session.get('incomplete'):
        result['incomplete'] = True
        result['reason'] = session.get('reason') or ''
    return result


def dedupe_by_plex(config, song_ids):
    """Plex 不允许同一曲目在歌单里重复，按 Plex guid 去重（保留首次出现）。"""
    path = Path(config.get('state_dir', '')) / 'catalog-map.json'
    if not path.exists():
        return song_ids, 0
    projection = load_catalog_map_cached(config.get('state_dir', ''))
    if not projection:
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


def _tracks_to_lines(tracks) -> list:
    lines = []
    for tr in tracks or []:
        if not isinstance(tr, dict):
            continue
        art = str(tr.get('artist') or '').strip()
        ttl = str(tr.get('title') or '').strip()
        if ttl:
            lines.append(f'{art} - {ttl}' if art else ttl)
    return lines


def apply_stage(service, uid, key, mode, skip_auto_fill=False, tg=None):
    """按用户选择写入。mode=overwrite 覆盖原歌单，mode=new 新建。超过 200 首分批写入避免超时。"""
    key = str(key or '')
    uid_str = str(uid)
    skey = session_key(uid, key)
    path, data = load_store(service, uid=uid)
    pending = (data.get('_pending') or {}).get(skey)
    if not pending:
        raise AccountError('expired', '这次匹配结果已过期，请重新发送歌单链接。')
    songs = [str(x) for x in (pending.get('matched') or []) if x]
    name = str(pending.get('name') or '导入歌单')[:120]
    if not songs:
        raise AccountError('empty', '没有可写入的歌曲：库里一首都没匹配上。')
    songs, removed = dedupe_by_plex(service.config, songs)
    if not songs:
        raise AccountError('empty', '去重后没有可写入的歌曲。')

    mine = data.get(uid_str) or {}
    previous = mine.get(key) or {}
    client = client_for(service, uid)

    # 分批写入 Navidrome：首批最多 WRITE_BATCH_SIZE(200) 首 createPlaylist，后续分批 updatePlaylist 追加
    first_chunk = songs[:WRITE_BATCH_SIZE]
    args = {'name': name, 'songId': first_chunk, 'public': 'false'}
    playlist_id = previous.get('nav_id') if mode == 'overwrite' else None
    existing_pl = None
    original_entries = []
    original_name = name
    if playlist_id:
        args['playlistId'] = playlist_id
        nav_username = _nav_username(service, uid)
        db_meta = _nav_playlist_meta(service, playlist_id)
        if db_meta and db_meta.get('found'):
            # 优先用只读 nav_db 校验，避免 Subsonic 响应缺少 rules/isSmart 或 owner 是用户名导致误判。
            if db_meta.get('public'):
                raise AccountError('forbidden', '原歌单是公开歌单，不能覆盖；请改选生成新歌单。')
            if db_meta.get('is_smart') or str(db_meta.get('rules') or '').strip():
                raise AccountError('forbidden', '原歌单是智能歌单，不能覆盖；请改选生成新歌单。')
            if str(db_meta.get('owner_id') or '') and str(db_meta.get('owner_id')) != uid_str:
                raise AccountError('forbidden', '原歌单不属于当前账号，不能覆盖；请改选生成新歌单。')
        existing_pl = None
        try:
            resp = client.call('getPlaylist', id=playlist_id) or {}
            existing_pl = (resp.get('playlist') if isinstance(resp, dict) else None) or {}
        except Exception as err:
            if _is_explicit_playlist_missing(err) and not (db_meta and db_meta.get('found')):
                # 仅 Subsonic 明确 code=70 且 nav_db 确认不存在时才按新建处理。
                existing_pl = {}
                playlist_id = None
                args.pop('playlistId', None)
            else:
                raise AccountError('temporary', '读取原歌单失败，为保护原歌单内容已中止覆盖，请稍后重试。') from err
        if playlist_id:
            if not existing_pl:
                raise AccountError('temporary', '读取原歌单失败，为保护原歌单内容已中止覆盖，请稍后重试。')
            if existing_pl.get('public') or (db_meta and db_meta.get('found') and db_meta.get('public')):
                raise AccountError('forbidden', '原歌单是公开歌单，不能覆盖；请改选生成新歌单。')
            if existing_pl.get('isSmart') or str(existing_pl.get('rules') or '').strip() or (db_meta and db_meta.get('found') and db_meta.get('is_smart')):
                raise AccountError('forbidden', '原歌单是智能歌单，不能覆盖；请改选生成新歌单。')
            owner = str(existing_pl.get('owner') or '').strip()
            if owner and not _owner_matches(owner, uid, nav_username):
                raise AccountError('forbidden', '原歌单不属于当前账号，不能覆盖；请改选生成新歌单。')
            song_count = _parse_song_count(existing_pl.get('songCount'))
            raw_entries = existing_pl.get('entry')
            backup_entries = None
            if song_count is not None:
                if raw_entries is None and song_count == 0:
                    backup_entries = []
                else:
                    backup_entries = _entry_ids_from_backup(raw_entries)
                if backup_entries is not None and len(backup_entries) != song_count:
                    backup_entries = None
            if backup_entries is None:
                db_lookup = _load_nav_playlist_via_db(service, uid, nav_pl_id=playlist_id)
                db_pl = db_lookup.get('playlist') if isinstance(db_lookup, dict) and db_lookup.get('found') else None
                db_count = _parse_song_count(db_pl.get('songCount')) if isinstance(db_pl, dict) else None
                expected_count = song_count
                if expected_count is None:
                    expected_count = db_count
                elif db_count is not None and db_count != expected_count:
                    expected_count = None
                backup_entries = _entry_ids_from_backup(db_pl.get('entry')) if isinstance(db_pl, dict) else None
                if (expected_count is None or backup_entries is None
                        or len(backup_entries) != expected_count):
                    raise AccountError('temporary', '原歌单条目备份不完整，为保护原歌单内容已中止覆盖，请稍后重试。')
            original_entries = backup_entries
            original_name = existing_pl.get('name') or name
    new_id = None
    try:
        result = client.call('createPlaylist', **args)
        playlist = (result or {}).get('playlist') or {}
        new_id = playlist.get('id')
        if not new_id:
            raise AccountError('write_failed', 'Navidrome 没有确认歌单写入，请稍后重试。')

        for offset in range(WRITE_BATCH_SIZE, len(songs), WRITE_BATCH_SIZE):
            chunk = songs[offset:offset + WRITE_BATCH_SIZE]
            if chunk:
                client.call('updatePlaylist', playlistId=new_id, songIdToAdd=chunk)
    except Exception:
        if playlist_id:
            _restore_playlist_after_failure(client, playlist_id, original_name, original_entries)
        elif new_id:
            try:
                client.call('deletePlaylist', id=new_id)
            except Exception as err:
                logger.warning('清理未写完的新歌单失败 %s: %s', new_id, err)
        raise

    # 显式锁定为「仅创建者可见」：既符合用户预期，也是 library_sync 同步到 Plex 的前提。
    try:
        client.call('updatePlaylist', playlistId=new_id, public='false')
    except Exception:
        pass
    existing_comment = (existing_pl.get('comment') or '') if isinstance(existing_pl, dict) else ''
    _ensure_nav_playlist_signature(client, new_id, existing_comment)
    actual = client.call('getPlaylist', id=new_id).get('playlist') or {}
    entries = [x.get('id') for x in (actual.get('entry') or [])]

    with _locked_store(path):
        latest = _read_store_unlocked(path)
        latest_mine = latest.get(uid_str) or {}
        latest_mine[key] = {
            'nav_id': new_id,
            'name': actual.get('name') or name,
            'count': len(entries),
            'source_name': name,
            'at': time.time(),
            'mode': mode,
            'deduped': removed,
        }
        latest[uid_str] = latest_mine
        latest_pending = (latest.get('_pending') or {}).get(skey) or pending
        _write_store_atomic_unlocked(path, latest)

    try:
        _sync_nav_id_to_sync_store(
            service,
            uid,
            old_nav_id=previous.get('nav_id') or '',
            new_nav_id=new_id,
            new_name=actual.get('name') or name,
            url=pending.get('url') or '',
            import_key=key,
        )
    except Exception as err:
        logger.warning('同步 nav_id 到订阅同步库失败 %s: %s', key, err)

    # 若该迁移歌单有缺失曲目，异步提交给 MusicOps 补齐（上限 AUTO_FILL_LIMIT=500 首）；
    # 仅在后台真正提交成功后再持锁更新 auto_enqueued=True，失败记日志且保留下次重试能力。
    auto_queued = 0
    miss_all = [] if skip_auto_fill else (latest_pending.get('missing_all') or latest_pending.get('missing_tracks') or [])[:AUTO_FILL_LIMIT]
    if miss_all and not latest_pending.get('auto_enqueued') and not latest_pending.get('ingested'):
        lines = _tracks_to_lines(miss_all)
        if lines:
            should_launch = False
            with _AUTO_FILL_GUARD:
                if skey not in _AUTO_FILL_INFLIGHT:
                    _AUTO_FILL_INFLIGHT.add(skey)
                    should_launch = True
            if should_launch:
                auto_queued = len(lines)
                fill_url = str(latest_pending.get('url') or '').strip()
                if fill_url and not latest_pending.get('backfill_registered'):
                    sync_tg = tg
                    if sync_tg is None and hasattr(service, 'db'):
                        try:
                            with service.db() as _db:
                                _r = _db.execute('SELECT tg_id FROM accounts WHERE nav_id=?', (uid_str,)).fetchone()
                                if _r:
                                    sync_tg = _r[0]
                        except Exception:
                            sync_tg = None
                    if sync_tg is None:
                        try:
                            sync_tg = int(uid)
                        except (TypeError, ValueError):
                            sync_tg = None
                    if sync_tg is not None:
                        try:
                            register_sync_stage(
                                service, sync_tg, uid, fill_url,
                                playlist_id=str(latest_pending.get('playlist_id') or ''),
                                name=name,
                                nav_pl_id=new_id,
                                backfill_once=True,
                            )
                            with _locked_store(path):
                                cur_store = _read_store_unlocked(path)
                                p_item = (cur_store.get('_pending') or {}).get(skey)
                                if isinstance(p_item, dict):
                                    p_item['backfill_registered'] = True
                                    _write_store_atomic_unlocked(path, cur_store)
                        except Exception as err:
                            logger.warning('登记后台自动回填失败 %s: %s', skey, err)
                    else:
                        logger.warning('缺少有效 tg_id，跳过登记后台自动回填 %s (uid=%s)', skey, uid)

                def _bg_fill(pl_name=name, track_lines=lines, store_p=path, pending_key=skey, fill_uid=uid):
                    try:
                        import musicops_bridge
                        musicops_bridge._save_and_enqueue_lines(
                            _scoped_fill_playlist_name(fill_uid, pending_key, pl_name),
                            track_lines,
                            'import',
                            subscribe=False,
                            interval_hours=24,
                            complete_album=False,
                        )
                        with _locked_store(store_p):
                            cur = _read_store_unlocked(store_p)
                            p_item = (cur.get('_pending') or {}).get(pending_key)
                            if isinstance(p_item, dict):
                                p_item['auto_enqueued'] = True
                                p_item['auto_enqueued_at'] = time.time()
                                p_item['auto_enqueued_count'] = len(track_lines)
                                _write_store_atomic_unlocked(store_p, cur)
                    except Exception as err:
                        logger.warning('后台自动补齐缺失曲目失败 %s: %s', pending_key, err)
                    finally:
                        with _AUTO_FILL_GUARD:
                            _AUTO_FILL_INFLIGHT.discard(pending_key)

                threading.Thread(target=_bg_fill, daemon=True).start()

    return {
        'nav_id': new_id,
        'name': actual.get('name') or name,
        'count': len(entries),
        'mode': mode,
        'deduped': removed,
        'verified': entries[:5] == songs[:5],
        'auto_queued_missing': auto_queued,
        'auto_fill_limit': AUTO_FILL_LIMIT,
    }


def _scoped_fill_playlist_name(uid, pending_key: str, pl_name: str) -> str:
    """为补齐歌单生成带用户/会话作用域的唯一名称，防止不同用户同名歌单互相覆盖。"""
    suffix = hashlib.sha1(f'{uid}:{pending_key}'.encode('utf-8')).hexdigest()[:8]
    base = str(pl_name or '导入歌单').strip()[:90]
    return f'[补齐]{base}-{suffix}'


def ingest_stage(service, uid, key):
    """把本次缺失的曲目统一通过 musicops_bridge._save_and_enqueue_lines 提交到 MusicOps 入库流程。"""
    import musicops_bridge
    skey = session_key(uid, key)
    path, data = load_store(service, uid=uid)
    pending = (data.get('_pending') or {}).get(skey)
    if not pending:
        raise AccountError('expired', '这次导入已过期，请重新发送歌单链接。')

    miss_items = (pending.get('missing_all') or pending.get('missing_tracks') or [])[:MAX_INGEST]
    lines = _tracks_to_lines(miss_items)
    if not lines:
        raise AccountError('empty', '这次没有可提交的缺失曲目。')
    pl_name = str(pending.get('name') or '导入歌单')[:120]
    try:
        result = musicops_bridge._save_and_enqueue_lines(
            _scoped_fill_playlist_name(uid, skey, pl_name),
            lines,
            'import',
            subscribe=False,
            interval_hours=24,
            complete_album=False,
        )
    except Exception as error:
        raise AccountError('musicops', '提交 MusicOps 失败：%s' % str(error)[:160])

    submitted_count = len(lines)
    with _locked_store(path):
        latest = _read_store_unlocked(path)
        cur_pending = (latest.get('_pending') or {}).get(skey)
        if isinstance(cur_pending, dict):
            cur_pending['ingested'] = {'count': submitted_count, 'at': time.time()}
            _write_store_atomic_unlocked(path, latest)
    return {
        'submitted': submitted_count,
        'scene': 'playlist',
        'detail': str(result)[:300],
    }


def _nav_list_playlists(client):
    fn = getattr(client, 'get_playlists', None)
    res = fn() if callable(fn) else (client.call('getPlaylists') or {})
    container = res.get('playlists') if isinstance(res, dict) else {}
    if isinstance(container, dict):
        items = container.get('playlist') or []
    elif isinstance(container, list):
        items = container
    else:
        items = []
    return [x for x in items if isinstance(x, dict)]


def _nav_get_playlist(client, playlist_id):
    fn = getattr(client, 'get_playlist', None)
    res = fn(playlist_id) if callable(fn) else (client.call('getPlaylist', id=playlist_id) or {})
    if not isinstance(res, dict):
        return {}
    pl = res.get('playlist')
    if isinstance(pl, dict):
        return pl
    return res if ('entry' in res or 'name' in res or 'id' in res) else {}


def _nav_playlist_song_ids(playlist):
    ids = []
    for entry in (playlist or {}).get('entry') or []:
        if not isinstance(entry, dict):
            continue
        sid = str(entry.get('id') or entry.get('songId') or '').strip()
        if sid:
            ids.append(sid)
    return ids


def list_nav_playlists_stage(service, uid):
    """列出当前用户可见的 Navidrome 歌单，供 /merge 引导模式展示。"""
    client = client_for(service, uid)
    try:
        rows = _nav_list_playlists(client)
    except Exception as e:
        raise AccountError('temporary', f'读取 Navidrome 歌单列表失败：{e}')
    items = []
    for row in rows:
        name = str(row.get('name') or '').strip()
        if not name:
            continue
        try:
            song_count = int(row.get('songCount') if row.get('songCount') is not None else (row.get('count') or 0))
        except (TypeError, ValueError):
            song_count = 0
        items.append({
            'id': str(row.get('id') or ''),
            'name': name,
            'song_count': song_count,
            'public': bool(row.get('public')),
            'owner': str(row.get('owner') or ''),
        })
    return {'playlists': items, 'count': len(items)}


def _normalize_online_playlist_source(raw_source: str) -> str:
    """统一清洗在线歌单来源：仅当能识别为受支持在线平台时才补协议头。"""
    text = str(raw_source or '').strip()
    if not text:
        return ''
    match = re.search(r'(?:https?://)?[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s<>]*', text, re.I)
    if not match:
        return text
    url = match.group(0).rstrip('.,;!?)]}\'\"\u3001\u3002\uff0c\uff1b\uff1a\uff09\uff3d\uff5d\u3011\u300b\u3009\u300d\u201d\uff1f\uff01')
    if not re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', url):
        url = 'https://' + url
    return url if platform_of(url) is not None else text


def _maybe_sync_merged_playlist_to_plex(service, uid: str, playlist_id: str, name: str):
    """尝试复用已有 Plex 歌单同步能力；当前仓库由 library_sync 周期任务负责，这里优雅降级。"""
    for module_name in ('library_sync', 'plex_sync'):
        try:
            module = __import__(module_name)
        except ImportError:
            continue
        for fn_name in ('sync_merged_playlist', 'sync_playlist_to_plex', 'sync_playlist'):
            fn = getattr(module, fn_name, None)
            if not callable(fn):
                continue
            try:
                try:
                    result = fn(service, uid, playlist_id, name)
                except TypeError:
                    result = fn(playlist_id)
                if result is False:
                    return False, 'Plex 同步未成功，请稍后检查 Plex 同步任务状态。'
                return True, ('Plex 同步成功' if result in (None, True) else 'Plex 同步已触发')
            except Exception as exc:
                logger.warning('合并歌单 Plex 同步失败 %s: %s', playlist_id, exc)
                return False, f'Plex 同步失败：{exc}'
    return False, '已写入 Navidrome；Plex 约每 5 分钟由同步任务自动同步'


def _validate_merge_target_playlist(pl, listing_row, uid, nav_username):
    """校验合并目标：本人普通可写歌单；只读/智能/无法确认归属的公开歌单一律拒绝。"""
    pl = pl if isinstance(pl, dict) else {}
    row = listing_row if isinstance(listing_row, dict) else {}
    readonly = bool(pl.get('readonly') or row.get('readonly'))
    if readonly:
        raise AccountError('forbidden', '指定的目标歌单是只读歌单，不能合并写入。')
    is_smart = bool(pl.get('isSmart') or str(pl.get('rules') or '').strip() or row.get('isSmart') or str(row.get('rules') or '').strip())
    if is_smart:
        raise AccountError('forbidden', '指定的目标歌单是智能歌单，不能合并写入。')
    owner = str(pl.get('owner') or row.get('owner') or '').strip()
    if owner and not _owner_matches(owner, uid, nav_username):
        raise AccountError('forbidden', '指定的目标歌单不属于当前账号，不能合并写入。')
    public = bool(pl.get('public') or row.get('public'))
    if public and (not owner or not _owner_matches(owner, uid, nav_username)):
        raise AccountError('forbidden', '指定的目标歌单是公开/他人歌单，不能合并写入。')


def merge_playlists_stage(service, uid, target_name, sources, target_playlist_id=''):
    """合并在线歌单/已有 Navidrome 歌单：按 songId 保序去重，可精准追加到指定目标歌单。"""
    target_name = str(target_name or '').strip()[:120]
    if not target_name:
        target_name = '合并歌单 ' + time.strftime('%m-%d')
    if isinstance(sources, str):
        sources = [part.strip() for part in re.split(r'[|\r\n]+', sources) if part.strip()]
    if not isinstance(sources, (list, tuple)):
        sources = []
    sources = [str(s).strip() for s in sources if str(s or '').strip()]

    client = client_for(service, uid)
    nav_username = _nav_username(service, uid)
    try:
        nav_playlists = _nav_list_playlists(client)
    except Exception as e:
        raise AccountError('temporary', f'读取 Navidrome 歌单列表失败：{e}')

    existing_target = None
    target_playlist_id = str(target_playlist_id or '').strip()
    if target_playlist_id:
        existing_target = next(
            (row for row in nav_playlists if str(row.get('id') or '').strip() == target_playlist_id), None
        )
        if not existing_target:
            raise AccountError('not_found', '指定的合并目标歌单不存在或不在当前账号可见歌单中。')
    else:
        for row in nav_playlists:
            if str(row.get('name') or '').strip() == target_name:
                existing_target = row
                break
    existing_ids = []
    existing_playlist_id = ''
    final_name = target_name
    if existing_target:
        existing_playlist_id = str(existing_target.get('id') or '').strip()
        if existing_playlist_id:
            try:
                existing_pl = _nav_get_playlist(client, existing_playlist_id)
            except Exception as e:
                raise AccountError('temporary', f'读取已有歌单「{final_name or target_name}」失败：{e}')
            _validate_merge_target_playlist(existing_pl, existing_target, uid, nav_username)
            existing_ids = _nav_playlist_song_ids(existing_pl)
            final_name = str(existing_pl.get('name') or target_name).strip()[:120] or target_name

    seen = set(existing_ids)
    ordered_new_ids = []
    skipped_dup_count = 0
    missing_count = 0
    source_results = []

    for raw_source in sources:
        source = _normalize_online_playlist_source(raw_source)
        if not source:
            continue
        is_online = bool(re.match(r'^https?://', source, re.I)) and platform_of(source) is not None
        kind = 'url' if is_online else 'playlist'
        info = {
            'source': source,
            'kind': kind,
            'title': source,
            'count': 0,
            'matched_count': 0,
            'missing_count': 0,
            'added_count': 0,
            'skipped_dup_count': 0,
            'skipped_target': False,
            'error': '',
        }
        if kind == 'playlist' and existing_playlist_id and source == existing_playlist_id:
            info['skipped_target'] = True
            info['title'] = str(existing_target.get('name') or source)
            source_results.append(info)
            continue
        if kind == 'url':
            errors = []
            try:
                _, _, remote = _fetch_remote_playlist(source, error_holder=errors)
            except Exception as e:
                remote = None
                errors.append(str(e))
            if not remote or not remote.get('tracks'):
                info['error'] = '；'.join(str(x) for x in errors if x) or '歌单解析失败或没有曲目'
                source_results.append(info)
                continue
            info['title'] = str(remote.get('name') or source)
            tracks = list(remote.get('tracks') or [])[:MAX_TRACKS]
            info['count'] = len(tracks)
            try:
                local_index = _load_nav_db_index(service, uid, prefer_catalog_map=False)
                hits = _match_tracks_with_index(client, local_index, tracks, service=service, uid=uid) if tracks else []
            except Exception as e:
                info['error'] = f'曲库匹配失败：{e}'
                source_results.append(info)
                continue
            for hit in hits:
                sid = str((hit or {}).get('id') or '').strip() if isinstance(hit, dict) else ''
                if not sid:
                    missing_count += 1
                    info['missing_count'] += 1
                    continue
                info['matched_count'] += 1
                if sid in seen:
                    skipped_dup_count += 1
                    info['skipped_dup_count'] += 1
                    continue
                seen.add(sid)
                ordered_new_ids.append(sid)
                info['added_count'] += 1
        else:
            row = None
            for candidate in nav_playlists:
                if str(candidate.get('id') or '').strip() == source:
                    row = candidate
                    break
            if row is None:
                for candidate in nav_playlists:
                    if str(candidate.get('name') or '').strip() == source:
                        row = candidate
                        break
            pl = {}
            pl_id = str((row or {}).get('id') or '').strip()
            if pl_id:
                try:
                    pl = _nav_get_playlist(client, pl_id)
                except Exception as e:
                    info['error'] = f'读取歌单失败：{e}'
                    source_results.append(info)
                    continue
            if not pl_id:
                info['error'] = f'没有找到当前账号可见的 Navidrome 歌单：{source}'
                source_results.append(info)
                continue
            if existing_playlist_id and pl_id == existing_playlist_id:
                info['skipped_target'] = True
                info['title'] = str(pl.get('name') or (row or {}).get('name') or source)
                source_results.append(info)
                continue
            info['title'] = str(pl.get('name') or (row or {}).get('name') or source)
            ids = _nav_playlist_song_ids(pl)
            info['count'] = len(ids)
            info['matched_count'] = len(ids)
            for sid in ids:
                if sid in seen:
                    skipped_dup_count += 1
                    info['skipped_dup_count'] += 1
                    continue
                seen.add(sid)
                ordered_new_ids.append(sid)
                info['added_count'] += 1
        source_results.append(info)

    if not existing_playlist_id and not ordered_new_ids:
        details = '；'.join(x.get('error') for x in source_results if x.get('error'))
        msg = '没有可合并的歌曲（来源可能为空、解析失败或曲库内缺失）'
        if details:
            msg += '：' + details
        raise AccountError('empty', msg)

    playlist_id = existing_playlist_id
    if existing_playlist_id:
        for offset in range(0, len(ordered_new_ids), WRITE_BATCH_SIZE):
            chunk = ordered_new_ids[offset:offset + WRITE_BATCH_SIZE]
            if chunk:
                client.call('updatePlaylist', playlistId=existing_playlist_id, songIdToAdd=chunk)
        total_count = len(existing_ids) + len(ordered_new_ids)
    else:
        first_chunk = ordered_new_ids[:WRITE_BATCH_SIZE]
        result = client.call('createPlaylist', name=target_name, songId=first_chunk, public='false')
        created_pl = (result or {}).get('playlist') or {}
        playlist_id = str(created_pl.get('id') or '').strip()
        if not playlist_id:
            raise AccountError('write_failed', 'Navidrome 没有确认歌单写入，请稍后重试。')
        for offset in range(WRITE_BATCH_SIZE, len(ordered_new_ids), WRITE_BATCH_SIZE):
            chunk = ordered_new_ids[offset:offset + WRITE_BATCH_SIZE]
            if chunk:
                client.call('updatePlaylist', playlistId=playlist_id, songIdToAdd=chunk)
        try:
            client.call('updatePlaylist', playlistId=playlist_id, public='false')
        except Exception:
            pass
        total_count = len(ordered_new_ids)
        final_name = target_name
        # 将新建合并歌单 ID 登记进托管状态文件，避免 pin_chart_playlists.py 误判为非托管歌单而反复清除署名。
        if service is not None and isinstance(getattr(service, 'config', None), dict) and service.config.get('state_dir'):
            try:
                user_store = store_path(service, uid)
                with _locked_store(user_store):
                    store_data = _read_store_unlocked(user_store)
                    uid_bucket = store_data.setdefault(str(uid), {})
                    if not isinstance(uid_bucket, dict):
                        uid_bucket = {}
                        store_data[str(uid)] = uid_bucket
                    uid_bucket['merge:' + str(playlist_id)] = {
                        'nav_id': str(playlist_id),
                        'name': str(final_name),
                        'merged': True,
                        'updated_at': int(time.time()),
                    }
                    _write_store_atomic_unlocked(user_store, store_data)
            except Exception as err:
                logger.warning('登记合并歌单托管状态失败 %s: %s', playlist_id, err)

    _ensure_nav_playlist_signature(client, playlist_id)
    plex_synced, plex_sync_status = _maybe_sync_merged_playlist_to_plex(service, uid, playlist_id, final_name)
    missing_urls = [
        item.get('source') for item in source_results
        if item.get('kind') == 'url' and int(item.get('missing_count') or 0) > 0
    ]
    return {
        'ok': True,
        'name': final_name,
        'playlist_id': playlist_id,
        'source_count': len(source_results),
        'added_count': len(ordered_new_ids),
        'skipped_dup_count': skipped_dup_count,
        'missing_count': missing_count,
        'total_count': total_count,
        'sources': source_results,
        'missing_urls': missing_urls,
        'plex_synced': bool(plex_synced),
        'plex_sync_status': plex_sync_status,
    }


def handle(service, tg, data):
    stage = str(data.get('stage') or 'parse')
    row = service.row(tg)
    uid = row['nav_id']
    if stage == 'parse':
        return parse_stage(service, uid, str(data.get('url', '')))
    if stage == 'match':
        return match_stage(service, uid, str(data.get('key', '')))
    if stage == 'finalize':
        return finalize_stage(service, uid, str(data.get('key', '')))
    if stage == 'apply':
        mode = 'overwrite' if str(data.get('mode')) in ('over', 'overwrite') else 'new'
        return apply_stage(service, uid, str(data.get('key', '')), mode, skip_auto_fill=bool(data.get('skip_auto_fill')), tg=tg)
    if stage == 'ingest':
        return ingest_stage(service, uid, str(data.get('key', '')))
    if stage == 'merge':
        raw_sources = data.get('sources')
        if isinstance(raw_sources, str):
            raw_sources = [part.strip() for part in re.split(r'[|\r\n]+', raw_sources) if part.strip()]
        elif not isinstance(raw_sources, (list, tuple)):
            raw_sources = []
        return merge_playlists_stage(
            service,
            uid,
            str(data.get('name') or data.get('target_name') or ''),
            list(raw_sources),
            target_playlist_id=str(data.get('target_playlist_id', '')),
        )
    if stage == 'list_nav':
        return list_nav_playlists_stage(service, uid)
    if stage in ('qr_create', 'qr_poll', 'save_cookie'):
        # 旧客户端可能残留扫码/粘贴 Cookie 入口；本仓库未接入底层实现，统一降级到网页端登录提示。
        raise AccountError('unsupported', '当前版本不支持在聊天内扫码或粘贴 Cookie 登录，请先在 MusicOps 网页端登录对应平台后重试。')
    if stage == 'history':
        _, store = load_store(service, uid=uid)
        items = sorted((store.get(str(uid)) or {}).values(), key=lambda x: -x.get('at', 0))[:10]
        return {'items': [{'name': i.get('name'), 'count': i.get('count'), 'at': i.get('at')} for i in items]}
    if stage == 'register_sync':
        return register_sync_stage(
            service,
            tg,
            uid,
            str(data.get('url', '')),
            playlist_id=str(data.get('playlist_id', '')),
            name=str(data.get('name', '')),
            nav_pl_id=str(data.get('nav_pl_id', '')),
            backfill_once=bool(data.get('backfill_once', False)),
        )
    if stage == 'unregister_sync':
        return unregister_sync_stage(
            service,
            tg,
            playlist_id=str(data.get('playlist_id', '')),
            url=str(data.get('url', '')),
        )
    if stage == 'list_sync':
        return list_sync_stage(service, tg)
    if stage == 'sync_subscribed':
        pid = str(data.get('playlist_id', '')).strip() or None
        try:
            wait_sec = float(data.get('lock_wait_seconds', 5.0))
        except (ValueError, TypeError):
            wait_sec = 5.0
        wait_sec = max(0.0, min(30.0, wait_sec))
        return sync_subscribed_playlists(service, only_tg_id=tg, only_playlist_id=pid, lock_wait_seconds=wait_sec)
    raise AccountError('invalid', '未知的导入操作。')


def _install_sigterm_handler():
    """systemd 超时杀进程时把 SIGTERM 转成 SystemExit，让 finally/锁释放正常执行。

    写入意图在重写开始前已落盘，所以即使这里来不及清理，下一轮启动自愈也能补全。
    """
    import signal

    def _convert(signum, frame):
        raise SystemExit(128 + int(signum))

    try:
        signal.signal(signal.SIGTERM, _convert)
    except (ValueError, OSError):  # pragma: no cover - 非主线程等环境限制
        pass


def _cli_main(argv=None):
    """CLI 入口：供 systemd timer 定期执行订阅歌单增量同步。"""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description='订阅歌单增量同步到用户 Navidrome 私有歌单')
    parser.add_argument('--sync-subscribed', required=True, help='account-config.json 路径')
    parser.add_argument('--tg-id', type=int, default=None, help='仅同步指定 Telegram UID')
    parser.add_argument('--playlist-id', default=None, help='仅同步指定订阅 playlist_id')
    parser.add_argument('--lock-wait-seconds', type=float, default=180.0, help='等待 integration.lock 的最大秒数')
    parser.add_argument('--heal-only', action='store_true',
                        help='只运行写入意图自愈（heal_pending_write_intents）后退出，不做增量同步。'
                             '供 5 分钟级 systemd timer 快速补齐上一轮被超时截断的歌单，'
                             '把残缺暴露窗口从最长 1 小时压缩到约 5 分钟。')
    args = parser.parse_args(argv)
    _install_sigterm_handler()

    cfg_path = Path(args.sync_subscribed)
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))

    class _CfgService:
        def __init__(self, config):
            self.config = config

    if args.heal_only:
        result = heal_pending_write_intents(_CfgService(cfg), lock_wait_seconds=args.lock_wait_seconds)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if not int(result.get('failed') or 0) else 1

    result = sync_subscribed_playlists(
        _CfgService(cfg),
        only_tg_id=args.tg_id,
        only_playlist_id=args.playlist_id,
        lock_wait_seconds=args.lock_wait_seconds,
    )
    print(json.dumps(result, ensure_ascii=False))
    if result.get('skipped') and result.get('reason') == 'busy':
        # 与 navidrome-plex-sync / library-sync 一致：锁忙属于优雅跳过，等下一轮定时即可。
        return 1 if int(result.get('errors') or 0) > 0 else 0
    return 0


if __name__ == '__main__':
    raise SystemExit(_cli_main())
