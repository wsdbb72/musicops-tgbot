"""MusicOps Go 核心 v1 REST API 客户端（宿主机 127.0.0.1:8080）。

支持：
  - 全平台歌单（含汽水音乐短链展开 + HTML _ROUTER_DATA 兜底）：单次入库 & 周期订阅
  - 歌手搜索候选确认 + 单次入库 & 周期订阅
  - 专辑（歌手名 + 专辑名 + 可选年份）MusicBrainz 候选确认 + 单次入库 & 周期订阅
"""
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
import copy
import datetime
import email.utils
import hashlib
import html
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

logger = logging.getLogger(__name__)

_DEFAULT_BASE = 'http://127.0.0.1:8080'
BASE = os.environ.get('MUSICOPS_URL', '').strip().rstrip('/') or _DEFAULT_BASE
PASSWORD_FILE = '/opt/stack/musicops/config/web-password'
STATE_DIR = Path(os.environ.get('STATE_DIR', '').strip() or '/opt/navidrome-plex/state')
ALBUM_SUBS_FILE = STATE_DIR / 'album-subscriptions.json'
ARTIST_MB_SUBS_FILE = STATE_DIR / 'artist-mb-subscriptions.json'
CHART_SUBS_FILE = STATE_DIR / 'chart-subscriptions.json'
SUB_OWNERS_FILE = STATE_DIR / 'sub-owners.json'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'

# 允许访问的已知音乐平台域名白名单（防 SSRF）
ALLOWED_MUSIC_HOSTS = (
    'music.163.com',
    'y.music.163.com',
    '163cn.tv',
    '163cn.link',
    'y.qq.com',
    'c.y.qq.com',
    'c6.y.qq.com',
    'i.y.qq.com',
    'music.apple.com',
    'itunes.apple.com',
    'rss.applemarketingtools.com',
    'rss.marketingtools.apple.com',
    'open.spotify.com',
    'spotify.com',
    'spotify.link',
    'youtube.com',
    'music.youtube.com',
    'youtu.be',
    'kugou.com',
    't1.kugou.com',
    't2.kugou.com',
    'kuwo.cn',
    'm.kuwo.cn',
    'migu.cn',
    'music.migu.cn',
    'qishui.douyin.com',
    'music.douyin.com',
    'v.douyin.com',
    'douyin.com',
    'luna.music.douyin.com',
    'bilibili.com',
    'b23.tv',
    'qobuz.com',
    'open.qobuz.com',
    'deezer.com',
    'api.deezer.com',
    'deezer.page.link',
    'link.deezer.com',
)

SHORT_URL_HOSTS = (
    'qishui.douyin.com',
    'v.douyin.com',
    '163cn.tv',
    '163cn.link',
    'b23.tv',
    'spotify.link',
    'c6.y.qq.com',
    'c.y.qq.com',
    't1.kugou.com',
    't2.kugou.com',
    'deezer.page.link',
    'link.deezer.com',
)

_CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')
_FILE_LOCKS_GUARD = threading.Lock()
_FILE_LOCKS = {}


class MusicOpsError(Exception):
    pass


def _parse_admin_ids(raw) -> set:
    """解析逗号/空格分隔或列表形式的管理员 Telegram UID，忽略 0 与非法值。"""
    ids = set()
    if raw is None:
        return ids
    if isinstance(raw, int):
        if raw > 0:
            ids.add(raw)
        return ids
    if isinstance(raw, str):
        tokens = re.split(r'[\s,;]+', raw.strip())
    elif isinstance(raw, (list, tuple, set)):
        tokens = list(raw)
    else:
        return ids
    for tok in tokens:
        try:
            val = int(str(tok).strip())
            if val > 0:
                ids.add(val)
        except Exception:
            continue
    return ids


def _resolve_default_admin_tg_id() -> int:
    ids = sorted(_parse_admin_ids(os.environ.get('ADMIN_TG_ID', '')))
    return ids[0] if ids else 0


# 保留 ADMIN_TG_ID 兼容旧引用（从 env 解析首个非零正整数，无则为 0）
ADMIN_TG_ID = _resolve_default_admin_tg_id()


def is_admin_tg(tg_id, config=None) -> bool:
    """统一管理员身份判断：合并 config(admin_tg_ids/admin_tg_id) 与环境变量 ADMIN_TG_ID。"""
    try:
        uid = int(tg_id or 0)
    except Exception:
        return False
    if uid <= 0:
        return False
    admins = set()
    if isinstance(config, dict):
        admins |= _parse_admin_ids(config.get('admin_tg_ids'))
        admins |= _parse_admin_ids(config.get('admin_tg_id'))
    admins |= _parse_admin_ids(os.environ.get('ADMIN_TG_ID', ''))
    if isinstance(ADMIN_TG_ID, int) and ADMIN_TG_ID > 0:
        admins.add(ADMIN_TG_ID)
    return uid in admins


def _get_path_rlock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FILE_LOCKS[key] = lock
        return lock


@contextmanager
def _locked_json_file(path: Path):
    """线程锁 + Linux fcntl.flock 文件锁，确保本地 JSON 状态并发读写安全。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rlock = _get_path_rlock(path)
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


def _backup_corrupt_json_unlocked(path: Path) -> Path:
    ts = int(time.time())
    backup = path.with_name(f'{path.name}.corrupt-{ts}')
    idx = 1
    while backup.exists():
        backup = path.with_name(f'{path.name}.corrupt-{ts}-{idx}')
        idx += 1
    try:
        os.replace(str(path), str(backup))
    except OSError as exc:
        logger.error('备份损坏状态文件失败 %s -> %s: %s', path, backup, exc)
    return backup


def _read_json_unlocked(path: Path, default_factory, *, strict: bool = False):
    if not path.exists():
        return default_factory()
    expected_type = list if default_factory is list else (dict if default_factory is dict else None)
    try:
        raw = path.read_text(encoding='utf-8-sig')
        data = json.loads(raw)
        if expected_type is not None and not isinstance(data, expected_type):
            raise ValueError(f'期望顶层类型为 {expected_type.__name__}，实际为 {type(data).__name__}')
        return data
    except Exception as e:
        if strict:
            backup = _backup_corrupt_json_unlocked(path)
            logger.error('状态文件解析或类型校验失败，已备份至 %s: %s', backup, e)
            raise MusicOpsError('数据文件异常，为保护数据已拒绝写入，请联系管理员。') from e
        logger.warning('读取 JSON 文件失败 %s: %s', path, e)
        return default_factory()


def _write_json_atomic_unlocked(path: Path, data):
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
            json.dump(data, tf, ensure_ascii=False, indent=2)
            tf.flush()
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


def _load_json_file(path: Path, default_factory):
    with _locked_json_file(path):
        return _read_json_unlocked(path, default_factory)


def _save_json_file(path: Path, data):
    with _locked_json_file(path):
        _write_json_atomic_unlocked(path, data)


def _update_json_file(path: Path, default_factory, mutator):
    with _locked_json_file(path):
        current = _read_json_unlocked(path, default_factory, strict=True)
        updated = mutator(current)
        _write_json_atomic_unlocked(path, updated)
        return updated


def _host_matches(host: str, allowed_hosts) -> bool:
    h = (host or '').strip().lower().rstrip('.')
    if not h:
        return False
    for allowed in allowed_hosts:
        a = (allowed or '').strip().lower().rstrip('.')
        if not a:
            continue
        if h == a or h.endswith('.' + a):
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
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix='dns-check')


def _clear_dns_safety_cache():
    """清空公网 URL 校验的 DNS 缓存（供测试或配置刷新使用）。"""
    with _DNS_CACHE_LOCK:
        _DNS_SAFETY_CACHE.clear()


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
            # 清理过期项；若仍满则淘汰最早过期的若干条目
            expired = [k for k, v in _DNS_SAFETY_CACHE.items() if now >= v[0]]
            for k in expired:
                _DNS_SAFETY_CACHE.pop(k, None)
            if len(_DNS_SAFETY_CACHE) >= _DNS_CACHE_MAX_SIZE:
                for k in sorted(_DNS_SAFETY_CACHE, key=lambda item: _DNS_SAFETY_CACHE[item][0])[:64]:
                    _DNS_SAFETY_CACHE.pop(k, None)
        _DNS_SAFETY_CACHE[cache_key] = (now + _DNS_CACHE_TTL, is_safe)
    return is_safe


def _is_safe_public_url(url: str, allowed_hosts=None) -> bool:
    """校验 URL 协议、域名白名单及解析后的全部 IP 均为公网地址，防御 SSRF。"""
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

    # 如果 host 本身是 IP 字面量，直接校验是否公网 IP
    try:
        ipaddress.ip_address(host.split('%', 1)[0])
        return _is_public_ip(host)
    except ValueError:
        pass

    target_port = port or (443 if parsed.scheme.lower() == 'https' else 80)
    return _resolve_host_is_public(host, target_port)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向安全校验：每跳都必须通过公网 IP 与白名单域名检查。"""

    max_redirections = 5

    def __init__(self, allowed_hosts=None):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_safe_public_url(target, allowed_hosts=self.allowed_hosts):
            raise urllib.error.URLError('已拦截不安全的重定向目标地址')
        return super().redirect_request(req, fp, code, msg, headers, target)


def _safe_urlopen(url: str, headers=None, timeout: int = 15, allowed_hosts=None, method=None):
    if not _is_safe_public_url(url, allowed_hosts=allowed_hosts):
        raise MusicOpsError('不支持该链接地址，请发送音乐平台链接。')
    req = urllib.request.Request(url, headers=headers or {'User-Agent': UA}, method=method)
    opener = urllib.request.build_opener(_SafeRedirectHandler(allowed_hosts=allowed_hosts))
    return opener.open(req, timeout=timeout)


def _escape_lucene(text: str) -> str:
    """对 MusicBrainz Lucene 引号短语中的反斜杠与双引号做转义。"""
    return (text or '').replace('\\', '\\\\').replace('"', '\\"')


def _resolve_base_url() -> str:
    """解析 MusicOps 服务地址：优先显式覆盖的 BASE，其次读取环境变量 MUSICOPS_URL。"""
    if BASE and BASE != _DEFAULT_BASE:
        return BASE.rstrip('/')
    env_url = os.environ.get('MUSICOPS_URL', '').strip().rstrip('/')
    return env_url or _DEFAULT_BASE


def _auth():
    env_token = os.environ.get('MUSICOPS_TOKEN', '').strip()
    if env_token:
        password = env_token
    else:
        password = Path(PASSWORD_FILE).read_text(encoding='utf-8').strip()
    return 'Basic ' + base64.b64encode(('musicops:' + password).encode('utf-8')).decode('ascii')


def _v1(path, payload=None, method=None, timeout=60):
    data = None
    headers = {'Authorization': _auth(), 'Accept': 'application/json'}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(
        _resolve_base_url() + path,
        data=data,
        headers=headers,
        method=method or ('POST' if data is not None else 'GET'),
    )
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
    parsed = urllib.parse.urlparse(u)
    host = (parsed.hostname or '').lower().rstrip('.')
    path = (parsed.path or '').lower()
    is_short = False
    if host == 'qishui.douyin.com' and path.startswith('/s/'):
        is_short = True
    elif host == 'c.y.qq.com' and '/base/fcgi-bin/u' in path:
        is_short = True
    elif _host_matches(host, tuple(h for h in SHORT_URL_HOSTS if h not in ('qishui.douyin.com', 'c.y.qq.com'))):
        is_short = True
    if not is_short:
        return u
    try:
        with _safe_urlopen(
            u,
            headers={'User-Agent': UA, 'Range': 'bytes=0-1023'},
            timeout=15,
            allowed_hosts=ALLOWED_MUSIC_HOSTS,
        ) as resp:
            final_url = resp.geturl() or u
            if _is_safe_public_url(final_url, allowed_hosts=ALLOWED_MUSIC_HOSTS):
                return final_url
            return u
    except Exception as e:
        logger.warning('短链展开失败 %s: %s', u, e)
        return u


HOSTLIKE_RE = re.compile(r'^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?=[/?#:]|$)')


def _with_scheme(u: str) -> str:
    """补全用户直接粘贴的、不带 https:// 的链接，便于解析出 hostname。"""
    u = (u or '').strip()
    if not u or re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', u):
        return u
    if HOSTLIKE_RE.match(u):
        return 'https://' + u
    return u


def _normalize_netease_playlist_url(raw_url: str) -> str:
    """将网易云各种形态的歌单链接（含 #/、m/、my/m/music/playlist、/playlist/<id>、参数乱序等）规范化为标准 https://music.163.com/playlist?id=<id>。"""
    raw = (raw_url or '').strip()
    if not raw:
        return raw_url
    url = _with_scheme(extract_url(raw))
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return raw_url
    host = (parsed.hostname or '').lower().rstrip('.')
    if not _host_matches(host, ('music.163.com',)):
        return raw_url
    parts = [parsed]
    if parsed.fragment:
        frag = parsed.fragment
        if not frag.startswith('/'):
            frag = '/' + frag
        parts.append(urllib.parse.urlparse(frag))
    for part in parts:
        path = (part.path or '').lower().strip()
        qs = urllib.parse.parse_qs(part.query or '')
        m_path = re.search(r'(?:^|/)playlist/(\d{1,18})(?:/|$)', path)
        if m_path:
            return f'https://music.163.com/playlist?id={m_path.group(1)}'
        if (
            re.search(r'(?:^|/)(?:playlist|discover/toplist)(?:/|$)', path)
            or re.search(r'(?:^|/)my/m(?:/music)?/playlist(?:/|$)', path)
        ):
            for val in (qs.get('id') or []):
                cand = str(val).strip()
                if re.fullmatch(r'\d{1,18}', cand):
                    return f'https://music.163.com/playlist?id={cand}'
    for part in parts:
        path = (part.path or '').lower().strip()
        qs = urllib.parse.parse_qs(part.query or '')
        if re.search(r'(?:^|/)my/m/?$', path):
            for val in (qs.get('id') or []):
                cand = str(val).strip()
                if re.fullmatch(r'\d{1,18}', cand):
                    return f'https://music.163.com/playlist?id={cand}'
    return raw_url


def _extract_netease_artist_id(raw: str) -> str:
    """从网易云歌手链接或纯数字 ID 中提取规范化歌手 ID；非歌手链接返回空串。"""
    text = (raw or '').strip()
    if re.fullmatch(r'\d{2,15}', text):
        return text
    url = extract_url(text)
    parsed = urllib.parse.urlparse(_with_scheme(url))
    host = (parsed.hostname or '').lower().rstrip('.')
    if not _host_matches(host, ('music.163.com',)):
        return ''
    parts = [parsed]
    if parsed.fragment:
        parts.append(urllib.parse.urlparse(parsed.fragment))
    for part in parts:
        path = (part.path or '').lower()
        qs = urllib.parse.parse_qs(part.query or '')
        if '/artist' in path or path.startswith('artist'):
            for vals in (qs.get('id') or []):
                cand = str(vals).strip()
                if re.fullmatch(r'\d{2,15}', cand):
                    return cand
            m = re.search(r'/artist/(\d{2,15})(?:/|$)', path)
            if m:
                return m.group(1)
    return ''


def detect_platform(raw_url: str) -> str:
    u = _with_scheme(extract_url(raw_url))
    host = (urllib.parse.urlparse(u).hostname or '').lower().rstrip('.')
    if not host:
        # 纯数字是网易云歌单/精选集的旧式写法；保持“裸 ID 走网易云”的既有行为，
        # 但无法识别的文本不再一律当作网易云（那样会把拼错的链接误投到网易云）。
        if re.fullmatch(r'\d+', u or ''):
            return 'netease'
        return 'unknown'
    if _host_matches(host, ('music.163.com', 'y.music.163.com', '163cn.tv', '163cn.link')):
        return 'netease'
    if _host_matches(host, ('y.qq.com', 'c.y.qq.com', 'c6.y.qq.com', 'i.y.qq.com')):
        return 'qqmusic'
    if _host_matches(host, ('music.apple.com', 'itunes.apple.com')):
        return 'applemusic'
    if _host_matches(host, ('open.spotify.com', 'spotify.com', 'spotify.link')):
        return 'spotify'
    if _host_matches(host, ('youtube.com', 'music.youtube.com', 'youtu.be')):
        return 'youtube'
    if _host_matches(host, ('kugou.com', 't1.kugou.com', 't2.kugou.com')):
        return 'kugou'
    if _host_matches(host, ('kuwo.cn',)):
        return 'kuwo'
    if _host_matches(host, ('migu.cn', 'music.migu.cn')):
        return 'migu'
    if _host_matches(host, ('qishui.douyin.com', 'music.douyin.com', 'v.douyin.com', 'douyin.com', 'luna.music.douyin.com')):
        return 'qishui'
    if _host_matches(host, ('bilibili.com', 'b23.tv')):
        return 'bilibili'
    if _host_matches(host, ('qobuz.com', 'open.qobuz.com')):
        return 'qobuz'
    if _host_matches(host, ('deezer.com', 'api.deezer.com', 'deezer.page.link', 'link.deezer.com')):
        return 'deezer'
    return 'unknown'


def _fetch_qishui_fallback(url: str):
    """当 MusicOps 直接拉取汽水接口失败时，解析分享页 HTML 中的 _ROUTER_DATA 提取曲目。"""
    try:
        with _safe_urlopen(
            url,
            headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9'},
            timeout=20,
            allowed_hosts=('qishui.douyin.com', 'music.douyin.com', 'v.douyin.com', 'douyin.com', 'luna.music.douyin.com'),
        ) as resp:
            final_url = resp.geturl() or url
            page_html = resp.read().decode('utf-8', 'replace')
    except MusicOpsError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
        raise MusicOpsError(f'拉取汽水歌单页面失败：{e}')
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
    m = re.search(r'_ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>', page_html, re.S)
    if not m:
        raise MusicOpsError('汽水歌单页面未返回公开曲目数据（可能为私密歌单或链接已失效）')
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise MusicOpsError(f'解析汽水歌单数据失败：{e}')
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
    return _load_json_file(ALBUM_SUBS_FILE, list)


def _save_album_subs(rows):
    _save_json_file(ALBUM_SUBS_FILE, rows)


def _load_mb_artist_subs():
    return _load_json_file(ARTIST_MB_SUBS_FILE, list)


def _save_mb_artist_subs(rows):
    _save_json_file(ARTIST_MB_SUBS_FILE, rows)


def _load_chart_subs():
    return _load_json_file(CHART_SUBS_FILE, list)


# Apple Music 排行榜支持的美/日区 storefront 与展示名
APPLE_CHART_REGIONS = {
    'us': '美区',
    'jp': '日区',
}


def apple_chart_region_label(region: str) -> str:
    return APPLE_CHART_REGIONS.get(str(region or '').strip().lower(), '未知区域')


def fetch_apple_chart_albums(region: str, limit: int = 25):
    """拉取 Apple Music 指定区域「热门专辑」排行榜（美/日区），返回按名次排序的列表。"""
    region = str(region or '').strip().lower()
    if region not in APPLE_CHART_REGIONS:
        raise MusicOpsError('目前仅支持美区（us）与日区（jp）排行榜')
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 25
    limit = max(5, min(limit, 100))
    url = f'https://rss.marketingtools.apple.com/api/v2/{region}/music/most-played/{limit}/albums.json'
    try:
        with _safe_urlopen(
            url,
            headers={'User-Agent': UA},
            timeout=20,
            allowed_hosts=('rss.marketingtools.apple.com', 'rss.applemarketingtools.com'),
        ) as resp:
            data = json.loads(resp.read().decode('utf-8', 'replace'))
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError, ValueError) as e:
        raise MusicOpsError(f'Apple Music 排行榜拉取失败：{e}')
    feed = data.get('feed') if isinstance(data, dict) else {}
    results = (feed or {}).get('results') if isinstance(feed, dict) else []
    out = []
    for it in (results or []):
        if not isinstance(it, dict):
            continue
        album = str(it.get('name') or '').strip()
        artist = str(it.get('artistName') or '').strip()
        if not album:
            continue
        try:
            rank = int(it.get('rank') or len(out) + 1)
        except (TypeError, ValueError):
            rank = len(out) + 1
        out.append({'position': rank, 'album': album, 'artist': artist})
    if not out:
        raise MusicOpsError('暂未获取到排行榜数据，请稍后重试')
    return out


def _apple_album_lookup_id_from_song_url(url: str) -> str:
    """从 Apple Music 歌曲/专辑 URL 中提取路径末尾的数字 ID（榜单歌曲 URL 通常指向所属专辑）。"""
    raw = str(url or '').strip()
    if not raw:
        return ''
    try:
        parsed = urllib.parse.urlparse(raw)
        path = parsed.path or ''
    except Exception:
        path = raw.split('?', 1)[0]
    m = re.search(r'/(?:album|song)/[^/]+/(\d+)(?:/|$)', path)
    if not m:
        m = re.search(r'/(\d{4,})(?:/|$)', path)
    return m.group(1) if m else ''


def _apple_itunes_lookup_collections(ids, region: str):
    """批量调用 iTunes Lookup，返回 (外部ID->专辑ID 映射, 专辑ID->{album, artist} 信息)。"""
    id_to_cid = {}
    collections = {}
    uniq = list(dict.fromkeys([str(x).strip() for x in (ids or []) if str(x).strip()]))
    for start in range(0, len(uniq), 150):
        chunk = uniq[start:start + 150]
        params = urllib.parse.urlencode({
            'id': ','.join(chunk),
            'country': region.upper(),
            'limit': 200,
        })
        url = 'https://itunes.apple.com/lookup?' + params
        try:
            with _safe_urlopen(
                url,
                headers={'User-Agent': UA},
                timeout=20,
                allowed_hosts=('itunes.apple.com',),
            ) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
        except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError, ValueError) as e:
            raise MusicOpsError(f'Apple Music 排行榜拉取失败：{e}')
        for row in (data.get('results') if isinstance(data, dict) else []) or []:
            if not isinstance(row, dict):
                continue
            cid = str(row.get('collectionId') or '').strip()
            if not cid:
                continue
            rid = str(row.get('trackId') or cid).strip()
            if rid:
                id_to_cid[rid] = cid
            album = str(row.get('collectionName') or row.get('name') or '').strip()
            artist = str(row.get('artistName') or '').strip()
            if not album:
                continue
            if row.get('wrapperType') == 'collection' or cid not in collections:
                collections[cid] = {'album': album, 'artist': artist}
    return id_to_cid, collections


def fetch_apple_chart_song_albums(region: str = 'us', top: int = 50):
    """拉取 Apple Music 指定区域「热门歌曲所属专辑」榜并反查精确专辑名，按专辑 ID 去重。"""
    region = str(region or '').strip().lower()
    if region not in APPLE_CHART_REGIONS:
        raise MusicOpsError('目前仅支持美区（us）与日区（jp）排行榜')
    try:
        top = int(top)
    except (TypeError, ValueError):
        top = 50
    top = max(5, min(top, 100))
    url = f'https://rss.marketingtools.apple.com/api/v2/{region}/music/most-played/{top}/songs.json'
    try:
        with _safe_urlopen(
            url,
            headers={'User-Agent': UA},
            timeout=20,
            allowed_hosts=('rss.marketingtools.apple.com',),
        ) as resp:
            data = json.loads(resp.read().decode('utf-8', 'replace'))
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError, ValueError) as e:
        raise MusicOpsError(f'Apple Music 排行榜拉取失败：{e}')
    feed = data.get('feed') if isinstance(data, dict) else {}
    results = (feed or {}).get('results') if isinstance(feed, dict) else []
    lookup_ids = []
    for it in (results or []):
        if not isinstance(it, dict):
            continue
        raw_id = _apple_album_lookup_id_from_song_url(it.get('url'))
        if not raw_id:
            m = re.search(r'(\d{4,})', str(it.get('id') or ''))
            raw_id = m.group(1) if m else ''
        if raw_id:
            lookup_ids.append(raw_id)
    if not lookup_ids:
        raise MusicOpsError('暂未获取到排行榜数据，请稍后重试')
    id_to_cid, collections = _apple_itunes_lookup_collections(lookup_ids, region)
    out = []
    seen_cids = set()
    for raw_id in lookup_ids:
        cid = id_to_cid.get(raw_id) or raw_id
        if cid in seen_cids:
            continue
        info = collections.get(cid)
        if not info or not info.get('album'):
            continue
        seen_cids.add(cid)
        out.append({
            'position': len(out) + 1,
            'album': info['album'],
            'artist': info.get('artist', ''),
        })
    if not out:
        raise MusicOpsError('暂未获取到排行榜数据，请稍后重试')
    return out


_MB_MIN_INTERVAL = 1.0
_MB_CACHE_TTL = 300.0
_MB_CACHE_MAX = 256
_MB_BACKOFF_SECONDS = 5.0
_MB_RATE_LOCK = threading.Lock()
_MB_GUARD = threading.Lock()
_MB_LAST_REQUEST = 0.0
_MB_BACKOFF_UNTIL = 0.0
_MB_CACHE = {}
_MB_INFLIGHT = {}
_MB_RETRY_ATTEMPTS = 3
_MB_RETRY_DELAYS = (1.5, 3.0, 6.0)
_MB_RETRY_MAX_DELAY = 30.0
_MB_RETRY_BUDGET = 25.0
_MB_REQUEST_TIMEOUT = 15.0
_MB_TRANSIENT_HTTP_CODES = (429, 502, 503, 504)


def _mb_retry_after(headers):
    if not headers:
        return None
    try:
        raw = headers.get('Retry-After')
    except Exception:
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = float(text)
        return value if value >= 0 else None
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return max(0.0, parsed.timestamp() - time.time())
    except Exception:
        return None


def _mb_retry_delay(attempt, retry_after=None):
    if retry_after is not None:
        delay = max(0.0, float(retry_after))
    elif attempt < len(_MB_RETRY_DELAYS):
        delay = float(_MB_RETRY_DELAYS[attempt])
    else:
        delay = float(_MB_RETRY_DELAYS[-1]) * (2 ** (attempt - len(_MB_RETRY_DELAYS) + 1))
    return min(_MB_RETRY_MAX_DELAY, max(0.0, delay))


def _mb_get(path, params):
    """MusicBrainz 查询：无阻塞缓存命中 + 进程级节流（约 1 req/s）+ 同 key single-flight + 瞬态错误退避重试。"""
    global _MB_LAST_REQUEST, _MB_BACKOFF_UNTIL
    cache_key = (path, tuple(sorted((str(k), str(v)) for k, v in (params or {}).items())))
    with _MB_GUARD:
        now = time.monotonic()
        cached = _MB_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return copy.deepcopy(cached[1])
        if now < _MB_BACKOFF_UNTIL:
            raise MusicOpsError('查询过于频繁，请稍后重试')
        inflight = _MB_INFLIGHT.get(cache_key)
        if inflight is None:
            inflight = {'event': threading.Event(), 'data': None, 'error': None}
            _MB_INFLIGHT[cache_key] = inflight
            owner = True
        else:
            owner = False
    if not owner:
        inflight['event'].wait()
        if inflight['error'] is not None:
            err = inflight['error']
            if isinstance(err, MusicOpsError):
                raise MusicOpsError(str(err))
            # 保留 owner 抛出的原始异常类型/消息（含 BaseException 子类）。
            raise err
        return copy.deepcopy(inflight['data'])
    try:
        url = 'https://musicbrainz.org/ws/2/' + path + '?' + urllib.parse.urlencode({**(params or {}), 'fmt': 'json'})
        data = None
        succeeded = False
        last_error = None
        attempts = max(0, int(_MB_RETRY_ATTEMPTS)) + 1
        try:
            budget = max(0.0, float(_MB_RETRY_BUDGET))
        except (TypeError, ValueError):
            budget = 25.0
        deadline = time.monotonic() + budget
        for attempt in range(attempts):
            if attempt > 0 and deadline - time.monotonic() <= 0:
                break
            # 每次重试同样遵守最小请求间隔（>=1s）与全局退避；重试等待受总预算约束。
            throttle_ok = True
            with _MB_RATE_LOCK:
                with _MB_GUARD:
                    now = time.monotonic()
                    if now < _MB_BACKOFF_UNTIL:
                        raise MusicOpsError('查询过于频繁，请稍后重试')
                wait = _MB_MIN_INTERVAL - (time.monotonic() - _MB_LAST_REQUEST)
                if attempt > 0 and wait > 0 and wait >= deadline - time.monotonic():
                    throttle_ok = False
                if throttle_ok:
                    if wait > 0:
                        time.sleep(wait)
                        with _MB_GUARD:
                            if time.monotonic() < _MB_BACKOFF_UNTIL:
                                raise MusicOpsError('查询过于频繁，请稍后重试')
                    _MB_LAST_REQUEST = time.monotonic()
            if not throttle_ok:
                break
            remaining = deadline - time.monotonic()
            if attempt > 0 and remaining <= 0:
                break
            if remaining > 0:
                request_timeout = min(_MB_REQUEST_TIMEOUT, max(0.05, remaining))
            else:
                request_timeout = min(_MB_REQUEST_TIMEOUT, 0.05)
            req = urllib.request.Request(url, headers={'User-Agent': 'MusicOpsBot/1.0 (https://github.com/wsdbb72/MusicOps)'})
            retry_after = None
            transient = False
            try:
                with urllib.request.urlopen(req, timeout=request_timeout) as resp:
                    data = json.loads(resp.read().decode('utf-8', 'replace'))
                succeeded = True
                break
            except urllib.error.HTTPError as e:
                last_error = e
                transient = e.code in _MB_TRANSIENT_HTTP_CODES
                if transient:
                    retry_after = _mb_retry_after(getattr(e, 'headers', None))
            except (urllib.error.URLError, TimeoutError, OSError, ConnectionError) as e:
                last_error = e
                transient = True
            except json.JSONDecodeError as e:
                last_error = e
                transient = False
            if not transient or attempt >= attempts - 1:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = _mb_retry_delay(attempt, retry_after)
            if delay > remaining:
                logger.warning(
                    'MusicBrainz 重试预算不足（剩余 %.1fs，需退避 %.1fs），停止重试并降级: %s',
                    remaining, delay, last_error,
                )
                break
            logger.warning(
                'MusicBrainz 请求瞬态失败（第 %d/%d 次，%s），%.1fs 后重试',
                attempt + 1, attempts, last_error, delay,
            )
            if delay > 0:
                time.sleep(delay)
        if not succeeded:
            with _MB_GUARD:
                _MB_BACKOFF_UNTIL = time.monotonic() + _MB_BACKOFF_SECONDS
            _code_m = re.search(r'\b(4\d\d|5\d\d)\b', str(last_error))
            raise MusicOpsError('查询失败，请稍后重试' + (f'（HTTP {_code_m.group(1)}）' if _code_m else ''))
        with _MB_GUARD:
            if len(_MB_CACHE) >= _MB_CACHE_MAX:
                expired = [k for k, v in _MB_CACHE.items() if v[0] <= time.monotonic()]
                for k in expired:
                    _MB_CACHE.pop(k, None)
                while len(_MB_CACHE) >= _MB_CACHE_MAX:
                    _MB_CACHE.pop(next(iter(_MB_CACHE)))
            _MB_CACHE[cache_key] = (time.monotonic() + _MB_CACHE_TTL, data)
        inflight['data'] = data
        return copy.deepcopy(data)
    except BaseException as err:
        inflight['error'] = err
        raise
    finally:
        with _MB_GUARD:
            _MB_INFLIGHT.pop(cache_key, None)
        inflight['event'].set()


def _itunes_countries_for(text: str):
    """按语种选择海外无审查 iTunes 区域：日文用 JP+US，中文用 TW+HK+US（绕过大陆平台屏蔽），其余 US。"""
    s = text or ''
    if re.search(r'[\u3040-\u30ff]', s):
        return ['JP', 'US']
    if re.search(r'[\u4e00-\u9fff]', s):
        return ['TW', 'HK', 'US']
    return ['US']


def _itunes_artist_name_matches(wanted: str, candidate: str) -> bool:
    """严格比对 iTunes 返回的艺人名，避免仅凭前两字把 Jason Mraz 混进 Jay。"""
    a = ' '.join(unicodedata.normalize('NFKC', wanted or '').casefold().split())
    b = ' '.join(unicodedata.normalize('NFKC', candidate or '').casefold().split())
    if not a or not b:
        return True
    if a == b:
        return True
    for x, y in ((a, b), (b, a)):
        if y.startswith(x) and len(y) > len(x) and y[len(x)] in ' \t-–—(（[/&,，、':
            return True
    # 简繁转换后长度相同且仅个别字不同（如 周杰伦/周杰倫）：仅接受已知简繁字对，
    # 避免把“林俊杰/林俊峰”“张杰/张宇”这类同姓不同艺人误判为同一人。
    if (
        re.search(r'[\u4e00-\u9fff]', a)
        and re.search(r'[\u4e00-\u9fff]', b)
        and len(a) == len(b)
        and a[0] == b[0]
    ):
        diffs = [(ch1, ch2) for ch1, ch2 in zip(a, b) if ch1 != ch2]
        if diffs and all((x, y) in _TRADSIMP_CHAR_PAIRS or (y, x) in _TRADSIMP_CHAR_PAIRS for x, y in diffs):
            if len(diffs) <= max(1, len(a) // 3):
                return True
    return False


# 常见简繁字形对（仅用于艺人名匹配时容忍简繁差异）。
_TRADSIMP_CHAR_PAIRS = {
    ('伦', '倫'), ('杰', '傑'), ('华', '華'), ('东', '東'), ('陈', '陳'), ('张', '張'),
    ('刘', '劉'), ('杨', '楊'), ('黄', '黃'), ('赵', '趙'), ('吴', '吳'), ('郑', '鄭'),
    ('冯', '馮'), ('孙', '孫'), ('邓', '鄧'), ('萧', '蕭'), ('叶', '葉'), ('韩', '韓'),
    ('罗', '羅'), ('谭', '譚'), ('许', '許'), ('谢', '謝'), ('艺', '藝'), ('龙', '龍'),
    ('凤', '鳳'), ('飞', '飛'), ('云', '雲'), ('韵', '韻'), ('洁', '潔'), ('静', '靜'),
    ('颖', '穎'), ('涛', '濤'), ('鹏', '鵬'), ('辉', '輝'), ('伟', '偉'), ('强', '強'),
    ('宪', '憲'), ('庆', '慶'), ('国', '國'), ('爱', '愛'), ('丽', '麗'), ('诗', '詩'),
    ('语', '語'), ('乐', '樂'), ('阳', '陽'), ('维', '維'), ('兴', '興'), ('达', '達'),
    ('远', '遠'), ('进', '進'), ('铭', '銘'), ('锋', '鋒'), ('锦', '錦'), ('锐', '銳'),
    ('钟', '鐘'), ('镇', '鎮'), ('颜', '顏'), ('顾', '顧'), ('韦', '韋'), ('陆', '陸'),
    ('卢', '盧'), ('蒋', '蔣'), ('苏', '蘇'), ('邹', '鄒'), ('贺', '賀'), ('汤', '湯'),
    ('毕', '畢'), ('时', '時'), ('齐', '齊'), ('贝', '貝'), ('计', '計'), ('谈', '談'),
    ('庞', '龐'), ('纪', '紀'), ('项', '項'), ('蓝', '藍'), ('闵', '閔'), ('贾', '賈'),
    ('娄', '婁'), ('骆', '駱'), ('万', '萬'), ('经', '經'), ('缪', '繆'), ('应', '應'),
    ('单', '單'), ('诸', '諸'), ('钮', '鈕'), ('龚', '龔'), ('荣', '榮'), ('储', '儲'),
    ('乌', '烏'), ('车', '車'), ('宫', '宮'), ('宁', '寧'), ('栾', '欒'), ('厉', '厲'),
    ('蓟', '薊'), ('怀', '懷'), ('从', '從'), ('赖', '賴'), ('蔺', '藺'), ('乔', '喬'),
    ('阴', '陰'), ('苍', '蒼'), ('双', '雙'), ('闻', '聞'), ('党', '黨'), ('贡', '貢'),
    ('劳', '勞'), ('郦', '酈'), ('却', '卻'), ('寿', '壽'), ('边', '邊'), ('郏', '郟'),
    ('农', '農'), ('温', '溫'), ('别', '別'), ('庄', '莊'), ('习', '習'), ('鱼', '魚'),
    ('终', '終'), ('满', '滿'), ('广', '廣'), ('禄', '祿'), ('阙', '闕'), ('欧', '歐'),
    ('师', '師'), ('巩', '鞏'), ('厍', '厙'), ('聂', '聶'), ('阚', '闞'), ('简', '簡'),
    ('饶', '饒'), ('养', '養'), ('须', '須'), ('丰', '豐'), ('关', '關'), ('后', '後'),
    ('红', '紅'), ('权', '權'), ('盖', '蓋'), ('伟', '偉'), ('纬', '緯'), ('玮', '瑋'),
    ('莹', '瑩'), ('莺', '鶯'), ('樱', '櫻'), ('晓', '曉'), ('尧', '堯'), ('舜', '舜'),
}


def _fetch_itunes_artist_releases(artist_name: str = '', itunes_artist_id: str = '', max_pages: int = 25, return_meta: bool = False):
    """从海外 iTunes（港台/日/美区）分页拉取歌手专辑/EP/单曲，避免单页 limit=200 截断与大陆曲库屏蔽。
    返回列表；return_meta=True 时返回 {releases, truncated, reason, complete}。"""
    out = []
    seen = set()
    truncated = False
    truncated_reason = ''
    page_size = 200
    preferred = _itunes_countries_for(artist_name or '中文') if not itunes_artist_id else []
    countries = list(dict.fromkeys(list(preferred) + ['TW', 'HK', 'JP', 'US']))
    pages_budget = max(1, int(max_pages or 25))

    def _consume_results(results, require_name_match: bool):
        collections = 0
        for it in (results or []):
            if it.get('wrapperType') != 'collection':
                continue
            collections += 1
            aname = str(it.get('artistName') or '').strip()
            if require_name_match and artist_name:
                if not _itunes_artist_name_matches(artist_name, aname):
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
        return collections

    def _search_paginated(ccode: str, term: str):
        nonlocal truncated, truncated_reason
        for page in range(pages_budget):
            offset = page * page_size
            params = urllib.parse.urlencode({
                'term': term,
                'entity': 'album',
                'country': ccode,
                'limit': str(page_size),
                'offset': str(offset),
            })
            url = 'https://itunes.apple.com/search?' + params
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode('utf-8', 'replace'))
            except Exception as exc:
                truncated = True
                if not truncated_reason:
                    truncated_reason = f'iTunes 分页 {term} ({ccode}) 第 {page + 1} 页拉取失败：{exc}'
                return
            results = data.get('results') or []
            _consume_results(results, require_name_match=True)
            if len(results) < page_size:
                return
        truncated = True
        if not truncated_reason:
            truncated_reason = f'iTunes 歌手 {term} ({ccode}) 发行超过 {pages_budget} 页上限，结果可能不完整'

    for ccode in countries:
        try:
            if itunes_artist_id:
                url = f'https://itunes.apple.com/lookup?id={urllib.parse.quote(itunes_artist_id)}&entity=album&country={ccode}&limit={page_size}'
                req = urllib.request.Request(url, headers={'User-Agent': UA})
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode('utf-8', 'replace'))
                results = data.get('results') or []
                if not artist_name:
                    for it in results:
                        if it.get('wrapperType') == 'artist' and str(it.get('artistName') or '').strip():
                            artist_name = str(it.get('artistName')).strip()
                            break
                    if not artist_name:
                        for it in results:
                            aname = str(it.get('artistName') or '').strip()
                            if aname:
                                artist_name = aname
                                break
                col_count = _consume_results(results, require_name_match=False)
                # Apple /lookup 单次上限为 200 条且不支持 offset，触顶时通过 /search 分页补齐其余发行
                if len(results) >= page_size or col_count >= page_size:
                    if artist_name:
                        _search_paginated(ccode, artist_name)
                    else:
                        truncated = True
                        if not truncated_reason:
                            truncated_reason = f'iTunes /lookup 达到单次 {page_size} 条上限且无法取得歌手名继续分页，结果可能不完整'
            elif artist_name:
                _search_paginated(ccode, artist_name)
        except Exception as exc:
            truncated = True
            if not truncated_reason:
                truncated_reason = f'iTunes 区域 {ccode} 查询失败：{exc}'
            continue
    if return_meta:
        return {'releases': out, 'truncated': truncated, 'reason': truncated_reason, 'complete': not truncated}
    return out


class _DiscographyList(list):
    """发行目录列表，附带完整性元数据；保持列表接口兼容既有调用方。"""
    truncated = False
    reason = ''
    complete = True


def fetch_mb_artist_discography(mbid: str, artist_name: str = ''):
    """拉取歌手权威发行目录：优先 MusicBrainz Album/EP；若不足 3 张自动补齐 Single 及海外 iTunes 发行。"""
    if str(mbid).startswith('itunes-artist:'):
        aid = str(mbid).split(':', 1)[1]
        report = _fetch_itunes_artist_releases(artist_name=artist_name, itunes_artist_id=aid, return_meta=True)
        if report.get('truncated'):
            logger.warning('iTunes 发行目录可能不完整: %s', report.get('reason'))
        out = report['releases']
        out.sort(key=lambda x: (x['year'] or '9999', x['title'].lower()))
        result = _DiscographyList(out)
        result.truncated = bool(report.get('truncated'))
        result.reason = str(report.get('reason') or '')
        result.complete = not result.truncated
        return result

    bad_sec = {'Compilation', 'DJ-mix', 'Mixtape/Street', 'Remix', 'Interview', 'Spokenword', 'Live', 'Audio drama', 'Audiobook'}
    out = []
    seen = set()
    truncated = False
    truncated_reason = ''

    def _mark_truncated(reason: str):
        nonlocal truncated, truncated_reason
        truncated = True
        if not truncated_reason:
            truncated_reason = reason

    def _collect(rtypes: str, max_pages: int = 10):
        page_size = 100
        offset = 0
        for page in range(max_pages):
            try:
                data = _mb_get('release-group', {'artist': mbid, 'type': rtypes, 'limit': str(page_size), 'offset': str(offset)})
            except Exception as exc:
                _mark_truncated(
                    f'MusicBrainz {rtypes} 第 {page + 1} 页拉取失败（已保留前 {page} 页共 {len(out)} 张）：{exc}'
                )
                return
            groups = data.get('release-groups') or []
            if not groups:
                return
            for g in groups:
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
            offset += len(groups)
            total_count = int(data.get('release-group-count') or 0)
            if len(groups) < page_size or (total_count > 0 and offset >= total_count):
                return
        _mark_truncated(f'MusicBrainz {rtypes} 发行超过 {max_pages} 页上限，结果可能不完整')

    _collect('album|ep')
    # 若正规专辑/EP 不足 3 张（例如网络/独立/被封禁歌手以单曲为主），自动补充 Single + 海外 iTunes 发行
    if len(out) < 3:
        _collect('single')
        if artist_name:
            report = _fetch_itunes_artist_releases(artist_name=artist_name, return_meta=True)
            if report.get('truncated'):
                logger.warning('iTunes 发行目录可能不完整: %s', report.get('reason'))
                _mark_truncated(str(report.get('reason') or 'iTunes 发行目录可能不完整'))
            for it in report['releases']:
                key = it['title'].lower()
                if key not in seen:
                    seen.add(key)
                    out.append(it)
    out.sort(key=lambda x: (x['year'] or '9999', x['title'].lower()))
    result = _DiscographyList(out)
    result.truncated = truncated
    result.reason = truncated_reason
    result.complete = not truncated
    return result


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
    for chart in _load_chart_subs():
        ckind = _normalize_chart_kind(chart.get('chart_kind') or ('songs' if str(chart.get('id') or '').endswith('-songs') else 'albums'))
        rows.append({
            'playlist_id': chart.get('id', ''),
            'name': _apple_chart_name(str(chart.get('region') or ''), ckind, int(chart.get('top') or 25)),
            'artist_id': '',
            'platform': 'apple_chart',
            'interval_hours': chart.get('interval_hours', 24),
            'paused': bool(chart.get('paused')),
            'last_result': chart.get('last_result', '已入库/追踪中'),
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


def _fetch_deezer_playlist(url: str, max_tracks: int = 2000):
    m = re.search(r'/playlist/(\d+)', url)
    if not m:
        raise MusicOpsError('未能从 Deezer 链接提取歌单 ID')
    pid = m.group(1)
    try:
        req = urllib.request.Request(f'https://api.deezer.com/playlist/{pid}', headers={'User-Agent': UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode('utf-8', 'replace'))
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        raise MusicOpsError('歌单读取失败，请确认链接有效且歌单已公开')
    if data.get('error'):
        raise MusicOpsError(f"Deezer 接口错误：{data['error'].get('message', '无法读取')}")
    name = str(data.get('title') or f'Deezer-{pid}')
    tracks_obj = data.get('tracks') or {}
    tracks = list(tracks_obj.get('data') or [])
    next_url = tracks_obj.get('next')
    pages = 0
    incomplete = False
    reason = ''
    while next_url and len(tracks) < max_tracks and pages < 40:
        pages += 1
        try:
            with _safe_urlopen(
                str(next_url),
                headers={'User-Agent': UA},
                timeout=20,
                allowed_hosts=('api.deezer.com',),
            ) as resp:
                page_data = json.loads(resp.read().decode('utf-8', 'replace'))
        except Exception as e:
            logger.warning('Deezer 歌单分页拉取中断（已拉取 %d 首）: %s', len(tracks), e)
            incomplete = True
            reason = f'Deezer 歌单分页拉取中断（已拉取 {len(tracks)} 首），结果可能不完整'
            break
        page_items = page_data.get('data') or []
        if not page_items:
            break
        tracks.extend(page_items)
        next_url = page_data.get('next')
    if next_url:
        incomplete = True
        if not reason:
            reason = f'Deezer 歌单超过 {max_tracks} 首上限或分页次数上限，结果可能不完整'

    lines = []
    for t in tracks[:max_tracks]:
        title = str(t.get('title') or '').strip()
        artist = str((t.get('artist') or {}).get('name') or 'Unknown').strip()
        if title:
            lines.append(f'{artist} - {title}')
    if not lines:
        raise MusicOpsError('Deezer 歌单为空或未公开')
    return {
        'name': name, 'playlist_id': f'deezer-{pid}', 'lines': lines,
        'incomplete': incomplete, 'truncated': incomplete, 'reason': reason,
    }


def _fetch_qobuz_playlist(url: str):
    m = re.search(r'/playlist/(\d+)', url)
    if not m:
        raise MusicOpsError('未能从 Qobuz 链接提取歌单 ID')
    pid = m.group(1)
    open_url = f'https://open.qobuz.com/playlist/{pid}'
    try:
        with _safe_urlopen(
            open_url,
            headers={'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.9'},
            timeout=20,
            allowed_hosts=('open.qobuz.com', 'qobuz.com'),
        ) as resp:
            html_txt = resp.read().decode('utf-8', 'replace')
    except MusicOpsError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
        raise MusicOpsError('歌单读取失败，请确认链接有效且歌单已公开')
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
                raw_artist = (
                    by.get('name')
                    if isinstance(by, dict)
                    else (by[0].get('name') if isinstance(by, list) and by and isinstance(by[0], dict) else '')
                )
                artist = str(raw_artist or 'Unknown').strip() or 'Unknown'
                if title:
                    lines.append(f'{artist} - {title}')
    if not lines:
        raise MusicOpsError('Qobuz 歌单页面未返回公开曲目（可能为私密歌单）')
    return {'name': name, 'playlist_id': f'qobuz-{pid}', 'lines': lines}


def _extract_queued_count(enq: dict, fallback: int = 0) -> int:
    if not isinstance(enq, dict):
        return fallback
    if enq.get('queued') is not None:
        return int(enq.get('queued') or 0)
    rep = enq.get('report')
    if isinstance(rep, dict) and isinstance(rep.get('created'), list):
        return len(rep['created'])
    return fallback


def _fallback_name_suffix(platform: str, remote_id: str, display_name: str) -> str:
    """生成稳定唯一的 ASCII 后缀：平台+清洗后的远端标识+原始值 8 位哈希。
    哈希基于原始 remote_id/display_name，避免大小写差异或清洗后撞名（如 a.b.c vs abc）。"""
    plat = re.sub(r'[^a-z0-9]+', '', str(platform or 'playlist').lower()) or 'playlist'
    plat = plat[:8]
    rid_raw = str(remote_id or '').strip()
    rid = re.sub(r'[^A-Za-z0-9_-]+', '', rid_raw).strip('_-').lower()[:20]
    if rid.startswith(plat + '-') or rid.startswith(plat + '_'):
        rid = rid[len(plat) + 1:]
    digest = hashlib.sha1(f'{plat}:{rid_raw or display_name or ""}'.encode('utf-8')).hexdigest()[:8]
    if rid:
        return f'{plat}-{rid}-{digest}'[:40]
    return f'{plat}-{digest}'


def _musicops_playlist_slug(name: str) -> str:
    """模拟 MusicOps playlistSlug 规则：仅保留 a-z0-9_，其余字符转 -，上限 80 字符。"""
    return re.sub(r'[^a-z0-9_]', '-', str(name or '').lower())[:80]


_SAVE_NAME_MAX_LEN = 80


def _friendly_save_name(platform: str, remote_id: str, display_name: str) -> str:
    """展示名 + ASCII 唯一后缀：为唯一后缀预留预算并优先保留，确保 slug ≤80 且同名不覆盖。"""
    base = str(display_name or '').strip() or f'{platform or "playlist"} 歌单'
    suffix = _fallback_name_suffix(platform, remote_id, display_name)
    tail = f' [{suffix}]'
    # 预留 suffix + " [" + "]" 的字节位置，必要时截 base 而不截后缀，避免 playlistSlug 截断导致撞名。
    budget = max(0, _SAVE_NAME_MAX_LEN - len(tail))
    base = base[:budget]
    name = f'{base}{tail}'
    # 极端情况下若展示名含多字节字符或控制字符导致 slug 仍超限，按字符再收缩一次直到 slug ≤80。
    while len(name) > 1 and len(_musicops_playlist_slug(name)) > _SAVE_NAME_MAX_LEN:
        base = base[:-1]
        name = f'{base}{tail}'
    return name


def _save_and_enqueue_lines(
    name: str,
    lines: list,
    plat: str,
    subscribe: bool,
    interval_hours: int,
    complete_album: bool = False,
    tg_id: int = 0,
    extra_meta: dict = None,
    remote_id: str = '',
    subscribe_remote: bool = False,
    priority: int = 0,
):
    save_name = _friendly_save_name(plat, remote_id, name)
    saved = _v1(
        '/v1/playlists',
        {
            'name': save_name,
            'content': '\n'.join(lines),
            'text_order': 'artist-title',
        },
        timeout=60,
    )
    pl = saved.get('playlist') or {}
    pid = pl.get('id') or ''
    enq = {}
    async_enq = False

    def _run_enqueue(target_pid):
        def _enq_with_batches(job_target):
            return _enqueue_playlist_batched(job_target, len(lines), bool(complete_album), priority=priority)

        try:
            return _enq_with_batches(target_pid)
        except MusicOpsError as e:
            # 兼容 MusicOps v1.0.66：若 /v1/playlists/enqueue 仅识别 incoming/playlist-<job_id>.m3u，
            # 先通过 /v1/search(scene='playlist', playlist_id=pid) 挂载任务清单再入队。
            if 'PLAYLIST_NOT_FOUND' in str(e) or '没有找到这份歌单的曲目文件' in str(e):
                job_id = 'tg-pl-' + hashlib.sha1(f'{target_pid}:{time.time()}'.encode('utf-8')).hexdigest()[:10]
                _v1(
                    '/v1/search',
                    {
                        'job_id': job_id,
                        'batch_id': job_id,
                        'scene': 'playlist',
                        'playlist_id': target_pid,
                        'query': name,
                        'expected_title': name,
                        'synthetic': False,
                        'identity': {
                            'evidence_id': f'ev-{job_id}',
                            'kind': 'catalog',
                            'source': 'musicops-tgbot',
                            'subject_id': target_pid,
                            'tracklist_verified': False,
                            'identity_confirmed': False,
                            'payload': name,
                        },
                    },
                    timeout=60,
                )
                return _enq_with_batches(job_id)
            raise

    sub_ok = False
    sub_error = ''
    remote_sub_skipped = ''
    static_reason = ''
    if subscribe and not subscribe_remote:
        static_reason = '该平台暂不支持自动追新，已按当前列表静态订阅（不追新）。'
    if subscribe and pid:
        # 先写占位（已知 playlist_id），再建远端订阅；中途退出也能对账补回 owner
        _record_pending_sub_claim('', tg_id, pid=pid)
        try:
            sub_payload = {
                'playlist_id': pid,
                'interval_hours': max(1, min(168, int(interval_hours or 6))),
                'include_existing': False,
                'album_completion': bool(complete_album),
            }
            # 仅明确支持远端刷新的平台传 platform/remote_id；Deezer/Qobuz 兜底保持静态订阅语义。
            if subscribe_remote and plat:
                remote_text = str(remote_id or '').strip()
                if re.fullmatch(r'[A-Za-z0-9_-]{4,80}', remote_text):
                    sub_payload['platform'] = str(plat)
                    sub_payload['remote_id'] = remote_text
                else:
                    remote_sub_skipped = '歌单链接不合法，已按当前列表静态订阅（不追新）。'
                    static_reason = remote_sub_skipped
                    logger.warning('跳过远端订阅参数 %s: %s', plat, remote_sub_skipped)
            _v1('/v1/subscriptions', sub_payload, timeout=30)
            _claim_sub_owner('', pid, tg_id)
            sub_ok = True
        except MusicOpsError as e:
            sub_error = str(e)
            if not _is_uncertain_network_error(e):
                _clear_pending_sub_claim('', tg_id, pid=pid)
            logger.warning('创建歌单订阅失败 %s: %s', pid, e)
    pl_display_name = pl.get('name') or save_name
    if pid:
        if len(lines) > 100:
            async_enq = True

            def _bg_enq(
                target_pid=pid,
                total=len(lines),
                pl_name=pl_display_name,
                notify_uid=int(tg_id or 0),
                is_full_album=bool(complete_album),
            ):
                rep = {}
                enqueue_err = ''
                try:
                    out = _run_enqueue(target_pid)
                    rep = (out or {}).get('report') or {}
                except Exception as exc:
                    enqueue_err = str(exc)
                    logger.warning('后台大歌单入队失败 %s: %s', target_pid, exc)
                failed_batches = int(rep.get('failed_batches') or 0)
                failed_ranges = rep.get('failed_ranges') or []
                unmatched_n = int(rep.get('unmatched_count') or len(rep.get('unmatched') or []))
                has_failure = bool(enqueue_err) or failed_batches > 0
                if has_failure:
                    _record_failed_enqueue_batches(
                        target_pid, target_pid, pl_name, failed_batches or 1, failed_ranges, error=enqueue_err
                    )
                if notify_uid > 0:
                    created_n = int(rep.get('created_count') or len(rep.get('created') or []))
                    albums_n = int(rep.get('albums') or 0)
                    skipped_n = int(rep.get('skipped_count') or len(rep.get('skipped') or []))
                    mode_lbl = '全专辑入库' if is_full_album else '仅单曲入库'
                    extra_lines = ''
                    if unmatched_n > 0:
                        extra_lines += f'• 未匹配曲目：<b>{unmatched_n}</b> 首\n'
                    if has_failure:
                        err_hint = f'• 失败批次：<b>{failed_batches or 1}</b> 批（已保留补偿记录）\n'
                        if enqueue_err:
                            err_hint += f'• 错误信息：{html.escape(enqueue_err)}\n'
                        sent = _send_tg_text(
                            notify_uid,
                            f'⚠️ <b>歌单后台入库部分失败</b>\n'
                            f'歌单：<b>{html.escape(str(pl_name))}</b>（共 {total} 首）\n'
                            f'已提交：<b>{created_n}</b> 首 · 跳过已有：<b>{skipped_n}</b> 首\n'
                            f'{extra_lines}'
                            f'{err_hint}'
                            '请稍后重试或联系管理员。',
                        )
                    else:
                        sent = _send_tg_text(
                            notify_uid,
                            f'✅ <b>歌单已提交后台入库</b>\n'
                            f'歌单：<b>{html.escape(str(pl_name))}</b>（共 {total} 首）\n'
                            f'已提交：<b>{created_n}</b> 首 · 跳过已有：<b>{skipped_n}</b> 首\n'
                            f'{extra_lines}'
                            '入库完成后会自动加入歌单。',
                        )
                    if not sent:
                        logger.error('后台歌单入队回执推送失败 chat=%s playlist=%s', notify_uid, target_pid)

            threading.Thread(target=_bg_enq, daemon=True).start()
        else:
            enq = _run_enqueue(pid)
            rep = (enq or {}).get('report') or {}
            failed_batches = int(rep.get('failed_batches') or 0)
            if failed_batches > 0:
                _record_failed_enqueue_batches(
                    pid, pid, pl_display_name, failed_batches, rep.get('failed_ranges') or []
                )
    out = {
        'playlist_id': pid,
        'platform': plat,
        'name': pl.get('name') or save_name,
        'display_name': name,
        'track_count': len(lines),
        'queued': _extract_queued_count(enq, fallback=0 if async_enq else len(lines)),
        'async_enqueue': async_enq,
        'subscribed': bool(sub_ok) if subscribe else False,
        'complete_album': bool(complete_album),
    }
    if sub_error:
        out['subscribe_error'] = sub_error
    if remote_sub_skipped:
        out['remote_subscribe_skipped'] = remote_sub_skipped
    # 仅订阅实际创建成功且确实降级为静态订阅时才标记；创建失败只通过 subscribe_error 表达。
    if subscribe and sub_ok and (static_reason or remote_sub_skipped):
        out['static_subscription'] = True
        out['static_subscription_reason'] = static_reason or remote_sub_skipped
    if isinstance(extra_meta, dict):
        for k, v in extra_meta.items():
            if v not in (None, ''):
                out[k] = v
    return out


def _record_failed_enqueue_batches(job_id: str, playlist_id: str, name: str, failed_batches: int, failed_ranges, error: str = ''):
    try:
        failed_file = SUB_OWNERS_FILE.parent / 'failed-enqueue-batches.json'

        def _append(rows):
            if not isinstance(rows, list):
                rows = []
            rows.append({
                'job_id': str(job_id or ''),
                'playlist_id': str(playlist_id or ''),
                'name': str(name or ''),
                'failed_batches': int(failed_batches or 0),
                'failed_ranges': list(failed_ranges or []),
                'error': str(error or ''),
                'ts': int(time.time()),
            })
            return rows[-200:]

        _update_json_file(failed_file, list, _append)
    except Exception as exc:
        logger.warning('记录失败入队批次补偿信息失败 %s: %s', job_id, exc)


def _enqueue_playlist_batched(
    job_id: str,
    total_tracks: int,
    complete_album: bool,
    batch_size: int = 200,
    max_retries: int = 2,
    retry_delay: float = 1.0,
    priority: int = 0,
):
    """按每批 batch_size 首分批调用 /v1/playlists/enqueue，支持失败批次退避重试并如实汇报失败批次。"""
    def _enqueue_payload(payload_job_id, indices=None):
        payload = {'job_id': payload_job_id, 'album_completion': bool(complete_album)}
        if int(priority or 0) > 0:
            payload['priority'] = int(priority)
        if indices is not None:
            payload['indices'] = indices
        return payload

    if total_tracks <= 0 or total_tracks <= batch_size:
        return _v1(
            '/v1/playlists/enqueue',
            _enqueue_payload(job_id),
            timeout=180,
        )
    created_total = 0
    albums_total = 0
    skipped_total = 0
    unmatched_total = 0
    failed_batches = 0
    failed_ranges = []
    for start in range(0, total_tracks, batch_size):
        end = min(total_tracks, start + batch_size)
        indices = list(range(start, end))
        resp = None
        last_exc = None
        for attempt in range(max(0, int(max_retries)) + 1):
            try:
                resp = _v1(
                    '/v1/playlists/enqueue',
                    _enqueue_payload(job_id, indices),
                    timeout=180,
                )
                last_exc = None
                break
            except MusicOpsError as exc:
                # 首批遇到清单缺失直接上抛触发外层兜底逻辑
                if start == 0 and ('PLAYLIST_NOT_FOUND' in str(exc) or '没有找到这份歌单的曲目文件' in str(exc)):
                    raise
                last_exc = exc
                if attempt < max(0, int(max_retries)):
                    delay = float(retry_delay) * (2 ** attempt)
                    if delay > 0:
                        time.sleep(delay)
        if last_exc is not None:
            failed_batches += 1
            failed_ranges.append([start, end])
            logger.warning('大歌单分批 enqueue 失败 %s [%d:%d]（已重试 %d 次）: %s', job_id, start, end, max_retries, last_exc)
            continue
        rep = resp.get('report') if isinstance(resp, dict) else None
        if isinstance(rep, dict):
            created_total += len(rep.get('created') or [])
            albums_total += int(rep.get('albums') or 0)
            skipped_total += len(rep.get('skipped') or [])
            unmatched_total += len(rep.get('unmatched') or [])
    return {
        'ok': failed_batches == 0,
        'queued': created_total,
        'report': {
            'created_count': created_total,
            'albums': albums_total,
            'skipped_count': skipped_total,
            'unmatched_count': unmatched_total,
            'failed_batches': failed_batches,
            'failed_ranges': failed_ranges,
        },
    }


def process_playlist(
    url_or_id: str,
    subscribe: bool = True,
    platform: str = '',
    interval_hours: int = 6,
    complete_album: bool = False,
    tg_id: int = 0,
    priority: int = 0,
):
    raw = _with_scheme(extract_url(url_or_id))
    if not raw:
        raise MusicOpsError('请提供歌单链接或 ID')
    expanded = expand_short_url(raw)
    plat = platform or detect_platform(expanded)
    if plat == 'netease':
        expanded = _normalize_netease_playlist_url(expanded)
    if plat == 'unknown':
        raise MusicOpsError('暂不支持该音乐平台链接，请检查链接或显式指定平台')
    if plat == 'bilibili':
        raise MusicOpsError('暂不支持 Bilibili 歌单链接，请改用网易云、QQ音乐、Apple Music、Spotify 等平台歌单链接。')
    if plat == 'deezer':
        fb = _fetch_deezer_playlist(expanded)
        return _save_and_enqueue_lines(
            fb['name'], fb['lines'], 'deezer', subscribe, interval_hours, complete_album=complete_album, tg_id=tg_id,
            remote_id=str(fb.get('playlist_id') or ''),
            extra_meta={'complete': not fb.get('incomplete'), 'incomplete': bool(fb.get('incomplete')),
                        'truncated': bool(fb.get('truncated')), 'reason': fb.get('reason') or ''},
        )
    if plat == 'qobuz':
        fb = _fetch_qobuz_playlist(expanded)
        return _save_and_enqueue_lines(
            fb['name'], fb['lines'], 'qobuz', subscribe, interval_hours, complete_album=complete_album, tg_id=tg_id,
            remote_id=str(fb.get('playlist_id') or ''),
        )
    if subscribe:
        # 建远端订阅前先写占位，进程中途退出也能在对账时补回 owner
        try:
            reconcile_sub_owners()
        except Exception as e:
            logger.warning('订阅 owner 对账失败（忽略）: %s', e)
        _record_pending_sub_claim(expanded, tg_id)
    try:
        # MusicOps /v1/playlists/fetch 仅负责拉取清单并创建识别任务（返回 playlist_id 与 job_id），
        # 不直接消费 album_completion / interval_hours；后续必须通过 /v1/playlists/enqueue 显式下发 album_completion。
        fetch_payload = {
            'platform': plat,
            'playlist_id': expanded,
            'save': True,
            'subscribe': bool(subscribe),
            'enqueue': True,
            'mode': 'all',
        }
        if int(priority or 0) > 0:
            fetch_payload['priority'] = int(priority)
        body = _v1(
            '/v1/playlists/fetch',
            fetch_payload,
            timeout=240,
        )
    except MusicOpsError as e:
        if plat != 'qishui':
            if subscribe and not _is_uncertain_network_error(e):
                _clear_pending_sub_claim(expanded, tg_id)
            raise
        if subscribe:
            _clear_pending_sub_claim(expanded, tg_id)
        # 汽水音乐 HTML _ROUTER_DATA 兜底：保存为歌单并触发入库
        fb = _fetch_qishui_fallback(expanded)
        return _save_and_enqueue_lines(
            fb['name'], fb['lines'], 'qishui', subscribe, interval_hours, complete_album=complete_album, tg_id=tg_id,
            remote_id=str(fb.get('playlist_id') or ''), subscribe_remote=True,
        )

    playlist_id = body.get('id') or body.get('playlist_id') or ''
    if not playlist_id and isinstance(body.get('playlist'), dict):
        playlist_id = body['playlist'].get('id') or ''
    job_id = body.get('job_id') or ''
    track_count = int(body.get('track_count') or body.get('count') or 0)
    actual_subscribed = False
    sub_error = ''
    if subscribe and playlist_id:
        # 先把拿到的 playlist_id 回填占位（尚不算正式 owner），待远端订阅确认建立后再原子登记 owner，
        # 避免截断/预览歌单未建远端订阅时留下孤儿 owner 记录。
        _record_pending_sub_claim(expanded, tg_id, pid=playlist_id)
        try:
            _v1(
                '/v1/subscriptions',
                {
                    'playlist_id': playlist_id,
                    'interval_hours': max(1, min(168, int(interval_hours or 6))),
                    'include_existing': False,
                    'album_completion': bool(complete_album),
                },
                timeout=30,
            )
            actual_subscribed = True
            _claim_sub_owner(expanded, playlist_id, tg_id)
        except MusicOpsError as e:
            sub_error = str(e)
            if not _is_uncertain_network_error(e):
                _clear_pending_sub_claim(expanded, tg_id, pid=playlist_id)
            logger.warning('同步订阅周期 interval_hours 失败 %s: %s', playlist_id, e)
    enq = {}
    async_enq = False
    is_truncated_no_job = (
        not job_id
        and bool(body.get('truncated') or body.get('preview'))
        and not bool(body.get('canonical_reused'))
    )
    enqueue_target = '' if is_truncated_no_job else (job_id or playlist_id)
    pl_display_name = body.get('name') or (body.get('playlist') or {}).get('name') or playlist_id or raw
    if is_truncated_no_job:
        logger.warning('歌单 %s 截断且未生成 job_id（非 canonical_reused），跳过入队', playlist_id or raw)
    if enqueue_target:
        if track_count > 100 or track_count == 0:
            # 大歌单（数百/数千首）按每批 200 首后台分批调用 /v1/playlists/enqueue，
            # 既防止前端超时，又避免单次 4000+ 首入队超过 600s 中断，完成后主动推送统计回执。
            async_enq = True

            def _bg_enqueue(
                target=enqueue_target,
                sub_pid=playlist_id,
                do_sub=bool(subscribe),
                total=track_count,
                pl_name=pl_display_name,
                notify_uid=int(tg_id or 0),
                is_full_album=bool(complete_album),
            ):
                rep = {}
                enqueue_err = ''
                try:
                    out = _enqueue_playlist_batched(target, total, is_full_album, batch_size=200, priority=priority)
                    rep = (out or {}).get('report') or {}
                except MusicOpsError as exc:
                    if not job_id and ('PLAYLIST_NOT_FOUND' in str(exc) or '没有找到这份歌单的曲目文件' in str(exc)):
                        logger.warning('歌单 %s 未生成可入队清单，跳过额外 enqueue: %s', sub_pid, exc)
                    else:
                        enqueue_err = str(exc)
                        logger.warning('后台大歌单分批 enqueue 失败 %s: %s', target, exc)
                failed_batches = int(rep.get('failed_batches') or 0)
                failed_ranges = rep.get('failed_ranges') or []
                unmatched_n = int(rep.get('unmatched_count') or len(rep.get('unmatched') or []))
                has_failure = bool(enqueue_err) or failed_batches > 0
                if has_failure:
                    _record_failed_enqueue_batches(
                        target, sub_pid, pl_name, failed_batches or 1, failed_ranges, error=enqueue_err
                    )
                if notify_uid > 0:
                    created_n = int(rep.get('created_count') or len(rep.get('created') or []))
                    albums_n = int(rep.get('albums') or 0)
                    skipped_n = int(rep.get('skipped_count') or len(rep.get('skipped') or []))
                    mode_lbl = '全专辑入库' if is_full_album else '仅单曲入库'
                    extra_lines = ''
                    if unmatched_n > 0:
                        extra_lines += f'• 未匹配曲目：<b>{unmatched_n}</b> 首\n'
                    if has_failure:
                        err_hint = f'• 失败批次：<b>{failed_batches or 1}</b> 批（已保留补偿记录）\n'
                        if enqueue_err:
                            err_hint += f'• 错误信息：{html.escape(enqueue_err)}\n'
                        sent = _send_tg_text(
                            notify_uid,
                            f'⚠️ <b>歌单后台入库部分失败</b>\n'
                            f'歌单：<b>{html.escape(str(pl_name))}</b>（共 {total} 首）\n'
                            f'已提交：<b>{created_n}</b> 首 · 跳过已有：<b>{skipped_n}</b> 首\n'
                            f'{extra_lines}'
                            f'{err_hint}'
                            '本次检查已暂停，请稍后重试或联系管理员。',
                        )
                    else:
                        sent = _send_tg_text(
                            notify_uid,
                            f'✅ <b>歌单已提交后台入库</b>\n'
                            f'歌单：<b>{html.escape(str(pl_name))}</b>（共 {total} 首）\n'
                            f'已提交：<b>{created_n}</b> 首 · 跳过已有：<b>{skipped_n}</b> 首\n'
                            f'{extra_lines}'
                            '入库完成后会自动加入歌单。',
                        )
                    if not sent:
                        logger.error('后台歌单入队回执推送失败 chat=%s playlist=%s', notify_uid, sub_pid or target)
                if do_sub and sub_pid and not has_failure:
                    _safe_check(sub_pid)

            threading.Thread(target=_bg_enqueue, daemon=True).start()
        else:
            try:
                enqueue_payload = {'job_id': enqueue_target, 'album_completion': bool(complete_album)}
                if int(priority or 0) > 0:
                    enqueue_payload['priority'] = int(priority)
                enq = _v1(
                    '/v1/playlists/enqueue',
                    enqueue_payload,
                    timeout=120,
                )
            except MusicOpsError as e:
                if not job_id and ('PLAYLIST_NOT_FOUND' in str(e) or '没有找到这份歌单的曲目文件' in str(e)):
                    logger.warning('歌单 %s 未生成可入队清单，跳过额外 enqueue: %s', playlist_id, e)
                else:
                    raise
            if subscribe and playlist_id:
                threading.Thread(target=lambda pid=playlist_id: _safe_check(pid), daemon=True).start()
    elif subscribe and playlist_id:
        threading.Thread(target=lambda pid=playlist_id: _safe_check(pid), daemon=True).start()
    out = {
        'playlist_id': playlist_id,
        'platform': plat,
        'name': body.get('name') or (body.get('playlist') or {}).get('name') or playlist_id or raw,
        'track_count': track_count,
        'queued': _extract_queued_count(enq, fallback=int(body.get('queued') or 0)),
        'async_enqueue': async_enq,
        'subscribed': bool(actual_subscribed) if subscribe else False,
        'complete_album': bool(complete_album),
    }
    if sub_error:
        out['subscribe_error'] = sub_error
    if is_truncated_no_job:
        out['enqueue_skipped'] = True
        out['complete'] = False
        out['incomplete'] = True
        out['truncated'] = True
        if not out.get('reason'):
            out['reason'] = str(body.get('reason') or '歌单曲目被上游截断且未生成入队任务，本次未提交入库。')
    declared_body = body.get('track_count') or body.get('count')
    body_truncated = bool(body.get('truncated') or body.get('incomplete') or body.get('complete') is False)
    if declared_body and track_count and int(declared_body) > track_count:
        body_truncated = True
    if not body_truncated and body.get('state') not in (None, '', 'completed'):
        body_truncated = True
    if body_truncated:
        out['complete'] = False
        out['incomplete'] = True
        out['truncated'] = True
        if body.get('reason'):
            out['reason'] = str(body.get('reason'))
    elif body.get('complete') is True:
        out['complete'] = True
    return out


def subscribe_playlist(url_or_id: str, platform: str = '', interval_hours: int = 6, complete_album: bool = False):
    return process_playlist(
        url_or_id,
        subscribe=True,
        platform=platform,
        interval_hours=interval_hours,
        complete_album=complete_album,
    )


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
            area = a.get('area') if isinstance(a.get('area'), dict) else {}
            out.append({
                'id': aid,
                'name': name,
                'country': str(a.get('country') or ''),
                'area': str(area.get('name') or ''),
                'type': str(a.get('type') or ''),
                'disambiguation': str(a.get('disambiguation') or ''),
                'album_size': 0,
                'album_count': 0,
                'source': 'musicbrainz',
            })
    except Exception:
        pass

    # 2. 海外 iTunes（中文自动查 TW/HK 港台区，收录被大陆屏蔽的华语独立歌手）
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
                    'area': ccode,
                    'genre': str(a.get('primaryGenreName') or ''),
                    'disambiguation': str(a.get('primaryGenreName') or f'Apple Music {ccode}'),
                    'album_size': 0,
                    'album_count': 0,
                    'source': 'itunes',
                })
        except Exception:
            continue

    return out[:limit]


def _lookup_itunes_artist_name(itunes_artist_id: str) -> str:
    for ccode in ('TW', 'HK', 'JP', 'US'):
        try:
            url = f'https://itunes.apple.com/lookup?id={urllib.parse.quote(itunes_artist_id)}&country={ccode}'
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for it in (data.get('results') or []):
                name = str(it.get('artistName') or '').strip()
                if name:
                    return name
        except Exception:
            continue
    return ''


def _album_cursor_key(alb: dict) -> str:
    """生成歌手专辑增量游标键：优先使用 rgid，缺失时回退到稳定的 title+year 哈希。"""
    if not isinstance(alb, dict):
        return ''
    rgid = str(alb.get('rgid') or '').strip()
    if rgid:
        return rgid
    title = str(alb.get('title') or '').strip().lower()
    year = str(alb.get('year') or '').strip()
    if not title:
        return ''
    return 'title:' + hashlib.sha1(f'{title}|{year}'.encode('utf-8')).hexdigest()[:12]


def process_artist(
    artist_input: str,
    subscribe: bool = True,
    interval_hours: int = 24,
    display_name: str = '',
    tg_id: int = 0,
):
    raw = (artist_input or '').strip()
    if not raw:
        raise MusicOpsError('请提供歌手名称或链接')
    original_raw = raw
    is_mbid = bool(re.fullmatch(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', raw)) or raw.startswith('itunes-artist:')
    candidate_url = _with_scheme(extract_url(raw))
    url_host = (urllib.parse.urlparse(candidate_url).hostname or '').lower().rstrip('.')
    if _host_matches(url_host, ('163cn.tv', '163cn.link')):
        candidate_url = _with_scheme(expand_short_url(candidate_url))
        url_host = (urllib.parse.urlparse(candidate_url).hostname or '').lower().rstrip('.')
    netease_artist_id = _extract_netease_artist_id(candidate_url) if _host_matches(url_host, ('music.163.com',)) else ''
    if netease_artist_id:
        raw = netease_artist_id
        url_host = ''
    raw_was_url = bool(re.search(r'https?://', original_raw)) or bool(HOSTLIKE_RE.match(original_raw.strip()))
    host = url_host
    if not is_mbid and not re.fullmatch(r'\d{2,15}', raw) and not _host_matches(host, ('music.163.com',)):
        cands = search_artists(raw, limit=5)
        if not cands:
            raise MusicOpsError(f'未找到歌手「{raw}」')
        raw = cands[0]['id']
        display_name = display_name or cands[0]['name']
        is_mbid = (cands[0].get('source') in ('musicbrainz', 'itunes'))

    if is_mbid:
        art_name = display_name
        if not art_name:
            if raw.startswith('itunes-artist:'):
                # 不拿 itunes-artist: 前缀请求 MusicBrainz，改为查询 iTunes artistName
                aid = raw.split(':', 1)[1]
                art_name = _lookup_itunes_artist_name(aid) or raw
            else:
                try:
                    info = _mb_get('artist/' + raw, {})
                    art_name = str(info.get('name') or raw)
                except Exception:
                    art_name = raw
        albums = fetch_mb_artist_discography(raw, artist_name=art_name)
        disc_truncated = bool(getattr(albums, 'truncated', False)) or getattr(albums, 'complete', True) is False
        disc_reason = str(getattr(albums, 'reason', '') or '')
        if disc_truncated:
            logger.warning('歌手 %s 发行目录可能不完整: %s', art_name, disc_reason)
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

        sync_albums = albums[:10] if len(albums) > 15 else albums
        bg_albums = albums[10:] if len(albums) > 15 else []
        queued = 0
        seen_rgids = []
        for alb in sync_albums:
            try:
                process_album(art_name, alb['title'], alb['year'], '', subscribe=False)
                queued += 1
                ckey = _album_cursor_key(alb)
                if ckey:
                    seen_rgids.append(ckey)
            except Exception as e:
                logger.warning('同步提交歌手专辑失败 %s - %s: %s', art_name, alb.get('title'), e)
                continue

        sub_id = 'mbartist-' + hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]
        if subscribe:
            _record_pending_sub_claim(f'mbartist:{raw}', tg_id, pid=sub_id)
            def _upsert_sub(rows):
                existing = next((r for r in rows if r.get('id') == sub_id), None)
                new_rows = [r for r in rows if r.get('id') != sub_id]
                merged_seen = list(existing.get('seen_rgids') or []) if isinstance(existing, dict) else []
                for rgid in seen_rgids:
                    if rgid and rgid not in merged_seen:
                        merged_seen.append(rgid)
                last_msg = f'已提交 {len(albums)} 张专辑，已入库 {queued} 张'
                if bg_albums:
                    last_msg += f'（其余 {len(bg_albums)} 张后台入库中）'
                if disc_truncated:
                    last_msg += '；发行目录可能不完整'
                new_rows.append({
                    'id': sub_id,
                    'mbid': raw,
                    'name': art_name,
                    'interval_hours': max(6, min(168, int(interval_hours or 24))),
                    'paused': False,
                    'seen_rgids': merged_seen,
                    'last_result': last_msg,
                })
                return new_rows
            _update_json_file(ARTIST_MB_SUBS_FILE, list, _upsert_sub)
            _claim_sub_owner(f'mbartist:{raw}', sub_id, tg_id)

        if bg_albums:
            def _bg_submit_remaining(artist=art_name, rem=list(bg_albums), sid=sub_id, is_sub=bool(subscribe), init_q=queued, total_n=len(albums)):
                bg_ok = 0
                bg_rgids = []
                for alb in rem:
                    try:
                        process_album(artist, alb['title'], alb['year'], '', subscribe=False)
                        bg_ok += 1
                        ckey = _album_cursor_key(alb)
                        if ckey:
                            bg_rgids.append(ckey)
                    except Exception as err:
                        logger.warning('后台提交歌手专辑失败 %s - %s: %s', artist, alb.get('title'), err)
                logger.info('歌手「%s」后台批量提交完成：成功 %d / %d 张', artist, bg_ok, len(rem))
                if is_sub and (bg_ok or bg_rgids):
                    def _merge_bg(rows):
                        for r in rows:
                            if r.get('id') == sid:
                                merged = list(dict.fromkeys(list(r.get('seen_rgids') or []) + bg_rgids))
                                r['seen_rgids'] = merged
                                r['last_result'] = f'已提交 {total_n} 张专辑，已入库 {init_q + bg_ok} 张'
                                break
                        return rows
                    try:
                        _update_json_file(ARTIST_MB_SUBS_FILE, list, _merge_bg)
                    except Exception as err:
                        logger.warning('更新歌手后台入队状态失败 %s: %s', sid, err)

            threading.Thread(target=_bg_submit_remaining, daemon=True).start()

        return {
            'playlist_id': sub_id if subscribe else ('once-' + sub_id),
            'artist_id': raw,
            'name': art_name,
            'track_count': len(albums),
            'queued': queued,
            'background_queued': len(bg_albums),
            'subscribed': bool(subscribe),
            'source': 'musicbrainz',
            'incomplete': disc_truncated,
            'reason': disc_reason,
            'albums': [f"{a['title']} ({a['year']})" if a['year'] else a['title'] for a in albums[:10]],
        }

    if not subscribe:
        job_id = 'tg-artist-' + hashlib.sha1(f'{raw}:{time.time()}'.encode('utf-8')).hexdigest()[:10]
        subject_id = raw
        if netease_artist_id or raw.isdigit():
            subject_id = raw
        artist_source = ('netease' if subject_id.isdigit() else detect_platform(raw)) if not raw.startswith(('http://', 'https://')) else detect_platform(raw)
        if artist_source == 'unknown':
            artist_source = 'telegram'
        query_value = display_name or (raw if raw_was_url or original_raw != raw else raw)
        _v1(
            '/v1/search',
            {
                'job_id': job_id,
                'batch_id': job_id,
                'scene': 'upgrade',
                'query': query_value,
                'expected_artist': query_value,
                'expected_title': query_value,
                'synthetic': False,
                'identity': {
                    'evidence_id': 'tg-artist-' + job_id,
                    'kind': 'catalog',
                    'source': artist_source,
                    'subject_id': subject_id,
                    'tracklist_verified': False,
                    'identity_confirmed': False,
                    'payload': display_name or query_value,
                },
            },
            timeout=60,
        )
        return {'playlist_id': job_id, 'artist_id': subject_id, 'name': display_name or query_value, 'queued': 1, 'subscribed': False}
    claim_ref = f'artist:{raw}'
    _record_pending_sub_claim(claim_ref, tg_id)
    try:
        body = _v1(
            '/v1/subscriptions',
            {'artist': raw, 'interval_hours': max(1, min(168, int(interval_hours or 12))), 'include_existing': True},
            timeout=60,
        )
    except MusicOpsError as e:
        if not _is_uncertain_network_error(e):
            _clear_pending_sub_claim(claim_ref, tg_id)
        raise
    sub = body.get('subscription') or {}
    pid = sub.get('playlist_id') or ''
    if pid:
        _claim_sub_owner(claim_ref, pid, tg_id)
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

    seen_map = {}
    out = []

    def _norm(s: str) -> str:
        s = unicodedata.normalize('NFKC', (s or '')).lower().strip()
        return re.sub(r'\s+', ' ', s)

    def _add(mbid, art_name, title, yr, tcount=0, country='', release_type=''):
        art_name = (art_name or artist or '').strip()
        title = (title or '').strip()
        yr = str(yr or '')[:4]
        tcount = int(tcount or 0)
        if not title:
            return
        if year and re.fullmatch(r'\d{4}', year) and yr and yr != year:
            return
        key = (_norm(title), yr, tcount) if artist else (_norm(art_name), _norm(title), tcount)
        item = {
            'mbid': str(mbid or ''),
            'artist': art_name,
            'album': title,
            'year': yr,
            'track_count': tcount,
            'country': str(country or ''),
            'release_type': str(release_type or ''),
        }
        if key in seen_map:
            idx = seen_map[key]
            prev = out[idx]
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
                _add(
                    f"itunes-{item.get('collectionId','')}",
                    item.get('artistName'),
                    item.get('collectionName'),
                    item.get('releaseDate'),
                    item.get('trackCount'),
                    item.get('country'),
                    item.get('collectionType') or '',
                )
        except Exception:
            pass

    # 2. Deezer Search API 补充（发行年份详情并发补齐，避免串行 N+1 拖慢交互）
    if len(out) < limit:
        try:
            params = urllib.parse.urlencode({'q': full_q, 'limit': '8'})
            req = urllib.request.Request('https://api.deezer.com/search/album?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            dz_items = (data.get('data') or [])[:limit]

            def _deezer_year(item):
                yr = str(item.get('release_date') or '')[:4]
                did = item.get('id', '')
                if yr or not did:
                    return yr
                try:
                    dreq = urllib.request.Request(f'https://api.deezer.com/album/{did}', headers={'User-Agent': UA})
                    with urllib.request.urlopen(dreq, timeout=4) as dresp:
                        dd = json.loads(dresp.read().decode('utf-8', 'replace'))
                        return str(dd.get('release_date') or '')[:4]
                except Exception:
                    return ''

            if dz_items:
                with ThreadPoolExecutor(max_workers=min(4, len(dz_items))) as pool:
                    years = list(pool.map(_deezer_year, dz_items))
            else:
                years = []
            for item, yr in zip(dz_items, years):
                did = item.get('id', '')
                _add(f'deezer-{did}', (item.get('artist') or {}).get('name'), item.get('title'), yr, item.get('nb_tracks'), '')
        except Exception:
            pass

    # 3. MusicBrainz 补充（始终查询以保留日/中区原版与初回限定版，转义 Lucene 反斜杠与双引号）
    parts = []
    if artist and album:
        parts.append(f'release:"{_escape_lucene(album)}"')
        parts.append(f'artist:"{_escape_lucene(artist)}"')
    else:
        parts.append(_escape_lucene(full_q))
    if year and re.fullmatch(r'\d{4}', year):
        parts.append(f'date:{year}*')
    try:
        data = _mb_get('release/', {'query': ' AND '.join(parts), 'limit': '8'})
        for rel in (data.get('releases') or []):
            credits = rel.get('artist-credit') or []
            art_name = ''.join(
                (c.get('name') or (c.get('artist') or {}).get('name') or '') + (c.get('joinphrase') or '')
                for c in credits if isinstance(c, dict)
            ).strip()
            _add(rel.get('id'), art_name, rel.get('title'), rel.get('date'), rel.get('track-count'), rel.get('country'),
                 ((rel.get('release-group') or {}).get('primary-type') or ''))
    except Exception:
        pass

    # 优先排序：歌手名与用户输入原文一致 > 有准确年份 > 曲目数多
    if artist:
        na = _norm(artist)
        out.sort(key=lambda x: (
            0 if _norm(x.get('artist', '')) == na else 1,
            0 if x.get('year') else 1,
            -int(x.get('track_count') or 0),
        ))
    return out[:limit]


def process_album(
    artist: str,
    album: str,
    year: str = '',
    mbid: str = '',
    subscribe: bool = False,
    tg_id: int = 0,
):
    artist = (artist or '').strip()
    album = (album or '').strip()
    year = (year or '').strip()
    if not album:
        raise MusicOpsError('请提供专辑名称')
    query = f'{artist} {album}'.strip()
    job_id = 'tg-album-' + hashlib.sha1(f'{artist}:{album}:{year}:{time.time()}'.encode('utf-8')).hexdigest()[:10]
    payload = {
        'job_id': job_id,
        'batch_id': job_id,
        'scene': 'upgrade',
        'query': query,
        'expected_artist': artist,
        'expected_title': album,
        'synthetic': False,
        'identity': {
            'evidence_id': 'tg-mb-' + job_id,
            'kind': 'catalog',
            'source': 'musicbrainz',
            'subject_id': mbid or '',
            'tracklist_verified': False,
            'identity_confirmed': False,
            'payload': year or '',
        },
    }
    _v1('/v1/search', payload, timeout=60)
    sub_id = ''
    if subscribe:
        sub_id = 'album-' + hashlib.sha1(f'{artist.lower()}:{album.lower()}:{year}'.encode('utf-8')).hexdigest()[:10]
        _record_pending_sub_claim(f'album:{sub_id}', tg_id, pid=sub_id)

        def _add_album_sub(rows):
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
            return rows

        _update_json_file(ALBUM_SUBS_FILE, list, _add_album_sub)
        _claim_sub_owner(f'album:{sub_id}', sub_id, tg_id)
    return {
        'playlist_id': sub_id or job_id,
        'name': f'{artist} - {album}' + (f' ({year})' if year else ''),
        'queued': 1,
        'subscribed': bool(subscribe),
    }


def _normalize_chart_kind(chart_kind: str) -> str:
    kind = str(chart_kind or 'albums').strip().lower()
    if kind in ('songs', 'song', '歌曲', '热歌'):
        return 'songs'
    if kind in ('albums', 'album', '专辑', '热门专辑', ''):
        return 'albums'
    raise MusicOpsError('不支持的排行榜类型')


def _apple_chart_name(region: str, chart_kind: str, count: int, suffix: str = '') -> str:
    label = apple_chart_region_label(region)
    base = '热门歌曲所属专辑' if chart_kind == 'songs' else '排行榜'
    return f'Apple Music {label} {base}{suffix} Top {count}'


def _try_native_apple_chart_sub(region: str, top: int, chart_kind: str = 'albums', tg_id: int = 0):
    """优先委托 MusicOps 原生 Apple Music 排行榜周期订阅（覆盖 albums 与 songs）；上游不支持时返回 None 走本地回退。"""
    kind = _normalize_chart_kind(chart_kind)
    try:
        res = _v1(
            '/v1/subscriptions/applemusic-charts',
            {
                'storefront': region,
                'period': 'daily',
                'chart_kind': kind,
                'limit': top,
            },
            timeout=30,
        )
    except MusicOpsError as e:
        logger.warning('MusicOps 原生 Apple 排行榜订阅不可用，回退本地订阅: %s', e)
        return None
    if not isinstance(res, dict):
        return None
    sub = res.get('subscription') if isinstance(res.get('subscription'), dict) else {}
    pid = str(
        res.get('playlist_id') or res.get('id')
        or sub.get('playlist_id') or sub.get('id') or ''
    ).strip()
    if not pid:
        return None
    if tg_id:
        record_sub_owner(pid, tg_id)
    name = str(
        res.get('name') or sub.get('name')
        or _apple_chart_name(region, kind, top)
    )
    try:
        queued = int(res.get('queued') or res.get('track_count') or res.get('count') or top)
    except (TypeError, ValueError):
        queued = top
    return {
        'playlist_id': pid,
        'name': name,
        'queued': queued,
        'subscribed': True,
        'chart_kind': kind,
        'native': True,
    }


def _try_native_apple_song_chart_sub(region: str, top: int, tg_id: int = 0):
    """兼容旧调用：委托 _try_native_apple_chart_sub(chart_kind='songs')。"""
    return _try_native_apple_chart_sub(region, top, chart_kind='songs', tg_id=tg_id)


def _try_native_apple_chart_run(region: str, top: int, chart_kind: str = 'albums'):
    """非订阅一次性补下：优先调用 MusicOps 原生排行榜运行接口，避免把专辑名当单曲名错位入队。"""
    kind = _normalize_chart_kind(chart_kind)
    try:
        saved = _v1(
            '/v1/subscriptions/applemusic-charts',
            {
                'storefront': region,
                'period': 'daily',
                'chart_kind': kind,
                'limit': top,
            },
            timeout=30,
        )
        saved_sub = saved.get('subscription') if isinstance(saved, dict) and isinstance(saved.get('subscription'), dict) else {}
        pid = str((saved or {}).get('playlist_id') or (saved or {}).get('id') or saved_sub.get('playlist_id') or saved_sub.get('id') or '').strip()
        if not pid:
            logger.warning('MusicOps 原生 Apple 排行榜订阅未返回 playlist_id，回退本地路径')
            return None
        res = _v1(
            '/v1/subscriptions/applemusic-charts/run',
            {
                'playlist_id': pid,
                'limit': top,
            },
            timeout=60,
        )
    except MusicOpsError as e:
        logger.warning('MusicOps 原生 Apple 排行榜一次性补下不可用，回退本地路径: %s', e)
        return None
    if not isinstance(res, dict):
        return None
    has_signal = (
        res.get('ok') is True
        or any(res.get(k) not in (None, '') for k in ('playlist_id', 'id', 'job_id', 'queued', 'enqueued', 'created'))
    )
    if not has_signal:
        return None
    pid = str(res.get('playlist_id') or res.get('id') or res.get('job_id') or '').strip()
    name = str(res.get('name') or _apple_chart_name(region, kind, top))
    raw_queued = res.get('queued')
    if raw_queued is None:
        raw_queued = res.get('enqueued') if res.get('enqueued') is not None else res.get('created')
    if raw_queued is None:
        raw_queued = res.get('track_count') if res.get('track_count') is not None else res.get('count')
    try:
        queued = int(raw_queued) if raw_queued is not None else top
    except (TypeError, ValueError):
        queued = top
    return {
        'playlist_id': pid,
        'name': name,
        'queued': queued,
        'subscribed': False,
        'chart_kind': kind,
        'native': True,
    }


def process_apple_chart(
    region: str,
    top: int = 25,
    subscribe: bool = True,
    tg_id: int = 0,
    chart_kind: str = 'albums',
) -> dict:
    """订阅/单次入库 Apple Music 美/日区热门专辑或热门歌曲所属专辑排行榜。"""
    region = str(region or '').strip().lower()
    if region not in APPLE_CHART_REGIONS:
        raise MusicOpsError('目前仅支持美区（us）与日区（jp）排行榜')
    kind = _normalize_chart_kind(chart_kind)
    try:
        top = int(top)
    except (TypeError, ValueError):
        top = 50 if kind == 'songs' else 25
    top = max(5, min(top, 100))
    if subscribe:
        native = _try_native_apple_chart_sub(region, top, chart_kind=kind, tg_id=tg_id)
        if native is not None:
            return native
    else:
        native = _try_native_apple_chart_run(region, top, chart_kind=kind)
        if native is not None:
            return native
    label = apple_chart_region_label(region)
    if kind == 'songs':
        albums = fetch_apple_chart_song_albums(region, top)
    else:
        albums = fetch_apple_chart_albums(region, top)
    lines = [f"{a['artist']} - {a['album']}" for a in albums]
    name = _apple_chart_name(region, kind, len(lines))
    saved = _save_and_enqueue_lines(
        name, lines, 'applemusic-chart',
        subscribe=False, interval_hours=24, complete_album=True, tg_id=tg_id,
        priority=2,
    )
    pid = str((saved.get('playlist_id') if isinstance(saved, dict) else saved) or '')
    sub_id = ''
    if subscribe:
        sub_id = f'applechart-{region}-songs' if kind == 'songs' else f'applechart-{region}'
        seen = [f"{a['artist']} - {a['album']}".lower() for a in albums]

        def _add_chart_sub(rows):
            for r in rows:
                if r.get('id') == sub_id:
                    r['top'] = max(int(r.get('top') or 0), top)
                    r['chart_kind'] = kind
                    r['seen'] = list(dict.fromkeys(list(r.get('seen') or []) + seen))[-500:]
                    r['last_result'] = f'已入库 Top {len(lines)} 张专辑'
                    return rows
            rows.append({
                'id': sub_id,
                'region': region,
                'chart_kind': kind,
                'top': top,
                'interval_hours': 24,
                'paused': False,
                'seen': seen[-500:],
                'last_result': f'已入库 Top {len(lines)} 张专辑',
            })
            return rows

        _update_json_file(CHART_SUBS_FILE, list, _add_chart_sub)
        if tg_id:
            record_sub_owner(sub_id, tg_id)
    return {
        'playlist_id': sub_id or pid,
        'name': name,
        'queued': len(lines),
        'subscribed': bool(subscribe),
        'chart_kind': kind,
    }


def process_netease_hot_chart(subscribe: bool = True, complete_album: bool = True, tg_id: int = 0) -> dict:
    """订阅/入库网易云音乐热歌榜（歌单 3778678），按 24h 周期检查。"""
    return process_playlist(
        'https://music.163.com/playlist?id=3778678',
        subscribe=subscribe,
        platform='netease',
        interval_hours=24,
        complete_album=complete_album,
        tg_id=tg_id,
    )


def check_subscription(playlist_id: str):
    pid = str(playlist_id).strip()
    if pid.startswith('mbartist-'):
        rows = _load_mb_artist_subs()
        target = next((r for r in rows if r.get('id') == pid), None)
        if not target:
            raise MusicOpsError('未找到该歌手订阅')
        seen_set = set(target.get('seen_rgids') or [])
        albums = fetch_mb_artist_discography(target['mbid'], artist_name=target.get('name', ''))
        disc_truncated = bool(getattr(albums, 'truncated', False)) or getattr(albums, 'complete', True) is False
        disc_reason = str(getattr(albums, 'reason', '') or '')
        added_n = 0
        for alb in albums:
            ckey = _album_cursor_key(alb)
            if ckey and ckey in seen_set:
                continue
            try:
                process_album(target['name'], alb['title'], alb['year'], '', subscribe=False)
                added_n += 1
                if ckey:
                    seen_set.add(ckey)
            except Exception as e:
                logger.warning('检查歌手订阅时入队专辑失败 %s - %s: %s', target.get('name'), alb.get('title'), e)
                continue

        def _update_mb(cur_rows):
            for r in cur_rows:
                if r.get('id') == pid:
                    r['seen_rgids'] = list(seen_set)
                    msg = f'已检查：共 {len(albums)} 张专辑，新增入库 {added_n} 张'
                    if disc_truncated:
                        msg += '；发行目录可能不完整'
                    r['last_result'] = msg
                    break
            return cur_rows

        _update_json_file(ARTIST_MB_SUBS_FILE, list, _update_mb)
        out = {'ok': True, 'queued': added_n, 'incomplete': disc_truncated}
        if disc_truncated:
            out['reason'] = disc_reason
        return out
    if pid.startswith('album-'):
        rows = _load_album_subs()
        target = next((r for r in rows if r.get('id') == pid), None)
        if not target:
            raise MusicOpsError('未找到该专辑订阅')
        res = process_album(
            target.get('artist', ''),
            target.get('album', ''),
            target.get('year', ''),
            target.get('mbid', ''),
            subscribe=False,
        )

        def _update_alb(cur_rows):
            for r in cur_rows:
                if r.get('id') == pid:
                    r['last_result'] = f"已重新检查入库（{res['playlist_id']}）"
                    break
            return cur_rows

        _update_json_file(ALBUM_SUBS_FILE, list, _update_alb)
        return {'ok': True, 'queued': 1}
    if pid.startswith('applechart-'):
        rows = _load_chart_subs()
        target = next((r for r in rows if r.get('id') == pid), None)
        if not target:
            raise MusicOpsError('未找到该排行榜订阅')
        region = str(target.get('region') or pid[len('applechart-'):].split('-')[0])
        top = int(target.get('top') or 25)
        ckind = _normalize_chart_kind(target.get('chart_kind') or ('songs' if pid.endswith('-songs') else 'albums'))
        if ckind == 'songs':
            albums = fetch_apple_chart_song_albums(region, top)
        else:
            albums = fetch_apple_chart_albums(region, top)
        keys = {f"{a['artist']} - {a['album']}".lower() for a in albums}
        seen = set(target.get('seen') or [])
        new_lines = [
            f"{a['artist']} - {a['album']}" for a in albums
            if f"{a['artist']} - {a['album']}".lower() not in seen
        ]
        added_n = 0
        if new_lines:
            _save_and_enqueue_lines(
                _apple_chart_name(region, ckind, len(albums)),
                new_lines, 'applemusic-chart',
                subscribe=False, interval_hours=24, priority=2,
            )
            added_n = len(new_lines)

        def _update_chart(cur_rows):
            ordered_keys = [f"{a['artist']} - {a['album']}".lower() for a in albums]
            for r in cur_rows:
                if r.get('id') == pid:
                    r['seen'] = list(dict.fromkeys(list(r.get('seen') or []) + ordered_keys))[-500:]
                    r['last_result'] = f'已检查：新增入队 {added_n} 张'
                    break
            return cur_rows

        _update_json_file(CHART_SUBS_FILE, list, _update_chart)
        return {'ok': True, 'queued': added_n}
    return _v1('/v1/subscriptions/check', {'playlist_id': pid}, timeout=180)


def _normalize_owner_ids(val) -> list:
    if isinstance(val, int) and not isinstance(val, bool):
        return [val] if val > 0 else []
    if isinstance(val, (list, tuple, set)):
        out = []
        for item in val:
            try:
                uid = int(item)
            except Exception:
                continue
            if uid > 0 and uid not in out:
                out.append(uid)
        return out
    try:
        uid = int(val)
        return [uid] if uid > 0 else []
    except Exception:
        return []


# 订阅 owner 的“先占位、后确认”流程：
# 远端订阅一旦建好而本地 owner 还没落盘（进程退出、写文件失败），该订阅就变成谁都不认领
# 的孤儿。因此创建远端订阅之前先把待认领记录写进 sub-owners.json，拿到 playlist_id 后再
# 一次原子写入正式 owner 并清掉占位；中断遗留的占位由 reconcile_sub_owners() 补回。
PENDING_CLAIM_KEY = '_pending_claims'
PENDING_CLAIM_TTL = 7 * 24 * 3600
SUB_RECONCILE_MIN_INTERVAL = 300.0
_SUB_RECONCILE_GUARD = threading.Lock()
_last_sub_reconcile = 0.0


def _pending_claim_key(url: str) -> str:
    return hashlib.sha1(str(url or '').strip().encode('utf-8')).hexdigest()[:12]


def _record_pending_sub_claim(url: str, tg_id: int, pid: str = '') -> str:
    """远端订阅创建前先落盘占位（只记待认领，不算 owner）。返回占位键。

    url 可用于按链接对账；已知 playlist_id 时也可只用 pid 建占位。
    """
    u = str(url or '').strip()
    pid = str(pid or '').strip()
    try:
        uid = int(tg_id or 0)
    except Exception:
        uid = 0
    if (not u and not pid) or uid <= 0:
        return ''
    key = _pending_claim_key(u) if u else 'pid:' + hashlib.sha1(pid.encode('utf-8')).hexdigest()[:12]
    now = time.time()

    def _put(mapping):
        if not isinstance(mapping, dict):
            mapping = {}
        pending = mapping.get(PENDING_CLAIM_KEY)
        if not isinstance(pending, dict):
            pending = {}
        cur = pending.get(key) if isinstance(pending.get(key), dict) else {}
        owners = _normalize_owner_ids(cur.get('tg_ids'))
        if uid not in owners:
            owners.append(uid)
        per_user_pids = cur.get('playlist_ids') if isinstance(cur.get('playlist_ids'), dict) else {}
        per_user_pids = {str(k): str(v) for k, v in per_user_pids.items() if str(v or '').strip()}
        if pid:
            per_user_pids[str(uid)] = pid
        pending[key] = {
            'url': cur.get('url') or u,
            'tg_ids': owners,
            'at': cur.get('at') or now,
            'playlist_id': pid or cur.get('playlist_id') or '',
            'playlist_ids': per_user_pids,
        }
        mapping[PENDING_CLAIM_KEY] = pending
        return mapping

    try:
        _update_json_file(SUB_OWNERS_FILE, dict, _put)
    except Exception as e:
        logger.warning('写入订阅占位失败 %s: %s', u or pid, e)
        return ''
    return key


def _is_uncertain_network_error(err) -> bool:
    """判断错误是否属于结果不确定的网络超时/断连（此类错误需保留 pending claim 供对账恢复）。"""
    msg = str(err or '').lower()
    if any(tok in msg for tok in (
        '服务不可达', 'timed out', 'timeout', 'connectionreset', 'connection reset',
        'remotedisconnected', 'broken pipe', 'eof occurred', 'http 502', 'http 503', 'http 504',
    )):
        return True
    return False


def _clear_pending_sub_claim(url: str, tg_id: int, pid: str = '') -> None:
    """确定性失败时清理当前用户在 _pending_claims 中的占位，避免垃圾占位堆积。"""
    u = str(url or '').strip()
    pid = str(pid or '').strip()
    try:
        uid = int(tg_id or 0)
    except Exception:
        uid = 0
    if (not u and not pid) or uid <= 0:
        return
    key = _pending_claim_key(u) if u else ''
    pid_key = ('pid:' + hashlib.sha1(pid.encode('utf-8')).hexdigest()[:12]) if pid else ''

    def _drop(mapping):
        if not isinstance(mapping, dict):
            return mapping
        pending = mapping.get(PENDING_CLAIM_KEY)
        if not isinstance(pending, dict):
            return mapping
        for k, v in list(pending.items()):
            if not isinstance(v, dict):
                continue
            matched = bool((key and k == key) or (pid_key and k == pid_key) or (pid and str(v.get('playlist_id') or '') == pid))
            if not matched:
                continue
            remaining = [o for o in _normalize_owner_ids(v.get('tg_ids')) if o != uid]
            per_user_pids = v.get('playlist_ids') if isinstance(v.get('playlist_ids'), dict) else None
            if isinstance(per_user_pids, dict):
                per_user_pids.pop(str(uid), None)
            if remaining:
                v['tg_ids'] = remaining
                if isinstance(per_user_pids, dict):
                    v['playlist_ids'] = per_user_pids
            else:
                pending.pop(k, None)
        if pending:
            mapping[PENDING_CLAIM_KEY] = pending
        else:
            mapping.pop(PENDING_CLAIM_KEY, None)
        return mapping

    try:
        _update_json_file(SUB_OWNERS_FILE, dict, _drop)
    except Exception as e:
        logger.warning('清理订阅占位失败 %s: %s', u or pid, e)


def _claim_sub_owner(url: str, pid: str, tg_id: int) -> None:
    """远端订阅已创建：一次原子写入登记 owner 并清掉同一链接的占位。"""
    pid = str(pid or '').strip()
    try:
        uid = int(tg_id or 0)
    except Exception:
        uid = 0
    if not pid or uid <= 0:
        return
    key = _pending_claim_key(url) if str(url or '').strip() else ''

    def _claim(mapping):
        if not isinstance(mapping, dict):
            mapping = {}
        owners = _normalize_owner_ids(mapping.get(pid))
        if uid not in owners:
            owners.append(uid)
        mapping[pid] = owners
        pending = mapping.get(PENDING_CLAIM_KEY)
        if isinstance(pending, dict):
            # 同一链接并发订阅时占位会合并多个用户的 tg_ids，只清理当前用户；
            # 其他用户的占位保留用于崩溃恢复，避免先完成者把后者的恢复依据删掉。
            for k, v in list(pending.items()):
                if not isinstance(v, dict):
                    continue
                if not ((key and k == key) or str(v.get('playlist_id') or '') == pid):
                    continue
                remaining = [u for u in _normalize_owner_ids(v.get('tg_ids')) if u != uid]
                per_user_pids = v.get('playlist_ids') if isinstance(v.get('playlist_ids'), dict) else None
                if isinstance(per_user_pids, dict):
                    per_user_pids.pop(str(uid), None)
                if remaining:
                    v['tg_ids'] = remaining
                    if not v.get('playlist_id'):
                        v['playlist_id'] = pid
                    if isinstance(per_user_pids, dict):
                        v['playlist_ids'] = per_user_pids
                else:
                    pending.pop(k, None)
            if pending:
                mapping[PENDING_CLAIM_KEY] = pending
            else:
                mapping.pop(PENDING_CLAIM_KEY, None)
        return mapping

    _update_json_file(SUB_OWNERS_FILE, dict, _claim)


def _extract_source_id_from_url(url: str) -> str:
    """从歌单链接中提取平台侧 ID（用于对账时按 url 匹配远端订阅）。"""
    u = str(url or '').strip()
    if not u:
        return ''
    if u.startswith('artist:'):
        return u.split(':', 1)[1].strip()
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


def _match_remote_pid_by_claim(claim: dict, remote: dict) -> str:
    """当占位尚未记录 playlist_id 时，尝试按 url / artist / source_id 唯一匹配远端订阅。"""
    claim_url = str(claim.get('url') or '').strip()
    if not claim_url:
        return ''
    if claim_url.startswith('artist:'):
        want_artist = claim_url.split(':', 1)[1].strip()
        matches = [
            pid for pid, row in remote.items()
            if pid and isinstance(row, dict) and (
                str(row.get('artist_id') or '').strip() == want_artist
                or str(row.get('source_url') or '').strip() == want_artist
                or str(row.get('url') or '').strip() == want_artist
            )
        ]
        return matches[0] if len(matches) == 1 else ''

    want_sid = _extract_source_id_from_url(claim_url)
    matches = []
    for pid, row in remote.items():
        if not pid or not isinstance(row, dict):
            continue
        r_urls = [
            str(row.get('url') or '').strip(),
            str(row.get('source_url') or '').strip(),
            str(row.get('playlist_url') or '').strip(),
        ]
        if any(ru and ru == claim_url for ru in r_urls):
            matches.append(pid)
            continue
        if want_sid:
            r_sids = [
                str(row.get('source_id') or '').strip(),
                str(row.get('remote_id') or '').strip(),
            ]
            if any(rs and rs == want_sid for rs in r_sids):
                matches.append(pid)
                continue
            if any(ru and _extract_source_id_from_url(ru) == want_sid for ru in r_urls):
                matches.append(pid)
                continue
            if pid == want_sid or pid.endswith('-' + want_sid) or pid.endswith('_' + want_sid):
                matches.append(pid)
                continue
    return matches[0] if len(matches) == 1 else ''


def reconcile_sub_owners(force: bool = False) -> dict:
    """对账中断遗留的订阅占位：远端订阅仍在就补回 owner，否则丢弃占位。

    只在本机读取（owner 文件 + /v1/subscriptions），不会访问除 MusicOps 之外的站点。
    """
    global _last_sub_reconcile
    now = time.time()
    with _SUB_RECONCILE_GUARD:
        if not force and now - _last_sub_reconcile < SUB_RECONCILE_MIN_INTERVAL:
            return {'checked': 0, 'claimed': 0, 'dropped': 0, 'skipped': 'recent'}
        _last_sub_reconcile = now
    pending = _load_sub_owners().get(PENDING_CLAIM_KEY)
    if not isinstance(pending, dict) or not pending:
        return {'checked': 0, 'claimed': 0, 'dropped': 0}
    try:
        remote = {str(r.get('playlist_id') or ''): r for r in list_subscriptions()}
    except Exception as e:
        logger.warning('订阅 owner 对账跳过（读取订阅列表失败）: %s', e)
        return {'checked': 0, 'claimed': 0, 'dropped': 0, 'error': str(e)}
    checked = claimed = dropped = 0
    for key in list(pending.keys()):
        result = {'kind': 'skip'}

        def _reconcile_one(mapping, key=key, result=result):
            if not isinstance(mapping, dict):
                mapping = {}
            entries = mapping.get(PENDING_CLAIM_KEY)
            if not isinstance(entries, dict) or not isinstance(entries.get(key), dict):
                result['kind'] = 'gone'
                return mapping
            claim = entries[key]
            legacy_pid = str(claim.get('playlist_id') or '').strip()
            per_user_pids = claim.get('playlist_ids') if isinstance(claim.get('playlist_ids'), dict) else {}
            tg_ids = _normalize_owner_ids(claim.get('tg_ids'))
            try:
                at = float(claim.get('at') or 0)
            except Exception:
                at = 0.0
            if not tg_ids:
                entries.pop(key, None)
                result['kind'] = 'dropped'
            elif not per_user_pids and not legacy_pid:
                resolved_pid = _match_remote_pid_by_claim(claim, remote)
                if resolved_pid and resolved_pid in remote:
                    owners = _normalize_owner_ids(mapping.get(resolved_pid))
                    missing = [u for u in tg_ids if u not in owners]
                    if missing:
                        owners.extend(missing)
                        mapping[resolved_pid] = owners
                        result['kind'] = 'claimed'
                    else:
                        result['kind'] = 'confirmed'
                    entries.pop(key, None)
                elif now - at > PENDING_CLAIM_TTL:
                    entries.pop(key, None)
                    result['kind'] = 'dropped'
                    logger.warning('订阅占位超时仍无法确认，请人工检查远端订阅：%s', claim.get('url'))
            else:
                any_claimed = False
                any_dropped = False
                keep_pending = False
                for uid in tg_ids:
                    pid = str(per_user_pids.get(str(uid)) or '').strip() or legacy_pid
                    if not pid:
                        # 同一链接多人并发订阅时，每个人必须认领自己记录的 playlist_id；
                        # 缺少个人记录且无 legacy pid 时不能猜测归属。
                        if now - at > PENDING_CLAIM_TTL:
                            any_dropped = True
                        else:
                            keep_pending = True
                        continue
                    if pid in remote:
                        owners = _normalize_owner_ids(mapping.get(pid))
                        if uid not in owners:
                            owners.append(uid)
                            mapping[pid] = owners
                            any_claimed = True
                    elif now - at < 300:
                        # 在途 pending claim 宽限期保护（300s），避免并发对账误删尚未落盘的占位。
                        keep_pending = True
                    else:
                        any_dropped = True
                if keep_pending:
                    result['kind'] = 'claimed' if any_claimed else 'skip'
                else:
                    entries.pop(key, None)
                    if any_claimed:
                        result['kind'] = 'claimed'
                    elif any_dropped:
                        result['kind'] = 'dropped'
                    else:
                        result['kind'] = 'confirmed'
            if entries:
                mapping[PENDING_CLAIM_KEY] = entries
            else:
                mapping.pop(PENDING_CLAIM_KEY, None)
            return mapping

        try:
            _update_json_file(SUB_OWNERS_FILE, dict, _reconcile_one)
        except Exception as e:
            logger.warning('订阅 owner 对账写入失败 %s: %s', key, e)
            continue
        if result['kind'] not in ('skip', 'gone', 'confirmed'):
            checked += 1
        if result['kind'] == 'claimed':
            claimed += 1
        if result['kind'] == 'dropped':
            dropped += 1
    # 存量孤儿：远端/本地订阅存在但没有任何 owner，且不是本次占位对象。无法安全猜测归属，
    # 只记录日志（管理员在列表里仍能看到全部订阅），由管理员确认后再补 owner。
    current = _load_sub_owners()
    leftover = current.get(PENDING_CLAIM_KEY) if isinstance(current.get(PENDING_CLAIM_KEY), dict) else {}
    pending_pids = {str(v.get('playlist_id') or '') for v in leftover.values() if isinstance(v, dict)}
    orphans = []
    for pid, row in remote.items():
        if not pid or pid in pending_pids:
            continue
        if not _normalize_owner_ids(current.get(pid)):
            orphans.append(pid)
    if orphans:
        logger.warning(
            '发现 %d 个没有 owner 的订阅，请人工确认归属：%s',
            len(orphans),
            '、'.join(orphans[:5]),
        )
    return {'checked': checked, 'claimed': claimed, 'dropped': dropped, 'orphans': len(orphans)}



def _remove_sub_owner(pid: str, tg_id: int = 0) -> list:
    if not pid:
        return []
    remaining = []
    target_uid = int(tg_id or 0)

    def _drop(mapping):
        nonlocal remaining
        if not isinstance(mapping, dict):
            mapping = {}
        key = str(pid)
        if target_uid <= 0:
            mapping.pop(key, None)
            remaining = []
            return mapping
        owners = _normalize_owner_ids(mapping.get(key))
        remaining = [u for u in owners if u != target_uid]
        if remaining:
            mapping[key] = remaining
        else:
            mapping.pop(key, None)
        return mapping

    _update_json_file(SUB_OWNERS_FILE, dict, _drop)
    return remaining


def delete_subscription(playlist_id: str, tg_id: int = 0, is_admin: bool = False):
    pid = str(playlist_id).strip()
    uid = int(tg_id or 0)
    if uid > 0 and not is_admin:
        # 非管理员必须是该订阅的已登记 owner，严禁越权删除无 owner 或他人的订阅；
        # 读取/判断/移除同桶 owner 必须在同一个原子更新回调内完成，避免两位 owner 并发取消
        # 时都看到对方存在、各自只解除自己，最终留下零 owner 的远端孤儿订阅。
        decision = {'action': 'last', 'remaining': 0}

        def _detach_owner(mapping):
            if not isinstance(mapping, dict):
                mapping = {}
            owners = _normalize_owner_ids(mapping.get(pid))
            if uid not in owners:
                decision['action'] = 'forbidden'
                return mapping
            remaining = [o for o in owners if o != uid]
            if remaining:
                mapping[pid] = remaining
                decision['action'] = 'detached'
                decision['remaining'] = len(remaining)
                return mapping
            # 确认自己是最后一个 owner：先保留 owner 记录，待远端/本地删除成功后再移除，
            # 删除失败也不会形成无 owner 订阅。
            decision['action'] = 'last'
            return mapping

        _update_json_file(SUB_OWNERS_FILE, dict, _detach_owner)
        if decision['action'] == 'forbidden':
            raise MusicOpsError('只能取消你自己的订阅')
        if decision['action'] == 'detached':
            return {'ok': True, 'detached': True, 'remaining_owners': decision['remaining']}
    owner_drop_uid = 0 if is_admin else uid
    if pid.startswith('mbartist-'):
        _update_json_file(
            ARTIST_MB_SUBS_FILE,
            list,
            lambda rows: [r for r in rows if r.get('id') != pid],
        )
        _remove_sub_owner(pid, owner_drop_uid)
        return {'ok': True}
    if pid.startswith('album-'):
        _update_json_file(
            ALBUM_SUBS_FILE,
            list,
            lambda rows: [r for r in rows if r.get('id') != pid],
        )
        _remove_sub_owner(pid, owner_drop_uid)
        return {'ok': True}
    if pid.startswith('applechart-'):
        _update_json_file(
            CHART_SUBS_FILE,
            list,
            lambda rows: [r for r in rows if r.get('id') != pid],
        )
        _remove_sub_owner(pid, owner_drop_uid)
        return {'ok': True}
    res = _v1('/v1/subscriptions/delete', {'playlist_id': pid}, timeout=30)
    _remove_sub_owner(pid, owner_drop_uid)
    return res


def pause_subscription(playlist_id: str, paused: bool = True, tg_id: int = 0, is_admin: bool = False):
    """暂停或恢复订阅（统一支持 MusicOps 远端订阅与本地歌手/专辑/排行榜订阅）。"""
    pid = str(playlist_id).strip()
    uid = int(tg_id or 0)
    if uid > 0 and not is_admin:
        owners = _normalize_owner_ids(_load_sub_owners().get(pid))
        if uid not in owners:
            raise MusicOpsError('只能操作你自己的订阅')
        if len(owners) > 1:
            raise MusicOpsError('该订阅由多位用户共享，为避免影响他人，仅管理员可全局暂停/恢复；如需退出请直接取消你自己的订阅。')
    paused_flag = bool(paused)
    status_note = '已暂停' if paused_flag else '已恢复'
    local_map = (
        ('mbartist-', ARTIST_MB_SUBS_FILE),
        ('album-', ALBUM_SUBS_FILE),
        ('applechart-', CHART_SUBS_FILE),
    )
    for prefix, target_file in local_map:
        if pid.startswith(prefix):
            found = {'ok': False}

            def _toggle(rows):
                for r in rows:
                    if r.get('id') == pid:
                        r['paused'] = paused_flag
                        r['last_result'] = status_note
                        found['ok'] = True
                        break
                return rows

            _update_json_file(target_file, list, _toggle)
            if not found['ok']:
                raise MusicOpsError('未找到该订阅')
            return {'ok': True, 'playlist_id': pid, 'paused': paused_flag}
    res = _v1('/v1/subscriptions/pause', {'playlist_id': pid, 'paused': paused_flag}, timeout=30)
    return {'ok': True, 'playlist_id': pid, 'paused': paused_flag, 'subscription': res.get('subscription')}


def resolve_playlist(url, platform='auto', poll_seconds=240):
    """兼容旧 playlist_import 调用：使用 Go 核心 /v1/playlists/fetch 解析歌单。"""
    expanded = expand_short_url(url)
    plat = detect_platform(expanded) if platform in ('', 'auto', None) else platform
    if plat == 'bilibili':
        raise MusicOpsError('暂不支持 Bilibili 歌单链接，请改用网易云、QQ音乐、Apple Music、Spotify 等平台歌单链接。')
    body = _v1(
        '/v1/playlists/fetch',
        {
            'platform': plat,
            'playlist_id': expanded,
            'save': True,
            'subscribe': False,
            'enqueue': False,
            'include_tracks': True,
        },
        timeout=min(180, poll_seconds),
    )
    raw_tracks = body.get('tracks')
    if not raw_tracks and isinstance(body.get('playlist'), dict):
        raw_tracks = body['playlist'].get('tracks')
    tracks = raw_tracks or []
    targets = []
    for t in tracks:
        if isinstance(t, dict):
            raw_dur = t.get('duration')
            dur = 0
            if raw_dur is not None and raw_dur != '' and raw_dur != 0:
                try:
                    dur = int(round(float(raw_dur)))
                except (TypeError, ValueError):
                    dur = 0
            elif t.get('duration_ms') is not None and t.get('duration_ms') != '':
                try:
                    dur = int(round(float(t['duration_ms']) / 1000.0))
                except (TypeError, ValueError):
                    dur = 0
            targets.append({
                'title': t.get('title') or '',
                'artist': t.get('artist') or '',
                'album': t.get('album') or '',
                'duration': dur,
            })
        elif isinstance(t, str) and t.strip():
            line = t.strip()
            if ' - ' in line:
                artist, title = line.split(' - ', 1)
            else:
                artist, title = '', line
            targets.append({
                'title': title.strip(),
                'artist': artist.strip(),
                'album': '',
                'duration': 0,
            })
    declared = body.get('track_count')
    truncated = bool(body.get('truncated') or body.get('incomplete') or body.get('complete') is False)
    reason = str(body.get('reason') or '')
    if declared and len(targets) < int(declared):
        truncated = True
        if not reason:
            reason = f'MusicOps 歌单声明 {declared} 首，实际只取到 {len(targets)} 首，结果可能不完整'
    if not truncated and body.get('state') not in (None, '', 'completed'):
        truncated = True
        if not reason:
            reason = 'MusicOps 解析状态未完成：' + str(body.get('state'))
    return {
        'state': 'completed',
        'complete': not truncated,
        'incomplete': truncated,
        'truncated': truncated,
        'reason': reason,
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
    except Exception as e:
        logger.warning('后台检查订阅 %s 失败: %s', pid, e)


def _load_sub_owners():
    return _load_json_file(SUB_OWNERS_FILE, dict)


def _save_sub_owners(mapping):
    _save_json_file(SUB_OWNERS_FILE, mapping)


def record_sub_owner(pid: str, tg_id: int):
    if not pid or not tg_id:
        return
    uid = int(tg_id)
    if uid <= 0:
        return

    def _set_owner(mapping):
        if not isinstance(mapping, dict):
            mapping = {}
        key = str(pid)
        owners = _normalize_owner_ids(mapping.get(key))
        if uid not in owners:
            owners.append(uid)
        mapping[key] = owners
        return mapping

    _update_json_file(SUB_OWNERS_FILE, dict, _set_owner)


def list_subscriptions_for_user(tg_id: int, config=None, is_admin=None):
    try:
        # 顺手补回此前中断的订阅 owner，让孤儿订阅重新出现在用户列表里
        reconcile_sub_owners()
    except Exception as e:
        logger.warning('订阅 owner 对账失败（忽略）: %s', e)
    rows = list_subscriptions()
    admin_flag = bool(is_admin) if is_admin is not None else is_admin_tg(tg_id, config=config)
    if admin_flag:
        return rows
    try:
        uid = int(tg_id or 0)
    except Exception:
        return []
    if uid <= 0:
        return []
    owners = _load_sub_owners()
    return [r for r in rows if uid in _normalize_owner_ids(owners.get(str(r.get('playlist_id', ''))))]


def is_owner_or_admin(tg_id: int, pid: str, config=None, is_admin=None) -> bool:
    admin_flag = bool(is_admin) if is_admin is not None else is_admin_tg(tg_id, config=config)
    if admin_flag:
        return True
    try:
        uid = int(tg_id or 0)
    except Exception:
        return False
    if uid <= 0:
        return False
    owners = _load_sub_owners()
    return uid in _normalize_owner_ids(owners.get(str(pid)))


def can_manage_sub(tg_id: int, pid: str, config=None, is_admin=None) -> bool:
    return is_owner_or_admin(tg_id, pid, config=config, is_admin=is_admin)


def _fetch_html_meta(url: str):
    try:
        with _safe_urlopen(
            url,
            headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'},
            timeout=15,
            allowed_hosts=ALLOWED_MUSIC_HOSTS,
        ) as r:
            html_txt = r.read(512 * 1024).decode('utf-8', 'replace')
    except MusicOpsError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
        raise MusicOpsError(f'抓取网页元信息失败：{e}')
    og_t = ''
    og_d = ''
    m1 = re.search(r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)["']""", html_txt, re.I)
    if m1:
        og_t = html.unescape(m1.group(1).strip())
    m2 = re.search(r"""<meta[^>]+property=["']og:description["'][^>]+content=["']([^"']+)["']""", html_txt, re.I)
    if m2:
        og_d = html.unescape(m2.group(1).strip())
    if not og_t:
        mt = re.search(r'<title[^>]*>([^<]+)</title>', html_txt, re.I)
        if mt:
            og_t = html.unescape(mt.group(1).strip())
    return og_t, og_d


def detect_url_kind(url: str) -> str:
    low = (url or '').lower()
    if any(k in low for k in ('/playlist', 'playlist_id=', 'playlist?id=', '/songlist/', '/special/single/', 'list=pl', 'disstid=')):
        return 'playlist'
    # Apple Music 单曲分享链接形如 /album/<slug>/<album_id>?i=<track_id>，带 i= 参数时应判为单曲
    try:
        parsed = urllib.parse.urlparse(url or '')
        host = (parsed.hostname or '').lower()
        qs = urllib.parse.parse_qs(parsed.query)
        i_vals = qs.get('i') or []
        if host.endswith('apple.com') and '/album/' in (parsed.path or '').lower() and any(v.strip().isdigit() for v in i_vals):
            return 'track'
    except Exception:
        pass
    if any(k in low for k in ('/album/', '/album?', 'albumdetail', 'album_id=')):
        return 'album'
    if any(k in low for k in ('/track/', '/song?', '/song/', 'songdetail', 'track_id=', 'watch?v=', 'youtu.be/')):
        return 'track'
    return 'playlist'


def _resolve_album_or_track_url(url: str, kind: str, plat: str):
    """解析各平台专辑/单曲链接，返回 (artist, title, year)。"""
    if not _is_safe_public_url(url, allowed_hosts=ALLOWED_MUSIC_HOSTS):
        raise MusicOpsError('暂不支持该链接，请发送音乐平台链接或「歌手名 - 专辑名」')
    artist, title, year = '', '', ''
    try:
        if plat == 'deezer':
            m = re.search(r'/(album|track)/(\d+)', url)
            if m:
                with urllib.request.urlopen(
                    urllib.request.Request(f'https://api.deezer.com/{m.group(1)}/{m.group(2)}', headers={'User-Agent': UA}),
                    timeout=12,
                ) as resp:
                    d = json.loads(resp.read().decode('utf-8', 'replace'))
                title = str(d.get('title') or '').strip()
                artist = str((d.get('artist') or {}).get('name') or '').strip()
                year = str(d.get('release_date') or '')[:4]
                if title:
                    return artist, title, year
        elif plat == 'applemusic':
            parsed_am = urllib.parse.urlparse(url)
            qs_am = urllib.parse.parse_qs(parsed_am.query)
            track_ids = [v.strip() for v in (qs_am.get('i') or []) if v.strip().isdigit()]
            path_ids = re.findall(r'(\d{6,15})', parsed_am.path or '')
            all_ids = re.findall(r'(\d{6,15})', url)
            lookup_id = (track_ids[0] if (kind == 'track' and track_ids) else (path_ids[-1] if path_ids else (all_ids[-1] if all_ids else '')))
            if lookup_id:
                with urllib.request.urlopen(
                    urllib.request.Request(f'https://itunes.apple.com/lookup?id={lookup_id}', headers={'User-Agent': UA}),
                    timeout=12,
                ) as resp:
                    d = json.loads(resp.read().decode('utf-8', 'replace'))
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
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f'https://music.163.com/api/v1/album/{nid}',
                            headers={'User-Agent': UA, 'Referer': 'https://music.163.com/'},
                        ),
                        timeout=12,
                    ) as resp:
                        d = json.loads(resp.read().decode('utf-8', 'replace'))
                    alb = d.get('album') or {}
                    title = str(alb.get('name') or '').strip()
                    artist = str((alb.get('artist') or {}).get('name') or '').strip()
                    pub = int(alb.get('publishTime') or 0)
                    year = time.strftime('%Y', time.gmtime(pub / 1000)) if pub > 0 else ''
                else:
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f'https://music.163.com/api/song/detail/?ids=[{nid}]',
                            headers={'User-Agent': UA, 'Referer': 'https://music.163.com/'},
                        ),
                        timeout=12,
                    ) as resp:
                        d = json.loads(resp.read().decode('utf-8', 'replace'))
                    s = (d.get('songs') or [{}])[0]
                    title = str(s.get('name') or '').strip()
                    arts = s.get('artists') or []
                    artist = str(arts[0].get('name') if arts else '').strip()
                if title:
                    return artist, title, year
        elif plat == 'spotify':
            with urllib.request.urlopen(
                urllib.request.Request(
                    'https://open.spotify.com/oembed?' + urllib.parse.urlencode({'url': url}),
                    headers={'User-Agent': UA},
                ),
                timeout=12,
            ) as resp:
                d = json.loads(resp.read().decode('utf-8', 'replace'))
            title = str(d.get('title') or '').strip()
            try:
                _, og_d = _fetch_html_meta(url)
                if ' · ' in og_d:
                    artist = og_d.split(' · ')[0].strip()
            except Exception:
                pass
            if title:
                return artist, title, year
        elif plat == 'qobuz':
            m = re.search(r'/(album|track)/([A-Za-z0-9_-]+)', url)
            if m:
                try:
                    og_t, _ = _fetch_html_meta(url)
                    if og_t and og_t.strip().lower() not in ('open qobuz', 'qobuz'):
                        clean_t = re.sub(r'\s*[-|_·]\s*Qobuz.*$', '', og_t, flags=re.I).strip()
                        if clean_t and clean_t.lower() != 'open qobuz':
                            for sep in (' - ', ' — ', ' – ', ' by '):
                                if sep in clean_t:
                                    p1, p2 = clean_t.split(sep, 1)
                                    return (
                                        p2.strip() if sep == ' by ' else p1.strip(),
                                        p1.strip() if sep == ' by ' else p2.strip(),
                                        year,
                                    )
                            return '', clean_t, year
                except MusicOpsError:
                    raise
                except Exception as e:
                    logger.warning('Qobuz 链接元信息抓取失败 %s: %s', url, e)
                raise MusicOpsError('未能从该 qobuz 链接解析出专辑或歌曲信息，请直接发送「歌手名 - 专辑名」')
    except MusicOpsError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        logger.warning('平台 %s 链接直解失败，回退 OG 抓取: %s', plat, e)

    # 通用 HTML OG 兜底（仅允许通过 _is_safe_public_url 白名单与公网 IP 校验的已知音乐平台）
    if _is_safe_public_url(url, allowed_hosts=ALLOWED_MUSIC_HOSTS):
        try:
            og_t, _ = _fetch_html_meta(url)
            if og_t:
                clean_t = re.sub(
                    r'\s*[-|_·]\s*(QQ音乐|网易云音乐|汽水音乐|酷狗音乐|酷我音乐|Spotify|Apple Music|YouTube.*|Qobuz).*$',
                    '',
                    og_t,
                    flags=re.I,
                ).strip()
                for sep in (' - ', ' — ', ' – ', ' by '):
                    if sep in clean_t:
                        p1, p2 = clean_t.split(sep, 1)
                        return (
                            p2.strip() if sep == ' by ' else p1.strip(),
                            p1.strip() if sep == ' by ' else p2.strip(),
                            year,
                        )
                return artist, clean_t, year
        except MusicOpsError:
            pass
        except Exception as e:
            logger.warning('通用 OG 抓取失败 %s: %s', url, e)
    raise MusicOpsError(f'未能从该 {plat} 链接解析出专辑或歌曲信息，请直接发送「歌手名 - 专辑名」')


def process_media_url(raw_url: str, subscribe: bool = True, tg_id: int = 0, complete_album: bool = False):
    url = expand_short_url(_with_scheme(extract_url(raw_url)))
    plat = detect_platform(url)
    kind = detect_url_kind(url)
    if kind == 'playlist':
        res = process_playlist(url, subscribe=subscribe, platform=plat, complete_album=complete_album, tg_id=tg_id)
        if subscribe and res.get('playlist_id') and res.get('subscribed') is True:
            record_sub_owner(res['playlist_id'], tg_id)
        elif subscribe and res.get('subscribe_error'):
            logger.warning('歌单订阅未建立，跳过登记 owner %s: %s', res.get('playlist_id'), res.get('subscribe_error'))
        res['media_kind'] = 'playlist'
        return res
    artist, title, year = _resolve_album_or_track_url(url, kind, plat)
    if kind == 'album':
        res = process_album(artist, title, year, '', subscribe=subscribe, tg_id=tg_id)
        if subscribe and res.get('playlist_id') and res.get('subscribed') is not False:
            record_sub_owner(res['playlist_id'], tg_id)
        res['media_kind'] = 'album'
        return res
    # 单曲链接：单次入库（不订阅）
    job_id = 'tg-trk-' + hashlib.sha1(f'{artist}:{title}:{time.time()}'.encode('utf-8')).hexdigest()[:10]
    query = f'{artist} {title}'.strip()
    _v1(
        '/v1/search',
        {
            'job_id': job_id,
            'batch_id': job_id,
            'scene': 'playlist',
            'query': query,
            'expected_artist': artist,
            'expected_title': title,
            'identity': {
                'evidence_id': 'tg-trk-' + job_id,
                'kind': 'catalog',
                'source': 'musicops-tgbot',
                'subject_id': '',
                'tracklist_verified': False,
                'identity_confirmed': False,
                'payload': url,
            },
            'synthetic': False,
        },
        timeout=60,
    )
    return {
        'playlist_id': job_id,
        'name': f'{artist} - {title}' if artist else title,
        'queued': 1,
        'subscribed': False,
        'media_kind': 'track',
    }


_CHECK_ALL_LOCK = threading.Lock()
_CHECK_ALL_RUNNING = set()


def check_all_subscriptions_for_user(tg_id: int, config=None, is_admin=None) -> dict:
    """后台异步一键刷新当前用户有权限的全部订阅（管理员刷新全部），带重入保护。"""
    admin_flag = bool(is_admin) if is_admin is not None else is_admin_tg(tg_id, config=config)
    scope_key = 'all' if admin_flag else f'user:{int(tg_id or 0)}'
    with _CHECK_ALL_LOCK:
        if scope_key in _CHECK_ALL_RUNNING or (not admin_flag and 'all' in _CHECK_ALL_RUNNING):
            return {'ok': True, 'count': 0, 'already_running': True}
        _CHECK_ALL_RUNNING.add(scope_key)

    try:
        items = list_subscriptions_for_user(tg_id, config=config, is_admin=admin_flag)
        pids = [str(it.get('playlist_id') or '') for it in items if it.get('playlist_id') and not it.get('paused')]
    except Exception:
        with _CHECK_ALL_LOCK:
            _CHECK_ALL_RUNNING.discard(scope_key)
        raise

    if not pids:
        with _CHECK_ALL_LOCK:
            _CHECK_ALL_RUNNING.discard(scope_key)
        return {'ok': True, 'count': 0}

    def _worker():
        try:
            for pid in pids:
                try:
                    check_subscription(pid)
                except Exception as e:
                    logger.warning('批量检查订阅 %s 失败: %s', pid, e)
        finally:
            with _CHECK_ALL_LOCK:
                _CHECK_ALL_RUNNING.discard(scope_key)

    threading.Thread(target=_worker, daemon=True).start()
    return {'ok': True, 'count': len(pids)}


def search_tracks(query: str, limit: int = 6):
    """海外多区（iTunes 港台/日/美区 + Deezer + MusicBrainz）搜索单曲版本，绕开大陆平台屏蔽。"""
    q = (query or '').strip()
    if not q:
        return []
    seen = set()
    out = []

    def _norm(s: str) -> str:
        return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', s or '').lower().strip())

    def _add(artist, title, album, yr, duration=0, country=''):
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
        try:
            duration = int(duration or 0)
        except (TypeError, ValueError):
            duration = 0
        out.append({
            'artist': artist, 'title': title, 'album': album, 'year': yr,
            'duration': duration, 'country': str(country or ''),
        })

    # 1. iTunes 多区（中文优先 TW + HK 港台区，日文优先 JP，绕过大陆封禁）
    for ccode in _itunes_countries_for(q):
        try:
            params = urllib.parse.urlencode({'term': q, 'entity': 'song', 'country': ccode, 'limit': '8'})
            req = urllib.request.Request('https://itunes.apple.com/search?' + params, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            for item in (data.get('results') or []):
                _add(item.get('artistName'), item.get('trackName'), item.get('collectionName'), item.get('releaseDate'), item.get('trackTimeMillis'), item.get('country'))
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
                aname = ''.join(
                    (c.get('name') or (c.get('artist') or {}).get('name') or '') + (c.get('joinphrase') or '')
                    for c in credits if isinstance(c, dict)
                ).strip()
                rels = rec.get('releases') or []
                alb = str(rels[0].get('title') or '') if rels else ''
                yr = str(rels[0].get('date') or '')[:4] if rels else ''
                _add(aname, rec.get('title'), alb, yr)
        except Exception:
            pass

    return out[:limit]


def process_track(artist: str, title: str, album: str = '', year: str = '', full_album: bool = False, tg_id: int = 0) -> dict:
    """单曲或所属全专辑入库。"""
    artist = (artist or '').strip()
    title = (title or '').strip()
    album = (album or '').strip()
    year = (year or '').strip()
    if not title:
        raise MusicOpsError('请提供曲目名称')
    if full_album and album:
        return process_album(artist, album, year=year, subscribe=False)
    label = f'{artist} - {title}' if artist else title
    if album:
        label = f'{label} ({album})'
    q = f'{artist} {title} {album}'.strip()
    job_id = 'tg-trk-' + hashlib.sha1(f'{artist}:{title}:{album}:{time.time()}'.encode('utf-8')).hexdigest()[:10]
    body = {
        'job_id': job_id,
        'batch_id': job_id,
        'scene': 'playlist',
        'query': q,
        'expected_artist': artist,
        'expected_title': title,
        'synthetic': False,
        'identity': {
            'evidence_id': 'tg-trk-' + job_id,
            'kind': 'catalog',
            'source': 'musicops-tgbot',
            'subject_id': '',
            'tracklist_verified': False,
            'identity_confirmed': False,
            'payload': json.dumps({'artist': artist, 'album': album or title, 'title': title, 'year': year}, ensure_ascii=False),
        },
    }
    res = _v1('/v1/search', body, method='POST', timeout=30)
    return {
        'ok': True,
        'name': label,
        'queued': 1,
        'job_id': (res or {}).get('job_id') or job_id,
        'full_album': False,
    }


def qobuz_direct_search(query: str, limit: int = 6) -> list:
    """调用 MusicOps 的 /v1/qobuz/search 检索直下候选（不走入库流程）。"""
    q = (query or '').strip()
    if not q:
        return []
    path = '/v1/qobuz/search?' + urllib.parse.urlencode({'q': q, 'limit': str(limit)})
    body = _v1(path, timeout=25)
    return list((body or {}).get('items') or [])


def get_netease_cookie_status():
    """查询 MusicOps 网易云音乐登录/Cookie 当前状态。"""
    return _v1('/v1/settings/streaming/netease/status', timeout=15)


def save_netease_cookie(cookie_json: str):
    """保存 MusicOps 网易云音乐 Cookie，并立即回查登录验证结果（昵称 / VIP / logged_in）。"""
    cookie_text = str(cookie_json or '').strip()
    saved = _v1(
        '/v1/settings/streaming/netease',
        {'cookie_json': cookie_text},
        method='POST',
        timeout=20,
    )
    saved_body = dict(saved) if isinstance(saved, dict) else {'ok': True}
    if saved_body.get('ok') is False:
        return saved_body
    saved_body.setdefault('saved', True)
    try:
        status = get_netease_cookie_status()
    except Exception:
        status = None
    if isinstance(status, dict):
        merged = dict(saved_body)
        merged.update(status)
        merged.setdefault('ok', True)
        merged.setdefault('saved', saved_body.get('saved', True))
        return merged
    return saved_body


def start_netease_qr_login():
    """发起 MusicOps 网易云本机扫码登录，返回 key 与 qr_url。"""
    return _v1('/v1/settings/streaming/netease/qr/start', {}, method='POST', timeout=15)


def poll_netease_qr_login(key):
    """轮询 MusicOps 网易云扫码登录状态。"""
    return _v1(
        '/v1/settings/streaming/netease/qr/poll',
        {'key': str(key or '').strip()},
        method='POST',
        timeout=15,
    )


def get_apple_music_wrapper_status():
    """查询 Apple Music Wrapper / ALAC 与 Cookie 当前状态。"""
    return _v1('/api/applemusic/wrapper/status', timeout=15)


def start_apple_music_wrapper_login(email='', password='', prefer_sms=True, use_saved=False):
    """发起 Apple Music Wrapper 登录，默认优先短信验证码。

    use_saved=True 或未提供邮箱密码时，使用后端已加密保存的账号凭据，仅触发 2FA 验证码。
    """
    if use_saved or (not str(email or '') and not str(password or '')):
        payload = {'use_saved': True, 'prefer_sms': bool(prefer_sms)}
    else:
        payload = {
            'email': str(email or ''),
            'password': str(password or ''),
            'prefer_sms': bool(prefer_sms),
        }
    return _v1('/api/applemusic/wrapper/login/start', payload, timeout=130)


def clear_apple_music_wrapper_credentials():
    """清除 MusicOps 后端已加密保存的 Apple Music Wrapper 账号凭据。"""
    try:
        return _v1('/api/applemusic/wrapper/credentials', method='DELETE', timeout=30)
    except MusicOpsError as exc:
        low = str(exc or '').lower()
        if any(tok in low for tok in (
            'http 404', 'http 405', 'http 501', 'not found', 'method not allowed',
            'not implemented', 'unsupported', 'no such route',
        )):
            raise MusicOpsError('当前 MusicOps 后端尚未升级，暂不支持清除已保存账号。') from exc
        raise


def select_apple_music_wrapper_phone(session_id, phone_id):
    """在 Wrapper 登录会话中选择接收短信验证码的手机号。"""
    return _v1('/api/applemusic/wrapper/login/select-phone', {
        'session_id': str(session_id or ''),
        'phone_id': str(phone_id or ''),
    })


def verify_apple_music_wrapper_login(session_id, code):
    """提交短信验证码完成 Wrapper 登录。"""
    return _v1('/api/applemusic/wrapper/login/verify', {
        'session_id': str(session_id or ''),
        'code': str(code or '').strip(),
    }, timeout=130)


def cancel_apple_music_wrapper_login(session_id):
    """取消当前 Wrapper 登录会话。"""
    return _v1('/api/applemusic/wrapper/login/cancel', {
        'session_id': str(session_id or ''),
    })


def refresh_apple_music_cookies(content, fmt='auto'):
    """使用 Cookie 文本刷新 Apple Music 凭据。"""
    return _v1('/api/applemusic/cookies/refresh', {
        'content': str(content or ''),
        'format': str(fmt or 'auto'),
    })


class _SpooledMultipartBody:
    """流式 multipart/form-data 请求体（基于 SpooledTemporaryFile，大 APK 落盘零双倍内存）。"""

    _CHUNK_SIZE = 65536
    _SMALL_PREVIEW_LIMIT = 65536

    def __init__(self, spooled, total_length: int):
        self._file = spooled
        self._length = int(total_length)
        self._closed = False
        self._small_preview = None

    def __len__(self) -> int:
        return self._length

    def read(self, size: int = -1) -> bytes:
        if self._closed:
            return b''
        return self._file.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._file.seek(offset, whence)

    def tell(self) -> int:
        return self._file.tell()

    def __contains__(self, item) -> bool:
        if not isinstance(item, (bytes, bytearray, memoryview)):
            return False
        needle = bytes(item)
        if self._small_preview is not None:
            return needle in self._small_preview
        if self._closed:
            return False
        pos = self._file.tell()
        try:
            self._file.seek(0)
            overlap = max(0, len(needle) - 1)
            prev = b''
            while True:
                chunk = self._file.read(self._CHUNK_SIZE)
                if not chunk:
                    return False
                buf = prev + chunk
                if needle in buf:
                    return True
                prev = buf[-overlap:] if overlap else b''
        finally:
            self._file.seek(pos)

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._length <= self._SMALL_PREVIEW_LIMIT:
                self._file.seek(0)
                self._small_preview = self._file.read()
        except Exception:
            pass
        try:
            self._file.close()
        finally:
            self._closed = True


def upload_apple_music_wrapper_apk(filename, file_bytes):
    """上传 Apple Music Wrapper APK（multipart/form-data，字段名 file；流式分块避免双倍内存）。"""
    safe_name = os.path.basename(str(filename or 'wrapper.apk')).replace('\r', '').replace('\n', '').replace('"', '_') or 'wrapper.apk'
    boundary = '----MusicOpsBoundary' + uuid.uuid4().hex
    head = (
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        'Content-Type: application/vnd.android.package-archive\r\n\r\n'
    ).encode('utf-8')
    tail = f'\r\n--{boundary}--\r\n'.encode('ascii')

    spooled = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode='w+b')
    body_stream = None
    try:
        total_len = spooled.write(head)
        if hasattr(file_bytes, 'read'):
            while True:
                chunk = file_bytes.read(65536)
                if not chunk:
                    break
                total_len += spooled.write(chunk)
        elif file_bytes:
            mv = memoryview(file_bytes)
            for offset in range(0, len(mv), 65536):
                total_len += spooled.write(mv[offset:offset + 65536])
        total_len += spooled.write(tail)
        spooled.seek(0)
        body_stream = _SpooledMultipartBody(spooled, total_len)
        headers = {
            'Authorization': _auth(),
            'Accept': 'application/json',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Content-Length': str(total_len),
        }
        req = urllib.request.Request(
            _resolve_base_url() + '/api/applemusic/wrapper/apk',
            data=body_stream,
            headers=headers,
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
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
    finally:
        if body_stream is not None:
            body_stream.close()
        else:
            try:
                spooled.close()
            except Exception:
                pass


def _read_tg_bot_token() -> str:
    for env_key in ('MUSIC_TELEGRAM_TOKEN', 'TG_TOKEN', 'TELEGRAM_BOT_TOKEN'):
        env_tok = os.environ.get(env_key, '').strip()
        if env_tok:
            return env_tok
    env_p = '/opt/navidrome-plex/telegram.env'
    if os.path.isfile(env_p):
        with open(env_p, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                for prefix in ('MUSIC_TELEGRAM_TOKEN=', 'TG_TOKEN=', 'TELEGRAM_BOT_TOKEN='):
                    if line.startswith(prefix):
                        val = line.split('=', 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
    return ''


# Telegram Bot API 瞬时故障自动重试参数：最多 3 次尝试（两次重试退避 0.5s / 1.5s）。
TG_MAX_ATTEMPTS = 3
TG_RETRY_BACKOFF = (0.5, 1.5)
TG_RETRY_MAX_DELAY = 10.0
TG_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def _tg_safe_log(value, token: str = '', max_len: int = 300) -> str:
    """日志脱敏：去除 Bot Token、带 token 的 API URL 与控制字符。"""
    text = str(value or '')
    tok = str(token or '')
    if tok:
        text = text.replace(tok, '<redacted>')
    text = re.sub(r'(?i)(https?://api\.telegram\.org/(?:file/)?bot)[^/\s]+', r'\1<redacted>', text)
    text = re.sub(r'bot\d+:[A-Za-z0-9_-]+', 'bot<redacted>', text)
    text = re.sub(r'[\r\n\x00-\x1f\x7f]+', ' ', text)
    return text.strip()[:max_len]


def _tg_is_transient_exception(exc) -> bool:
    """仅把连接中断/超时类异常视为可重试瞬时故障。"""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return True
    name = type(exc).__name__.lower()
    return 'timeout' in name or 'connection' in name


def _tg_parse_retry_after(body, headers=None):
    candidates = []
    if isinstance(body, dict):
        params = body.get('parameters')
        if isinstance(params, dict):
            candidates.append(params.get('retry_after'))
        candidates.append(body.get('retry_after'))
    if headers:
        for key in ('Retry-After', 'retry-after'):
            try:
                val = headers.get(key)
            except Exception:
                val = None
            if val is not None:
                candidates.append(val)
    for val in candidates:
        if val is None or val == '':
            continue
        try:
            sec = float(val)
        except (TypeError, ValueError):
            continue
        if sec >= 0:
            return min(sec, TG_RETRY_MAX_DELAY)
    return None


def _tg_retry_delay(attempt: int, status=None, body=None, headers=None) -> float:
    """计算重试退避：429 优先使用 retry_after（封顶 10s），否则使用短退避。"""
    if status == 429:
        retry_after = _tg_parse_retry_after(body, headers)
        if retry_after is not None:
            return retry_after
    idx = min(max(int(attempt), 0), len(TG_RETRY_BACKOFF) - 1)
    return TG_RETRY_BACKOFF[idx]


def _tg_decode_json(raw):
    try:
        return json.loads(raw) if raw and str(raw).strip() else {}
    except Exception:
        return {}


def _send_tg_audio_file(chat_id: int, file_path: str, title: str, performer: str, caption: str = ''):
    """直接通过 Python 标准库 multipart/form-data 调用 Telegram sendAudio，杜绝 curl 注入与 Token 命令行泄露。"""
    token = _read_tg_bot_token()
    if not token:
        raise RuntimeError('missing MUSIC_TELEGRAM_TOKEN')
    ext = os.path.splitext(file_path)[1].lower()
    ctype = 'audio/mpeg' if ext == '.mp3' else ('audio/flac' if ext == '.flac' else 'application/octet-stream')
    fields = {
        'chat_id': str(int(chat_id)),
        'title': title or 'Track',
        'performer': performer or 'Unknown',
        'caption': caption or '',
    }
    # 将 multipart 写入临时文件并分块拷贝音频，避免整文件与请求体同时驻留内存。
    boundary = '----MusicOpsBoundary' + uuid.uuid4().hex
    with tempfile.TemporaryFile() as body_fp:
        for k, v in fields.items():
            safe_key = str(k).replace('\r', '').replace('\n', '').replace('"', '')
            body_fp.write(f'--{boundary}\r\n'.encode('ascii'))
            body_fp.write(f'Content-Disposition: form-data; name="{safe_key}"\r\n\r\n'.encode('utf-8'))
            body_fp.write(str(v if v is not None else '').encode('utf-8'))
            body_fp.write(b'\r\n')
        safe_fname = os.path.basename(str(file_path or 'audio.flac')).replace('\r', '').replace('\n', '').replace('"', '_')
        body_fp.write(f'--{boundary}\r\n'.encode('ascii'))
        body_fp.write(
            f'Content-Disposition: form-data; name="audio"; filename="{safe_fname}"\r\n'.encode('utf-8')
        )
        body_fp.write(f'Content-Type: {ctype}\r\n\r\n'.encode('ascii'))
        with open(file_path, 'rb') as src:
            while True:
                chunk = src.read(64 * 1024)
                if not chunk:
                    break
                body_fp.write(chunk)
        body_fp.write(b'\r\n')
        body_fp.write(f'--{boundary}--\r\n'.encode('ascii'))
        body_size = body_fp.tell()
        res = {}
        for attempt in range(TG_MAX_ATTEMPTS):
            body_fp.seek(0)
            req = urllib.request.Request(
                f'https://api.telegram.org/bot{token}/sendAudio',
                data=body_fp,
                headers={
                    'Content-Type': f'multipart/form-data; boundary={boundary}',
                    'Content-Length': str(body_size),
                },
                method='POST',
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    raw = resp.read().decode('utf-8', 'replace')
                    res = _tg_decode_json(raw)
                break
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read().decode('utf-8', 'replace')
                except Exception:
                    raw = ''
                err_body = _tg_decode_json(raw)
                status = getattr(e, 'code', 0) or err_body.get('error_code') or 0
                desc = err_body.get('description') or f'HTTP {status}'
                if status in TG_RETRYABLE_STATUS and attempt + 1 < TG_MAX_ATTEMPTS:
                    delay = _tg_retry_delay(attempt, status=status, body=err_body, headers=getattr(e, 'headers', None))
                    logger.warning(
                        'Telegram sendAudio 暂时失败 chat=%s status=%s，%.1fs 后重试（%s/%s）: %s',
                        chat_id, status, delay, attempt + 2, TG_MAX_ATTEMPTS, _tg_safe_log(desc, token),
                    )
                    time.sleep(delay)
                    continue
                raise RuntimeError(_tg_safe_log(desc, token))
            except Exception as e:
                if _tg_is_transient_exception(e) and attempt + 1 < TG_MAX_ATTEMPTS:
                    delay = _tg_retry_delay(attempt)
                    logger.warning(
                        'Telegram sendAudio 网络抖动 chat=%s，%.1fs 后重试（%s/%s）: %s',
                        chat_id, delay, attempt + 2, TG_MAX_ATTEMPTS, type(e).__name__,
                    )
                    time.sleep(delay)
                    continue
                raise RuntimeError(f'Telegram sendAudio 网络错误: {type(e).__name__}')
    if not isinstance(res, dict) or not res.get('ok'):
        raise RuntimeError(_tg_safe_log((res or {}).get('description') if isinstance(res, dict) else '', token) or 'Telegram sendAudio failed')
    return True


def _send_tg_text(chat_id: int, text: str) -> bool:
    token = _read_tg_bot_token()
    if not token:
        logger.error('缺少 Telegram Bot Token (MUSIC_TELEGRAM_TOKEN / TG_TOKEN)，无法发送异步消息 chat=%s', chat_id)
        return False
    payload = json.dumps({'chat_id': int(chat_id), 'text': text, 'parse_mode': 'HTML'}).encode('utf-8')
    for attempt in range(TG_MAX_ATTEMPTS):
        req = urllib.request.Request(
            f'https://api.telegram.org/bot{token}/sendMessage',
            data=payload,
            headers={'Content-Type': 'application/json'},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode('utf-8', 'replace')
                body = _tg_decode_json(raw)
            if isinstance(body, dict) and body.get('ok') is False:
                code = body.get('error_code') or 0
                if code in TG_RETRYABLE_STATUS and attempt + 1 < TG_MAX_ATTEMPTS:
                    delay = _tg_retry_delay(attempt, status=code, body=body)
                    logger.warning(
                        'Telegram sendMessage 暂时失败 chat=%s status=%s，%.1fs 后重试（%s/%s）: %s',
                        chat_id, code, delay, attempt + 2, TG_MAX_ATTEMPTS,
                        _tg_safe_log(body.get('description') or '', token),
                    )
                    time.sleep(delay)
                    continue
                logger.warning(
                    'Telegram sendMessage 返回失败 chat=%s: %s',
                    chat_id,
                    _tg_safe_log(body.get('description') or 'unknown error', token),
                )
                return False
            return True
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode('utf-8', 'replace')
            except Exception:
                raw = ''
            err_body = _tg_decode_json(raw)
            status = getattr(e, 'code', 0) or err_body.get('error_code') or 0
            desc = err_body.get('description') or (f'HTTP {status}' if status else 'HTTP error')
            if status in TG_RETRYABLE_STATUS and attempt + 1 < TG_MAX_ATTEMPTS:
                delay = _tg_retry_delay(attempt, status=status, body=err_body, headers=getattr(e, 'headers', None))
                logger.warning(
                    'Telegram sendMessage 暂时失败 chat=%s status=%s，%.1fs 后重试（%s/%s）: %s',
                    chat_id, status, delay, attempt + 2, TG_MAX_ATTEMPTS, _tg_safe_log(desc, token),
                )
                time.sleep(delay)
                continue
            logger.warning(
                'Telegram sendMessage 返回失败 chat=%s status=%s: %s',
                chat_id, status, _tg_safe_log(desc, token),
            )
            return False
        except Exception as e:
            if _tg_is_transient_exception(e) and attempt + 1 < TG_MAX_ATTEMPTS:
                delay = _tg_retry_delay(attempt)
                logger.warning(
                    '发送 Telegram 文本消息网络抖动 chat=%s，%.1fs 后重试（%s/%s）: %s',
                    chat_id, delay, attempt + 2, TG_MAX_ATTEMPTS, type(e).__name__,
                )
                time.sleep(delay)
                continue
            logger.warning('发送 Telegram 文本消息失败 chat=%s: %s', chat_id, type(e).__name__)
            return False
    return False


def tg_api(method: str, **kwargs):
    """统一 Telegram Bot API 调用入口（请求重试逻辑在 bot_accounts.tg_api）。"""
    from bot_accounts import tg_api as _call
    return _call(method, **kwargs)


_tg_call = tg_api

def _sanitize_log_value(val, max_len: int = 200) -> str:
    """过滤日志中的换行与控制字符，防止用户输入伪造日志行。"""
    return re.sub(r'[\r\n\x00-\x1f\x7f]+', ' ', str(val or '')).strip()[:max_len]


_QDL_SEM = threading.BoundedSemaphore(2)
_QDL_MAX_HD_BYTES = 48 * 1024 * 1024
_QDL_MAX_BYTES = 49 * 1024 * 1024


def _qobuz_download_to_file(url: str, part_path: str, max_bytes: int):
    """流式下载 Qobuz 直下文件到磁盘，超限提前中止；返回 (headers, bytes_written, too_large)。"""
    req = urllib.request.Request(url, headers={'Authorization': _auth()})
    total = 0
    with urllib.request.urlopen(req, timeout=120) as resp:
        hdrs = dict(resp.headers.items())
        cl = resp.headers.get('Content-Length')
        if cl and str(cl).strip().isdigit() and int(str(cl).strip()) > max_bytes:
            return hdrs, int(str(cl).strip()), True
        with open(part_path, 'wb') as f:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return hdrs, total, True
                f.write(chunk)
    return hdrs, total, False


def qobuz_direct_send_async(chat_id: int, track_id: str, title: str = '', artist: str = ''):
    """后台通过 MusicOps /v1/qobuz/direct-download 拉取无损文件并直接发送到 TG（不走入库流程）。"""
    if not _read_tg_bot_token():
        raise MusicOpsError('直发服务暂未配置，请联系管理员。')
    if not _QDL_SEM.acquire(blocking=False):
        raise MusicOpsError('当前 Qobuz 直下任务较多，请稍候再试。')

    def _worker():
        try:
            safe_name = re.sub(r'[\\/:*?"<>|]+', '_', f'{artist} - {title}'.strip(' -') or f'qobuz-{track_id}')[:100]
            with tempfile.TemporaryDirectory(prefix='qdl_') as tmp_dir:
                chosen_fmt = 27
                size = 0
                hdrs = {}
                part_path = os.path.join(tmp_dir, 'download.part')
                # 优先 Hi-Res (27)，超过 TG 50MB 限制或 27 请求 HTTP 失败时自动回退 16bit FLAC (6)；全程流式落盘。
                for fmt_id in (27, 6):
                    limit = _QDL_MAX_HD_BYTES if fmt_id == 27 else _QDL_MAX_BYTES
                    url = _resolve_base_url() + '/v1/qobuz/direct-download?' + urllib.parse.urlencode(
                        {'track_id': track_id, 'format_id': str(fmt_id)}
                    )
                    try:
                        hdrs, size, too_large = _qobuz_download_to_file(url, part_path, limit)
                    except Exception as err:
                        if fmt_id == 27:
                            logger.warning('Qobuz Hi-Res(27) 拉取失败，回退 16bit(6): %s', _sanitize_log_value(err, 200))
                            continue
                        raise
                    chosen_fmt = fmt_id
                    if too_large and fmt_id == 27:
                        continue
                    break
                if size <= 0:
                    _send_tg_text(chat_id, '❌ Qobuz 下载返回空文件，请稍后重试。')
                    return
                if size > _QDL_MAX_BYTES:
                    esc_artist = html.escape(str(artist or ''))
                    esc_title = html.escape(str(title or ''))
                    _send_tg_text(
                        chat_id,
                        f'⚠️ <b>{esc_artist} - {esc_title}</b> 无损文件体积 {size/1024/1024:.1f} MB 超过 Telegram Bot 50MB 单文件上限，请改用直链接口下载。',
                    )
                    return
                ext = '.mp3' if 'mpeg' in str(hdrs.get('Content-Type', '')).lower() else '.flac'
                named_path = os.path.join(tmp_dir, safe_name + ext)
                os.replace(part_path, named_path)
                bd = hdrs.get('X-MusicOps-Bit-Depth') or ('24' if chosen_fmt == 27 else '16')
                sr = hdrs.get('X-MusicOps-Sample-Rate') or '44.1'
                cap = f'⬇️ Qobuz 直下（未入库） · {bd}bit/{sr}kHz · {size/1024/1024:.1f} MB'
                _send_tg_audio_file(chat_id, named_path, title or safe_name, artist or 'Qobuz', caption=cap)
        except Exception as e:
            logger.warning(
                'Qobuz 直下失败 track_id=%s: %s',
                _sanitize_log_value(track_id, 64),
                _sanitize_log_value(e, 300),
            )
            _send_tg_text(chat_id, f'❌ Qobuz 直下失败：{html.escape(str(e))}，请稍后重试或重新发送 /download。')
        finally:
            _QDL_SEM.release()

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except Exception:
        _QDL_SEM.release()
        raise
    return {'ok': True, 'queued': True}


def qobuz_settings_status(timeout: int = 15) -> dict:
    """查询 MusicOps Qobuz 凭据配置状态（不含明文秘钥）。"""
    return _v1('/v1/settings/streaming/qobuz', method='GET', timeout=timeout)


def qobuz_settings_save(user_auth_token: str, user_id: str = '', enabled: bool = True, timeout: int = 20) -> dict:
    """保存 Qobuz user_auth_token 到 MusicOps 加密 Vault（绝不记录明文）。"""
    tok = str(user_auth_token or '').strip()
    if not tok:
        raise MusicOpsError('请提供有效的 Qobuz user_auth_token。')
    payload = {'user_auth_token': tok, 'enabled': bool(enabled)}
    uid = str(user_id or '').strip()
    if uid:
        payload['user_id'] = uid
    return _v1('/v1/settings/streaming/qobuz', payload=payload, method='POST', timeout=timeout)


def qobuz_settings_test(timeout: int = 25) -> dict:
    """调用 MusicOps POST /v1/settings/streaming/qobuz/test 验证当前已保存凭据。"""
    req = urllib.request.Request(
        _resolve_base_url() + '/v1/settings/streaming/qobuz/test',
        data=b'{}',
        headers={
            'Authorization': _auth(),
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', 'replace')
            body = json.loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                body = {}
            body.setdefault('ok', True)
            body.setdefault('http_status', int(getattr(resp, 'status', 200) or 200))
            return body
    except urllib.error.HTTPError as exc:
        raw = ''
        try:
            raw = exc.read().decode('utf-8', 'replace')
        except Exception:
            raw = ''
        try:
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            body = {'message': raw.strip()[:200]} if raw.strip() else {}
        if not isinstance(body, dict):
            body = {}
        body['ok'] = False
        body['http_status'] = int(getattr(exc, 'code', 0) or 0)
        return body
    except Exception as exc:
        raise MusicOpsError(f'MusicOps 服务不可达：{type(exc).__name__}')
