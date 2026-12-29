"""Account wizard added around the original song-request path."""
import contextlib
import hashlib
import html
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import struct
import threading
import time
import zlib
import requests

LOG = logging.getLogger('bot-accounts')
_HTTP_429_RE = re.compile(
    r'(?i)(?:http(?:\s*error)?\s*[:=]?\s*|status(?:\s*code)?\s*[:=]?\s*|code\s*[:=]\s*)429\b'
    r'|\b429\s+too many requests\b'
)
_HTTP_TRANSIENT_RE = re.compile(
    r'(?i)(?:http(?:\s*error)?\s*[:=]?\s*|status(?:\s*code)?\s*[:=]?\s*|code\s*[:=]\s*)(?:502|503|504)\b'
    r'|\b(?:502|503|504)\s+(?:bad gateway|service temporarily unavailable|service unavailable|gateway time-?out)\b'
)
_TECH_EXCEPTION_RE = re.compile(
    r'(?i)\b(?:KeyError|ValueError|TypeError|RuntimeError|OperationalError|AttributeError|IndexError|ImportError|ModuleNotFoundError|ConnectionError|TimeoutError|OSError|sqlite3\.\w*Error|Exception)\s*:'
)


def _pick_field(cand, *keys, default=''):
    for key in keys:
        if not isinstance(cand, dict):
            break
        val = cand.get(key)
        if val is None or val == '' or val == [] or val == {}:
            continue
        return val
    return default


def _candidate_track_samples(cand, limit=2):
    """兼容新旧搜索接口字段，提取代表曲目/热门曲目用于候选展示。"""
    for key in ('representative_tracks', 'top_tracks', 'hot_tracks', 'popular_tracks', 'sample_tracks', 'tracks'):
        val = cand.get(key) if isinstance(cand, dict) else None
        if isinstance(val, str) and val.strip():
            return val.strip()[:60]
        if isinstance(val, list) and val:
            names = []
            for item in val[:limit]:
                if isinstance(item, dict):
                    name = str(item.get('title') or item.get('name') or '').strip()
                    art = str(item.get('artist') or '').strip()
                    if name:
                        names.append(f'{art} - {name}' if art and art.lower() != str(cand.get('name') or '').lower() else name)
                elif item:
                    names.append(str(item).strip())
            if names:
                return '、'.join(names)[:60]
    return ''


def _candidate_album_count(cand):
    val = _pick_field(cand, 'album_count', 'album_size', 'release_count', 'albums_count', default=0)
    try:
        num = int(val)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _artist_meta_parts(cand):
    parts = []
    region = str(_pick_field(cand, 'country', 'area', 'region', default='')).strip()
    if region:
        parts.append(region)
    album_n = _candidate_album_count(cand)
    if album_n:
        parts.append(f'{album_n} 张专辑')
    dis = str(_pick_field(cand, 'disambiguation', 'description', 'genre', 'primaryGenreName', default='')).strip()
    if dis and not dis.lower().startswith('apple music'):
        parts.append(dis[:24])
    rep = _candidate_track_samples(cand, 1)
    if rep:
        parts.append('代表作：' + rep)
    return parts


def _album_meta_parts(cand):
    parts = []
    year = str(_pick_field(cand, 'year', 'release_year', 'release_date', default='')).strip()[:4]
    if year:
        parts.append(year)
    try:
        tracks = int(_pick_field(cand, 'track_count', 'tracks_count', 'nb_tracks', default=0) or 0)
    except (TypeError, ValueError):
        tracks = 0
    if tracks > 0:
        parts.append(f'{tracks} 首')
    kind = str(_pick_field(cand, 'release_type', 'album_type', 'type', default='')).strip()
    if kind:
        parts.append(kind[:12])
    region = str(_pick_field(cand, 'country', 'region', default='')).strip()
    if region:
        parts.append(region)
    sample = _candidate_track_samples(cand, 2)
    if sample:
        parts.append('曲目：' + sample)
    return parts


def _format_duration(ms_or_sec):
    try:
        val = float(ms_or_sec or 0)
    except (TypeError, ValueError):
        return ''
    if val <= 0:
        return ''
    if val > 1000:
        val = val / 1000.0
    mins = int(val) // 60
    secs = int(val) % 60
    return f'{mins}:{secs:02d}'


def _friendly_error_text(result):
    code = str((result or {}).get('code') or '').strip().lower()
    raw = str((result or {}).get('message') or '').strip()
    low = raw.lower()
    if code == 'rate_limit' or any(k in low for k in ('too many requests', 'rate limit', '请求过于频繁', '限流')) or _HTTP_429_RE.search(raw):
        return '请求过于频繁，请稍等 1–2 分钟后再试。'
    if any(k in low for k in ('未鉴权', '未认证', 'ai 鉴权', 'ai未鉴权', 'unauthorized', 'unauthenticated', 'authentication', 'auth failed', 'auth failure', 'not authenticated', 'invalid token', 'token 无效', '登录已过期', 'cookie 失效')):
        return '音乐服务需要重新登录：请先在 MusicOps 网页端登录对应平台，再回来重试。'
    if any(k in low for k in ('cache full', 'cache is full', '缓存已满', '缓存满', '缓存空间不足')):
        return '音乐服务缓存暂时已满，请稍后重试；如持续出现请联系管理员清理缓存。'
    if (_HTTP_TRANSIENT_RE.search(raw)
            or any(k in low for k in ('timeout', 'timed out', '超时', 'connection', '连接失败', '服务不可达', 'unreachable', 'temporarily unavailable'))):
        if ('超时' in raw and len(raw) <= 40
                and not any(k in low for k in ('timeout', 'timed out', 'http', 'error', 'exception', 'traceback'))):
            return raw.rstrip('。') + '，请稍后重试；当前操作未被重复提交。'
        return '音乐服务或上游平台响应超时/暂时不可用，请稍后重试；当前操作未被重复提交。'
    if any(k in raw for k in ('Traceback (most recent call last)', 'File "', '\n  File ')) or _TECH_EXCEPTION_RE.search(raw):
        return '操作暂未完成，请稍后重试；如持续失败可 /status 查看服务状态或联系管理员。'
    if raw:
        return raw[:300]
    return '操作未完成，请稍后重试；如持续失败可 /sync 或 /status 查看进度。'


def _is_transient_result(result):
    return str((result or {}).get('code') or '').lower() in (
        'temporary', 'upstream_http', 'registration_unavailable', 'registration_pending'
    )


TG_API_BASE = 'https://api.telegram.org'


def _tg_env_token() -> str:
    for env_key in ('MUSIC_TELEGRAM_TOKEN', 'TG_TOKEN', 'TELEGRAM_BOT_TOKEN'):
        val = os.environ.get(env_key, '').strip()
        if val:
            return val
    try:
        from musicops_bridge import _read_tg_bot_token
        return _read_tg_bot_token() or ''
    except Exception:
        return ''


def _tg_module():
    import musicops_bridge as mb
    return mb


def _tg_is_retryable_exc(exc) -> bool:
    try:
        exc_mod = getattr(requests, 'exceptions', None)
        if exc_mod is not None:
            for cls_name in ('Timeout', 'ConnectionError'):
                cls = getattr(exc_mod, cls_name, None)
                if isinstance(cls, type) and isinstance(exc, cls):
                    return True
    except Exception:
        pass
    name = type(exc).__name__.lower()
    if 'httperror' in name or 'http_error' in name:
        return False
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    return 'timeout' in name or 'connection' in name


def tg_api(method, token=None, timeout=30, **params):
    """统一 Telegram Bot API 调用：瞬时网络错误/5xx/429 自动重试退避，业务/鉴权错误不重试。

    返回 Telegram JSON 响应 dict；所有日志均脱敏，绝不输出 Bot Token 或含 token 的 URL。
    """
    mb = _tg_module()
    tok = str(token or '').strip() or _tg_env_token()
    if not tok:
        LOG.error('Telegram API %s 缺少 Bot Token，无法发送请求', method)
        return {}
    url = f'{TG_API_BASE}/bot{tok}/{method}'
    if method == 'answerCallbackQuery':
        # 回调应答必须尽快返回，避免长超时拖住按钮交互；过期/限流仍按既有策略处理。
        try:
            timeout = min(float(timeout or 5), 5)
        except (TypeError, ValueError):
            timeout = 5
    max_attempts = getattr(mb, 'TG_MAX_ATTEMPTS', 3)
    retryable = getattr(mb, 'TG_RETRYABLE_STATUS', frozenset({429, 500, 502, 503, 504}))
    photo_bytes = None
    photo_filename = 'qr.png'
    form_data = None
    if method == 'sendPhoto' and isinstance(params.get('photo'), (bytes, bytearray, memoryview)):
        photo_bytes = bytes(params.pop('photo'))
        photo_filename = str(params.pop('filename', None) or 'qr.png')
        form_data = {}
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, (dict, list)):
                form_data[k] = json.dumps(v, ensure_ascii=False)
            else:
                form_data[k] = str(v)
    for attempt in range(max_attempts):
        try:
            if photo_bytes is not None:
                resp = requests.post(
                    url,
                    data=form_data,
                    files={'photo': (photo_filename, photo_bytes, 'image/png')},
                    timeout=timeout,
                )
            else:
                resp = requests.post(url, json=params, timeout=timeout)
        except Exception as exc:
            if _tg_is_retryable_exc(exc) and attempt + 1 < max_attempts:
                delay = mb._tg_retry_delay(attempt)
                LOG.warning(
                    'Telegram API %s 网络抖动，%.1fs 后自动重试（%s/%s）: %s',
                    method, delay, attempt + 2, max_attempts, type(exc).__name__,
                )
                time.sleep(delay)
                continue
            LOG.warning('Telegram API %s 请求失败: %s', method, type(exc).__name__)
            return {}
        status = getattr(resp, 'status_code', 0) or 0
        try:
            body = resp.json() if hasattr(resp, 'json') else resp
            if not isinstance(body, dict):
                raise ValueError('non-dict Telegram response')
        except Exception:
            body = {'ok': False, 'description': f'HTTP {status}' if status else 'invalid response'}
        if body.get('ok') is True:
            return body
        try:
            code = int(status or body.get('error_code') or 0)
        except (TypeError, ValueError):
            code = 0
        desc = body.get('description') or (f'HTTP {code}' if code else 'unknown error')
        # 过期回调属于 Telegram 正常清理行为，安全忽略并降级为 debug，不当错误告警
        if method == 'answerCallbackQuery' and code == 400 and 'query is too old' in str(desc).lower():
            LOG.debug('Telegram API answerCallbackQuery 过期回调已安全忽略')
            return body
        if code in retryable and attempt + 1 < max_attempts:
            delay = mb._tg_retry_delay(
                attempt, status=code, body=body, headers=getattr(resp, 'headers', None),
            )
            LOG.warning(
                'Telegram API %s 暂时失败 status=%s，%.1fs 后自动重试（%s/%s）: %s',
                method, code, delay, attempt + 2, max_attempts, mb._tg_safe_log(desc, tok),
            )
            time.sleep(delay)
            continue
        LOG.warning(
            'Telegram API %s 返回失败 status=%s: %s',
            method, code, mb._tg_safe_log(desc, tok),
        )
        return body
    return {}


# 兼容旧命名/通用封装别名。
_tg_call = tg_api


def tg_poll_updates(token=None, offset=0, timeout=30, http_timeout=40,
                    allowed_updates='["message","callback_query"]'):
    """长轮询 getUpdates，瞬时断连/429/5xx 自动重试退避，绝不输出 Token。

    与 tg_api 共用退避策略；409 冲突（多实例抢轮询）不重试，直接如实返回，
    避免多实例互相踢下线造成持续断联。
    """
    mb = _tg_module()
    tok = str(token or '').strip() or _tg_env_token()
    if not tok:
        LOG.error('Telegram API getUpdates 缺少 Bot Token，无法轮询')
        return {'ok': False, 'error_code': 401, 'description': 'AUTH_REQUIRED', 'result': []}
    url = f'{TG_API_BASE}/bot{tok}/getUpdates'
    params = {
        'offset': offset,
        'timeout': timeout,
        'allowed_updates': allowed_updates,
    }
    max_attempts = getattr(mb, 'TG_MAX_ATTEMPTS', 3)
    retryable = getattr(mb, 'TG_RETRYABLE_STATUS', frozenset({429, 500, 502, 503, 504}))
    for attempt in range(max_attempts):
        try:
            resp = requests.get(url, params=params, timeout=http_timeout)
        except Exception as exc:
            if _tg_is_retryable_exc(exc) and attempt + 1 < max_attempts:
                delay = mb._tg_retry_delay(attempt)
                LOG.warning('Telegram API getUpdates 网络抖动，%.1fs 后自动重试（%s/%s）: %s',
                            delay, attempt + 2, max_attempts, type(exc).__name__)
                time.sleep(delay)
                continue
            LOG.warning('Telegram API getUpdates 请求失败: %s', type(exc).__name__)
            return {'ok': False, 'error_code': None, 'description': type(exc).__name__, 'result': []}
        status = getattr(resp, 'status_code', 0) or 0
        try:
            body = resp.json() if hasattr(resp, 'json') else resp
            if not isinstance(body, dict):
                raise ValueError('non-dict Telegram response')
        except Exception:
            body = {'ok': False, 'description': f'HTTP {status}' if status else 'invalid response'}
        if body.get('ok') is True:
            return body
        try:
            code = int(status or body.get('error_code') or 0)
        except (TypeError, ValueError):
            code = 0
        desc = body.get('description') or (f'HTTP {code}' if code else 'unknown error')
        if code == 409:
            LOG.warning('Telegram API getUpdates 检测到并发轮询冲突，稍后重试')
            return body
        if code in retryable and attempt + 1 < max_attempts:
            delay = mb._tg_retry_delay(attempt, status=code, body=body,
                                       headers=getattr(resp, 'headers', None))
            LOG.warning('Telegram API getUpdates 暂时失败 status=%s，%.1fs 后自动重试（%s/%s）: %s',
                        code, delay, attempt + 2, max_attempts, mb._tg_safe_log(desc, tok))
            time.sleep(delay)
            continue
        LOG.warning('Telegram API getUpdates 返回失败 status=%s: %s',
                    code, mb._tg_safe_log(desc, tok))
        return body
    return {'ok': False, 'error_code': None, 'description': 'retry_exhausted', 'result': []}


MANGA_API_BASE = 'http://127.0.0.1:9700'
MANGA_TOKEN_FILE = '/data/manga-api-token'
MANGA_PUBLIC_HOST = 'https://mmanga.julao.de/'
MANGA_POLL_INTERVAL = 180
MANGA_USERNAME_RE = re.compile(r'[A-Za-z0-9_.\-]{3,20}')


def manga_api_call(endpoint, payload=None, timeout=25):
    """调用宿主机受限漫画 API；失败统一返回 ok=False，不抛出到消息处理流程。"""
    try:
        token_path = os.environ.get('MANGA_TOKEN_FILE') or MANGA_TOKEN_FILE
        with open(token_path, encoding='utf-8') as handle:
            token = handle.read().strip()
    except Exception:
        return {'ok': False, 'message': '服务未就绪，请稍后重试。'}
    body = dict(payload or {})
    body['token'] = token
    base = (os.environ.get('MANGA_API_URL') or MANGA_API_BASE).rstrip('/')
    try:
        resp = requests.post(base + endpoint, timeout=timeout, json=body)
        return resp.json()
    except Exception as exc:
        LOG.warning('manga api %s failed: %s', endpoint, type(exc).__name__)
        return {'ok': False, 'message': '漫画服务暂时不可用。'}


def format_manga_status_text():
    res = manga_api_call('/manga/status', {}, timeout=20)
    if not res.get('ok'):
        return '❌ ' + html.escape(str(res.get('message') or '获取状态失败'))
    lu = res.get('last_update') or {}
    lines = [
        '📚 <b>sManga 漫画库状态</b>',
        '总计：<b>%s</b> 部 · 磁盘剩余 <b>%s GB</b>' % (
            html.escape(str(res.get('total', 0))), html.escape(str(res.get('free_gb', 0)))),
    ]
    if lu:
        lines.append(
            '上次追更：%s · 更新 <b>%s</b> 部 / <b>+%s</b> 话' % (
                html.escape(str(lu.get('ts', '-'))),
                html.escape(str(lu.get('volumes', 0))),
                html.escape(str(lu.get('chapters', 0))))
            + (('（待重试 %s）' % html.escape(str(lu.get('failed', 0)))) if lu.get('failed') else '')
        )
    if res.get('running'):
        lines.append('运行中任务：' + ', '.join(html.escape(str(x)) for x in res['running']))
    for m in (res.get('media') or []):
        lines.append('• %s：<b>%s</b>' % (
            html.escape(str(m.get('name', ''))), html.escape(str(m.get('count', 0)))))
    return '\n'.join(lines)


class State:
    CLEANUP_INTERVAL = 1800
    def __init__(self, filename=None):
        self.path = Path(filename or os.environ.get('BOT_STATE_DB', '/data/bot-state.sqlite'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._last_cleanup_mono = time.monotonic()
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT,expires REAL)')
        self.path.chmod(0o600)
    def _maybe_auto_cleanup(self):
        try:
            interval = float(getattr(self, 'CLEANUP_INTERVAL', 1800) or 0)
            if interval <= 0:
                return
            with self.lock:
                now = time.monotonic()
                if now - getattr(self, '_last_cleanup_mono', 0.0) < interval:
                    return
                self._last_cleanup_mono = now
            try:
                self.cleanup()
            except Exception:
                pass
        except Exception:
            pass
    @contextlib.contextmanager
    def db(self):
        with self.lock:
            db = sqlite3.connect(self.path, timeout=15)
            db.execute('PRAGMA busy_timeout=15000')
            db.execute("PRAGMA synchronous=NORMAL")
            try:
                yield db
                db.commit()
            finally: db.close()
    def get(self, key, default=None, allow_expired=False):
        self._maybe_auto_cleanup()
        with self.db() as db:
            row = db.execute('SELECT value,expires FROM kv WHERE key=?', (key,)).fetchone()
        if row and (allow_expired or not row[1] or row[1] > time.time()): return json.loads(row[0])
        return default
    def put(self, key, value, ttl=0):
        self._maybe_auto_cleanup()
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO kv VALUES (?,?,?)', (key, json.dumps(value), time.time()+ttl if ttl else 0))
    def remove(self, key):
        with self.db() as db: db.execute('DELETE FROM kv WHERE key=?', (key,))
    def claim_once(self,key,ttl=86400):
        self._maybe_auto_cleanup()
        with self.db() as db:
            db.execute('DELETE FROM kv WHERE key=? AND expires>0 AND expires<=?',(key,time.time()))
            return db.execute('INSERT OR IGNORE INTO kv VALUES(?,?,?)',(key,'true',time.time()+ttl)).rowcount==1
    def keys(self,prefix):
        self._maybe_auto_cleanup()
        with self.db() as db:
            return [r[0] for r in db.execute('SELECT key FROM kv WHERE key LIKE ? AND (expires=0 OR expires>?) ORDER BY key',(prefix+'%',time.time()))]
    def cleanup(self):
        # 保留未过期行与最近 1 小时内的 closed tombstone；其余过期/遗留 flow:% 行物理清理，避免状态库膨胀。
        now = time.time()
        cutoff = now - 3600
        with self.db() as db:
            db.execute("DELETE FROM kv WHERE expires>0 AND expires<? AND key NOT LIKE 'flow:%'", (cutoff,))
            rows = db.execute("SELECT key,value,expires FROM kv WHERE key LIKE 'flow:%'").fetchall()
            for key, raw, expires in rows:
                try:
                    exp = float(expires) if expires is not None else 0.0
                except (TypeError, ValueError):
                    db.execute('DELETE FROM kv WHERE key=?', (key,))
                    continue
                try:
                    value = json.loads(raw) if raw is not None else None
                except (TypeError, ValueError):
                    # JSON 损坏的 flow 行无论 expires 是否未来都应清理，避免长期占位。
                    db.execute('DELETE FROM kv WHERE key=?', (key,))
                    continue
                if not isinstance(value, dict):
                    db.execute('DELETE FROM kv WHERE key=?', (key,))
                    continue
                # 保留仍有效的活动 flow（JSON 合法），不能因 until 脏数据误删未过期输入步骤。
                if exp > now:
                    continue
                until_raw = value.get('until')
                try:
                    until = float(until_raw) if until_raw not in (None, '') else 0.0
                except (TypeError, ValueError):
                    # 已过期/遗留行且 until 脏数据无法判断保留，直接清理避免整次 cleanup 回滚。
                    db.execute('DELETE FROM kv WHERE key=?', (key,))
                    continue
                if until > now:
                    continue
                step = str(value.get('step') or '')
                if step == 'closed' and max(exp, until) >= cutoff:
                    continue
                db.execute('DELETE FROM kv WHERE key=?', (key,))

class Client:
    _READ_RETRY_ACTIONS = {'status', 'find', 'track_links', 'sync_status', 'services', 'health', 'my_stats', 'daily'}
    def __init__(self):
        self.url = os.environ.get('ACCOUNT_API_URL', 'http://127.0.0.1:4538/account')
        self.secret = os.environ.get('ACCOUNT_API_KEY', '')
    @staticmethod
    def _error_kind(exc):
        try:
            exc_mod = getattr(requests, 'exceptions', None)
            if exc_mod is not None:
                timeout_cls = getattr(exc_mod, 'Timeout', None)
                conn_cls = getattr(exc_mod, 'ConnectionError', None)
                if isinstance(timeout_cls, type) and isinstance(exc, timeout_cls):
                    return 'timeout'
                if isinstance(conn_cls, type) and isinstance(exc, conn_cls):
                    return 'connection'
        except Exception:
            pass
        name = type(exc).__name__.lower()
        if 'timeout' in name:
            return 'timeout'
        if 'connection' in name or 'connect' in name:
            return 'connection'
        return 'other'
    def call(self, uid, action, **data):
        tmo = 300 if action in ('musicops_sub', 'playlist_import') else (150 if action in ('signup', 'login') else 45)
        attempts = 3 if action in self._READ_RETRY_ACTIONS else 1
        retryable_http = (429, 500, 502, 503, 504)
        for attempt in range(attempts):
            try:
                r = requests.post(self.url, json={'tg_id': uid, 'action': action, **data},
                                  headers={'Authorization': 'Bearer '+self.secret}, timeout=tmo)
                status = int(getattr(r, 'status_code', 0) or 0)
                if status in retryable_http and action in self._READ_RETRY_ACTIONS and attempt + 1 < attempts:
                    delay = 0.5 * (2 ** attempt)
                    LOG.warning('账号查询返回 HTTP %s（action=%s），%.1fs 后自动重试', status, action, delay)
                    time.sleep(delay)
                    continue
                try:
                    body = r.json()
                except Exception:
                    return {'ok': False, 'code': 'temporary',
                            'message': '账号服务返回了无法解析的响应，请稍后重试；如持续出现可 /status 查看服务状态。'}
                if not isinstance(body, dict):
                    return {'ok': False, 'code': 'temporary', 'message': '账号服务返回格式异常，请稍后重试。'}
                if status in retryable_http and body.get('ok') is not False:
                    return {'ok': False, 'code': 'temporary',
                            'message': '账号服务暂时繁忙，请稍后重试；系统不会重复创建账号。'}
                return body
            except Exception as exc:
                kind = self._error_kind(exc)
                if kind in ('timeout', 'connection') and attempt + 1 < attempts:
                    delay = 0.5 * (2 ** attempt)
                    LOG.warning('账号服务%s（action=%s），%.1fs 后自动重试: %s',
                                '超时' if kind == 'timeout' else '连接中断', action, delay, type(exc).__name__)
                    time.sleep(delay)
                    continue
                if kind == 'timeout':
                    if action == 'signup':
                        msg = '账号服务响应超时，注册可能仍在后台完成。请稍后点击「重试注册」，或先 /status 查看；不要更换用户名重复提交。'
                    elif action == 'login':
                        msg = '账号服务响应超时，请稍等几秒后重新发送密码重试；不要重复刷新页面或提交其他操作。'
                    else:
                        msg = '账号服务响应超时，请稍后重试；如持续出现可 /status 查看服务状态。'
                    return {'ok': False, 'code': 'temporary', 'message': msg}
                if kind == 'connection':
                    return {'ok': False, 'code': 'temporary', 'message': '网络连接暂时不稳定，已自动重试，请稍后继续；无需重复点击提交。'}
                return {'ok': False, 'code': 'temporary', 'message': '账号服务暂时未完成，请稍后重试；如持续出现可 /status 查看服务状态或联系管理员。'}

def parse_merge_command(args_text, now=None):
    """解析 /merge 参数：支持 `名称 | 来源1 | 来源2`、换行/竖线分隔及直接 `链接1 链接2` 默认命名。"""
    text = str(args_text or '').strip()
    if not text:
        return {'mode': 'guide', 'name': '', 'sources': []}
    default_name = '合并歌单 ' + time.strftime('%m-%d', time.localtime(now if now is not None else time.time()))
    def _is_url(token):
        return bool(re.match(r'^https?://', str(token or '').strip(), re.I))
    segments = [part.strip() for part in re.split(r'[|\r\n]+', text) if part.strip()]
    if len(segments) >= 2:
        name = segments[0][:120] or default_name
        sources = []
        for seg in segments[1:]:
            tokens = seg.split()
            if len(tokens) > 1 and all(_is_url(t) for t in tokens):
                sources.extend(tokens)
            else:
                sources.append(seg)
        return {'mode': 'merge', 'name': name, 'sources': sources}
    tokens = text.split()
    if all(_is_url(t) for t in tokens):
        return {'mode': 'merge', 'name': default_name, 'sources': tokens}
    first_url = next((i for i, t in enumerate(tokens) if _is_url(t)), -1)
    if first_url > 0 and all(_is_url(t) for t in tokens[first_url:]):
        name = ' '.join(tokens[:first_url])[:120] or default_name
        return {'mode': 'merge', 'name': name, 'sources': tokens[first_url:]}
    return {'mode': 'merge', 'name': default_name, 'sources': tokens}


# ── 内置纯 Python 零外部依赖 QR Code PNG 生成器（ISO/IEC 18004, Version 1–10 Byte Mode）──
_QR_GF_EXP = [0] * 512
_QR_GF_LOG = [0] * 256
_qr_x = 1
for _qr_i in range(255):
    _QR_GF_EXP[_qr_i] = _qr_x
    _QR_GF_LOG[_qr_x] = _qr_i
    _qr_x <<= 1
    if _qr_x & 0x100:
        _qr_x ^= 0x11D
for _qr_i in range(255, 512):
    _QR_GF_EXP[_qr_i] = _QR_GF_EXP[_qr_i - 255]

# (ec_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_QR_SPEC_M = {
    1: (10, 1, 16, 0, 0),
    2: (16, 1, 28, 0, 0),
    3: (26, 1, 44, 0, 0),
    4: (18, 2, 32, 0, 0),
    5: (24, 2, 43, 0, 0),
    6: (16, 4, 27, 0, 0),
    7: (18, 4, 31, 0, 0),
    8: (22, 2, 38, 2, 39),
    9: (22, 3, 36, 2, 37),
    10: (26, 4, 43, 1, 44),
}
_QR_SPEC_L = {
    1: (7, 1, 19, 0, 0),
    2: (10, 1, 34, 0, 0),
    3: (15, 1, 55, 0, 0),
    4: (20, 1, 80, 0, 0),
    5: (26, 1, 108, 0, 0),
    6: (18, 2, 68, 0, 0),
    7: (20, 2, 78, 0, 0),
    8: (24, 2, 97, 0, 0),
    9: (30, 2, 116, 0, 0),
    10: (18, 2, 68, 2, 69),
}
_QR_ALIGN_POS = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}
_QR_REMAINDER_BITS = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}


def _qr_rs_encode(data, ec_count):
    poly = [1]
    for i in range(ec_count):
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            if coeff:
                nxt[j + 1] ^= _QR_GF_EXP[_QR_GF_LOG[coeff] + i]
        poly = nxt
    rem = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            log_c = _QR_GF_LOG[coef]
            for j in range(1, len(poly)):
                if poly[j]:
                    rem[i + j] ^= _QR_GF_EXP[log_c + _QR_GF_LOG[poly[j]]]
    return rem[len(data):]


def _qr_format_bits(ecc_level, mask):
    ecc_bits = 0b01 if ecc_level == 'L' else 0b00
    data = (ecc_bits << 3) | (mask & 0b111)
    rem = data << 10
    for i in range(14, 9, -1):
        if (rem >> i) & 1:
            rem ^= 0x537 << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _qr_version_bits(version):
    rem = version << 12
    for i in range(17, 11, -1):
        if (rem >> i) & 1:
            rem ^= 0x1F25 << (i - 12)
    return (version << 12) | rem


def _qr_penalty(grid):
    n = len(grid)
    score = 0
    # Rule 1: 5+ consecutive same-colored modules in row/col
    for r in range(n):
        run_c = 1
        for c in range(1, n):
            if grid[r][c] == grid[r][c - 1]:
                run_c += 1
            else:
                if run_c >= 5:
                    score += 3 + (run_c - 5)
                run_c = 1
        if run_c >= 5:
            score += 3 + (run_c - 5)
    for c in range(n):
        run_r = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run_r += 1
            else:
                if run_r >= 5:
                    score += 3 + (run_r - 5)
                run_r = 1
        if run_r >= 5:
            score += 3 + (run_r - 5)
    # Rule 2: 2x2 same-colored blocks
    for r in range(n - 1):
        row0 = grid[r]
        row1 = grid[r + 1]
        for c in range(n - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3
    # Rule 3: finder-like 1:1:3:1:1 patterns with 4-module white margin
    pat1 = (True, False, True, True, True, False, True, False, False, False, False)
    pat2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            seg = tuple(row[c:c + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(n):
        col = [grid[r][c] for r in range(n)]
        for r in range(n - 10):
            seg = tuple(col[r:r + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    # Rule 4: dark module ratio deviation from 50%
    dark = sum(1 for row in grid for cell in row if cell)
    total = n * n
    pct = (dark * 100) // total
    k = min(abs(pct - 50) // 5, abs((pct + 1) - 50) // 5)
    score += k * 10
    return score


def _qr_encode_matrix(payload: bytes):
    """纯 Python ISO/IEC 18004 QR Code 矩阵编码（Version 1–10, Byte Mode, ECC M/L）。"""
    if not isinstance(payload, (bytes, bytearray)):
        payload = str(payload or '').encode('utf-8')
    data = bytes(payload)
    chosen = None
    for ecc_level, table in (('M', _QR_SPEC_M), ('L', _QR_SPEC_L)):
        for ver in range(1, 11):
            ec_cw, g1_b, g1_d, g2_b, g2_d = table[ver]
            total_data_cw = g1_b * g1_d + g2_b * g2_d
            cc_bits = 8 if ver <= 9 else 16
            if 4 + cc_bits + len(data) * 8 <= total_data_cw * 8:
                chosen = (ver, ecc_level, ec_cw, g1_b, g1_d, g2_b, g2_d, total_data_cw, cc_bits)
                break
        if chosen is not None:
            break
    if chosen is None:
        raise ValueError(f'QR payload too long ({len(data)} bytes)')
    ver, ecc_level, ec_cw, g1_b, g1_d, g2_b, g2_d, total_data_cw, cc_bits = chosen

    # 1. Encode Byte Mode bitstream
    bits = []
    def _push(val, width):
        for sh in range(width - 1, -1, -1):
            bits.append((val >> sh) & 1)

    _push(0b0100, 4)
    _push(len(data), cc_bits)
    for b in data:
        _push(b, 8)
    cap_bits = total_data_cw * 8
    term = min(4, cap_bits - len(bits))
    _push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i:i + 8]:
            v = (v << 1) | b
        codewords.append(v)
    pad_seq = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_seq[pad_idx & 1])
        pad_idx += 1

    # 2. Split into RS blocks & interleave
    data_blocks = []
    ec_blocks = []
    offset = 0
    for _ in range(g1_b):
        blk = codewords[offset:offset + g1_d]
        offset += g1_d
        data_blocks.append(blk)
        ec_blocks.append(_qr_rs_encode(blk, ec_cw))
    for _ in range(g2_b):
        blk = codewords[offset:offset + g2_d]
        offset += g2_d
        data_blocks.append(blk)
        ec_blocks.append(_qr_rs_encode(blk, ec_cw))
    final_cw = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                final_cw.append(blk[i])
    for i in range(ec_cw):
        for blk in ec_blocks:
            final_cw.append(blk[i])

    stream_bits = []
    for cw in final_cw:
        for sh in range(7, -1, -1):
            stream_bits.append((cw >> sh) & 1)
    stream_bits.extend([0] * _QR_REMAINDER_BITS[ver])

    # 3. Build function patterns
    size = 17 + 4 * ver
    grid = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def _set_func(r, c, dark):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = bool(dark)
            is_func[r][c] = True

    def _place_finder(r0, c0):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = in_outer and (dr in (0, 6) or dc in (0, 6))
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, on_border or in_center)

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    # Alignment patterns
    centers = _QR_ALIGN_POS[ver]
    for ar in centers:
        for ac in centers:
            if (ar < 9 and ac < 9) or (ar < 9 and ac > size - 10) or (ar > size - 10 and ac < 9):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set_func(ar + dr, ac + dc, dark)

    # Timing patterns
    for i in range(8, size - 8):
        dark = (i % 2 == 0)
        if not is_func[6][i]:
            _set_func(6, i, dark)
        if not is_func[i][6]:
            _set_func(i, 6, dark)

    # Dark module
    _set_func(size - 8, 8, True)

    # Reserve format info areas
    for i in range(9):
        if i != 6:
            is_func[8][i] = True
            is_func[i][8] = True
    for i in range(8):
        is_func[8][size - 1 - i] = True
    for i in range(7):
        is_func[size - 1 - i][8] = True

    # Version info (v >= 7)
    if ver >= 7:
        vbits = _qr_version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            _set_func(a, b, bit)
            _set_func(b, a, bit)

    # 4. Place data bits in 2-column zigzag
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    grid[r][c] = bool(stream_bits[bit_idx]) if bit_idx < len(stream_bits) else False
                    bit_idx += 1
        upward = not upward
        col -= 2

    # 5. Evaluate all 8 masks and pick lowest penalty
    mask_fns = (
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2 + (r * c) % 3) % 2) == 0,
        lambda r, c: (((r + c) % 2 + (r * c) % 3) % 2) == 0,
    )

    def _apply_format(mat, fmt_bits):
        # Copy 1 around top-left finder
        coords1 = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        # Copy 2 across bottom-left and top-right finders
        coords2 = [
            (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
            (size - 5, 8), (size - 6, 8), (size - 7, 8),
            (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
            (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
        ]
        for idx, (r, c) in enumerate(coords1):
            bit = bool((fmt_bits >> (14 - idx)) & 1)
            mat[r][c] = bit
        for idx, (r, c) in enumerate(coords2):
            bit = bool((fmt_bits >> (14 - idx)) & 1)
            mat[r][c] = bit

    best_grid = None
    best_score = None
    for mask_id, fn in enumerate(mask_fns):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and fn(r, c):
                    cand[r][c] = not cand[r][c]
        _apply_format(cand, _qr_format_bits(ecc_level, mask_id))
        sc = _qr_penalty(cand)
        if best_score is None or sc < best_score:
            best_score = sc
            best_grid = cand
    return best_grid


def _qr_matrix_to_png(matrix, scale: int = 8, border: int = 4) -> bytes:
    """将布尔二维码矩阵渲染为标准 8-bit 灰度 PNG 字节流（零第三方依赖）。"""
    scale = max(1, int(scale))
    border = max(0, int(border))
    mod_n = len(matrix)
    img_size = (mod_n + 2 * border) * scale
    white_row = b'\x00' + (b'\xff' * img_size)
    raw = bytearray()
    for _ in range(border * scale):
        raw.extend(white_row)
    border_px = b'\xff' * (border * scale)
    dark_mod = b'\x00' * scale
    light_mod = b'\xff' * scale
    for row in matrix:
        line = bytearray(b'\x00')
        line.extend(border_px)
        for cell in row:
            line.extend(dark_mod if cell else light_mod)
        line.extend(border_px)
        for _ in range(scale):
            raw.extend(line)
    for _ in range(border * scale):
        raw.extend(white_row)

    def _chunk(ctype: bytes, cdata: bytes) -> bytes:
        crc = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        return struct.pack('>I', len(cdata)) + ctype + cdata + struct.pack('>I', crc)

    ihdr = struct.pack('>IIBBBBB', img_size, img_size, 8, 0, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', ihdr) + _chunk(b'IDAT', idat) + _chunk(b'IEND', b'')


def _pure_python_qr_png(text: str, scale: int = 8, border: int = 4) -> bytes:
    matrix = _qr_encode_matrix(str(text or '').encode('utf-8'))
    return _qr_matrix_to_png(matrix, scale=scale, border=border)


def generate_qr_png(text: str, scale: int = 8, border: int = 4) -> bytes:
    """本地生成 QR Code PNG 字节流（优先 qrcode/segno，不可用时回退纯 Python 实现；绝不外发任何第三方服务）。"""
    raw = str(text or '').strip()
    if not raw:
        raise ValueError('empty QR payload')
    try:
        import segno  # type: ignore
        buf = io.BytesIO()
        segno.make(raw, error='m').save(buf, kind='png', scale=scale, border=border)
        out = buf.getvalue()
        if out.startswith(b'\x89PNG\r\n\x1a\n'):
            return out
    except Exception:
        pass
    try:
        import qrcode  # type: ignore
        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=scale,
            border=border,
        )
        qr.add_data(raw)
        qr.make(fit=True)
        img = qr.make_image(fill_color='black', back_color='white')
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        out = buf.getvalue()
        if out.startswith(b'\x89PNG\r\n\x1a\n'):
            return out
    except Exception:
        pass
    return _pure_python_qr_png(raw, scale=scale, border=border)


class AccountUI:
    _sync_pl_sem = threading.BoundedSemaphore(8)
    _sync_pl_lock = threading.Lock()
    _sync_pl_running = set()
    _PASSWORD_TTL = 900  # 15 分钟自动过期清理内存中的注册密码缓存
    _NCM_POLL_INTERVAL = 2.5
    _NCM_POLL_TIMEOUT = 180.0

    def __init__(self, send, tg, bot_username, legacy_help, state=None, client=None, activity=None):
        self.send, self.tg, self.bot_username = send, tg, bot_username
        self.legacy_help = legacy_help
        self.state, self.client = state or State(), client or Client()
        self.activity = activity
        self.passwords = {}  # RAM only; never saved in State or logs.
        self._password_expires = {}  # uid -> expires_at timestamp
        self._sub_check_lock = threading.Lock()
        self._sub_check_running = set()
        self._ncm_poll_lock = threading.Lock()
        self._ncm_poll_tokens = {}
        self._manga_poll_lock = threading.Lock()
        self._manga_last_poll = 0.0

    def _prune_passwords(self):
        now = time.time()
        expired = [k for k, exp in list(self._password_expires.items()) if now > float(exp)]
        for k in expired:
            self._password_expires.pop(k, None)
            self.passwords.pop(k, None)

    def _set_password(self, uid, password):
        self._prune_passwords()
        self.passwords[uid] = password
        self._password_expires[uid] = time.time() + self._PASSWORD_TTL

    def _get_password(self, uid):
        self._prune_passwords()
        exp = self._password_expires.get(uid)
        if exp is not None and time.time() > float(exp):
            self._password_expires.pop(uid, None)
            self.passwords.pop(uid, None)
            return None
        return self.passwords.get(uid)

    def _pop_password(self, uid):
        self.passwords.pop(uid, None)
        self._password_expires.pop(uid, None)

    def _sub_cb_ref(self, uid, pid, name=''):
        """为订阅生成安全回调标识：短 pid 兼容直传，超长 pid (>46 字节) 映射短 token 到 state。"""
        pid = str(pid or '').strip()
        if not pid:
            return ''
        clean_name = str(name or '').strip()[:120]
        if clean_name:
            self.state.put(f'sub-name:{uid}:{pid}', clean_name, ttl=86400)
        if len(pid.encode('utf-8')) <= 46:
            return pid
        tok = hashlib.sha1(f'{uid}:{pid}'.encode('utf-8')).hexdigest()[:10]
        self.state.put(f'sub-pid:{uid}:{tok}', {'pid': pid, 'name': clean_name}, ttl=86400)
        return 't:' + tok

    def _resolve_sub_ref(self, uid, raw_ref):
        """解析订阅回调标识（兼容短 token t:<hex> 与旧直接 pid），返回 (pid, cached_name)。"""
        ref = str(raw_ref or '').strip()
        if not ref:
            return '', ''
        if ref.startswith('t:'):
            tok = ref[2:]
            rec = self.state.get(f'sub-pid:{uid}:{tok}')
            if isinstance(rec, dict) and rec.get('pid'):
                return str(rec['pid']), str(rec.get('name') or '')
            return '', ''
        cached_name = self.state.get(f'sub-name:{uid}:{ref}')
        return ref, (str(cached_name) if isinstance(cached_name, str) else '')

    def _sub_display_label(self, uid, pid, name='', is_admin=None):
        """面向普通用户展示可读歌单/订阅名称，避免泄露内部 pid；管理员保留 pid 便于排障。"""
        admin = self._is_admin(uid) if is_admin is None else bool(is_admin)
        clean_name = str(name or '').strip()
        clean_pid = str(pid or '').strip()
        if admin:
            if clean_name and clean_pid:
                return f'<b>{self.esc(clean_name)}</b>（<code>{self.esc(clean_pid)}</code>）'
            if clean_pid:
                return f'<code>{self.esc(clean_pid)}</code>'
            return f'<b>{self.esc(clean_name)}</b>' if clean_name else '该订阅'
        if clean_name:
            return f'<b>{self.esc(clean_name)}</b>'
        return '该订阅'
    @staticmethod
    def esc(value): return html.escape('' if value is None else str(value))
    @classmethod
    def _preview(cls, value, limit=120):
        text = '' if value is None else str(value)
        if len(text) > limit:
            text = text[:limit] + '…'
        return cls.esc(text)
    def _is_admin(self, uid, res=None) -> bool:
        if isinstance(res, dict) and isinstance(res.get('is_admin'), bool):
            return res['is_admin']
        try:
            uid_int = int(uid or 0)
        except (ValueError, TypeError):
            return False
        if uid_int <= 0:
            return False
        raw = os.environ.get('ADMIN_TG_ID', '')
        try:
            import musicops_bridge
            return uid_int in musicops_bridge._parse_admin_ids(raw)
        except Exception:
            pass
        admin_ids = set()
        for part in re.split(r'[\s,;]+', raw.strip()):
            if not part:
                continue
            try:
                val = int(part)
            except (ValueError, TypeError):
                continue
            if val > 0:
                admin_ids.add(val)
        return uid_int in admin_ids
    def buttons(self,status=None,is_admin=False):
        if status is not None:
            rows=[];n=status.get('navi',{});p=status.get('plex',{})
            if not n.get('bound'):
                auth_row=[]
                if not n.get('username'):auth_row.append({'text':'注册 Navidrome','callback_data':'acct:signup'})
                auth_row.append({'text':'登录 Navidrome','callback_data':'acct:navi'})
                rows.append(auth_row)
            if not p.get('bound'):rows.append([{'text':'重新授权 Plex' if p.get('username') else '绑定 Plex','callback_data':'acct:plex'}])
            if status.get('ready'):
                rows.append([{'text':'📡 入库与订阅','callback_data':'acct:sub:list'},{'text':'🔀 合并歌单','callback_data':'merge:menu'}])
                rows.append([{'text':'⬇️ 无损直下','callback_data':'acct:sub:direct_dl'},{'text':'🔄 歌单同步','callback_data':'acct:sync'}])
                rows.append([{'text':'🎵 每日推荐','callback_data':'acct:daily'},{'text':'📊 收听统计','callback_data':'acct:stats'}])
                rows.append([{'text':'🎵 Last.fm','callback_data':'acct:lastfm:status'},{'text':'🔑 API 令牌','callback_data':'acct:token'}])
                notify_on = status.get('sub_notify_enabled', True)
                rows.append([{'text':'🔔 入库通知：开' if notify_on else '🔕 入库通知：关','callback_data':'acct:notify:toggle'},{'text':'🌐 服务指南','callback_data':'acct:services'}])
                rows.append([{'text':'🔄 刷新状态','callback_data':'acct:status'}])
            else:
                notify_on = status.get('sub_notify_enabled', True)
                if n.get('bound'):
                    rows.append([{'text':'📡 入库与订阅','callback_data':'acct:sub:list'},{'text':'🎵 每日推荐','callback_data':'acct:daily'}])
                    rows.append([{'text':'🎵 Last.fm','callback_data':'acct:lastfm:status'},{'text':'🔑 API 令牌','callback_data':'acct:token'}])
                    rows.append([{'text':'🔔 入库通知：开' if notify_on else '🔕 入库通知：关','callback_data':'acct:notify:toggle'}])
                elif p.get('bound'):
                    rows.append([{'text':'🔑 API 令牌','callback_data':'acct:token'},{'text':'🔔 入库通知：开' if notify_on else '🔕 入库通知：关','callback_data':'acct:notify:toggle'}])
                rows.append([{'text':'🔄 刷新状态','callback_data':'acct:status'}])
            unbind_row=[]
            if n.get('bound'):unbind_row.append({'text':'🔓 解绑 Navi','callback_data':'acct:unbind_ask:navi'})
            if p.get('bound'):unbind_row.append({'text':'🔓 解绑 Plex','callback_data':'acct:unbind_ask:plex'})
            if unbind_row:rows.append(unbind_row)
            if is_admin:
                rows.append([{'text':'🎧 网易云登录','callback_data':'acct:ncmauth:status'},{'text':'🎼 Qobuz 登录','callback_data':'acct:qobuzauth:status'}])
            return rows
        rows = [[{'text':'注册 Navidrome','callback_data':'acct:signup'}, {'text':'登录 Navidrome','callback_data':'acct:navi'}],
                [{'text':'绑定 Plex','callback_data':'acct:plex'}],
                [{'text':'绑定状态','callback_data':'acct:status'}, {'text':'服务指南','callback_data':'acct:services'}]]
        if is_admin:
            rows.append([{'text':'🎧 网易云登录','callback_data':'acct:ncmauth:status'},{'text':'🎼 Qobuz 登录','callback_data':'acct:qobuzauth:status'}])
        return rows
    def private_link(self, chat_id):
        self.send(chat_id, '请私聊我完成操作。',
                  keyboard=[[{'text':'私聊机器人','url':'https://t.me/'+self.bot_username+'?start=bind'}]])
    def error(self, chat_id, result):
        self.send(chat_id, self.esc(_friendly_error_text(result)), keyboard=[[{'text':'查看账号状态','callback_data':'acct:status'}]])

    # ── 个人 API 令牌（/token，别名 /apikey；支持只读统计令牌与播放器订阅令牌） ──
    _TOKEN_BUTTONS = [
        [{'text': '🔄 重新生成（旧令牌立即作废）', 'callback_data': 'acct:token:rotate'}],
        [{'text': '🗑️ 吊销令牌', 'callback_data': 'acct:token:revoke'}],
        [{'text': '🎵 播放器订阅令牌', 'callback_data': 'acct:token:player'}],
        [{'text': '返回账号状态', 'callback_data': 'acct:status'}],
    ]
    _PLAYER_TOKEN_BUTTONS = [
        [{'text': '🔄 重新生成（旧令牌立即作废）', 'callback_data': 'acct:token:player:rotate'}],
        [{'text': '🗑️ 吊销令牌', 'callback_data': 'acct:token:player:revoke'}],
        [{'text': '📊 只读统计令牌', 'callback_data': 'acct:token'}],
        [{'text': '返回账号状态', 'callback_data': 'acct:status'}],
    ]

    def _token_buttons(self, token=None, kind='listening'):
        """签发/重新生成的消息额外提供一键复制按钮；状态查看与群聊不出现明文按钮。"""
        rows = []
        if token:
            rows.append([{'text': '📋 复制令牌', 'copy_text': {'text': str(token)}}])
        rows.extend(self._PLAYER_TOKEN_BUTTONS if kind == 'player' else self._TOKEN_BUTTONS)
        return rows

    def _token_require_bound(self, uid):
        status = self.client.call(uid, 'status')
        navi = (status.get('navi') or {}).get('bound')
        plex = (status.get('plex') or {}).get('bound')
        return bool(navi or plex), status

    def _render_player_token(self, uid):
        bound, status = self._token_require_bound(uid)
        if isinstance(status, dict) and status.get('ok') is False:
            self.error(uid, status)
            return
        if not bound:
            self.send(uid, '请先绑定音乐账号，再获取播放器订阅令牌。',
                      keyboard=[[{'text': '查看绑定状态', 'callback_data': 'acct:status'}]])
            return
        info = self.client.call(uid, 'token_info', kind='player')
        if info.get('ok') is False:
            if info.get('code') == 'binding_required':
                self.send(uid, '请先绑定音乐账号，再获取播放器订阅令牌。')
            else:
                self.error(uid, info)
            return
        service_url = str(info.get('service_url') or '').strip()
        url_line = f'服务地址：<code>{self.esc(service_url)}</code>\n' if service_url else ''
        if not info.get('configured'):
            self.send(
                uid,
                '🎵 <b>播放器订阅令牌</b>\n'
                f'{url_line}'
                '权限范围：提交本人单曲入库请求、查询本人请求状态（<code>track_requests:read</code>、<code>track_requests:write</code>）。\n'
                '适用于澄听等第三方播放器一键订阅与歌单补缺；不开放管理接口，解绑音乐账号时自动吊销。\n\n'
                '点击下方按钮确认签发：',
                keyboard=[
                    [{'text': '✅ 确认签发播放器订阅令牌', 'callback_data': 'acct:token:player:issue'}],
                    [{'text': '📊 只读统计令牌', 'callback_data': 'acct:token'}],
                    [{'text': '返回账号状态', 'callback_data': 'acct:status'}],
                ],
            )
            return
        created = info.get('created_at')
        used = info.get('last_used_at')
        created_txt = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(created))) if created else '未知'
        used_txt = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(used))) if used else '未使用'
        self.send(
            uid,
            '🎵 <b>播放器订阅令牌</b>\n'
            f'{url_line}'
            f'前缀：<code>{self.esc(info.get("token_prefix") or "")}</code>\n'
            f'权限：<code>track_requests:read</code> · <code>track_requests:write</code>\n'
            f'创建：{created_txt} · 最近：{used_txt}\n'
            '遗忘请点下方重新生成，解绑音乐账号自动失效。',
            keyboard=self._token_buttons(kind='player'),
        )

    def render_token(self, uid, kind='listening'):
        if str(kind or 'listening').strip().lower() in ('player', 'track_requests', 'sub'):
            self._render_player_token(uid)
            return
        bound, status = self._token_require_bound(uid)
        if isinstance(status, dict) and status.get('ok') is False:
            self.error(uid, status)
            return
        if not bound:
            self.send(uid, '请先绑定音乐账号，再获取个人统计 API 令牌。',
                      keyboard=[[{'text': '查看绑定状态', 'callback_data': 'acct:status'}]])
            return
        info = self.client.call(uid, 'token_info')
        if info.get('ok') is False:
            if info.get('code') == 'binding_required':
                self.send(uid, '请先绑定音乐账号，再获取个人统计 API 令牌。')
            else:
                self.error(uid, info)
            return
        if not info.get('configured'):
            result = self.client.call(uid, 'token_issue')
            if not result.get('ok') or not result.get('token'):
                self.error(uid, result)
                return
            token = str(result['token']).strip()
            self.send(uid,
                      '📊 <b>只读统计 API 令牌已生成</b>\n'
                      f'<code>{self.esc(token)}</code>\n'
                      '仅本次显示明文，只读本人统计，解绑自动失效。\n'
                      '如需澄听等播放器一键订阅/补缺，请点下方「🎵 播放器订阅令牌」。',
                      keyboard=self._token_buttons(token, kind='listening'))
            return
        created = info.get('created_at')
        used = info.get('last_used_at')
        created_txt = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(created))) if created else '未知'
        used_txt = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(used))) if used else '未使用'
        self.send(uid,
                  '📊 <b>只读统计 API 令牌</b>\n'
                  f'前缀：<code>{self.esc(info.get("token_prefix") or "")}</code>\n'
                  f'创建：{created_txt} · 最近：{used_txt}\n'
                  '遗忘请点下方重新生成；如需播放器单曲订阅令牌请点下方切换。',
                  keyboard=self._token_buttons(kind='listening'))

    def handle_token_callback(self, uid, action, keyboard=None):
        if action == 'acct:token':
            self.render_token(uid, kind='listening')
            return True
        if action == 'acct:token:rotate':
            self._delete_sensitive_message(uid, keyboard)
            result = self.client.call(uid, 'token_rotate')
            if not result.get('ok') or not result.get('token'):
                self.error(uid, result)
                return True
            token = str(result['token']).strip()
            self.send(uid,
                      '🔄 <b>已重新生成个人统计 API 令牌</b>，旧令牌立即作废。\n'
                      f'<code>{self.esc(token)}</code>\n\n仅本次显示明文，请妥善保存。',
                      keyboard=self._token_buttons(token, kind='listening'))
            return True
        if action == 'acct:token:revoke':
            self._delete_sensitive_message(uid, keyboard)
            result = self.client.call(uid, 'token_revoke')
            if result.get('ok') is False:
                self.error(uid, result)
                return True
            self.send(uid, '🗑️ 已吊销个人统计 API 令牌。如需继续使用，请重新获取。',
                      keyboard=[
                          [{'text': '🔑 重新获取统计令牌', 'callback_data': 'acct:token'}],
                          [{'text': '🎵 播放器订阅令牌', 'callback_data': 'acct:token:player'}],
                      ])
            return True
        if action == 'acct:token:player':
            self.render_token(uid, kind='player')
            return True
        if action in ('acct:token:player:issue', 'acct:token:player:rotate'):
            is_rotate = action.endswith(':rotate')
            if is_rotate:
                self._delete_sensitive_message(uid, keyboard)
            bound, status = self._token_require_bound(uid)
            if isinstance(status, dict) and status.get('ok') is False:
                self.error(uid, status)
                return True
            if not bound:
                self.send(uid, '请先绑定音乐账号，再获取播放器订阅令牌。',
                          keyboard=[[{'text': '查看绑定状态', 'callback_data': 'acct:status'}]])
                return True
            op = 'token_rotate' if is_rotate else 'token_issue'
            result = self.client.call(uid, op, kind='player')
            if not result.get('ok') or not result.get('token'):
                if not is_rotate and result.get('code') == 'token_exists':
                    self._render_player_token(uid)
                    return True
                self.error(uid, result)
                return True
            token = str(result['token']).strip()
            service_url = str(result.get('service_url') or '').strip()
            url_line = f'服务地址：<code>{self.esc(service_url)}</code>\n' if service_url else ''
            heading = (
                '🔄 <b>已重新生成播放器订阅令牌</b>，旧令牌立即作废。\n'
                if is_rotate
                else '🎵 <b>播放器订阅令牌已生成</b>\n'
            )
            self.send(
                uid,
                heading
                + url_line
                + f'<code>{self.esc(token)}</code>\n'
                + '权限：<code>track_requests:read</code> · <code>track_requests:write</code>\n'
                + '仅本次显示明文，请复制到播放器保存；解绑音乐账号自动失效。',
                keyboard=self._token_buttons(token, kind='player'),
            )
            return True
        if action == 'acct:token:player:revoke':
            self._delete_sensitive_message(uid, keyboard)
            result = self.client.call(uid, 'token_revoke', kind='player')
            if result.get('ok') is False:
                self.error(uid, result)
                return True
            self.send(
                uid,
                '🗑️ 已吊销播放器订阅令牌。如需继续使用，请重新签发。',
                keyboard=[
                    [{'text': '🎵 重新签发播放器订阅令牌', 'callback_data': 'acct:token:player'}],
                    [{'text': '📊 只读统计令牌', 'callback_data': 'acct:token'}],
                ],
            )
            return True
        return False

    # ── Apple Music 管理员授权管理（/am_auth） ────────────────────────────
    _AM_FLOW_PREFIX = 'amflow:'
    _AM_FLOW_TTL = 600
    _AM_BUTTONS = [
        [{'text': '🔐 登录并刷新 ALAC 与 Cookie', 'callback_data': 'acct:amauth:refresh'}],
        [
            {'text': '📊 重新检测', 'callback_data': 'acct:amauth:status'},
            {'text': '❌ 取消', 'callback_data': 'acct:amauth:cancel'},
        ],
    ]

    def _am_bridge(self):
        import musicops_bridge
        return musicops_bridge

    @staticmethod
    def _am_reason(value, fallback='请稍后重试'):
        text = ''
        if isinstance(value, dict):
            for key in ('error', 'message', 'reason', 'detail', 'description'):
                val = value.get(key)
                if isinstance(val, str) and val.strip():
                    text = val.strip()
                    break
        else:
            raw = str(value or '').strip()
            if 'Traceback (most recent call last)' not in raw and '\n  File ' not in raw:
                text = raw
        if not text:
            return fallback
        if 'MusicOps 返回错误：' in text:
            text = text.split('MusicOps 返回错误：', 1)[1]
        try:
            import musicops_bridge
            text = musicops_bridge._tg_safe_log(text, max_len=200)
        except Exception:
            text = re.sub(r'(?i)(https?://api\.telegram\.org/(?:file/)?bot)[^/\s]+', r'\1<redacted>', text)
            text = re.sub(r'bot\d+:[A-Za-z0-9_-]+', 'bot<redacted>', text)
            text = re.sub(r'[\r\n\x00-\x1f\x7f]+', ' ', text).strip()[:200]
        return (text or fallback)[:200]

    @staticmethod
    def _am_as_bool(value):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ('true', '1', 'yes', 'ok', 'valid', 'active', 'authenticated', 'ready', 'enabled', 'logged_in'):
                return True
            if low in ('false', '0', 'no', 'invalid', 'expired', 'failed', 'disabled', 'missing', 'not_logged_in', 'unauthenticated', 'off', 'none'):
                return False
        return None

    def _am_find(self, obj, *keys):
        if not isinstance(obj, dict):
            return None
        sources = [obj]
        for nest in ('data', 'result', 'payload'):
            val = obj.get(nest)
            if isinstance(val, dict):
                sources.append(val)
        for src in sources:
            for key in keys:
                if key in src:
                    val = src[key]
                    if val is not None and val != '' and val != [] and val != {}:
                        return val
        return None

    def _am_find_deep(self, obj, keys):
        if not isinstance(obj, dict):
            return None
        queue = [obj]
        seen = 0
        while queue and seen < 200:
            cur = queue.pop(0)
            seen += 1
            for key in keys:
                if key in cur and cur[key] not in (None, '', [], {}):
                    return cur[key]
            for val in cur.values():
                if isinstance(val, dict):
                    queue.append(val)
        return None

    def _am_section(self, res, *names):
        if not isinstance(res, dict):
            return {}
        sources = [res]
        for nest in ('data', 'result', 'payload'):
            val = res.get(nest)
            if isinstance(val, dict):
                sources.append(val)
        for src in sources:
            for name in names:
                val = src.get(name)
                if isinstance(val, dict):
                    return val
        return {}

    def _am_flow_key(self, uid):
        return self._AM_FLOW_PREFIX + str(uid)

    def _am_has_flow(self, uid):
        val = self.state.get(self._am_flow_key(uid), allow_expired=True)
        return isinstance(val, dict)

    def _am_clear_flow(self, uid):
        self.state.remove(self._am_flow_key(uid))

    def _am_abort_flow(self, uid, notify=False, call_cancel=True):
        flow = self.state.get(self._am_flow_key(uid), allow_expired=True)
        self._am_clear_flow(uid)
        sid = str(flow.get('session_id') or '') if isinstance(flow, dict) else ''
        if call_cancel and sid:
            try:
                self._am_bridge().cancel_apple_music_wrapper_login(sid)
            except Exception:
                pass
        if notify:
            self.send(uid, '✅ 已取消。')

    def _am_put_flow(self, uid, step, **data):
        self.clear(uid, tombstone=False)
        payload = {'step': step, 'until': time.time() + self._AM_FLOW_TTL}
        payload.update(data)
        self.state.put(self._am_flow_key(uid), payload, ttl=self._AM_FLOW_TTL)

    def _am_active_flow(self, uid):
        flow = self.state.get(self._am_flow_key(uid), allow_expired=True)
        if not isinstance(flow, dict):
            return None
        try:
            expired = time.time() > float(flow.get('until') or 0)
        except (TypeError, ValueError):
            expired = True
        if expired:
            self._am_abort_flow(uid, call_cancel=True)
            self.send(uid, '本次操作已超时，请重新 /am_auth。')
            return None
        return flow

    def _delete_sensitive_message(self, uid, msg):
        if not isinstance(msg, dict):
            return
        mid = msg.get('message_id')
        if mid in (None, ''):
            return
        try:
            self.tg('deleteMessage', chat_id=uid, message_id=mid)
        except Exception:
            try:
                self.tg('delete_message', chat_id=uid, message_id=mid)
            except Exception:
                pass

    @staticmethod
    def _extract_document(msg):
        if not isinstance(msg, dict):
            return None
        for key in ('document', 'file'):
            val = msg.get(key)
            if isinstance(val, dict):
                return val
        return None

    def _download_tg_file(self, file_id):
        token = ''
        try:
            token = self._am_bridge()._read_tg_bot_token() or ''
        except Exception:
            token = ''
        if not token:
            for env_key in ('MUSIC_TELEGRAM_TOKEN', 'TG_TOKEN', 'TELEGRAM_BOT_TOKEN'):
                token = os.environ.get(env_key, '').strip()
                if token:
                    break
        if not token:
            raise RuntimeError('未配置 Telegram 文件下载')
        info = self.tg('getFile', file_id=file_id)
        result = info.get('result') if isinstance(info, dict) and isinstance(info.get('result'), dict) else info
        file_path = ''
        if isinstance(result, dict):
            file_path = str(result.get('file_path') or '')
        if not file_path and isinstance(info, dict):
            file_path = str(info.get('file_path') or '')
        if not file_path:
            raise RuntimeError('未获取到文件路径')
        try:
            resp = requests.get(
                'https://api.telegram.org/file/bot' + token + '/' + file_path.lstrip('/'),
                timeout=30,
            )
            raise_for_status = getattr(resp, 'raise_for_status', None)
            if callable(raise_for_status):
                raise_for_status()
            return resp.content if hasattr(resp, 'content') else resp.read()
        except Exception as exc:
            response = getattr(exc, 'response', None)
            status_code = getattr(response, 'status_code', None)
            if status_code is not None:
                raise RuntimeError(f'Telegram 文件下载失败（HTTP {status_code}）') from None
            raise RuntimeError(f'Telegram 文件下载失败（{type(exc).__name__}）') from None

    def _am_read_document_bytes(self, msg, doc):
        for key in ('content', 'file_bytes', 'bytes', 'data', 'content_bytes'):
            for src in (doc, msg if isinstance(msg, dict) else {}):
                if isinstance(src, dict) and src.get(key) is not None:
                    val = src.get(key)
                    if isinstance(val, str):
                        return val.encode('utf-8')
                    if isinstance(val, (bytes, bytearray, memoryview)):
                        return bytes(val)
        for key in ('local_path', 'path', 'file_path'):
            val = doc.get(key) if isinstance(doc, dict) else None
            val = val if val is not None else (msg.get(key) if isinstance(msg, dict) else None)
            if val and os.path.isfile(str(val)):
                with open(str(val), 'rb') as fh:
                    return fh.read()
        file_id = ''
        if isinstance(doc, dict):
            file_id = str(doc.get('file_id') or '')
        if not file_id and isinstance(msg, dict):
            file_id = str(msg.get('file_id') or '')
        if file_id:
            return self._download_tg_file(file_id)
        raise RuntimeError('未读取到文件内容')

    def _am_read_document_text(self, msg, doc):
        raw = self._am_read_document_bytes(msg, doc)
        if isinstance(raw, str):
            return raw
        return bytes(raw or b'').decode('utf-8', 'replace')

    @staticmethod
    def _mask_phone(value):
        text = str(value or '').strip()
        if not text:
            return '***'
        if any(ch in text for ch in ('*', '•', '×')):
            return text
        digits = re.sub(r'\D', '', text)
        if len(digits) <= 4:
            return '*' * max(2, len(digits) - 1) + digits[-1:]
        return ('+' if text.startswith('+') else '') + '*' * max(3, len(digits) - 4) + digits[-4:]

    def _am_normalize_phones(self, raw):
        items = []
        if isinstance(raw, dict):
            raw = list(raw.values())
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    pid = item.get('id') or item.get('phone_id') or item.get('value') or item.get('number') or item.get('phone')
                    if pid in (None, ''):
                        continue
                    label = (
                        item.get('masked') or item.get('masked_phone') or item.get('display')
                        or item.get('label') or item.get('phone') or item.get('number') or pid
                    )
                    items.append({'id': str(pid), 'label': self._mask_phone(label)})
                elif item is not None and str(item).strip():
                    val = str(item).strip()
                    items.append({'id': val, 'label': self._mask_phone(val)})
        return items

    def _am_login_info(self, res):
        sources = []
        if isinstance(res, dict):
            sources.append(res)
            for nest in ('data', 'result', 'payload'):
                val = res.get(nest)
                if isinstance(val, dict):
                    sources.append(val)
        state = ''
        session_id = ''
        raw_phones = None
        src = sources[0] if sources else {}
        for item in sources:
            if not state:
                val = item.get('state') or item.get('next_state') or item.get('step') or item.get('status')
                if isinstance(val, str):
                    state = val.strip().lower()
            if not session_id:
                val = (
                    item.get('session_id') or item.get('sessionId')
                    or item.get('login_session_id') or item.get('login_id')
                )
                if val not in (None, ''):
                    session_id = str(val)
            if raw_phones is None:
                val = (
                    item.get('phones') or item.get('phone_numbers') or item.get('phone_options')
                    or item.get('phone_list') or item.get('available_phones') or item.get('phone_candidates')
                    or item.get('candidates') or item.get('numbers') or item.get('items')
                )
                if val:
                    raw_phones = val
                    src = item
        normalized = self._am_normalize_login_state(state, res, bool(raw_phones), session_id)
        return normalized, session_id, raw_phones, src

    def _am_normalize_login_state(self, state, res, has_phones, session_id):
        low = str(state or '').strip().lower()
        if low in ('awaiting_phone_selection', 'phone_selection', 'select_phone', 'awaiting_phone', 'choose_phone'):
            return 'phone'
        if low in ('awaiting_sms_code', 'sms_code', 'awaiting_sms', 'sms'):
            return 'sms'
        if low in ('awaiting_code', 'awaiting_two_factor', 'two_factor', 'two_factor_code', '2fa', 'challenge', 'awaiting_verification', 'verification', 'code'):
            return 'two_factor'
        if low in ('authenticated', 'success', 'logged_in', 'ready', 'complete', 'completed', 'ok', 'done', 'active'):
            return 'authenticated'
        if low in ('failed', 'error', 'cancelled', 'canceled', 'invalid', 'expired'):
            return 'failed'
        if 'phone' in low and ('await' in low or 'select' in low):
            return 'phone'
        if 'sms' in low and 'verification' not in low:
            return 'sms'
        if 'two_factor' in low or '2fa' in low or ('code' in low and 'await' in low) or 'verification' in low:
            return 'two_factor'
        if 'auth' in low and ('success' in low or 'ready' in low):
            return 'authenticated'
        if has_phones:
            return 'phone'
        if not low:
            if isinstance(res, dict):
                if res.get('ok') is False or res.get('success') is False:
                    return 'failed'
                if res.get('authenticated') is True or res.get('alac_ready') is True or res.get('success') is True:
                    return 'authenticated'
            if session_id:
                return 'two_factor'
            if isinstance(res, dict) and res.get('ok') is True:
                return 'authenticated'
        return low or 'failed'

    def _am_backend_message(self, res, src=None):
        for item in (res, src):
            if not isinstance(item, dict):
                continue
            for key in ('message', 'msg'):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    return self._am_reason(val)
        return ''

    def _am_saved_credentials_info(self, res):
        """解析后端是否已加密保存账号，仅读取脱敏字段 saved_account_masked。"""
        saved_val = self._am_find(
            res,
            'saved_credentials_configured', 'saved_credentials', 'has_saved_credentials',
        )
        if saved_val is None:
            wrapper = self._am_section(res, 'wrapper', 'apple_music_wrapper', 'applemusic')
            saved_val = self._am_find(
                wrapper,
                'saved_credentials_configured', 'saved_credentials', 'has_saved_credentials',
            )
        if saved_val is None:
            saved_val = self._am_find_deep(res, (
                'saved_credentials_configured', 'savedCredentialsConfigured',
                'has_saved_credentials', 'saved_credentials',
            ))
        masked_val = self._am_find_deep(res, (
            'saved_account_masked', 'savedAccountMasked',
        ))
        masked = masked_val.strip() if isinstance(masked_val, str) else ''
        saved = self._am_as_bool(saved_val)
        if saved is None:
            saved = bool(masked)
        return saved, masked[:120]

    def _am_buttons(self, saved=False):
        if saved:
            return [
                [{'text': '🔐 刷新 ALAC 与 Cookie（2FA）', 'callback_data': 'acct:amauth:refresh'}],
                [{'text': '🔑 更换账号密码', 'callback_data': 'acct:amauth:login'}],
                [{'text': '🗑 清除已保存账号', 'callback_data': 'acct:amauth:clear_saved'}],
                [
                    {'text': '📊 重新检测', 'callback_data': 'acct:amauth:status'},
                    {'text': '❌ 取消', 'callback_data': 'acct:amauth:cancel'},
                ],
            ]
        return self._AM_BUTTONS

    def _am_status_text(self, res):
        cookie = self._am_section(res, 'cookie', 'cookies', 'cookie_status')
        wrapper = self._am_section(res, 'wrapper', 'apple_music_wrapper', 'applemusic')
        alac = self._am_section(res, 'alac')
        cookie_valid = self._am_find(cookie, 'valid', 'is_valid', 'ok', 'available', 'authenticated', 'logged_in', 'status', 'state')
        if cookie_valid is None:
            cookie_valid = self._am_find(res, 'cookie_valid', 'cookies_valid', 'cookie_ok', 'apple_music_cookie_valid', 'cookie_status', 'cookie_state')
        cookie_ok = self._am_as_bool(cookie_valid)
        region = (
            self._am_find(cookie, 'region', 'storefront', 'area', 'country', 'zone', 'sf')
            or self._am_find(res, 'cookie_region', 'cookie_storefront', 'storefront', 'region', 'area', 'country', 'zone', 'sf')
            or ''
        )
        if cookie_ok is True:
            cookie_line = '🍪 Cookie：有效' + (f'（{self.esc(region)}）' if region else '')
        elif cookie_ok is False:
            cookie_line = '🍪 Cookie：失效' + (f'（{self.esc(region)}）' if region else '')
        else:
            cookie_line = '🍪 Cookie：未知' + (f'（{self.esc(region)}）' if region else '')

        raw_wrapper = self._am_find(res, 'wrapper')
        enabled = None
        if isinstance(raw_wrapper, bool):
            enabled = raw_wrapper
        if enabled is None:
            enabled = self._am_as_bool(self._am_find(wrapper, 'enabled', 'is_enabled', 'available', 'supported', 'configured'))
        if enabled is None:
            enabled = self._am_as_bool(self._am_find(res, 'wrapper_enabled', 'apple_music_wrapper_enabled', 'alac_enabled', 'wrapper_configured', 'configured'))
        state_txt = str(
            self._am_find(wrapper, 'state', 'status', 'login_state', 'wrapper_state')
            or self._am_find(res, 'wrapper_state', 'wrapper_status', 'alac_status')
            or (raw_wrapper if isinstance(raw_wrapper, str) else '')
            or ''
        ).strip().lower()
        if not state_txt and isinstance(res, dict):
            top_state = str(res.get('status') or res.get('state') or '').strip().lower()
            if top_state in (
                'ready', 'authenticated', 'logged_in', 'ok', 'active', 'not_logged_in',
                'unauthenticated', 'login_required', 'logged_out', 'expired', 'needs_login',
                'missing_apk', 'apk_missing', 'no_apk', 'apk_not_found',
                'disabled', 'not_enabled', 'off', 'unavailable',
            ):
                state_txt = top_state
        apk_missing = (
            self._am_as_bool(self._am_find(wrapper, 'apk_missing', 'missing_apk'))
            or self._am_as_bool(self._am_find(res, 'wrapper_apk_missing', 'apk_missing'))
            or state_txt in ('missing_apk', 'apk_missing', 'no_apk', 'apk_not_found')
        )
        apk_val = self._am_find(wrapper, 'apk_uploaded', 'apk_present', 'has_apk', 'apk_exists', 'apk_ready', 'apk_installed')
        if apk_val is None:
            apk_val = self._am_find(res, 'wrapper_apk_uploaded', 'wrapper_apk_present', 'wrapper_has_apk', 'wrapper_apk_exists', 'apk_uploaded', 'apk_present', 'has_apk', 'apk_exists', 'apk_ready', 'wrapper_apk_ready')
        apk_ok = self._am_as_bool(apk_val) if apk_val is not None else None
        logged = self._am_as_bool(self._am_find(wrapper, 'logged_in', 'authenticated', 'authorized', 'login_ok', 'alac_ready', 'ready', 'session_active'))
        if logged is None:
            logged = self._am_as_bool(self._am_find(res, 'wrapper_logged_in', 'wrapper_authenticated', 'wrapper_ready', 'alac_ready', 'alac_available', 'alac_logged_in'))
        if logged is None:
            logged = self._am_as_bool(self._am_find(alac, 'ready', 'logged_in', 'authenticated', 'available', 'enabled'))

        # A healthy wrapper with a valid Cookie and saved credentials but
        # logged_in=false is a transient native worker recycle (503 worker_busy),
        # not an expired Apple ID session. Do not ask the user to re-login.
        wrapper_healthy = self._am_as_bool(self._am_find(res, 'healthy', 'wrapper_healthy'))
        saved_credentials = self._am_as_bool(
            self._am_find(res, 'saved_credentials_configured', 'credentials_configured')
        )
        transient_recovery = (
            logged is False and wrapper_healthy is True
            and cookie_ok is True and saved_credentials is True
        )
        if enabled is False or state_txt in ('disabled', 'not_enabled', 'off', 'unavailable'):
            wrapper_line = '🎛 Wrapper / ALAC：未启用'
        elif apk_missing or apk_ok is False or state_txt in ('missing_apk', 'apk_missing', 'no_apk', 'apk_not_found'):
            wrapper_line = '🎛 Wrapper / ALAC：缺少 APK（请上传 Apple Music 3.6.0-beta build 1109 x86_64 APK/APKM）'
        elif logged is True or state_txt in ('ready', 'authenticated', 'logged_in', 'ok', 'active'):
            wrapper_line = '🎛 Wrapper / ALAC：已就绪'
        elif transient_recovery:
            wrapper_line = '🎛 Wrapper / ALAC：会话恢复中（临时繁忙），请稍后重新检测，暂无需重新登录'
        else:
            wrapper_line = '🎛 Wrapper / ALAC：未登录'
        saved, masked = self._am_saved_credentials_info(res)
        if saved:
            saved_line = '🔐 已保存账号：已保存' + (f'（{self.esc(masked)}）' if masked else '')
        else:
            saved_line = '🔐 已保存账号：未保存'
        return '🎵 Apple Music 授权状态\n' + cookie_line + '\n' + wrapper_line + '\n' + saved_line

    def render_am_auth_status(self, uid):
        res = None
        last_exc = None
        for attempt, delay in enumerate((0, 2, 4)):
            if delay:
                time.sleep(delay)
            try:
                res = self._am_bridge().get_apple_music_wrapper_status()
            except Exception as exc:
                last_exc = exc
                continue
            if not isinstance(res, dict):
                continue
            reason = ' '.join(str(res.get(k) or '') for k in ('error', 'message', 'reason')).lower()
            if ('worker_busy' in reason or '503' in reason or 'timeout' in reason
                    or '暂不可用' in reason or '稍后重试' in reason) and attempt < 2:
                last_exc = None
                continue
            break
        if res is None and last_exc is not None:
            self.send(uid, '❌ 状态检测失败：' + self.esc(self._am_reason(last_exc)), keyboard=self._AM_BUTTONS)
            return None
        saved, _ = self._am_saved_credentials_info(res)
        text = self._am_status_text(res)
        if saved:
            text += '\n\n已共用同一套加密账号：点击「🔐 刷新 ALAC 与 Cookie（2FA）」并回复 1 次 6 位验证码，即可同时刷新 ALAC/wrapper 与 Cookie，无需发送 Cookie。'
        else:
            text += '\n\n首次使用需输入 1 次 Apple ID 邮箱与密码（由服务端 Vault 加密保存，机器人不留存明文），随后回复 6 位 2FA 验证码即可同时刷新 ALAC/wrapper 与 Cookie，无需发送 Cookie。'
        self.send(uid, text, keyboard=self._am_buttons(saved=saved))
        return res

    def _am_begin_wrapper_login(self, uid):
        self._am_abort_flow(uid, call_cancel=True)
        self._am_put_flow(uid, 'wrapper_credentials')
        self.send(uid, '首次需要绑定 Apple 账号：请发送 Apple ID 邮箱与密码（两行或空格分隔），也可先发邮箱再发密码。\n提交后由服务端 Vault 加密保存，后续只需回复 6 位 2FA 验证码即可统一刷新 ALAC/wrapper 与 Cookie，无需发送 Cookie。\n\n/cancel 可取消。')

    @staticmethod
    def _am_missing_saved_credentials(text):
        low = str(text or '').lower()
        return any(tok in low for tok in (
            'saved_credentials_missing', '尚未保存', '未保存', '没有保存',
            'saved credentials', 'no saved', 'not configured',
        ))

    def _am_begin_saved_wrapper_login(self, uid, fallback_to_manual=True):
        self._am_abort_flow(uid, call_cancel=True)
        try:
            res = self._am_bridge().start_apple_music_wrapper_login(
                '', '', prefer_sms=True, use_saved=True,
            )
        except Exception as exc:
            self._am_abort_flow(uid, call_cancel=True)
            reason = self._am_reason(exc)
            if fallback_to_manual and self._am_missing_saved_credentials(reason):
                self._am_begin_wrapper_login(uid)
                return
            self.send(uid, '❌ 登录失败：' + self.esc(reason))
            return
        if isinstance(res, dict) and (res.get('ok') is False or res.get('success') is False or str(res.get('state') or '').lower() == 'failed'):
            reason = self._am_reason(
                self._am_find_deep(res, ('error', 'message', 'reason')) or res
            )
            if fallback_to_manual and self._am_missing_saved_credentials(reason):
                self._am_begin_wrapper_login(uid)
                return
        self._am_handle_login_response(uid, res)

    def _am_begin_unified_refresh(self, uid):
        """统一的 Apple Music 授权刷新：复用 Vault 账号直发 2FA 验证码；未保存则先引导绑定一次。"""
        self._am_abort_flow(uid, call_cancel=True)
        try:
            res = self._am_bridge().get_apple_music_wrapper_status()
        except Exception:
            res = None
        if isinstance(res, dict):
            saved, _ = self._am_saved_credentials_info(res)
        else:
            saved = None
        if saved is True:
            self._am_begin_saved_wrapper_login(uid)
        elif saved is False:
            self._am_begin_wrapper_login(uid)
        else:
            self._am_begin_saved_wrapper_login(uid, fallback_to_manual=True)

    def _am_clear_saved_credentials(self, uid):
        self._am_abort_flow(uid, call_cancel=True)
        try:
            res = self._am_bridge().clear_apple_music_wrapper_credentials()
        except Exception as exc:
            self.send(uid, '❌ 清除已保存账号失败：' + self.esc(self._am_reason(exc)))
            return
        if isinstance(res, dict) and (res.get('ok') is False or res.get('success') is False):
            reason_val = self._am_find_deep(res, ('error', 'message', 'reason', 'detail', 'description'))
            reason = self._am_reason(reason_val if reason_val is not None else res)
            self.send(uid, '❌ 清除已保存账号失败：' + self.esc(reason))
            return
        self.send(uid, '✅ 已清除服务端保存的账号凭据，后续需重新发送账号密码登录。')

    def _am_begin_cookie_refresh(self, uid):
        # 兼容旧按钮/旧告警的「刷新 Cookie」入口：统一改走代登录 + 2FA 流程，不再要求用户发送 Cookie。
        self._am_begin_unified_refresh(uid)

    def _am_unified_success_text(self, res):
        res = res if isinstance(res, dict) else {}
        wrapper_ok = self._am_as_bool(self._am_find_deep(res, ('wrapper_logged_in', 'logged_in')))
        alac_ok = self._am_as_bool(self._am_find_deep(res, ('alac_ready',)))
        cookie_valid = self._am_as_bool(self._am_find_deep(res, ('cookie_valid',)))
        cookie_synced = self._am_as_bool(self._am_find_deep(res, ('cookie_synced',)))
        if cookie_valid is True or cookie_synced is True:
            return '✅ 登录成功：ALAC/wrapper 与 Cookie 已统一刷新，均可用。'
        if cookie_valid is False or cookie_synced is False:
            backend_msg = self._am_backend_message(res)
            detail = ''
            if backend_msg and '单独更新 Cookie' not in backend_msg and '/am_auth' not in backend_msg:
                detail = '（' + self.esc(backend_msg[:120]) + '）'
            head = '⚠️ Wrapper 登录成功'
            if alac_ok is True:
                head += '，ALAC 已就绪'
            elif alac_ok is False or wrapper_ok is False:
                head += '，但 ALAC 尚未就绪'
            return head + '，Cookie 未同步' + detail + '。请稍后点击「🔐 刷新 ALAC 与 Cookie（2FA）」重试统一刷新。'
        return '✅ 登录成功：ALAC/wrapper 与 Cookie 已统一刷新。'

    def _am_handle_login_response(self, uid, res, fallback_sid=''):
        normalized, session_id, raw_phones, src = self._am_login_info(res)
        session_id = session_id or str(fallback_sid or '')
        if normalized == 'phone':
            phones = self._am_normalize_phones(raw_phones)
            if not phones:
                self._am_abort_flow(uid, call_cancel=True)
                self.send(uid, '❌ 未获取到可选手机号，请稍后重试。')
                return
            self._am_put_flow(uid, 'wrapper_phone', session_id=session_id, phones=phones)
            kb = [[{'text': p['label'], 'callback_data': f'acct:amauth:phone:{idx}'}] for idx, p in enumerate(phones)]
            kb.append([{'text': '❌ 取消', 'callback_data': 'acct:amauth:cancel'}])
            self.send(uid, '请选择验证手机号：', keyboard=kb)
        elif normalized in ('sms', 'two_factor'):
            if not session_id:
                self._am_abort_flow(uid, call_cancel=True)
                self.send(uid, '❌ 登录失败：未获取到登录会话，请稍后重试。')
                return
            self._am_put_flow(uid, 'wrapper_sms', session_id=session_id)
            backend_message = self._am_backend_message(res, src)
            if backend_message:
                self.send(uid, self.esc(backend_message))
            elif normalized == 'sms':
                self.send(uid, '短信验证码已发送，请直接回复 6 位验证码。')
            else:
                self.send(uid, 'Apple 已触发双重认证，请查看受信任设备弹窗或短信验证码，回复 6 位验证码。')
        elif normalized == 'authenticated':
            self._am_clear_flow(uid)
            self.send(uid, self._am_unified_success_text(res))
        else:
            reason_val = self._am_find_deep(res, ('error', 'message', 'reason', 'detail', 'description'))
            if reason_val is None and isinstance(src, dict) and any(k in src for k in ('error', 'message', 'reason', 'detail')):
                reason_val = src
            reason = self._am_reason(reason_val if reason_val is not None else (src if isinstance(src, dict) else res))
            self._am_abort_flow(uid, call_cancel=True)
            self.send(uid, '❌ 登录失败：' + self.esc(reason))

    def _am_submit_login(self, uid, email, password):
        try:
            res = self._am_bridge().start_apple_music_wrapper_login(email, password, prefer_sms=True)
        except Exception as exc:
            self._am_abort_flow(uid, call_cancel=True)
            self.send(uid, '❌ 登录失败：' + self.esc(self._am_reason(exc)))
            return
        self._am_handle_login_response(uid, res)

    def _am_verify_code(self, uid, flow, code):
        session_id = str(flow.get('session_id') or '')
        try:
            res = self._am_bridge().verify_apple_music_wrapper_login(session_id, code)
        except Exception as exc:
            self._am_abort_flow(uid, call_cancel=True)
            self.send(uid, '❌ 登录失败：' + self.esc(self._am_reason(exc)))
            return
        self._am_handle_login_response(uid, res, fallback_sid=session_id)

    @staticmethod
    def _am_format_subscription(value):
        if isinstance(value, bool):
            return '已订阅' if value else '未订阅'
        if isinstance(value, dict):
            for key in ('active', 'subscribed', 'is_subscribed', 'valid'):
                if key in value:
                    flag = AccountUI._am_as_bool(value.get(key))
                    if flag is not None:
                        return '已订阅' if flag else '未订阅'
            for key in ('status', 'state', 'plan', 'name', 'type'):
                if value.get(key) not in (None, ''):
                    return AccountUI._am_format_subscription(value.get(key))
            return ''
        text = str(value or '').strip()
        if not text:
            return ''
        low = text.lower()
        if low in ('active', 'valid', 'true', 'yes', 'subscribed', 'apple_music', 'apple music', 'ok'):
            return '已订阅'
        if low in ('inactive', 'invalid', 'false', 'no', 'expired', 'none', 'unsubscribed'):
            return '未订阅'
        return text[:40]

    def _am_refresh_cookie_content(self, uid, content):
        try:
            res = self._am_bridge().refresh_apple_music_cookies(str(content or ''), fmt='auto')
        except Exception as exc:
            self._am_abort_flow(uid, call_cancel=True)
            self.send(uid, '❌ Cookie 更新失败：' + self.esc(self._am_reason(exc)))
            return
        self._am_clear_flow(uid)
        res = res if isinstance(res, dict) else {}
        state_txt = str(self._am_find_deep(res, ('state', 'status')) or '').strip().lower()
        valid = self._am_as_bool(self._am_find_deep(res, ('valid', 'is_valid', 'cookie_valid')))
        if (res.get('ok') is False or res.get('success') is False
                or valid is False
                or state_txt in ('failed', 'error', 'invalid', 'expired')):
            reason_val = self._am_find_deep(res, ('error', 'message', 'reason', 'detail', 'description'))
            reason = self._am_reason(reason_val) if reason_val is not None else '请检查 Cookie 是否完整有效'
            self.send(uid, '❌ Cookie 更新失败：' + self.esc(reason))
            return
        region = self._am_find_deep(res, ('storefront', 'region', 'area', 'country', 'zone', 'sf'))
        sub = self._am_find_deep(res, (
            'subscription_status', 'subscription_active', 'has_subscription', 'is_subscribed',
            'subscribed', 'subscription', 'plan',
        ))
        parts = []
        if region not in (None, '', [], {}):
            region_text = region.get('storefront') or region.get('region') or region.get('code') if isinstance(region, dict) else region
            if region_text:
                parts.append('区服：' + self.esc(region_text))
        sub_text = self._am_format_subscription(sub) if sub is not None else ''
        if sub_text:
            parts.append('订阅：' + self.esc(sub_text))
        text = '✅ Cookie 已更新' + ('（' + '，'.join(parts) + '）' if parts else '')
        self.send(uid, text)

    @staticmethod
    def _am_looks_cookie_document(doc):
        name = str((doc or {}).get('file_name') or (doc or {}).get('name') or '').lower()
        if 'cookie' in name:
            return True
        if 'music.apple.com' in name and (name.endswith('.json') or name.endswith('.txt')):
            return True
        return False

    @staticmethod
    def _am_looks_cookie_text(raw):
        text = str(raw or '')
        if len(text) < 12:
            return False
        low = text.lower()
        if 'music.apple.com' in low:
            return True
        if '# netscape http cookie file' in low:
            return True
        if '"cookies"' in low and (text.lstrip().startswith(('{', '['))):
            return True
        if re.search(r'(?m)^[^\t\r\n]+\t(?:TRUE|FALSE)\t', text):
            return True
        return False

    def _am_upload_apk_document(self, uid, msg, doc):
        filename = str(doc.get('file_name') or doc.get('name') or 'wrapper.apk')
        try:
            data = self._am_read_document_bytes(msg, doc)
        except Exception as exc:
            self.send(uid, '❌ APK 上传失败：' + self.esc(self._am_reason(exc)))
            return
        if not data:
            self.send(uid, '❌ APK 文件为空，请重新发送。')
            return
        self.send(uid, '⏳ 正在上传 APK…')
        try:
            res = self._am_bridge().upload_apple_music_wrapper_apk(filename, data)
        except Exception as exc:
            self.send(uid, '❌ APK 上传失败：' + self.esc(self._am_reason(exc)))
            return
        if isinstance(res, dict) and res.get('ok') is False:
            self.send(uid, '❌ APK 上传失败：' + self.esc(self._am_reason(res)))
            return
        self.send(uid, '✅ APK 已上传。')

    def _am_parse_credentials(self, entered):
        text = str(entered or '').strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        email = ''
        password = ''
        if len(lines) >= 2:
            email = lines[0]
            password = lines[1]
        else:
            m = re.match(r'^\s*(\S+@\S+)\s+(.+)$', text, re.S)
            if m:
                email, password = m.group(1).strip(), m.group(2).strip()
            else:
                email = text.split()[0] if text else ''
        email_ok = bool(re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', email or ''))
        return email if email_ok else '', password

    def _handle_am_flow_message(self, uid, msg, entered, raw, flow, doc=None):
        step = flow.get('step')
        if step == 'cookie':
            # 旧版本遗留的 Cookie 流程状态：直接迁移为代登录 + 2FA 统一刷新。
            self._delete_sensitive_message(uid, msg)
            self._am_begin_unified_refresh(uid)
            return True
        if step in ('wrapper_credentials', 'wrapper_password'):
            if doc:
                self._delete_sensitive_message(uid, msg)
                self.send(uid, '请发送 Apple ID 邮箱与密码文本，或 /cancel 取消。')
                return True
            if not raw:
                return True
            self._delete_sensitive_message(uid, msg)
            if step == 'wrapper_credentials':
                email, password = self._am_parse_credentials(entered)
                if not email:
                    self.send(uid, '格式不正确，请发送 Apple ID 邮箱与密码（两行或空格分隔），也可先发邮箱再发密码。')
                    return True
                if not password:
                    self._am_put_flow(uid, 'wrapper_password', email=email)
                    self.send(uid, '请输入 Apple ID 密码。')
                    return True
                self._am_submit_login(uid, email, password)
                return True
            email = str(flow.get('email') or '')
            password = entered.strip()
            if not email:
                self._am_put_flow(uid, 'wrapper_credentials')
                self.send(uid, '请重新发送 Apple ID 邮箱与密码。')
                return True
            if not password:
                self.send(uid, '请输入 Apple ID 密码。')
                return True
            self._am_submit_login(uid, email, password)
            return True
        if step == 'wrapper_sms':
            if doc:
                self._delete_sensitive_message(uid, msg)
                self.send(uid, '请输入 6 位数字验证码，或 /cancel 取消。')
                return True
            if not raw:
                return True
            self._delete_sensitive_message(uid, msg)
            code = raw.strip()
            if not re.fullmatch(r'\d{6}', code):
                self.send(uid, '请输入 6 位数字验证码。')
                return True
            self._am_verify_code(uid, flow, code)
            return True
        if step == 'wrapper_phone':
            if doc:
                self._delete_sensitive_message(uid, msg)
                self.send(uid, '请点击上方按钮选择手机号，或 /cancel 取消。')
                return True
            if raw:
                if re.fullmatch(r'\d{6}', raw.strip()):
                    self._delete_sensitive_message(uid, msg)
                self.send(uid, '请点击上方按钮选择手机号，或 /cancel 取消。')
                return True
            return True
        return False

    def _handle_am_callback(self, uid, action, cq, chat):
        prefix = 'amauth:' if action.startswith('amauth:') else 'am_auth:'
        rest = action[len(prefix):]
        if rest in ('saved', 'login_saved', 'saved_login', '2fa'):
            self._am_begin_saved_wrapper_login(uid)
            return True
        if rest in ('login', 'wrapper_login', 'wrapper', 'replace', 'change_credentials'):
            self._am_begin_wrapper_login(uid)
            return True
        if rest in ('clear_saved', 'clear_credentials', 'delete_saved'):
            self._am_clear_saved_credentials(uid)
            return True
        if rest in ('cookie', 'refresh_cookie', 'refresh', 'refresh_auth', 'unified'):
            self._am_begin_unified_refresh(uid)
            return True
        if rest in ('status', 'check', 'refresh_status'):
            self._am_abort_flow(uid, call_cancel=True)
            self.render_am_auth_status(uid)
            return True
        if rest in ('cancel', 'cancel_all'):
            self._am_abort_flow(uid, notify=True, call_cancel=True)
            return True
        if rest.startswith('phone:'):
            idx_text = rest.split(':', 1)[1]
            had_flow = self._am_has_flow(uid)
            flow = self._am_active_flow(uid) if had_flow else None
            if had_flow and not flow:
                return True
            if not flow or flow.get('step') != 'wrapper_phone':
                self.send(uid, '该按钮已失效，请重新 /am_auth。')
                return True
            phones = flow.get('phones') or []
            try:
                idx = int(idx_text)
            except (TypeError, ValueError):
                idx = -1
            if not (0 <= idx < len(phones)):
                self.send(uid, '该手机号选项已失效，请重新 /am_auth。')
                return True
            session_id = str(flow.get('session_id') or '')
            phone_id = str(phones[idx].get('id') or '')
            try:
                res = self._am_bridge().select_apple_music_wrapper_phone(session_id, phone_id)
            except Exception as exc:
                self._am_abort_flow(uid, call_cancel=True)
                self.send(uid, '❌ 登录失败：' + self.esc(self._am_reason(exc)))
                return True
            self._am_handle_login_response(uid, res, fallback_sid=session_id)
            return True
        self.send(uid, '该按钮已失效，请重新 /am_auth。')
        return True

    # ── 网易云音乐管理员扫码登录（/ncm_auth） ────────────────────────────
    _NCM_BUTTONS = [
        [
            {'text': '📱 扫码登录网易云', 'callback_data': 'acct:ncmauth:start'},
            {'text': '📋 粘贴 Cookie 导入', 'callback_data': 'acct:ncmauth:cookie'},
        ],
        [
            {'text': '📊 重新检测', 'callback_data': 'acct:ncmauth:status'},
            {'text': '❌ 取消', 'callback_data': 'acct:ncmauth:cancel'},
        ],
    ]
    _NCM_REJECT_BUTTONS = [[
        {'text': '🔄 重新扫码', 'callback_data': 'acct:ncmauth:start'},
        {'text': '📋 粘贴 Cookie 更新', 'callback_data': 'acct:ncmauth:cookie'},
    ]]
    _NCM_COOKIE_STEP = 'ncm_cookie'
    _NCM_REJECT_KEYWORDS = (
        '请切换其他登录方式', '切换其他登录方式', '升级新版本',
        '风控', '拒绝', '失效',
        'rejected', 'risk control', 'risk_control', 'forbidden', 'blocked',
    )

    def _ncm_bridge(self):
        return self._am_bridge()

    def _ncm_cancel_poll(self, uid, notify=False):
        with self._ncm_poll_lock:
            ev = self._ncm_poll_tokens.pop(int(uid), None)
        if ev is not None:
            ev.set()
        if notify:
            self.send(uid, '✅ 已取消网易云扫码登录。')
        return ev is not None

    @classmethod
    def _ncm_is_rejection_text(cls, text):
        low = str(text or '').lower()
        if not low:
            return False
        return any(word in low for word in cls._NCM_REJECT_KEYWORDS)

    def _ncm_poll_reason(self, res):
        val = self._ncm_extract_field(res, 'message', 'error', 'reason', 'detail', 'description', 'msg')
        if isinstance(val, (dict, list)):
            return ''
        return str(val or '').strip()

    def _ncm_send_rejected(self, uid, reason=''):
        reason_txt = ''
        if reason:
            reason_txt = self._am_reason(reason, fallback='') if isinstance(reason, dict) else self._am_reason(reason, fallback='')
        lines = ['❌ 网易云扫码登录被风控/明确拒绝，已停止轮询。']
        if reason_txt:
            lines.append('原因：' + self.esc(reason_txt))
        lines.append('请点击下方按钮重新扫码，或直接粘贴 Cookie 更新登录态。')
        self.send(uid, '\n'.join(lines), keyboard=self._NCM_REJECT_BUTTONS)

    def _ncm_reject_keyboard(self):
        return [[dict(btn) for btn in row] for row in self._NCM_REJECT_BUTTONS]

    def _ncm_has_cookie_flow(self, uid):
        flow = self.state.get('flow:' + str(uid), allow_expired=True)
        return isinstance(flow, dict) and flow.get('step') == self._NCM_COOKIE_STEP

    def _ncm_cookie_flow(self, uid):
        flow = self.state.get('flow:' + str(uid), allow_expired=True)
        if isinstance(flow, dict) and flow.get('step') == self._NCM_COOKIE_STEP:
            return flow
        return None

    def _ncm_clear_cookie_flow(self, uid):
        if self._ncm_has_cookie_flow(uid):
            self.clear(uid, tombstone=False)

    def _ncm_begin_cookie_input(self, uid):
        self._ncm_cancel_poll(uid, notify=False)
        self._am_abort_flow(uid, call_cancel=True)
        self._clear_merge_session(uid)
        self.clear(uid, tombstone=False)
        self.flow(uid, self._NCM_COOKIE_STEP)
        self.send(
            uid,
            '📋 <b>粘贴 Cookie 更新网易云</b>\n'
            '请直接发送 Cookie-Editor 导出的网易云 Cookie JSON 文本，或上传 .json / .txt 文件。\n'
            '收到后我会立即删除含 Cookie 的消息，仅用于保存到 MusicOps，绝不记录或回显内容。\n\n'
            '/cancel 可取消。',
            keyboard=[[{'text': '❌ 取消', 'callback_data': 'acct:ncmauth:cancel'}]],
        )

    @staticmethod
    def _ncm_normalize_cookie_payload(text):
        raw = str(text or '').lstrip('\ufeff').strip()
        if not raw:
            raise ValueError('Cookie 内容为空')
        candidate = raw
        # 兼容 Cookie-Editor 可能带上的站点标签前缀，如 "music.163.com: [...]"
        m = re.match(r'^[A-Za-z0-9_.\-]+\s*:\s*(\[.*\])\s*$', raw, re.S)
        if m:
            candidate = m.group(1)
        try:
            parsed = json.loads(candidate)
        except Exception:
            raise ValueError('Cookie 需为 Cookie-Editor 导出的 JSON 数组') from None
        if isinstance(parsed, dict) and isinstance(parsed.get('cookies'), list):
            parsed = parsed['cookies']
            candidate = json.dumps(parsed, ensure_ascii=False)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError('Cookie JSON 不能为空，请重新导出完整 Cookie')
        for item in parsed:
            if not isinstance(item, dict) or not str(item.get('name') or '').strip():
                raise ValueError('Cookie JSON 条目格式不正确')
        return candidate.strip()

    @staticmethod
    def _ncm_redact(text, cookie_text=''):
        out = str(text or '')
        secret = str(cookie_text or '').strip()
        if not out or not secret:
            return out
        out = out.replace(secret, '***')
        for m in re.finditer(r'"value"\s*:\s*"([^"]{4,})"', secret):
            val = m.group(1)
            if val:
                out = out.replace(val, '***')
        return out

    def _ncm_mark_recovered(self, uid):
        act = getattr(self, 'activity', None)
        if act is None:
            try:
                from activity import Activity as _Activity
            except Exception:
                try:
                    from integrations.activity import Activity as _Activity
                except Exception:
                    _Activity = None
            if _Activity is not None:
                state_dir = os.environ.get('STATE_DIR', '').strip() or '/opt/navidrome-plex/state'
                try:
                    if Path(state_dir).is_dir():
                        act = _Activity({'state_dir': state_dir})
                except Exception:
                    act = None
        if act is not None:
            try:
                act.recovered('netease-cookie', '网易云音乐登录 Cookie 已更新并恢复正常。', notify=False)
            except Exception:
                pass
        # 容器内无宿主 state_dir 时，交由账号服务进程清理宿主 activity.sqlite 告警状态
        try:
            self.client.call(uid, 'netease_recovered')
        except Exception:
            pass

    def _handle_ncm_cookie_message(self, uid, msg, entered, raw, doc=None):
        # 先立即撤回管理员含 Cookie 的消息，再解析与保存；全程不记录/回显 Cookie 内容。
        self._delete_sensitive_message(uid, msg)
        if doc:
            name = str(doc.get('file_name') or doc.get('name') or '').lower()
            if not name.endswith(('.json', '.txt')):
                self.send(uid, '仅支持上传 .json 或 .txt 格式的 Cookie 文件，请重新上传，或 /cancel 取消。')
                return True
            try:
                content = self._am_read_document_text(msg, doc)
            except Exception as exc:
                LOG.warning('读取网易云 Cookie 文件失败 uid=%s: %s', uid, type(exc).__name__)
                self.send(uid, '❌ 读取 Cookie 文件失败：' + self.esc(self._am_reason(exc)))
                return True
            cookie_text = str(content or '').lstrip('\ufeff').strip()
        else:
            if raw.startswith('/'):
                self.send(uid, '请直接粘贴 Cookie-Editor 导出的 JSON 文本，或发送 /cancel 取消。')
                return True
            cookie_text = str(entered or raw or '').lstrip('\ufeff').strip()
        try:
            cookie_json = self._ncm_normalize_cookie_payload(cookie_text)
        except ValueError as exc:
            self.send(uid, '❌ ' + self.esc(str(exc)) + '\n请重新粘贴 Cookie-Editor 导出的 JSON 数组，或 /cancel 取消。')
            return True
        self.clear(uid, tombstone=False)
        try:
            res = self._ncm_bridge().save_netease_cookie(cookie_json)
        except Exception as exc:
            reason = self._ncm_redact(self._am_reason(exc), cookie_json)
            LOG.warning('保存网易云 Cookie 失败 uid=%s: %s', uid, type(exc).__name__)
            self.send(uid, '❌ 网易云 Cookie 保存失败：' + self.esc(reason), keyboard=self._ncm_reject_keyboard())
            return True
        if isinstance(res, dict) and res.get('ok') is False:
            reason = self._ncm_redact(self._am_reason(res), cookie_json)
            self.send(uid, '❌ 网易云 Cookie 保存失败：' + self.esc(reason), keyboard=self._ncm_reject_keyboard())
            return True
        logged_raw = self._ncm_extract_field(res, 'logged_in', 'loggedIn', 'valid', 'authenticated')
        logged_in = self._am_as_bool(logged_raw)
        nickname = str(self._ncm_extract_field(res, 'nickname', 'user_name', 'username', 'account_name') or '').strip()
        vip_txt = self._ncm_format_vip(res)
        reason = self._ncm_redact(str(self._ncm_extract_field(res, 'error', 'reason', 'message', 'detail') or '').strip(), cookie_json)
        parts = [p for p in (nickname, vip_txt) if p]
        detail = f'（{" · ".join(self.esc(p) for p in parts)}）' if parts else ''
        if logged_in is False:
            suffix = f'：{self.esc(reason[:160])}' if reason else ''
            self.send(
                uid,
                f'❌ 网易云 Cookie 已提交，但登录验证未通过{suffix}\n请确认 Cookie 完整有效后重试。',
                keyboard=self._ncm_reject_keyboard(),
            )
            return True
        if logged_in is True:
            self.send(uid, f'✅ 网易云 Cookie 已更新，当前状态：已登录{detail}。')
        else:
            self.send(uid, f'✅ 网易云 Cookie 已更新{detail}。')
        self._ncm_mark_recovered(uid)
        return True

    @staticmethod
    def _ncm_format_vip(res):
        if not isinstance(res, dict):
            return ''
        sources = [res]
        for nest in ('data', 'result', 'account', 'profile'):
            val = res.get(nest)
            if isinstance(val, dict):
                sources.append(val)
        vip_label = ''
        for src in sources:
            for key in ('vip_level', 'vip_name', 'vip_label', 'vip_type', 'vipType', 'vip'):
                val = src.get(key)
                if val is None or val == '':
                    continue
                if isinstance(val, bool):
                    return 'VIP' if val else '非 VIP'
                if isinstance(val, int):
                    if val <= 0:
                        return '非 VIP'
                    return '黑胶 VIP' if val == 11 else f'VIP({val})'
                text = str(val).strip()
                if text:
                    if text.isdigit():
                        num = int(text)
                        if num <= 0:
                            return '非 VIP'
                        return '黑胶 VIP' if num == 11 else f'VIP({num})'
                    vip_label = text
                    break
            if vip_label:
                break
        return vip_label

    @staticmethod
    def _ncm_extract_field(res, *keys):
        if not isinstance(res, dict):
            return None
        sources = [res]
        for nest in ('data', 'result', 'account', 'profile'):
            val = res.get(nest)
            if isinstance(val, dict):
                sources.append(val)
        for src in sources:
            for key in keys:
                if key in src and src[key] not in (None, ''):
                    return src[key]
        return None

    def _ncm_status_text(self, res):
        logged_raw = self._ncm_extract_field(res, 'logged_in', 'loggedIn', 'valid', 'authenticated')
        logged_in = self._am_as_bool(logged_raw)
        nickname = str(self._ncm_extract_field(res, 'nickname', 'user_name', 'username', 'account_name') or '').strip()
        vip_txt = self._ncm_format_vip(res)
        reason = str(self._ncm_extract_field(res, 'error', 'reason', 'message') or '').strip()
        lines = ['🎧 <b>网易云音乐登录状态</b>']
        if logged_in is True:
            info_parts = []
            if nickname:
                info_parts.append(self.esc(nickname))
            if vip_txt:
                info_parts.append(self.esc(vip_txt))
            suffix = f'（{" · ".join(info_parts)}）' if info_parts else ''
            lines.append(f'✅ 当前状态：已登录{suffix}')
            lines.append('\n如需更换账号或刷新同机独立会话，可点击下方按钮重新扫码登录。')
        elif logged_in is False:
            lines.append('❌ 当前状态：已失效 / 未登录')
            if reason:
                lines.append(f'原因：{self.esc(reason[:160])}')
            lines.append('\n点击下方按钮在服务器本机生成独立扫码会话，使用手机网易云 App 扫码即可一键刷新；若扫码被风控拦截，可点击「📋 粘贴 Cookie 导入」。')
        else:
            lines.append('⚠️ 当前状态：未知')
            if reason:
                lines.append(f'说明：{self.esc(reason[:160])}')
            lines.append('\n可点击下方按钮扫码登录网易云。')
        return '\n'.join(lines)

    def render_ncm_auth_status(self, uid):
        try:
            res = self._ncm_bridge().get_netease_cookie_status()
        except Exception as exc:
            self.send(uid, '❌ 获取网易云状态失败：' + self.esc(self._am_reason(exc)), keyboard=self._NCM_BUTTONS)
            return None
        self.send(uid, self._ncm_status_text(res), keyboard=self._NCM_BUTTONS)
        return res

    def _ncm_start_qr_login(self, uid):
        self._ncm_cancel_poll(uid, notify=False)
        retry_kb = [[{'text': '🔄 重新生成二维码', 'callback_data': 'acct:ncmauth:start'}]]
        try:
            res = self._ncm_bridge().start_netease_qr_login()
        except Exception as exc:
            self.send(uid, '❌ 发起网易云扫码登录失败：' + self.esc(self._am_reason(exc)), keyboard=retry_kb)
            return False
        if not isinstance(res, dict) or res.get('ok') is False:
            self.send(uid, '❌ 发起网易云扫码登录失败：' + self.esc(self._am_reason(res)), keyboard=retry_kb)
            return False
        key = str(self._ncm_extract_field(res, 'key', 'unikey', 'qr_key') or '').strip()
        qr_url = str(self._ncm_extract_field(res, 'qr_url', 'qrurl', 'url') or '').strip()
        if not key or not qr_url:
            self.send(uid, '❌ 后端未返回有效的扫码 key 或二维码链接，请确认 MusicOps 已升级。', keyboard=retry_kb)
            return False
        try:
            png_bytes = generate_qr_png(qr_url)
        except Exception as exc:
            self.send(uid, '❌ 本地生成二维码图片失败：' + self.esc(str(exc)), keyboard=retry_kb)
            return False

        caption = (
            '📱 <b>网易云音乐扫码登录</b>\n'
            '请使用手机网易云音乐 App 扫描上方二维码并确认登录（3 分钟内有效）。\n\n'
            f'扫码链接：<code>{self.esc(qr_url)}</code>'
        )
        photo_kb = {'inline_keyboard': [[{'text': '❌ 取消扫码', 'callback_data': 'acct:ncmauth:cancel'}]]}
        try:
            tg_res = self.tg(
                'sendPhoto',
                chat_id=uid,
                photo=png_bytes,
                filename='ncm_qr.png',
                caption=caption,
                parse_mode='HTML',
                reply_markup=photo_kb,
            )
        except Exception as exc:
            LOG.warning('发送网易云扫码图片异常 uid=%s: %s', uid, type(exc).__name__)
            tg_res = {'ok': False, 'description': 'sendPhoto failed'}
        if not isinstance(tg_res, dict) or tg_res.get('ok') is not True:
            self.send(
                uid,
                '⚠️ 二维码图片发送失败，请稍后重试或复制下方链接生成二维码扫码：\n'
                f'<code>{self.esc(qr_url)}</code>',
                keyboard=retry_kb,
            )
            return False

        stop_ev = threading.Event()
        with self._ncm_poll_lock:
            prev = self._ncm_poll_tokens.get(int(uid))
            if prev is not None:
                prev.set()
            self._ncm_poll_tokens[int(uid)] = stop_ev

        def _poll_worker(target_uid=int(uid), qr_key=key, ev=stop_ev):
            deadline = time.monotonic() + float(self._NCM_POLL_TIMEOUT)
            scanned_notified = False
            consecutive_errors = 0
            try:
                while not ev.is_set():
                    if ev.wait(float(self._NCM_POLL_INTERVAL)):
                        return
                    if ev.is_set():
                        return
                    if time.monotonic() >= deadline:
                        self.send(
                            target_uid,
                            '⏰ 二维码已超时失效，请重新生成二维码扫码登录。',
                            keyboard=retry_kb,
                        )
                        return
                    try:
                        poll_res = self._ncm_bridge().poll_netease_qr_login(qr_key)
                        consecutive_errors = 0
                    except Exception as exc:
                        err_text = self._am_reason(exc, fallback='')
                        if self._ncm_is_rejection_text(err_text) or self._ncm_is_rejection_text(str(exc or '')):
                            LOG.warning('网易云扫码登录被明确拒绝，停止轮询 uid=%s: %s', target_uid, err_text[:160])
                            self._ncm_send_rejected(target_uid, err_text)
                            return
                        consecutive_errors += 1
                        LOG.warning('轮询网易云扫码状态失败 uid=%s (%d): %s', target_uid, consecutive_errors, exc)
                        if consecutive_errors >= 5:
                            self.send(
                                target_uid,
                                '❌ 轮询网易云扫码状态连续失败：' + self.esc(self._am_reason(exc)),
                                keyboard=retry_kb,
                            )
                            return
                        continue
                    if ev.is_set():
                        return
                    status_str = str(self._ncm_extract_field(poll_res, 'status', 'state') or '').strip().lower()
                    code_val = self._ncm_extract_field(poll_res, 'code', 'status_code')
                    try:
                        code_num = int(code_val) if code_val is not None else None
                    except (TypeError, ValueError):
                        code_num = None
                    poll_reason = self._ncm_poll_reason(poll_res)
                    if status_str in ('rejected', 'blocked', 'forbidden', 'denied', 'risk', 'risk_control'):
                        LOG.warning('网易云扫码登录被明确拒绝 status=%s uid=%s: %s', status_str, target_uid, poll_reason[:160])
                        self._ncm_send_rejected(target_uid, poll_reason or '网易云风控拒绝，请切换其他登录方式')
                        return
                    if status_str not in ('expired', 'timeout', 'invalid', 'cancelled', 'canceled') and any(
                        word in poll_reason for word in ('请切换其他登录方式', '切换其他登录方式', '升级新版本', '风控', '拒绝')
                    ):
                        LOG.warning('网易云扫码登录轮询返回明确拒绝 uid=%s: %s', target_uid, poll_reason[:160])
                        self._ncm_send_rejected(target_uid, poll_reason)
                        return
                    if code_num == 802 or status_str in ('scanned', 'confirming', 'awaiting_confirm'):
                        if not scanned_notified:
                            scanned_notified = True
                            self.send(target_uid, '📱 已扫码，请在手机网易云 App 点击确认登录')
                        continue
                    if code_num == 803 or status_str in ('authorized', 'success', 'ok', 'logged_in', 'authenticated', 'confirmed'):
                        logged_raw = self._ncm_extract_field(poll_res, 'logged_in', 'loggedIn', 'valid', 'authenticated')
                        logged_in = self._am_as_bool(logged_raw)
                        if logged_in is False:
                            reason = str(self._ncm_extract_field(poll_res, 'error', 'reason', 'message', 'detail') or '').strip()
                            suffix = f'：{self.esc(reason[:160])}' if reason else ''
                            self.send(
                                target_uid,
                                f'❌ 网易云扫码已确认，但会话复核未通过{suffix}\n请改用粘贴 Cookie 方式完成登录。',
                                keyboard=self._ncm_reject_keyboard(),
                            )
                            return
                        nick = str(self._ncm_extract_field(poll_res, 'nickname', 'user_name', 'username', 'account_name') or '').strip()
                        vip = self._ncm_format_vip(poll_res)
                        parts = [p for p in (nick, vip) if p]
                        who = ' / '.join(self.esc(p) for p in parts)
                        detail = f'（{who}）' if who else ''
                        self.send(target_uid, f'✅ 网易云登录成功{detail}，已自动保存同机独立会话至 MusicOps')
                        self._ncm_mark_recovered(target_uid)
                        return
                    if code_num == 800 or status_str in ('expired', 'timeout', 'invalid', 'cancelled', 'canceled', 'failed'):
                        self.send(
                            target_uid,
                            '⏰ 网易云登录二维码已过期，请重新生成二维码。',
                            keyboard=retry_kb,
                        )
                        return
                    # 801 / waiting / pending -> continue polling
            finally:
                with self._ncm_poll_lock:
                    if self._ncm_poll_tokens.get(target_uid) is ev:
                        self._ncm_poll_tokens.pop(target_uid, None)

        threading.Thread(target=_poll_worker, daemon=True).start()
        return True

    def _handle_ncm_callback(self, uid, action, cq, chat):
        prefix = 'ncmauth:' if action.startswith('ncmauth:') else 'ncm_auth:'
        rest = action[len(prefix):]
        if rest in ('status', 'check', 'refresh_status'):
            self.render_ncm_auth_status(uid)
            return True
        if rest in ('start', 'qr', 'retry', 'login'):
            self._ncm_start_qr_login(uid)
            return True
        if rest in ('cookie', 'cookie_json', 'paste', 'cookie_import'):
            self._ncm_begin_cookie_input(uid)
            return True
        if rest in ('cancel', 'cancel_all'):
            had_cookie = self._ncm_has_cookie_flow(uid)
            if had_cookie:
                self.clear(uid, tombstone=False)
            self._ncm_cancel_poll(uid, notify=not had_cookie)
            if had_cookie:
                self.send(uid, '✅ 已取消网易云 Cookie 粘贴。')
            return True
        self.send(uid, '该按钮已失效，请重新 /ncm_auth。')
        return True

    # ── Qobuz 管理员快捷登录与巡检校验（/qobuz_auth） ───────────────────
    _QOBUZ_BUTTONS = [
        [{'text': '🔑 更新 Qobuz Token', 'callback_data': 'acct:qobuzauth:paste'}],
        [
            {'text': '📊 立即检测', 'callback_data': 'acct:qobuzauth:test'},
            {'text': '❌ 取消', 'callback_data': 'acct:qobuzauth:cancel'},
        ],
    ]

    def _qobuz_has_flow(self, uid):
        flow = self.state.get('flow:' + str(uid), allow_expired=True)
        return isinstance(flow, dict) and flow.get('step') == 'qobuz_token'

    def _qobuz_begin_token_input(self, uid):
        self.flow(uid, 'qobuz_token', until=time.time() + 300)
        self.send(
            uid,
            '🎼 <b>请粘贴 Qobuz user_auth_token</b>\n'
            '可直接粘贴 <code>user_auth_token</code>（或 <code>user_auth_token user_id</code>）。\n'
            '收到后会立即撤回你的消息，绝不记录明文，并自动保存校验。\n'
            '（5 分钟内有效，发送 /cancel 取消）',
            keyboard=[[{'text': '❌ 取消', 'callback_data': 'acct:qobuzauth:cancel'}]],
        )

    def render_qobuz_auth_status(self, uid):
        try:
            st = self._am_bridge().qobuz_settings_status()
        except Exception as exc:
            self.send(uid, '❌ 查询 Qobuz 状态失败：' + self.esc(self._am_reason(exc)),
                      keyboard=self._QOBUZ_BUTTONS)
            return None
        enabled = bool(st.get('enabled'))
        saved = bool(st.get('saved'))
        has_token = bool(st.get('has_token'))
        user_id = str(st.get('user_id') or '').strip()
        lines = [
            '🎼 <b>Qobuz 登录凭据状态</b>',
            f'• 启用状态：{"✅ 已启用" if enabled else "⏸ 未启用"}',
            f'• 凭据状态：{"✅ 已保存" + ("（Token）" if has_token else "") if saved else "⚠️ 未配置"}',
        ]
        if user_id:
            lines.append(f'• User ID：<code>{self.esc(user_id)}</code>')
        lines.append('\n快捷更新：直接发送 <code>/qobuz_auth 你的Token</code>（会立即撤回消息），或点击下方按钮交互粘贴。')
        self.send(uid, '\n'.join(lines), keyboard=self._QOBUZ_BUTTONS)
        return st

    def _qobuz_save_and_verify(self, uid, raw_text):
        parts = str(raw_text or '').strip().split()
        if not parts:
            self.send(uid, '⚠️ 未识别到有效的 Qobuz Token，请重新 /qobuz_auth。')
            return
        token = parts[0].strip().strip('"').strip("'")
        user_id = ''
        for extra in parts[1:]:
            if '=' in extra:
                k, v = extra.split('=', 1)
                if k.strip().lower() in ('user_id', 'uid'):
                    user_id = v.strip().strip('"').strip("'")
            elif not user_id and extra.isdigit():
                user_id = extra
        if not token or len(token) < 8:
            self.send(uid, '⚠️ Token 长度异常，请确认后重新 /qobuz_auth。')
            return
        bridge = self._am_bridge()
        try:
            bridge.qobuz_settings_save(token, user_id=user_id, enabled=True)
        except Exception as exc:
            self.send(uid, '❌ 保存 Qobuz Token 失败：' + self.esc(self._am_reason(exc)),
                      keyboard=self._QOBUZ_BUTTONS)
            return
        try:
            res = bridge.qobuz_settings_test()
        except Exception as exc:
            self.send(uid, '⚠️ Qobuz Token 已保存，但立即校验时服务异常：' + self.esc(self._am_reason(exc)),
                      keyboard=self._QOBUZ_BUTTONS)
            return
        if isinstance(res, dict) and res.get('ok'):
            qualities = []
            if res.get('hires'):
                qualities.append('Hi-Res')
            if res.get('lossless'):
                qualities.append('无损 FLAC')
            q_txt = ' / '.join(qualities) if qualities else '已通过'
            uid_txt = str(res.get('user_id') or user_id or '').strip()
            extra_line = f'\n• User ID：<code>{self.esc(uid_txt)}</code>' if uid_txt else ''
            self.send(
                uid,
                f'✅ <b>Qobuz Token 已更新并校验通过</b>\n• 权限：{self.esc(q_txt)}{extra_line}',
                keyboard=self._QOBUZ_BUTTONS,
            )
            return
        reason = self._am_reason(res, fallback=f'HTTP {res.get("http_status") or "error"}' if isinstance(res, dict) else '校验失败')
        self.send(
            uid,
            '⚠️ <b>Qobuz Token 已保存，但校验未通过</b>\n'
            f'• 原因：{self.esc(reason)}\n请确认 Token 是否有效后重试。',
            keyboard=self._QOBUZ_BUTTONS,
        )

    def _handle_qobuz_callback(self, uid, action, cq, chat):
        prefix = 'qobuzauth:' if action.startswith('qobuzauth:') else 'qobuz_auth:'
        sub = action[len(prefix):]
        if sub == 'status':
            self.render_qobuz_auth_status(uid)
            return True
        if sub == 'paste':
            self._qobuz_begin_token_input(uid)
            return True
        if sub == 'test':
            try:
                res = self._am_bridge().qobuz_settings_test()
            except Exception as exc:
                self.send(uid, '❌ 检测 Qobuz 登录态失败：' + self.esc(self._am_reason(exc)),
                          keyboard=self._QOBUZ_BUTTONS)
                return True
            if isinstance(res, dict) and res.get('ok'):
                qualities = []
                if res.get('hires'):
                    qualities.append('Hi-Res')
                if res.get('lossless'):
                    qualities.append('无损 FLAC')
                self.send(uid, '✅ Qobuz 登录态正常（' + self.esc(' / '.join(qualities) or '可用') + '）。',
                          keyboard=self._QOBUZ_BUTTONS)
            else:
                reason = self._am_reason(res, fallback='认证已失效')
                self.send(uid, '❌ Qobuz 登录态校验失败：' + self.esc(reason),
                          keyboard=self._QOBUZ_BUTTONS)
            return True
        if sub == 'cancel':
            if self._qobuz_has_flow(uid):
                self.clear(uid, tombstone=False)
            self.send(uid, '已取消 Qobuz Token 更新操作。')
            return True
        self.send(uid, '该按钮已失效，请重新 /qobuz_auth。')
        return True

    def clear(self, uid, tombstone=True):
        self._pop_password(uid)
        key = 'flow:' + str(uid)
        prev = self.state.get(key, allow_expired=True)
        prev_step = prev.get('step', '') if isinstance(prev, dict) else ''
        if tombstone and prev_step in ('login_password', 'signup_password', 'signup_confirm'):
            # 仅密码/确认步骤取消后保留短期 tombstone：迟到的密码或确认消息只被消费一次并删除，
            # 不会当成点歌查询；普通输入步骤取消后直接清理，避免误吞后续点歌消息。
            self.state.put(key, {'step': 'closed', 'prev_step': prev_step, 'until': time.time() + 120}, ttl=120)
        else:
            self.state.remove(key)
    def flow(self, uid, step, **data):
        self._pop_password(uid)
        if self._am_has_flow(uid):
            self._am_abort_flow(uid, call_cancel=True)
        self.state.put('flow:'+str(uid), {'step':step,'until':time.time()+900,**data}, ttl=900)
    def _submit_signup(self, uid, username, password):
        submit_key='signup-submit:'+str(uid)
        if not self.state.claim_once(submit_key, ttl=180):
            self.send(uid, '⏳ 正在创建账号，请勿重复提交；完成后会自动返回结果。')
            return {'ok': False, 'code': 'in_progress', 'message': '正在创建账号，请稍候。'}
        try:
            self.state.put('flow:'+str(uid), {'step':'signup_submitting','username':username,'until':time.time()+900}, ttl=900)
            result = self.client.call(uid, 'signup', username=username, password=password)
            if result.get('ok'):
                self._pop_password(uid)
                self.clear(uid, tombstone=False)
                self.render_status(uid, result)
                return result
            if str(result.get('code') or '').lower() == 'already_bound':
                status = self.client.call(uid, 'status')
                if status.get('ok') and (status.get('navi') or {}).get('bound'):
                    self._pop_password(uid)
                    self.clear(uid, tombstone=False)
                    self.render_status(uid, status)
                    return status
            if _is_transient_result(result) and password:
                flow = self.state.get('flow:' + str(uid), allow_expired=True)
                if not isinstance(flow, dict):
                    flow = {}
                flow.update(step='signup_confirm', username=username, until=time.time() + 900)
                self.state.put('flow:' + str(uid), flow, ttl=900)
                self._set_password(uid, password)
                self.send(uid, self.esc(_friendly_error_text(result)) +
                          '\n\n本次注册暂未确认完成，可直接点击下方按钮重试，无需重新输入密码；也可 /status 查看是否已创建成功。',
                          keyboard=[[{'text': '🔄 重试注册', 'callback_data': 'acct:signup_retry'}],
                                    [{'text': '查看账号状态', 'callback_data': 'acct:status'},
                                     {'text': '取消', 'callback_data': 'acct:cancel'}]])
                return result
            self._pop_password(uid)
            self.flow(uid, 'signup_password', username=username)
            self.error(uid, result)
            return result
        except Exception:
            # 网络/解析异常也要恢复可重试状态，避免状态机卡在“提交中”。
            self.state.put('flow:'+str(uid), {'step':'signup_confirm','username':username,'until':time.time() + 900}, ttl=900)
            self._set_password(uid, password)
            self.send(uid, '注册请求暂未完成，可直接点击「重试注册」，无需重新输入密码；也可 /status 查看是否已创建成功。',
                      keyboard=[[{'text': '🔄 重试注册', 'callback_data': 'acct:signup_retry'}],
                                [{'text': '查看账号状态', 'callback_data': 'acct:status'},
                                 {'text': '取消', 'callback_data': 'acct:cancel'}]])
            return {'ok': False, 'code': 'temporary', 'message': '注册请求暂未完成，请稍后重试。'}
        finally:
            self.state.remove(submit_key)

    def _submit_login(self, uid, username, password):
        submit_key='login-submit:'+str(uid)
        if not self.state.claim_once(submit_key, ttl=120):
            self.send(uid, '⏳ 正在验证登录，请勿重复发送密码。')
            return {'ok': False, 'code': 'in_progress', 'message': '正在验证登录，请稍候。'}
        try:
            self.flow(uid, 'login_submitting', username=username)
            self.send(uid, '正在验证 Navidrome 登录…')
            result = self.client.call(uid, 'login', username=username, password=password)
            if result.get('ok'):
                self.clear(uid, tombstone=False)
                self.render_status(uid, result)
            elif _is_transient_result(result):
                self.flow(uid, 'login_password', username=username)
                self.send(uid, self.esc(_friendly_error_text(result)) +
                          '\n\n用户名已保留，请稍等几秒后直接重新发送密码重试；也可 /login navi 重新开始。')
            else:
                self.flow(uid, 'login_password', username=username)
                self.error(uid, result)
            return result
        except Exception:
            self.flow(uid, 'login_password', username=username)
            self.send(uid, '登录验证暂未完成，请稍后直接重新发送密码重试；也可 /login navi 重新开始。')
            return {'ok': False, 'code': 'temporary', 'message': '登录验证暂未完成，请稍后重试。'}
        finally:
            self.state.remove(submit_key)

    def start_navi(self, uid, signup):
        status = self.client.call(uid, 'status')
        if not status.get('ok'):return self.error(uid,status)
        if status.get('navi',{}).get('bound'):
            return self.render_status(uid, status)
        self.flow(uid, 'signup_username' if signup else 'login_username')
        prompt = ('<b>注册 Navidrome</b>\n请输入新用户名（3–32 位字母/数字/._-）。'
                  if signup else '<b>登录 Navidrome</b>\n请输入 Navidrome 用户名。')
        self.send(uid, prompt + '\n/cancel 取消。')
    def start_plex(self, uid):
        status = self.client.call(uid, 'status')
        if not status.get('ok'):return self.error(uid,status)
        if status.get('plex',{}).get('bound'): return self.render_status(uid, status)
        self.flow(uid, 'plex_email')
        self.send(uid, '<b>绑定 Plex</b>\n请输入你的 Plex 注册邮箱（需先在 plex.tv 注册，无需密码）。\n/cancel 取消。')
    def render_status(self, chat_id, result, message_id=None):
        if not result.get('ok'): return self.error(chat_id, result)
        n, p = result.get('navi',{}), result.get('plex',{})
        lines=['<b>账号状态</b>',
               ('✅ Navidrome：'+self.esc(n.get('username'))) if n.get('bound') else '⬜ Navidrome：未绑定',
               ('✅ Plex：'+self.esc(p.get('username'))) if p.get('bound') else '⬜ Plex：未绑定']
        if result.get('ready') and result.get('pair_pending'):
            lines.append('✅ 已就绪（同步建立中）。')
        elif result.get('ready'):
            lines.append('✅ 已就绪，可点歌与同步。')
        elif result.get('pair_error'):
            lines.append(self.esc(result['pair_error']))
        elif result.get('pair_pending'):
            lines.append('⏳ 正在建立同步，完成后自动通知。')
        else:
            lines.append('两端绑定完成后解锁点歌与同步。')
        if p.get('bound'):
            flow=self.state.get('flow:'+str(chat_id))
            if flow and flow.get('step','').startswith('plex_'):self.clear(chat_id, tombstone=False)
        kb = self.buttons(result, is_admin=self._is_admin(chat_id, result))
        if message_id:return self.tg('editMessageText',chat_id=chat_id,message_id=message_id,text='\n'.join(lines),parse_mode='HTML',reply_markup={'inline_keyboard':kb})
        return self.send(chat_id, '\n'.join(lines), keyboard=kb)
    def render_plex(self, uid, result, message_id=None):
        def reply(text,keyboard=None):
            if message_id:return self.tg('editMessageText',chat_id=uid,message_id=message_id,text=text,parse_mode='HTML',reply_markup={'inline_keyboard':keyboard or []})
            return self.send(uid,text,keyboard=keyboard)
        recovery=[[{'text':'重新检查状态','callback_data':'acct:plex_check'}],[{'text':'重开授权链接','callback_data':'acct:plex_restart'},{'text':'更改邮箱','callback_data':'acct:plex_email'}],[{'text':'取消','callback_data':'acct:cancel'}]]
        if not result.get('ok'):return reply(self.esc(result.get('message') or 'Plex 暂未响应，进度已保留，请重试。'),keyboard=recovery)
        phase=result.get('state')
        if phase=='accounts': return self.render_status(uid,result,message_id=message_id)
        if phase=='authorize_plex':
            self.flow(uid,'plex_authorize',email=result['email'],oauth_url=result['oauth_url'])
            return reply('<b>Plex 授权</b>：'+self.esc(result['email'])+'\n1. 点击下方链接登录 Plex 授权\n2. 完成后回来点「已授权，核对账号」',
                      keyboard=[[{'text':'打开 Plex 授权页','url':result['oauth_url']}],
                                [{'text':'已授权，核对账号','callback_data':'acct:plex_check'}],
                                [{'text':'重开链接','callback_data':'acct:plex_restart'},{'text':'改邮箱','callback_data':'acct:plex_email'}],
                                [{'text':'取消','callback_data':'acct:cancel'}]])
        elif phase=='authorization_pending':
            keyboard=[]
            if result.get('oauth_url'):keyboard.append([{'text':'打开 Plex 授权页','url':result['oauth_url']}])
            return reply(self.esc(result['message'])+'\n后台会自动检查。',keyboard=keyboard+recovery)
        elif phase=='invitation_check_pending':
            return reply(self.esc(result['message']),keyboard=[[{'text':'检查加入状态','callback_data':'acct:plex_check'}],[{'text':'重新确认邀请','callback_data':'acct:plex_confirm'}]])
        elif phase=='confirm_invitation':
            return reply('Plex 邮箱验证通过：<b>'+self.esc(result['email'])+'</b>\n确认发送音乐库邀请？',
                      keyboard=[[{'text':'确认发送邀请','callback_data':'acct:plex_confirm'},{'text':'取消','callback_data':'acct:cancel'}]])
        elif phase=='invitation_pending':
            prefix=('已有访问权限，等待刷新：' if result.get('access_already_granted') else ('访问权限已更新：' if result.get('updated_share') else ('邀请已发送至 ' if result.get('email_sent') else '待接收邀请：')))
            text=prefix+'<b>'+self.esc(result['email'])+'</b>\n请点击下方链接加入（或查收邮件），完成后点「已加入，检查绑定」。'
            return reply(text,keyboard=[[{'text':'加入 Plex 音乐库' if result.get('specific_join_url') else '前往接收邀请','url':result['join_url']}],
                                        [{'text':'已加入，检查绑定','callback_data':'acct:plex_check'}]])
    def start_direct_dl(self, uid, query=''):
        raw = (query or '').strip()
        self.clear(uid, tombstone=False)
        if not raw:
            self.flow(uid, 'direct_dl')
            self.send(uid, '⬇️ <b>Qobuz 无损直下</b>\n发送 <code>歌手 歌名</code> 即可直接下载无损文件（不入库）。\n/cancel 取消。')
            return
        self.handle_direct_dl_query(uid, raw, auto_single=True)

    def handle_direct_dl_query(self, uid, raw, auto_single=False):
        raw = (raw or '').strip()
        inflight_key = 'qdl-inflight:' + str(uid)
        cooldown_key = 'qdl-cooldown:' + str(uid)
        if self.state.get(cooldown_key):
            self.send(uid, '⏳ 上一条 Qobuz 检索还在处理中，请稍候再试。')
            return
        # 检索请求可能超过 3 秒：处理中 claim TTL 需大于 Client.call 超时（300s），结束后再转入短冷却。
        if not self.state.claim_once(inflight_key, ttl=330):
            self.send(uid, '⏳ 上一条 Qobuz 检索还在处理中，请稍候再试。')
            return
        try:
            self.send(uid, f'🔎 正在 Qobuz 检索「{self._preview(raw)}」无损音频…')
            res = self.client.call(uid, 'musicops_sub', op='qobuz_search', query=raw)
            if not res.get('ok'):
                self.error(uid, res); return
            items = res.get('items') or []
            if not items:
                self.send(uid, 'Qobuz 未找到可下载的曲目，请换个关键词重试。'); return
            if auto_single and len(items) == 1:
                it = items[0]
                track_id = str(it.get('id') or '')
                # Client.call 超时 300s：claim TTL 取 330s；无 track_id 时用稳定 sha1 避免 PYTHONHASHSEED 变化。
                fallback_id = hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]
                auto_key = 'qdl-auto:' + str(uid) + ':' + (track_id or fallback_id)
                if not self.state.claim_once(auto_key, ttl=330):
                    self.send(uid, '⏳ 该曲目直下已提交，请勿重复点击。')
                    return
                self.send(uid, f'⏳ 正在从 Qobuz 拉取无损文件：<b>{self.esc(it.get("artist",""))} - {self.esc(it.get("title",""))}</b>，稍候直接发送到当前对话…')
                try:
                    res = self.client.call(uid, 'musicops_sub', op='qobuz_dl', track_id=track_id, title=str(it.get('title','')), artist=str(it.get('artist','')))
                except Exception:
                    self.state.remove(auto_key)
                    raise
                if not res.get('ok'):
                    self.state.remove(auto_key)
                    self.error(uid, res)
                return
            batch_id = secrets.token_hex(4)
            self.state.put(f'qdl-cands:{uid}:{batch_id}', items, ttl=3600)
            lines = ['⬇️ <b>Qobuz 直下无损文件（不入库，点选后直接发送到当前对话）：</b>']
            kb = []
            for i, it in enumerate(items):
                spec = f'{it.get("bit_depth") or 16}bit/{it.get("sample_rate") or 44.1}kHz'
                lines.append(f'{i+1}. <b>{self.esc(it.get("artist",""))} - {self.esc(it.get("title",""))}</b> · 《{self.esc(it.get("album",""))}》 [{self.esc(spec)}]')
                kb.append([{'text': f'⬇️ #{i+1} 直下 {str(it.get("title",""))[:20]} ({spec})', 'callback_data': f'acct:sub:qdl_pick:{i}:{batch_id}'}])
            self.send(uid, '\n'.join(lines), keyboard=kb)
        finally:
            self.state.remove(inflight_key)
            self.state.put(cooldown_key, '1', ttl=3)

    # ── 漫画助手（/manga）：菜单、单账号限制、库内订阅与新话推送 ──
    def _manga_public_url(self):
        return os.environ.get('MANGA_PUBLIC_HOST') or MANGA_PUBLIC_HOST

    def _manga_bindings(self, uid):
        raw = self.state.get('manga-bindings:' + str(uid)) or []
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw:
            if isinstance(item, dict) and str(item.get('username') or '').strip():
                out.append(item)
        return out

    def _manga_save_bindings(self, uid, bindings):
        self.state.put('manga-bindings:' + str(uid), bindings)

    def _manga_binding_summary(self, uid):
        bindings = self._manga_bindings(uid)
        if not bindings:
            return '未绑定'
        names = '、'.join('<code>%s</code>' % self.esc(b.get('username')) for b in bindings)
        if len(bindings) > 1:
            return '%s（%d 个）' % (names, len(bindings))
        return names

    def _manga_bound_names(self, uid):
        return [str(b.get('username') or '').strip() for b in self._manga_bindings(uid)
                if str(b.get('username') or '').strip()]

    def _manga_limit_reached(self, uid):
        if self._is_admin(uid):
            return False
        return bool(self._manga_bindings(uid))

    def _manga_add_binding(self, uid, username, via='signup', role=''):
        username = str(username or '').strip()
        if not username:
            return
        bindings = self._manga_bindings(uid)
        for item in bindings:
            if str(item.get('username') or '').strip().lower() == username.lower():
                item.update({'username': username, 'via': via, 'role': role,
                             'bound_at': item.get('bound_at') or time.time()})
                self._manga_save_bindings(uid, bindings)
                return
        bindings.append({'username': username, 'via': via, 'role': role, 'bound_at': time.time()})
        self._manga_save_bindings(uid, bindings)

    @staticmethod
    def _manga_validate_username(username):
        return bool(MANGA_USERNAME_RE.fullmatch(str(username or '').strip()))

    def _manga_menu_keyboard(self):
        return [
            [{'text': '📝 注册漫画账号', 'callback_data': 'mg:signup'},
             {'text': '🔗 绑定已有账号', 'callback_data': 'mg:bind'}],
            [{'text': '🔔 订阅漫画', 'callback_data': 'mg:sub'}],
        ]

    def show_manga_menu(self, uid):
        admin_note = '\n管理员可绑定多个账号。' if self._is_admin(uid) else ''
        text = '📚 <b>漫画助手</b>\n当前绑定：%s%s' % (self._manga_binding_summary(uid), admin_note)
        self.send(uid, text, keyboard=self._manga_menu_keyboard())

    def show_manga_sub_menu(self, uid):
        self.send(
            uid,
            '🔔 <b>漫画订阅</b>\n搜索漫画库并订阅，新话入库自动推送。',
            keyboard=[
                [{'text': '🔍 搜索并订阅', 'callback_data': 'mg:sub_search'}],
                [{'text': '📋 我的订阅', 'callback_data': 'mg:sub_list'},
                 {'text': '🗑 取消订阅', 'callback_data': 'mg:sub_cancel'}],
                [{'text': '⬅️ 返回', 'callback_data': 'mg:menu'}],
            ],
        )

    def _manga_is_bound_music_user(self, uid):
        if self._is_admin(uid):
            return True
        try:
            status = self.client.call(uid, 'status')
        except Exception:
            return False
        if not isinstance(status, dict) or not status.get('ok'):
            return False
        if status.get('ready'):
            return True
        navi = status.get('navi') if isinstance(status.get('navi'), dict) else {}
        plex = status.get('plex') if isinstance(status.get('plex'), dict) else {}
        return bool(navi.get('bound') or plex.get('bound'))

    def _manga_bind_fail_key(self, uid):
        return 'manga-bind-fail:' + str(uid)

    def _manga_bind_rate_limited(self, uid):
        rec = self.state.get(self._manga_bind_fail_key(uid))
        if not isinstance(rec, dict):
            return False
        try:
            return int(rec.get('count') or 0) >= 5
        except (TypeError, ValueError):
            return False

    def _manga_bind_record_fail(self, uid):
        key = self._manga_bind_fail_key(uid)
        rec = self.state.get(key)
        count = 0
        if isinstance(rec, dict):
            try:
                count = int(rec.get('count') or 0)
            except (TypeError, ValueError):
                count = 0
        self.state.put(key, {'count': count + 1, 'at': time.time()}, ttl=900)

    def _manga_bind_clear_fail(self, uid):
        self.state.remove(self._manga_bind_fail_key(uid))

    def _manga_start_signup(self, uid):
        if not self._manga_is_bound_music_user(uid):
            self.send(uid, '请先使用 /login 或 /signup 绑定音乐账号后再注册漫画账号。')
            return
        if self._manga_limit_reached(uid):
            self.send(uid, '你已绑定漫画账号：%s。普通用户仅可绑定 1 个，不能重复注册。'
                      % self._manga_binding_summary(uid))
            return
        self.flow(uid, 'manga_signup_user')
        self.send(uid, '📝 <b>注册漫画账号</b>\n发送用户名（3–20 位字母/数字/_.-），/cancel 取消。')

    def _manga_start_bind(self, uid, allow_new=False):
        if not self._manga_is_bound_music_user(uid):
            self.send(uid, '请先使用 /login 或 /signup 绑定音乐账号后再绑定漫画账号。')
            return
        bindings = self._manga_bindings(uid)
        if bindings and not allow_new:
            status = self._manga_binding_summary(uid)
            if self._is_admin(uid):
                self.send(
                    uid,
                    '当前已绑定：%s。\n管理员可继续绑定其他账号。' % status,
                    keyboard=[
                        [{'text': '➕ 绑定其他账号', 'callback_data': 'mg:bind_new'}],
                        [{'text': '⬅️ 返回', 'callback_data': 'mg:menu'}],
                    ],
                )
            else:
                self.send(
                    uid,
                    '当前已绑定：%s。\n普通用户仅可绑定 1 个，不能绑定其他账号。' % status,
                    keyboard=[
                        [{'text': '🔔 订阅漫画', 'callback_data': 'mg:sub'}],
                        [{'text': '⬅️ 返回', 'callback_data': 'mg:menu'}],
                    ],
                )
            return
        self.flow(uid, 'manga_bind_user')
        self.send(uid, '🔗 <b>绑定已有漫画账号</b>\n发送已有用户名（3–20 位字母/数字/_.-），/cancel 取消。')

    def _manga_submit_signup(self, uid, username, password):
        if not self._manga_is_bound_music_user(uid):
            self.send(uid, '请先使用 /login 或 /signup 绑定音乐账号后再注册漫画账号。')
            return False
        username = str(username or '').strip()
        if self._manga_limit_reached(uid):
            self.send(uid, '你已绑定漫画账号：%s。普通用户仅可绑定 1 个，不能重复注册。'
                      % self._manga_binding_summary(uid))
            return False
        if not self._manga_validate_username(username):
            self.send(uid, '用户名需为 3–20 位字母、数字、_、- 或 .。')
            return False
        res = manga_api_call('/manga/user', {'username': username, 'password': password}, timeout=30)
        if not res.get('ok'):
            self.send(uid, '❌ ' + self.esc(res.get('message') or '创建失败'))
            return False
        self._manga_add_binding(uid, username, via='signup', role='user')
        lines = ['✅ 已注册并绑定漫画账号：<code>%s</code>' % self.esc(username)]
        public = self._manga_public_url()
        if public:
            lines.append('登录：<code>%s</code>' % self.esc(public))
        self.send(uid, '\n'.join(lines), keyboard=[[
            {'text': '🔔 订阅漫画', 'callback_data': 'mg:sub'},
            {'text': '⬅️ 菜单', 'callback_data': 'mg:menu'},
        ]])
        return True

    def _manga_submit_bind(self, uid, username, password):
        if not self._manga_is_bound_music_user(uid):
            self.send(uid, '请先使用 /login 或 /signup 绑定音乐账号后再绑定漫画账号。')
            return False
        username = str(username or '').strip()
        if self._manga_limit_reached(uid):
            self.send(uid, '你已绑定漫画账号：%s。普通用户仅可绑定 1 个，不能绑定其他账号。'
                      % self._manga_binding_summary(uid))
            return False
        if self._manga_bind_rate_limited(uid):
            self.send(uid, '⏳ 绑定失败次数过多，请 15 分钟后再试。')
            return False
        if not self._manga_validate_username(username):
            self.send(uid, '用户名需为 3–20 位字母、数字、_、- 或 .。')
            return False
        res = manga_api_call('/manga/bind', {'username': username, 'password': password}, timeout=25)
        if not res.get('ok'):
            self._manga_bind_record_fail(uid)
            self.send(uid, '❌ ' + self.esc(res.get('message') or '绑定失败'))
            return False
        self._manga_bind_clear_fail(uid)
        actual = str(res.get('username') or username)
        role = str(res.get('role') or 'user')
        self._manga_add_binding(uid, actual, via='bind', role=role)
        lines = ['✅ 已绑定漫画账号：<code>%s</code>' % self.esc(actual)]
        public = self._manga_public_url()
        if public:
            lines.append('登录：<code>%s</code>' % self.esc(public))
        self.send(uid, '\n'.join(lines), keyboard=[[
            {'text': '🔔 订阅漫画', 'callback_data': 'mg:sub'},
            {'text': '⬅️ 菜单', 'callback_data': 'mg:menu'},
        ]])
        return True

    def _manga_show_status(self, uid):
        if not self._is_admin(uid):
            self.send(uid, '仅管理员可用。')
            return
        self.send(uid, format_manga_status_text())

    def _manga_trigger_update(self, uid):
        if not self._is_admin(uid):
            self.send(uid, '仅管理员可用。')
            return
        if not self.state.claim_once('mg:update:global', ttl=300):
            self.send(uid, '⏳ 追更任务 5 分钟内已触发过，请稍后再试。')
            return
        res = manga_api_call('/manga/update', {}, timeout=15)
        if res.get('ok'):
            self.send(uid, self.esc(res.get('message') or '已触发'))
        else:
            self.send(uid, '❌ ' + self.esc(res.get('message') or '触发失败'))

    def _manga_add_target(self, uid, target):
        if not self._is_admin(uid):
            self.send(uid, '仅管理员可用。')
            return
        res = manga_api_call('/manga/add', {'target': target}, timeout=20)
        self.send(uid, ('✅ ' if res.get('ok') else '❌ ') + self.esc(res.get('message') or ''))

    def _manga_mdex_search(self, uid, query):
        if not self._is_admin(uid):
            self.send(uid, '仅管理员可用。')
            return
        self.send(uid, '🔍 正在 MangaDex 搜索 <b>%s</b>…' % self.esc(query))
        res = manga_api_call('/manga/search', {'query': query}, timeout=25)
        if not res.get('ok'):
            self.send(uid, '❌ ' + self.esc(res.get('message') or '搜索失败'))
            return
        items = res.get('items') or []
        if not items:
            self.send(uid, '未在 MangaDex 找到相关漫画，请换关键词重试。')
            return
        lines = ['📚 <b>搜索结果（点选即可后台下载入库并纳入追更）：</b>']
        rows = []
        for idx, it in enumerate(items, 1):
            title = str(it.get('title') or '')
            yr = ' (%s)' % self.esc(it['year']) if it.get('year') else ''
            au = ' · %s' % self.esc(it['author']) if it.get('author') else ''
            st = self.esc(str(it.get('status') or ''))
            lines.append('%d. <b>%s</b>%s%s [%s]' % (idx, self.esc(title), yr, au, st))
            rows.append([{'text': '📥 #%d 入库《%s》' % (idx, title[:18]),
                          'callback_data': 'mg:add:%s' % it['id']}])
        self.send(uid, '\n'.join(lines), keyboard=rows)

    def _manga_subs(self, uid):
        raw = self.state.get('manga-subs:' + str(uid)) or []
        out = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                try:
                    mid = int(item.get('manga_id'))
                except (TypeError, ValueError):
                    continue
                if mid <= 0:
                    continue
                try:
                    last_id = int(item.get('last_chapter_id') or 0)
                except (TypeError, ValueError):
                    last_id = 0
                try:
                    last_count = int(item.get('last_count') or 0)
                except (TypeError, ValueError):
                    last_count = 0
                clean = {
                    'manga_id': mid,
                    'name': str(item.get('name') or '').strip(),
                    'last_chapter_id': last_id,
                    'last_count': last_count,
                }
                if item.get('subscribed_at'):
                    clean['subscribed_at'] = item.get('subscribed_at')
                out.append(clean)
        return out

    def _manga_save_subs(self, uid, subs):
        self.state.put('manga-subs:' + str(uid), subs)

    def _manga_search_library(self, uid, query):
        query = str(query or '').strip()
        if not query:
            self.send(uid, '请输入漫画名称关键词。')
            return
        self.send(uid, '🔍 正在搜索漫画库：<b>%s</b>…' % self.esc(query))
        res = manga_api_call('/manga/library/search', {'query': query}, timeout=20)
        if not res.get('ok'):
            self.send(uid, '❌ ' + self.esc(res.get('message') or '搜索失败'))
            return
        items = res.get('items') or []
        if not items:
            self.send(uid, '未在漫画库找到相关漫画，请换关键词重试。')
            return
        subs = self._manga_subs(uid)
        sub_ids = {int(s['manga_id']) for s in subs}
        lines = ['📚 <b>搜索结果（点选即可订阅更新推送）：</b>']
        cands = {}
        rows = []
        for idx, it in enumerate(items, 1):
            try:
                mid = int(it.get('mangaId') or it.get('manga_id') or 0)
            except (TypeError, ValueError):
                continue
            if mid <= 0:
                continue
            name = str(it.get('mangaName') or it.get('manga_name') or '').strip() or '未命名'
            author = str(it.get('author') or '').strip()
            try:
                count = int(it.get('chapterCount') or it.get('chapter_count') or 0)
            except (TypeError, ValueError):
                count = 0
            try:
                latest_id = int(it.get('latestChapterId') or it.get('latest_chapter_id') or 0)
            except (TypeError, ValueError):
                latest_id = 0
            latest_name = str(it.get('latestChapterName') or it.get('latest_chapter_name') or '').strip()
            latest_num = str(it.get('latestChapterNumber') or it.get('latest_chapter_number') or '').strip()
            meta = ['%d 话' % count]
            if latest_name:
                meta.append('最新：' + latest_name)
            elif latest_num:
                meta.append('最新：第%s话' % latest_num)
            if author:
                meta.append(author[:20])
            lines.append('%d. <b>%s</b> · %s' % (idx, self.esc(name), self.esc(' · '.join(meta))))
            cands[str(mid)] = {
                'manga_id': mid,
                'name': name,
                'last_chapter_id': latest_id,
                'last_count': count,
            }
            label = ('已订阅 ' if mid in sub_ids else '🔔 订阅 ') + '《%s》' % name[:22]
            rows.append([{'text': label[:60], 'callback_data': 'mg:sub_pick:%d' % mid}])
        self.state.put('manga-cands:' + str(uid), cands, ttl=1800)
        rows.append([{'text': '⬅️ 返回订阅菜单', 'callback_data': 'mg:sub'}])
        self.send(uid, '\n'.join(lines), keyboard=rows)

    def _manga_pick_subscription(self, uid, manga_id):
        try:
            mid = int(manga_id)
        except (TypeError, ValueError):
            self.send(uid, '⚠️ 该搜索结果已失效，请重新搜索。')
            return
        cands = self.state.get('manga-cands:' + str(uid)) or {}
        cand = cands.get(str(mid)) if isinstance(cands, dict) else None
        if mid <= 0 or not isinstance(cand, dict):
            self.send(uid, '⚠️ 该搜索结果已过期，请重新搜索。')
            return
        name = str(cand.get('name') or '').strip() or '未命名'
        subs = self._manga_subs(uid)
        for item in subs:
            if item['manga_id'] == mid:
                self.send(uid, '已订阅《%s》，有新话时会自动推送。' % self.esc(name))
                return
        try:
            last_id = int(cand.get('last_chapter_id') or 0)
        except (TypeError, ValueError):
            last_id = 0
        try:
            last_count = int(cand.get('last_count') or 0)
        except (TypeError, ValueError):
            last_count = 0
        subs.append({
            'manga_id': mid,
            'name': name,
            'last_chapter_id': last_id,
            'last_count': last_count,
            'subscribed_at': time.time(),
        })
        self._manga_save_subs(uid, subs)
        self.send(
            uid,
            '✅ 已订阅《%s》，有新话时会自动推送。' % self.esc(name),
            keyboard=[[
                {'text': '📋 我的订阅', 'callback_data': 'mg:sub_list'},
                {'text': '⬅️ 返回', 'callback_data': 'mg:sub'},
            ]],
        )

    def _manga_render_subs(self, uid):
        subs = self._manga_subs(uid)
        if not subs:
            self.send(uid, '📭 暂无漫画订阅。', keyboard=[
                [{'text': '🔍 搜索并订阅', 'callback_data': 'mg:sub_search'}],
                [{'text': '⬅️ 返回', 'callback_data': 'mg:sub'}],
            ])
            return
        lines = ['📋 <b>我的漫画订阅</b>（%d）' % len(subs)]
        for idx, item in enumerate(subs, 1):
            lines.append('%d. 《%s》' % (idx, self.esc(item.get('name') or '未命名')))
        self.send(uid, '\n'.join(lines), keyboard=[
            [{'text': '🗑 取消订阅', 'callback_data': 'mg:sub_cancel'}],
            [{'text': '⬅️ 返回', 'callback_data': 'mg:sub'}],
        ])

    def _manga_render_cancel_menu(self, uid):
        subs = self._manga_subs(uid)
        if not subs:
            self.send(uid, '📭 暂无漫画订阅。', keyboard=[
                [{'text': '🔍 搜索并订阅', 'callback_data': 'mg:sub_search'}],
                [{'text': '⬅️ 返回', 'callback_data': 'mg:sub'}],
            ])
            return
        rows = []
        for item in subs:
            label = '🗑 取消《%s》' % (item.get('name') or '未命名')[:24]
            rows.append([{'text': label[:60], 'callback_data': 'mg:sub_del:%d' % item['manga_id']}])
        rows.append([{'text': '⬅️ 返回', 'callback_data': 'mg:sub'}])
        self.send(uid, '选择要取消的漫画订阅：', keyboard=rows)

    def _manga_remove_subscription(self, uid, manga_id):
        try:
            mid = int(manga_id)
        except (TypeError, ValueError):
            self.send(uid, '⚠️ 无效的订阅。')
            return
        subs = self._manga_subs(uid)
        removed = [item for item in subs if item['manga_id'] == mid]
        remain = [item for item in subs if item['manga_id'] != mid]
        if not removed:
            self.send(uid, '未找到该订阅，可能已取消。')
            return
        self._manga_save_subs(uid, remain)
        self.send(uid, '🗑 已取消订阅《%s》。' % self.esc(removed[0].get('name') or str(mid)), keyboard=[
            [{'text': '📋 我的订阅', 'callback_data': 'mg:sub_list'},
             {'text': '⬅️ 返回', 'callback_data': 'mg:sub'}],
        ])

    def _handle_manga_command(self, uid, raw_args, msg=None):
        raw_args = str(raw_args or '').strip()
        if not raw_args:
            self.show_manga_menu(uid)
            return
        parts = raw_args.split()
        sub = parts[0].lower()
        if sub in ('status', '状态'):
            self._manga_show_status(uid)
            return
        if sub in ('update', '追更', '刷新'):
            self._manga_trigger_update(uid)
            return
        if sub in ('add', '入库', '下载') and len(parts) >= 2:
            self._manga_add_target(uid, ' '.join(parts[1:]))
            return
        if sub in ('search', '搜', '搜索') and len(parts) >= 2:
            self._manga_mdex_search(uid, ' '.join(parts[1:]).strip())
            return
        if len(parts) == 1 and 'mangadex.org/title/' in raw_args:
            self._manga_add_target(uid, raw_args)
            return
        if sub in ('sub', '订阅'):
            if len(parts) >= 2:
                self._manga_search_library(uid, ' '.join(parts[1:]))
            else:
                self.show_manga_sub_menu(uid)
            return
        if sub in ('bind', '绑定') and len(parts) >= 3:
            self._delete_sensitive_message(uid, msg)
            self._manga_submit_bind(uid, parts[1], ' '.join(parts[2:]))
            return
        if len(parts) == 2:
            self._delete_sensitive_message(uid, msg)
            self._manga_submit_signup(uid, parts[0], parts[1])
            return
        self.show_manga_menu(uid)

    def _handle_manga_callback(self, uid, action, cq, chat):
        if action in ('mg:menu', 'mg:home'):
            self.show_manga_menu(uid)
            return True
        if action == 'mg:signup':
            self._manga_start_signup(uid)
            return True
        if action == 'mg:bind':
            self._manga_start_bind(uid)
            return True
        if action == 'mg:bind_new':
            if not self._is_admin(uid):
                self.send(uid, '普通用户仅可绑定 1 个漫画账号。')
                return True
            self._manga_start_bind(uid, allow_new=True)
            return True
        if action == 'mg:sub':
            self.show_manga_sub_menu(uid)
            return True
        if action == 'mg:sub_search':
            self.flow(uid, 'manga_sub_search')
            self.send(uid, '🔍 发送漫画名称关键词，/cancel 取消。')
            return True
        if action == 'mg:sub_list':
            self._manga_render_subs(uid)
            return True
        if action == 'mg:sub_cancel':
            self._manga_render_cancel_menu(uid)
            return True
        if action.startswith('mg:sub_pick:'):
            self._manga_pick_subscription(uid, action.split(':', 2)[2])
            return True
        if action.startswith('mg:sub_del:'):
            self._manga_remove_subscription(uid, action.split(':', 2)[2])
            return True
        if action == 'mg:status':
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。')
                return True
            self._manga_show_status(uid)
            return True
        if action == 'mg:update':
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。')
                return True
            self._manga_trigger_update(uid)
            return True
        if action == 'mg:account_help':
            self.send(uid, '用法：/manga 打开菜单。注册：用户名 3–20 位（字母/数字/_.-），密码 6 位以上。')
            return True
        if action.startswith('mg:add:'):
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。')
                return True
            target = action[7:].strip()
            if not target:
                self.send(uid, '❌ 无效的漫画 ID。')
                return True
            if not self.state.claim_once('mg:add:%s:%s' % (uid, target), ttl=30):
                self.send(uid, '⏳ 该漫画刚才已提交入库，请勿重复点击。')
                return True
            self._manga_add_target(uid, target)
            return True
        self.send(uid, '无效操作或旧按钮已失效。')
        return True

    def poll_manga_updates(self, force=False):
        if not self._manga_poll_lock.acquire(blocking=False):
            return
        try:
            keys = self.state.keys('manga-subs:')
            if not keys:
                return
            if not force:
                try:
                    interval = float(os.environ.get('MANGA_POLL_INTERVAL', str(MANGA_POLL_INTERVAL)) or MANGA_POLL_INTERVAL)
                except (TypeError, ValueError):
                    interval = MANGA_POLL_INTERVAL
                now = time.monotonic()
                if self._manga_last_poll and now - self._manga_last_poll < interval:
                    return
            self._manga_last_poll = time.monotonic()
            subs_by_uid = {}
            for key in keys:
                raw_uid = key.split(':', 1)[1] if ':' in key else ''
                try:
                    uid = int(raw_uid)
                except (TypeError, ValueError):
                    uid = raw_uid
                subs = self._manga_subs(uid)
                if subs:
                    subs_by_uid[uid] = subs
            if not subs_by_uid:
                return
            manga_ids = sorted({item['manga_id'] for subs in subs_by_uid.values() for item in subs})
            res = manga_api_call('/manga/library/check', {'mangaIds': manga_ids}, timeout=20)
            if not res.get('ok'):
                return
            items = {}
            for item in (res.get('items') or []):
                if not isinstance(item, dict):
                    continue
                try:
                    mid = int(item.get('mangaId') or item.get('manga_id') or 0)
                except (TypeError, ValueError):
                    continue
                if mid > 0:
                    items[mid] = item
            for uid, subs in subs_by_uid.items():
                changed = False
                for item in subs:
                    current = items.get(item['manga_id'])
                    if not current:
                        continue
                    try:
                        cur_latest = int(current.get('latestChapterId') or current.get('latest_chapter_id') or 0)
                    except (TypeError, ValueError):
                        cur_latest = 0
                    try:
                        cur_count = int(current.get('chapterCount') or current.get('chapter_count') or 0)
                    except (TypeError, ValueError):
                        cur_count = 0
                    last_latest = int(item.get('last_chapter_id') or 0)
                    last_count = int(item.get('last_count') or 0)
                    if not (cur_latest > last_latest or cur_count > last_count):
                        continue
                    delta = cur_count - last_count if cur_count > last_count else 1
                    if delta <= 0:
                        delta = 1
                    latest_name = str(current.get('latestChapterName') or current.get('latest_chapter_name') or '').strip()
                    latest_num = str(current.get('latestChapterNumber') or current.get('latest_chapter_number') or '').strip()
                    detail = latest_name or (('第%s话' % latest_num) if latest_num else '')
                    text = '📚 <b>《%s》</b>更新了 %d 话' % (self.esc(item.get('name') or '未命名'), delta)
                    if detail:
                        text += '\n最新：%s' % self.esc(detail)
                    sent = self.send(uid, text, keyboard=[
                        [{'text': '📋 我的订阅', 'callback_data': 'mg:sub_list'}],
                    ])
                    if sent is None:
                        ok = True
                    elif isinstance(sent, dict):
                        ok = bool(sent.get('ok', True))
                    else:
                        ok = True
                    if ok:
                        item['last_chapter_id'] = cur_latest
                        item['last_count'] = cur_count
                        changed = True
                if changed:
                    self._manga_save_subs(uid, subs)
        except Exception as exc:
            LOG.warning('poll_manga_updates failed: %s', type(exc).__name__)
        finally:
            self._manga_poll_lock.release()

    def handle_message(self,msg):
        entered=msg.get('text') or '';raw=entered.strip();uid=(msg.get('from') or {}).get('id');chat=msg.get('chat') or {};chat_id=chat.get('id')
        doc=self._extract_document(msg)
        if not uid or (not raw and not doc):return False
        cmd=raw.split(None,1)[0].split('@')[0].lower() if raw.startswith('/') else ''
        args=raw.split(None,1)[1].strip().lower() if len(raw.split(None,1))>1 else ''
        if cmd in ('/manga','/漫画'):
            if chat.get('type','private')!='private':
                self.send(chat_id or uid,'请私聊机器人操作。');return True
            existing_flow = self.state.get('flow:'+str(uid), allow_expired=True)
            if isinstance(existing_flow, dict) and str(existing_flow.get('step') or '').startswith('manga_'):
                self.clear(uid, tombstone=False)
            raw_args = raw.split(None,1)[1].strip() if len(raw.split(None,1))>1 else ''
            self._handle_manga_command(uid, raw_args, msg=msg)
            return True
        commands={'/signup','/login','/unbind','/解绑','/sub','/subscribe','/订阅','/download','/status','/bindstatus','/cancel','/services','/daily','/start','/help','/menu','/find','/sync','/health','/stats','/lastfm','/import','/歌单','/merge','/合并','/token','/apikey'}
        if cmd in ('/token','/apikey'):
            if chat.get('type','private')!='private':
                self.send(chat_id or uid, '令牌仅在私聊中发放，避免泄露。',
                          keyboard=[[{'text':'私聊获取令牌','url':'https://t.me/'+self.bot_username+'?start=token'}]])
                return True
            self._delete_sensitive_message(uid, msg)
            token_kind = 'player' if args in ('player', 'sub', 'subscribe', 'track_requests') else 'listening'
            self.render_token(uid, kind=token_kind)
            return True
        if cmd in ('/am_auth','/apple_auth'):
            if chat.get('type','private')!='private':
                self.send(chat_id or uid,'请私聊机器人操作。');return True
            if not self._is_admin(uid):
                self.send(uid,'仅管理员可用。');return True
            self._am_abort_flow(uid, call_cancel=True)
            res = self.render_am_auth_status(uid)
            if isinstance(res, dict):
                saved, _ = self._am_saved_credentials_info(res)
                if not saved:
                    # 尚未保存加密凭据：直接进入首次绑定引导（仅采集一次账号密码，随后只需 2FA）。
                    self._am_begin_wrapper_login(uid)
            return True
        if cmd in ('/ncm_auth','/netease_auth'):
            if chat.get('type','private')!='private':
                self.send(chat_id or uid,'请私聊机器人操作。');return True
            if not self._is_admin(uid):
                self.send(uid,'仅管理员可用。');return True
            if args in ('start', 'qr', 'login'):
                self._ncm_start_qr_login(uid)
            elif args in ('cookie', 'paste', 'cookie_json'):
                self._ncm_begin_cookie_input(uid)
            else:
                self.render_ncm_auth_status(uid)
            return True
        if cmd in ('/qobuz_auth', '/qobuz'):
            raw_args = raw.split(None, 1)[1].strip() if len(raw.split(None, 1)) > 1 else ''
            if raw_args:
                # 无论群聊还是私聊，含明文 token 的消息第一时间撤回，绝不残留
                self._delete_sensitive_message(chat_id or uid, msg)
            if chat.get('type', 'private') != 'private':
                self.send(chat_id or uid, '请私聊机器人操作。'); return True
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。'); return True
            if raw_args:
                if raw_args.lower() in ('paste', 'set', 'update'):
                    self._qobuz_begin_token_input(uid)
                else:
                    self._qobuz_save_and_verify(uid, raw_args)
            else:
                self.render_qobuz_auth_status(uid)
            return True
        if cmd == '/userid':
            if chat.get('type','private')!='private':
                self.send(chat_id or uid,'请私聊机器人操作。');return True
            if not self._is_admin(uid):
                self.send(uid,'仅管理员可用。');return True
            raw_args = raw.split(None, 1)[1].strip() if len(raw.split(None, 1)) > 1 else ''
            self.handle_userid_command(uid, raw_args)
            return True
        if chat.get('type','private')!='private':
            if cmd in commands: self.private_link(chat_id);return True
            if self._is_admin(uid) and (self._am_has_flow(uid) or self._ncm_has_cookie_flow(uid) or self._qobuz_has_flow(uid)) and (doc or not raw.startswith('/')):
                self._delete_sensitive_message(chat_id or uid, msg)
                self.send(chat_id or uid, '请私聊机器人操作。')
                return True
            return False
        if cmd:
            # 任何斜杠命令（包括白名单命令）都说明用户已回到主流程，先清理 closed tombstone，
            # 避免 /cancel → /status 后后续普通文本仍被当成迟到密码吞掉。
            flow = self.state.get('flow:'+str(uid), allow_expired=True)
            if flow and flow.get('step') == 'closed':
                self.clear(uid, tombstone=False)
        if cmd and cmd not in ('/merge', '/合并'):
            active_flow = self.state.get('flow:'+str(uid), allow_expired=True)
            if active_flow and str(active_flow.get('step') or '').startswith('merge_'):
                self.clear(uid, tombstone=False)
                self._clear_merge_session(uid)
        if cmd in commands:
            if cmd in ('/import','/歌单'):
                self.send(uid,
                    '🎧 <b>歌单导入</b>\n'
                    '直接发送网易云 / QQ 音乐等歌单链接即可导入，缺失曲目会自动补齐。\n'
                    '合并歌单请用 /merge。')
                return True
            if cmd in ('/merge','/合并'):
                raw_args = raw.split(None,1)[1].strip() if len(raw.split(None,1))>1 else ''
                self.handle_merge_command(uid, raw_args)
                return True
            if cmd=='/lastfm':
                self.render_lastfm(uid,raw.split(None,1)[1] if len(raw.split(None,1))>1 else 'status');return True
            if cmd in ('/find','/sync','/health','/stats'):
                if cmd=='/find':
                    query=raw.split(None,1)[1] if len(raw.split(None,1))>1 else ''
                    self.render_links(uid,self.client.call(uid,'find',query=query))
                elif cmd=='/sync':self.render_sync(uid,self.client.call(uid,'sync_status'))
                elif cmd=='/stats':
                    result=self.client.call(uid,'my_stats')
                    if result.get('ok'):self.send(uid,self.esc(result['text']))
                    else:self.error(uid,result)
                else:
                    result=self.client.call(uid,'health')
                    if result.get('ok'):self.send(uid,'<b>服务健康状态</b>\n'+self.esc(json.dumps(result.get('health',{}),ensure_ascii=False,indent=2)))
                    else:self.error(uid,result)
                return True
            if cmd in ('/start','/help','/menu'):
                if cmd == '/start' and args == 'token':
                    self.render_token(uid)
                    return True
                status=self.client.call(uid,'status')
                is_ready = bool(status.get('ok') and status.get('ready'))
                if cmd == '/help':
                    text=(
                        '<b>命令速查</b>\n\n'
                        '• 发歌单链接：直接导入歌单\n'
                        '• /sub：入库或订阅歌单、歌手、专辑\n'
                        '• /download 歌手 歌名：直下无损文件\n'
                        '• /merge：合并去重多个歌单\n'
                        '• /find 关键词：查歌并打开双端\n'
                        '• /song 歌手,歌名：点歌 · /queue：队列\n'
                        '• /daily：每日推荐 · /sync：双端同步 · /stats：统计\n'
                        '• /lastfm · /token · /services · /status · /unbind\n'
                        '• /manga：漫画账号绑定与订阅推送\n'
                        '（电台直播仅支持 Navidrome 端）'
                    )
                    if self.legacy_help:
                        text += '\n\n' + self.legacy_help
                elif is_ready:
                    text=(
                        '<b>MusicOps 音乐助手</b>\n\n'
                        '• 直接发歌单链接：导入歌单\n'
                        '• /sub：入库/订阅 · /download：无损直下\n'
                        '• /find 关键词：查歌 · /merge：合并歌单\n\n'
                        '点击下方按钮快速操作，完整命令见 /help。'
                    )
                else:
                    text=(
                        '<b>欢迎使用 MusicOps</b>\n\n'
                        '1. 注册或登录 Navidrome\n'
                        '2. 绑定 Plex 并接受邀请\n'
                        '两端完成后解锁点歌、歌单同步与每日推荐。\n'
                        '（/cancel 可随时取消输入）'
                    )
                if self._is_admin(uid):
                    text+='\n\n🔐 管理员：/am_auth（/apple_auth）· /ncm_auth · /qobuz_auth · /userid'
                self.send(uid,text,keyboard=self.buttons(status if status.get('ok') else None, is_admin=self._is_admin(uid, status if isinstance(status, dict) else None)))
            elif cmd=='/signup': self.start_navi(uid,True)
            elif cmd=='/login':
                if args in ('navi','navidrome'):self.start_navi(uid,False)
                elif args=='plex':self.start_plex(uid)
                else:self.send(uid,'请选择要绑定的平台：',keyboard=self.buttons())
            elif cmd in ('/unbind','/解绑'):
                self.start_unbind(uid, args)
            elif cmd in ('/sub','/subscribe','/订阅'):
                raw_args = raw.split(None,1)[1].strip() if len(raw.split(None,1))>1 else ''
                self.handle_sub_command(uid, raw_args)
            elif cmd=='/download':
                raw_args = raw.split(None,1)[1].strip() if len(raw.split(None,1))>1 else ''
                self.start_direct_dl(uid, raw_args)
            elif cmd in ('/status','/bindstatus'): self.render_status(uid,self.client.call(uid,'status'))
            elif cmd=='/cancel':
                had_am=self._am_has_flow(uid)
                self.clear(uid);self._clear_merge_session(uid);self.client.call(uid,'cancel')
                if had_am:self._am_abort_flow(uid, call_cancel=True)
                self._ncm_cancel_poll(uid, notify=False)
                self.send(uid,'✅ 已取消当前操作。')
            elif cmd=='/services':
                result=self.client.call(uid,'services')
                if result.get('ok'):self.send(uid,self.esc(result['guide']))
                else:self.error(uid,result)
            elif cmd=='/daily':
                result=self.client.call(uid,'daily')
                if not result.get('ok'):self.error(uid,result)
                else:self.send(uid,'🎵 <b>每日推荐</b>（每天 06:00 更新）\n'+self.esc(result['name'])+'\n'+
                                (self.esc(result['date'])+' · '+str(result['count'])+' 首' if result.get('date') else '首次推荐准备中，稍后在客户端查看。')+
                                '\nPlex：'+('已同步' if result.get('plex_ready') else '绑定后自动同步'))
            return True
        if self._is_admin(uid):
            cookie_flow = self._ncm_cookie_flow(uid)
            if cookie_flow is not None:
                try:
                    cookie_expired = time.time() > float(cookie_flow.get('until') or 0)
                except (TypeError, ValueError):
                    cookie_expired = True
                if cookie_expired:
                    self.clear(uid, tombstone=False)
                    self.send(uid, '本次 Cookie 粘贴已超时，请重新 /ncm_auth。')
                    return True
                self._handle_ncm_cookie_message(uid, msg, entered, raw, doc)
                return True
            qobuz_flow = self.state.get('flow:' + str(uid), allow_expired=True) if self._qobuz_has_flow(uid) else None
            if qobuz_flow is not None:
                self._delete_sensitive_message(uid, msg)
                try:
                    qobuz_expired = time.time() > float(qobuz_flow.get('until') or 0)
                except (TypeError, ValueError):
                    qobuz_expired = True
                self.clear(uid, tombstone=False)
                if qobuz_expired:
                    self.send(uid, '本次 Qobuz Token 粘贴已超时，请重新 /qobuz_auth。')
                    return True
                self._qobuz_save_and_verify(uid, raw)
                return True
            had_am_flow = self._am_has_flow(uid)
            am_flow = self._am_active_flow(uid) if had_am_flow else None
            if had_am_flow and not am_flow:
                return True
            if am_flow:
                if self._handle_am_flow_message(uid, msg, entered, raw, am_flow, doc):
                    return True
            elif doc:
                if self._am_looks_cookie_document(doc):
                    self._delete_sensitive_message(uid, msg)
                    try:
                        content = self._am_read_document_text(msg, doc)
                    except Exception as exc:
                        self.send(uid, '❌ 读取 Cookie 文件失败：' + self.esc(self._am_reason(exc)))
                        return True
                    if content:
                        self._am_refresh_cookie_content(uid, content)
                    else:
                        self.send(uid, '未读取到 Cookie 内容，请稍后重试。')
                    return True
                name = str(doc.get('file_name') or doc.get('name') or '').lower()
                if name.endswith('.apk'):
                    self._am_upload_apk_document(uid, msg, doc)
                    return True
            elif raw and self._am_looks_cookie_text(raw):
                self._delete_sensitive_message(uid, msg)
                self._am_refresh_cookie_content(uid, raw)
                return True
        flow=self.state.get('flow:'+str(uid),allow_expired=True)
        if flow and flow.get('step') == 'closed':
            if time.time() <= float(flow.get('until') or 0):
                if raw.startswith('/'):
                    # /song、/queue 等命令始终交给主流程处理，不能被 tombstone 吞掉；
                    # 同时立即清理 tombstone，避免后续正常点歌文本仍被当作迟到密码。
                    self.clear(uid, tombstone=False)
                    return False
                url=self.playlist_link(raw)
                if url:
                    self.clear(uid, tombstone=False)
                    self.start_import(uid,url);return True
                prev_step=str(flow.get('prev_step') or '')
                if 'password' in prev_step or prev_step == 'signup_confirm':
                    if msg.get('message_id'):
                        try: self.tg('deleteMessage',chat_id=uid,message_id=msg.get('message_id'))
                        except Exception: pass
                    # 只消费一条迟到消息，之后恢复正常消息处理。
                    self.clear(uid, tombstone=False)
                    return True
                self.clear(uid, tombstone=False)
                return False
            self.clear(uid, tombstone=False)
            flow=None
        if not flow:
            url=self.playlist_link(raw)
            if url:
                self.start_import(uid,url);return True
            return False
        step=flow['step']
        if step.endswith('password') or step in ('signup_confirm', 'signup_submitting', 'login_submitting', 'manga_signup_pass', 'manga_bind_pass'):self.tg('deleteMessage',chat_id=uid,message_id=msg.get('message_id'))
        if time.time()>flow['until']:
            self.clear(uid, tombstone=False)
            if str(step).startswith('manga_'):
                self.send(uid,'本次漫画操作已超时，请重新 /manga。')
            else:
                self.send(uid,'本次输入步骤已超时，请 /signup 或 /login 重新开始。刚才的内容没有作为点歌提交。')
            return True
        if step in ('signup_submitting', 'login_submitting'):
            self.send(uid, '⏳ 正在处理上一次请求，请稍候；完成后会自动返回结果，请勿重复提交。');return True
        if not raw and doc:
            self.send(uid, '当前步骤需要文字输入，请发送文字内容，或发送 /cancel 取消。');return True
        if raw.startswith('/'):
            self.send(uid,'你正在输入账号信息。请先 /cancel，再使用其他命令。');return True
        if step in ('signup_username','login_username'):
            if step=='signup_username' and not re.fullmatch(r'[A-Za-z0-9_.-]{3,32}',raw):
                self.send(uid,'用户名格式不符合要求，请输入 3–32 位字母、数字、_、- 或 .。');return True
            if len(raw)>128:self.send(uid,'用户名太长，请重新输入。');return True
            self.flow(uid,'signup_password' if step=='signup_username' else 'login_password',username=raw)
            self.send(uid,'请输入密码'+('（8–128 位）' if step=='signup_username' else '')+'，发送后自动撤回。')
        elif step=='signup_password':
            if not 8<=len(entered)<=128:self.send(uid,'密码需为 8–128 位，请重新设置。');return True
            flow.update(step='signup_confirm',until=time.time()+900);self.state.put('flow:'+str(uid),flow,ttl=900);self._set_password(uid, entered)
            self.send(uid,'请再输入一次密码以确认。')
        elif step=='signup_confirm':
            password=self._get_password(uid)
            if password is None or entered!=password:
                self._pop_password(uid)
                self.flow(uid,'signup_password',username=flow['username']);self.send(uid,'密码确认不一致或会话已重启，请重新设置密码。');return True
            self.send(uid,'正在创建普通账号并开通音乐库访问…')
            self._submit_signup(uid, flow['username'], password)
        elif step=='login_password':
            self._submit_login(uid, flow['username'], entered)
        elif step=='sub_playlist':
            self.clear(uid, tombstone=False);self.ask_playlist_scope(uid, raw, subscribe=True)
        elif step == 'once_track':
            self.clear(uid, tombstone=False)
            self.send(uid, f'🔎 正在搜索单曲「{self._preview(raw)}」…')
            res = self.client.call(uid, 'musicops_sub', op='search_track', query=raw)
            if not res.get('ok'):
                self.error(uid, res)
                return True
            cands = res.get('tracks') or []
            if not cands:
                self.send(uid, '未找到匹配的单曲版本，请换个关键词重试。')
                return True
            batch_id = secrets.token_hex(4)
            self.state.put(f'sub-tracks:{uid}:{batch_id}', cands, ttl=3600)
            lines = ['🎵 <b>找到以下版本，请点选（支持连续点击多个版本）：</b>']
            kb = []
            for i, c in enumerate(cands):
                yr = f' ({self.esc(c["year"])})' if c.get('year') else ''
                alb = c.get('album') or '未知专辑'
                extras = []
                dur = _format_duration(c.get('duration') or c.get('duration_ms') or c.get('duration_seconds'))
                if dur:
                    extras.append(dur)
                region = str(_pick_field(c, 'country', 'region', default='')).strip()
                if region:
                    extras.append(region)
                extra_txt = (' · ' + ' · '.join(extras)) if extras else ''
                lines.append(f'{i+1}. <b>{self.esc(c["artist"])} - {self.esc(c["title"])}</b> · 《{self.esc(alb)}》{yr}{self.esc(extra_txt)}')
                kb.append([
                    {'text': f'🎵 #{i+1} 仅入库单曲', 'callback_data': f'acct:sub:pick_track:single:{i}:{batch_id}'},
                    {'text': f'💿 #{i+1} 入库全专辑', 'callback_data': f'acct:sub:pick_track:album:{i}:{batch_id}'},
                ])
            self.send(uid, '\n'.join(lines), keyboard=kb)
            return True
        elif step=='once_playlist':
            self.clear(uid, tombstone=False);self.ask_playlist_scope(uid, raw, subscribe=False)
        elif step=='direct_dl':
            self.clear(uid, tombstone=False)
            self.handle_direct_dl_query(uid, raw)
        elif step=='sub_artist':
            self.clear(uid, tombstone=False);self.do_sub_artist_flow(uid, raw, subscribe=True)
        elif step=='once_artist':
            self.clear(uid, tombstone=False);self.do_sub_artist_flow(uid, raw, subscribe=False)
        elif step=='sub_album':
            self.clear(uid, tombstone=False);self.do_sub_album_flow(uid, raw, subscribe=True)
        elif step=='once_album':
            self.clear(uid, tombstone=False);self.do_sub_album_flow(uid, raw, subscribe=False)
        elif step=='merge_new_name':
            session = self._get_merge_session(uid)
            selected = [int(i) for i in (session.get('selected') or []) if str(i).isdigit()]
            lists = session.get('lists') or []
            self.clear(uid, tombstone=False)
            if len(selected) < 2:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            sources = [str(lists[idx].get('id') or '') for idx in selected if 0 <= idx < len(lists)]
            self._execute_merge(uid, raw, sources, target_playlist_id='')
        elif step=='merge_online_new_name':
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            local_idx = session.get('local_idx')
            urls = [str(x) for x in (session.get('urls') or [])]
            self.clear(uid, tombstone=False)
            if not isinstance(local_idx, int) or not (0 <= local_idx < len(lists)) or not urls:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            sources = [str(lists[local_idx].get('id') or '')] + urls
            self._execute_merge(uid, raw, sources, target_playlist_id='')
        elif step=='merge_online_url':
            self.clear(uid, tombstone=False)
            urls = self._extract_merge_online_urls(raw)
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            local_idx = session.get('local_idx')
            if not urls:
                self.send(uid, '没有识别到支持的在线歌单链接。请重新发送，或 /cancel 退出。')
                return True
            if not isinstance(local_idx, int) or not (0 <= local_idx < len(lists)):
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            session['urls'] = urls
            self._save_merge_session(uid, session)
            local = lists[local_idx]
            kb = [
                [{'text': '📥 直接合并进「' + str(local.get('name') or '') + '」', 'callback_data': 'merge:online_exec:append'}],
                [{'text': '✨ 另存为新歌单', 'callback_data': 'merge:online_exec:new'}],
                [{'text': '❌ 取消', 'callback_data': 'merge:cancel'}],
            ]
            self.send(
                uid,
                '🎧 <b>已识别 ' + str(len(urls)) + ' 个在线歌单</b>\n'
                + '\n'.join('• ' + self.esc(u) for u in urls[:10])
                + '\n\n请选择合并方式。',
                keyboard=kb,
            )
            return True
        elif step=='manga_signup_user':
            if not self._manga_validate_username(raw):
                self.send(uid,'用户名需为 3–20 位字母、数字、_、- 或 .。');return True
            self.flow(uid,'manga_signup_pass',username=raw)
            self.send(uid,'请输入密码（6–64 位，发送后自动撤回）。')
        elif step=='manga_signup_pass':
            username = str(flow.get('username') or '').strip()
            self.clear(uid, tombstone=False)
            self._manga_submit_signup(uid, username, raw)
        elif step=='manga_bind_user':
            if not self._manga_validate_username(raw):
                self.send(uid,'用户名需为 3–20 位字母、数字、_、- 或 .。');return True
            self.flow(uid,'manga_bind_pass',username=raw)
            self.send(uid,'请输入密码（发送后自动撤回）。')
        elif step=='manga_bind_pass':
            username = str(flow.get('username') or '').strip()
            self.clear(uid, tombstone=False)
            self._manga_submit_bind(uid, username, raw)
        elif step=='manga_sub_search':
            self.clear(uid, tombstone=False)
            self._manga_search_library(uid, raw)
        elif step=='plex_email':
            result=self.client.call(uid,'plex_start',email=raw)
            if result.get('ok'):self.render_plex(uid,result)
            else:self.error(uid,result)
        elif step=='plex_authorize':
            if re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+',raw):self.render_plex(uid,self.client.call(uid,'plex_start',email=raw))
            else:self.render_plex(uid,self.client.call(uid,'plex_confirm',confirm=False))
        return True
    def handle_callback(self,cq):
        data=cq.get('data','')
        if data.startswith('acct:'):
            action=data[5:]
        elif data.startswith('pl|'):
            # 向下兼容旧消息里已发出的裸 pl| 歌单导入按钮，防止掉入电台点歌选曲兜底逻辑
            action=data
        elif data.startswith('merge:'):
            action=data
        elif data.startswith('mg:'):
            action=data
        elif data.startswith(('amauth:','am_auth:')):
            action=data
        elif data.startswith(('ncmauth:','ncm_auth:')):
            action=data
        elif data.startswith(('qobuzauth:','qobuz_auth:')):
            action=data
        else:
            return False
        uid=(cq.get('from') or {}).get('id');chat=(cq.get('message') or {}).get('chat') or {}
        self.tg('answerCallbackQuery',callback_query_id=cq.get('id'),text='正在处理…',timeout=5)
        if not uid or chat.get('type','private')!='private':
            if action.startswith(('amauth:','am_auth:','ncmauth:','ncm_auth:','qobuzauth:','qobuz_auth:')):
                self.send(chat.get('id') or uid, '请私聊机器人操作。')
            else:
                self.private_link(chat.get('id'))
            return True
        if action in ('token', 'token:rotate', 'token:revoke', 'token:player', 'token:player:issue', 'token:player:rotate', 'token:player:revoke'):
            return self.handle_token_callback(uid, 'acct:' + action, cq.get('message'))
        if action.startswith('mg:'):
            return self._handle_manga_callback(uid, action, cq, chat)
        if action.startswith(('amauth:','am_auth:')):
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。')
                return True
            return self._handle_am_callback(uid, action, cq, chat)
        if action.startswith(('ncmauth:','ncm_auth:')):
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。')
                return True
            return self._handle_ncm_callback(uid, action, cq, chat)
        if action.startswith(('qobuzauth:','qobuz_auth:')):
            if not self._is_admin(uid):
                self.send(uid, '仅管理员可用。')
                return True
            return self._handle_qobuz_callback(uid, action, cq, chat)
        if action.startswith('merge:'):
            return self._handle_merge_callback(cq, action, chat)
        if action.startswith('pl|'):
            try:_,mode,key=action.split('|',2)
            except ValueError:return True
            message = cq.get('message') or {}
            # 防重 key 纳入消息维度：同一歌单重新导入产生新消息/新按钮时可再次操作。
            msg_token = message.get('message_id')
            if msg_token in (None, ''):
                msg_token = message.get('edit_date') or cq.get('id') or secrets.token_hex(4)
            once_key='pl-used:'+str(uid)+':'+key+':'+mode+':'+str(msg_token)
            # 大歌单 apply 可能接近 Client.call 300s 超时，claim TTL 必须明显大于调用超时。
            if not self.state.claim_once(once_key,ttl=900):
                self.send(uid,'⏳ 该歌单按钮已处理或正在处理，请勿重复点击。')
                return True
            message_id=message.get('message_id')
            try:
                result=self.apply_import(uid,key,mode)
            except Exception:
                self.state.remove(once_key)
                self.error(uid,{'message':'歌单操作暂时未完成，请稍后重试。'})
                return True
            if result:
                if message_id and chat.get('id'):
                    try:self.tg('editMessageReplyMarkup',chat_id=chat['id'],message_id=message_id,reply_markup={'inline_keyboard':[]})
                    except Exception:pass
            else:
                # 失败/未完成时释放 claim，保留原键盘供用户重试。
                self.state.remove(once_key)
            return True
        if action.startswith('lastfm:'):
            callback_id=cq.get('id')
            if callback_id and not self.state.claim_once('lastfm-callback:'+str(uid)+':'+str(callback_id)):return True
            message_id=(cq.get('message') or {}).get('message_id')
            if action in ('lastfm:backfill','lastfm:backfill_confirm','lastfm:unlink','lastfm:unlink_confirm','lastfm:check','lastfm:start') and message_id:
                revision=(cq.get('message') or {}).get('edit_date') or (cq.get('message') or {}).get('date') or 0
                once='lastfm-button:'+str(uid)+':'+str(chat.get('id'))+':'+str(message_id)+':'+str(revision)+':'+action
                if not self.state.claim_once(once):return True
                self.tg('editMessageReplyMarkup',chat_id=chat['id'],message_id=message_id,reply_markup={'inline_keyboard':[]})
            self.render_lastfm(uid,action.split(':',1)[1],message_id=message_id);return True
        if action in ('sync','stats'):
            self.handle_message({'text':'/'+action,'from':{'id':uid},'chat':{'id':uid,'type':'private'}});return True
        if action.startswith('resolve:'):
            try:
                _,index,choice,version=action.split(':', 3)
                result=self.client.call(uid,'sync_resolve',index=int(index),choice=choice,version=version)
                if result.get('ok'):self.send(uid,'选择已保存，下一轮同步会执行。原有版本有恢复记录，可 /sync 查看进度。')
                else:self.error(uid,result)
            except (ValueError,KeyError):self.send(uid,'此按钮已无效，请重新 /sync。')
        elif action=='signup_retry':
            callback_id=cq.get('id')
            if callback_id and not self.state.claim_once('signup-retry:'+str(uid)+':'+str(callback_id), ttl=120):
                return True
            flow=self.state.get('flow:'+str(uid), allow_expired=True)
            if isinstance(flow, dict) and flow.get('step') == 'signup_submitting':
                self.send(uid,'⏳ 正在创建账号，请稍候，无需重复点击。')
                return True
            password=self._get_password(uid)
            if not isinstance(flow, dict):
                not_expired=False
            else:
                try:
                    not_expired=bool(time.time() <= float(flow.get('until') or 0))
                except (TypeError, ValueError):
                    not_expired=False
            if not isinstance(flow, dict) or flow.get('step')!='signup_confirm' or not password or not not_expired:
                self.clear(uid, tombstone=False)
                self.send(uid,'本次注册会话已过期，请 /signup 重新开始。')
                return True
            username=str(flow.get('username') or '').strip()
            if not username:
                self.clear(uid, tombstone=False)
                self.send(uid,'本次注册会话已过期，请 /signup 重新开始。')
                return True
            self.send(uid,'正在重试创建普通账号并开通音乐库访问…')
            self._submit_signup(uid, username, password)
        elif action=='signup':self.start_navi(uid,True)
        elif action=='navi':self.start_navi(uid,False)
        elif action=='plex':self.start_plex(uid)
        elif action in ('plex_confirm','plex_check','plex_restart'):
            callback_id=cq.get('id')
            if callback_id and not self.state.claim_once('plex-callback:'+str(uid)+':'+str(callback_id)):return True
            message_id=(cq.get('message') or {}).get('message_id')
            result=self.client.call(uid,'plex_restart') if action=='plex_restart' else self.client.call(uid,'plex_confirm',confirm=action=='plex_confirm')
            self.render_plex(uid,result,message_id=message_id)
        elif action=='plex_email':
            self.flow(uid,'plex_email');self.send(uid,'请输入正确的 Plex 注册邮箱，新的授权链接会替换本次旧链接。无需发送 Plex 密码。')
        elif action=='status':self.render_status(uid,self.client.call(uid,'status'))
        elif action=='daily':self.handle_message({'text':'/daily','from':{'id':uid},'chat':{'id':uid,'type':'private'}})
        elif action=='services':
            r=self.client.call(uid,'services')
            if r.get('ok'):self.send(uid,self.esc(r['guide']))
            else:self.error(uid,r)
        elif action.startswith('unbind_ask:'):
            target=action.split(':',1)[1]
            self.confirm_unbind(uid, target)
        elif action.startswith('unbind_do:'):
            target=action.split(':',1)[1]
            res=self.client.call(uid,'unbind',target=target)
            if res.get('ok'):
                self.clear(uid, tombstone=False)
                self.send(uid,'✅ '+self.esc(res.get('message') or '已解绑。'))
                self.render_status(uid, res)
            else:
                self.error(uid, res)
        elif action=='notify:toggle':
            res = self.client.call(uid, 'sub_notify_toggle')
            if not res.get('ok'):
                self.error(uid, res)
            else:
                enabled = bool(res.get('sub_notify_enabled', True))
                if enabled:
                    self.send(uid, '🔔 已开启「订阅入库完成通知」，后续订阅入库完成后会私聊汇总通知你。',
                              keyboard=[[{'text': '查看账号状态', 'callback_data': 'acct:status'}]])
                else:
                    self.send(uid, '🔕 已关闭「订阅入库完成通知」（提交订阅时的入队回执仍照常发送）。',
                              keyboard=[[{'text': '查看账号状态', 'callback_data': 'acct:status'}]])
        elif action=='sub:list':
            self.render_subscriptions(uid)
        elif action=='sub:checkall':
            res = self.client.call(uid, 'musicops_sub', op='check_all')
            if not res.get('ok'):
                self.error(uid, res)
                return True
            if res.get('already_running'):
                self.send(uid, '⏳ 已有后台一键刷新任务正在进行中，请稍候完成后再试。')
                return True
            cnt = int(res.get('count') or 0)
            if cnt == 0:
                self.send(uid, '📭 当前没有可刷新的订阅。')
            else:
                self.send(uid, f'⚡ 已触发后台刷新 {cnt} 个订阅，发现的新内容会自动入库。')
            self._async_sync_user_sub_playlists(uid)
        elif action=='sub:once_track':
            self.flow(uid, 'once_track')
            self.send(uid, '🎵 <b>单曲入库</b>\n发送 <code>歌手 歌名</code> 检索，/cancel 取消。')
        elif action.startswith('sub:pick_track:'):
            parts = action.split(':')
            mode = parts[2] if len(parts) > 2 else 'single'
            idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
            batch_id = parts[4] if len(parts) > 4 else ''
            state_key = f'sub-tracks:{uid}:{batch_id}' if batch_id else ('sub-tracks:' + str(uid))
            cands = self.state.get(state_key) or []
            if 0 <= idx < len(cands):
                c = cands[idx]
                full_alb = (mode == 'album')
                res = self.client.call(uid, 'musicops_sub', op='add_track', artist=c['artist'], title=c['title'], album=c['album'], year=c['year'], full_album=full_alb)
                if not res.get('ok'):
                    self.error(uid, res)
                else:
                    tag = '整张专辑' if full_alb else '此版本单曲'
                    self.send(uid, f'✅ 已提交入库（{tag}）：<b>{self.esc(c.get("artist"))} - {self.esc(c.get("title"))}</b>（{self.esc(c.get("album") or "未知专辑")}）')
            else:
                self.send(uid, '⚠️ 该选曲列表已过期，请重新发送歌名检索。')
        elif action.startswith('sub:import_pl:'):
            ikey = action.split(':', 2)[2]
            raw_item = self.state.get('sub-import:' + ikey)
            if not raw_item:
                self.send(uid, '该歌单同步按钮已过期，请重新发送歌单链接。')
            elif not self.state.claim_once('sub-import-used:' + ikey, ttl=300):
                self.send(uid, '⏳ 正在处理该歌单同步，请勿重复点击。')
            else:
                if isinstance(raw_item, dict):
                    raw_url = str(raw_item.get('url') or '')
                    sub_pid = str(raw_item.get('playlist_id') or '')
                    is_sub = bool(raw_item.get('subscribe'))
                    sub_name = str(raw_item.get('name') or '')
                    sub_plat = str(raw_item.get('platform') or '')
                else:
                    raw_url = str(raw_item)
                    sub_pid, is_sub, sub_name, sub_plat = '', False, '', ''
                url = self._normalize_playlist_import_url(raw_url, platform=sub_plat)
                self.send(uid, '📂 正在创建你的 Navidrome 私有歌单…')
                try:
                    applied = self.start_import(uid, url, auto_apply=True, skip_auto_fill=True)
                except Exception:
                    self.state.remove('sub-import-used:' + ikey)
                    self.send(uid, '歌单同步暂时失败，请稍后重新点击重试。')
                    return True
                if not (isinstance(applied, dict) and applied.get('nav_id')):
                    self.state.remove('sub-import-used:' + ikey)
                elif is_sub:
                    reg = self.client.call(
                        uid, 'playlist_import', stage='register_sync',
                        url=url, playlist_id=sub_pid,
                        name=applied.get('name') or sub_name,
                        nav_pl_id=applied.get('nav_id') or '',
                    )
                    if reg.get('ok'):
                        self.send(uid, '🔄 已开启自动同步：后续新增及补齐的曲目会自动加入你的 Navidrome & Plex 私有歌单。')
        elif action == 'sub:charts':
            self.send(uid, '<b>🏆 排行榜订阅</b>\n点击即可订阅并入库（Apple Music 美/日区、网易云热歌榜）：', keyboard=self._sub_chart_keyboard())
        elif action.startswith('sub:chart:'):
            parts = action.split(':')
            target = parts[2] if len(parts) > 2 else 'us'
            extras = parts[3:]
            sub = 'once' not in extras
            if target in ('netease', 'hot', '热歌榜'):
                self.do_sub_chart_flow(uid, 'netease', subscribe=sub)
            else:
                raw = target + (' songs' if 'songs' in extras else '')
                self.do_sub_chart_flow(uid, raw, subscribe=sub)
        elif action=='sub:direct_dl':
            self.start_direct_dl(uid)
        elif action.startswith('sub:qdl_pick:'):
            parts = action.split(':')
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            batch_id = parts[3] if len(parts) > 3 else ''
            state_key = f'qdl-cands:{uid}:{batch_id}' if batch_id else ('qdl-cands:' + str(uid))
            once_key = f'qdl-pick:{uid}:{batch_id}:{idx}'
            if not self.state.claim_once(once_key, ttl=900):
                self.send(uid, '⏳ 该曲目已提交下载，请勿重复点击。')
                return True
            items = self.state.get(state_key) or []
            if 0 <= idx < len(items):
                it = items[idx]
                self.send(uid, f'⏳ 正在从 Qobuz 拉取无损文件：<b>{self.esc(it.get("artist",""))} - {self.esc(it.get("title",""))}</b>，稍候直接发送到聊天窗口…')
                try:
                    res = self.client.call(uid, 'musicops_sub', op='qobuz_dl', track_id=str(it.get('id','')), title=str(it.get('title','')), artist=str(it.get('artist','')))
                except Exception as err:
                    self.state.remove(once_key)
                    self.error(uid, {'message': '直下提交失败，请稍后重试。'})
                    return True
                if not res.get('ok'):
                    self.state.remove(once_key)
                    self.error(uid, res)
                else:
                    message = cq.get('message') or {}
                    message_id = message.get('message_id')
                    if message_id and chat.get('id'):
                        target_cb = 'acct:' + action
                        markup = message.get('reply_markup')
                        kb = None
                        if isinstance(markup, dict) and isinstance(markup.get('inline_keyboard'), list):
                            new_kb = []
                            removed = False
                            for row in markup['inline_keyboard']:
                                if not isinstance(row, list):
                                    continue
                                kept = []
                                for btn in row:
                                    if isinstance(btn, dict) and btn.get('callback_data') == target_cb:
                                        removed = True
                                    else:
                                        kept.append(btn)
                                if kept:
                                    new_kb.append(kept)
                            if removed:
                                kb = new_kb
                        # 仅在 payload 合法且找到目标按钮时局部移除；无 reply_markup 或找不到时不动原键盘。
                        if kb is not None:
                            try:
                                self.tg('editMessageReplyMarkup', chat_id=chat['id'], message_id=message_id, reply_markup={'inline_keyboard': kb})
                            except Exception:
                                pass
            else:
                self.state.remove(once_key)
                self.send(uid, '⚠️ 该直下列表已过期，请重新检索。')
        elif action.startswith('sub:pl_scope:'):
            parts = action.split(':')
            scope = parts[2] if len(parts) > 2 else 'single'
            pkey = parts[3] if len(parts) > 3 else ''
            saved = self.state.get('pl-scope:' + pkey)
            if not saved:
                self.send(uid, '该选择已过期，请重新在 /sub 中发送歌单链接。')
            else:
                saved['scope'] = 'album' if scope == 'album' else 'single'
                self.state.put('pl-scope:' + pkey, saved, ttl=3600)
                mode_txt = '订阅歌单' if saved.get('subscribe') else '入库歌单'
                scope_txt = '整张专辑' if saved['scope'] == 'album' else '仅单曲'
                txt = (
                    f'📂 <b>{mode_txt}（2/2）</b> · 范围：<b>{scope_txt}</b>\n'
                    '是否同步建到你的个人歌单？'
                )
                kb = [
                    [{'text': '✅ 是，同步建个人歌单', 'callback_data': f'acct:sub:pl_sync:yes:{pkey}'}],
                    [{'text': '⏭ 否，仅入库曲库', 'callback_data': f'acct:sub:pl_sync:no:{pkey}'}],
                    [{'text': '取消', 'callback_data': 'acct:cancel'}],
                ]
                message_id = (cq.get('message') or {}).get('message_id')
                if message_id and chat.get('id'):
                    self.tg('editMessageText', chat_id=chat['id'], message_id=message_id, text=txt, parse_mode='HTML', reply_markup={'inline_keyboard': kb})
                else:
                    self.send(uid, txt, keyboard=kb)
        elif action.startswith('sub:pl_sync:'):
            parts = action.split(':')
            sync_choice = parts[2] if len(parts) > 2 else 'no'
            pkey = parts[3] if len(parts) > 3 else ''
            saved = self.state.get('pl-scope:' + pkey)
            if not saved:
                self.send(uid, '该选择已过期，请重新在 /sub 中发送歌单链接。')
            elif not self.state.claim_once('pl-sync-used:' + pkey, ttl=3600):
                self.send(uid, '⚠️ 该歌单已提交处理，请勿重复点击。')
            else:
                message_id = (cq.get('message') or {}).get('message_id')
                if message_id and chat.get('id'):
                    self.tg('editMessageReplyMarkup', chat_id=chat['id'], message_id=message_id, reply_markup={'inline_keyboard': []})
                try:
                    ok = self.do_sub_add(
                        uid,
                        'playlist',
                        saved['target'],
                        subscribe=saved.get('subscribe', True),
                        complete_album=(saved.get('scope') == 'album'),
                        auto_import_playlist=(sync_choice == 'yes'),
                    )
                    if ok is False:
                        self.state.remove('pl-sync-used:' + pkey)
                except Exception:
                    self.state.remove('pl-sync-used:' + pkey)
                    raise
        elif action=='sub:manage' or action.startswith('sub:manage:'):
            page = 0
            if action.startswith('sub:manage:'):
                raw_p = action.split(':', 2)[2]
                if raw_p.isdigit():
                    page = int(raw_p)
            self.render_sub_manage(uid, page=page)
        elif action in ('sub:add_playlist','sub:once_playlist'):
            sub = (action == 'sub:add_playlist')
            self.flow(uid, 'sub_playlist' if sub else 'once_playlist')
            title = '📡 <b>订阅歌单</b>' if sub else '📥 <b>单次入库歌单</b>'
            self.send(uid, title + '\n发送公开歌单链接或分享文案即可（支持网易云、QQ、汽水、Spotify、Apple Music 等）。\n/cancel 取消。')
        elif action in ('sub:add_artist','sub:once_artist'):
            sub = (action == 'sub:add_artist')
            self.flow(uid, 'sub_artist' if sub else 'once_artist')
            title = '🎤 <b>订阅歌手</b>' if sub else '📥 <b>单次入库歌手</b>'
            self.send(uid, title + '\n发送歌手名称即可，/cancel 取消。')
        elif action in ('sub:add_album','sub:once_album'):
            sub = (action == 'sub:add_album')
            self.flow(uid, 'sub_album' if sub else 'once_album')
            title = '📀 <b>订阅专辑</b>' if sub else '💿 <b>单次入库专辑</b>'
            self.send(uid, title + '\n发送 <code>歌手 - 专辑</code>（可选年份），/cancel 取消。')
        elif action.startswith('sub:pick:'):
            parts = action.split(':')
            if len(parts) == 4:
                self.handle_sub_pick(uid, parts[2], parts[3])
        elif action.startswith('sub:check:'):
            raw_ref = action.split(':', 2)[2]
            pid, sub_name = self._resolve_sub_ref(uid, raw_ref)
            if not pid:
                self.send(uid, '⚠️ 该订阅操作按钮已过期，请刷新订阅管理列表。')
                return True
            check_key = (int(uid), str(pid))
            with self._sub_check_lock:
                if check_key in self._sub_check_running:
                    self.send(uid, '⏳ 该订阅正在后台检查中，请稍候完成后再试。')
                    return True
                self._sub_check_running.add(check_key)
            self.send(uid, '🔄 正在后台检查订阅并更新新增曲目，完成后通知你…')

            def _bg_check(target_uid=uid, target_pid=pid, target_name=sub_name, lock_key=check_key):
                try:
                    res = self.client.call(target_uid, 'musicops_sub', op='check', playlist_id=target_pid)
                    if res.get('ok'):
                        checked = res.get('checked') or {}
                        detail = str(checked.get('message') or '').strip()
                        lbl = self._sub_display_label(target_uid, target_pid, target_name)
                        msg_txt = '✅ 检查完成：' + lbl + '，新增入库：' + str(checked.get('queued', 0)) + ' 项'
                        if detail:
                            msg_txt += '\n详情：' + self.esc(detail[:160])
                        self.send(target_uid, msg_txt)
                        self._async_sync_user_sub_playlists(target_uid, playlist_id=target_pid)
                    else:
                        self.error(target_uid, res)
                except Exception as exc:
                    LOG.warning('后台检查订阅失败 uid=%s pid=%s: %s', target_uid, target_pid, exc)
                    self.error(target_uid, {'message': '检查订阅暂时未完成，请稍后重试。'})
                finally:
                    with self._sub_check_lock:
                        self._sub_check_running.discard(lock_key)

            threading.Thread(target=_bg_check, daemon=True).start()
        elif action.startswith('sub:pause:') or action.startswith('sub:resume:'):
            paused = action.startswith('sub:pause:')
            raw_ref = action.split(':', 2)[2]
            pid, sub_name = self._resolve_sub_ref(uid, raw_ref)
            if not pid:
                self.send(uid, '⚠️ 该订阅操作按钮已过期，请刷新订阅管理列表。')
                return True
            res = self.client.call(uid, 'musicops_sub', op='pause', playlist_id=pid, paused=paused)
            if res.get('ok'):
                lbl = self._sub_display_label(uid, pid, sub_name)
                self.send(uid, ('⏸ 已暂停订阅：' if paused else '▶️ 已恢复订阅：') + lbl)
                self.render_sub_manage(uid)
            else:
                self.error(uid, res)
        elif action.startswith('sub:del_ask:'):
            raw_ref = action.split(':', 2)[2]
            pid, sub_name = self._resolve_sub_ref(uid, raw_ref)
            if not pid:
                self.send(uid, '⚠️ 该订阅操作按钮已过期，请刷新订阅管理列表。')
                return True
            cb_ref = self._sub_cb_ref(uid, pid, sub_name)
            lbl = self._sub_display_label(uid, pid, sub_name)
            id_line = f'订阅：{lbl}' if not self._is_admin(uid) else f'ID：<code>{self.esc(pid)}</code>' + (f'（{self.esc(sub_name)}）' if sub_name else '')
            self.send(
                uid,
                f'⚠️ <b>确认取消订阅？</b>\n{id_line}\n取消后将停止自动追新并解除个人歌单同步，已入库歌曲不会被删除。',
                keyboard=[
                    [{'text': '✅ 确认取消订阅', 'callback_data': f'acct:sub:del:{cb_ref}'}],
                    [{'text': '⬅️ 返回管理列表', 'callback_data': 'acct:sub:manage:0'}],
                ],
            )
        elif action.startswith('sub:del:'):
            raw_ref = action.split(':', 2)[2]
            pid, sub_name = self._resolve_sub_ref(uid, raw_ref)
            if not pid:
                self.send(uid, '⚠️ 该订阅操作按钮已过期，请刷新订阅管理列表。')
                return True
            res = self.client.call(uid, 'musicops_sub', op='delete', playlist_id=pid)
            if res.get('ok'):
                lbl = self._sub_display_label(uid, pid, sub_name)
                unreg = self.client.call(uid, 'playlist_import', stage='unregister_sync', playlist_id=pid)
                if not isinstance(unreg, dict) or not unreg.get('ok'):
                    err_msg = self.esc((unreg or {}).get('message') or '账号服务未确认') if isinstance(unreg, dict) else '账号服务未响应'
                    self.send(uid, f'⚠️ 已取消 MusicOps 订阅：{lbl}\n但解除个人歌单自动同步失败（{err_msg}），请稍后重试或联系管理员。')
                else:
                    self.send(uid, '🗑 已取消订阅：' + lbl)
                self.render_sub_manage(uid)
            else:
                self.error(uid, res)
        elif action=='cancel':
            had_am = self._am_has_flow(uid)
            self.clear(uid);self._clear_merge_session(uid);self.client.call(uid,'cancel')
            if had_am:
                self._am_abort_flow(uid, call_cancel=True)
            self._ncm_cancel_poll(uid, notify=False)
            self.send(uid,'已取消当前操作。')
        return True
    def render_lastfm(self,uid,operation='status',message_id=None):
        def reply(text,keyboard=None):
            if message_id:
                # Navigation updates one panel. A slow/uncertain Telegram response
                # must never cause a fallback send and duplicate visible messages.
                return self.tg('editMessageText',chat_id=uid,message_id=message_id,text=text,parse_mode='HTML',reply_markup={'inline_keyboard':keyboard or []})
            return self.send(uid,text,keyboard=keyboard)
        operation,_,query=operation.partition(' ')
        operation=operation.lower()
        if operation=='unlink':
            reply('解除后停止本系统提交听歌记录与同步喜欢，Last.fm 已有数据保留。确认解除？',keyboard=[[{'text':'确认解除 Last.fm','callback_data':'acct:lastfm:unlink_confirm'},{'text':'返回','callback_data':'acct:lastfm:status'}]])
            return
        if operation=='backfill':
            reply('补传近14天内保存了准确时间戳的真实听歌记录？这些记录会进入你的 Last.fm 个人档案，后台会先核对重复记录。',keyboard=[[{'text':'确认补传近14天记录','callback_data':'acct:lastfm:backfill_confirm'},{'text':'返回','callback_data':'acct:lastfm:status'}]])
            return
        if operation=='backfill_confirm':operation='backfill'
        if operation=='unlink_confirm':operation='unlink'
        if operation not in ('status','start','check','unlink','recent','tracks','artists','albums','tags','friends','weekly','info','artist','album','similar','search','tag','untag','profile','backfill'):
            reply('用法：/lastfm，打开授权、听歌记录与个人音乐档案。');return
        result=self.client.call(uid,'lastfm',operation=operation,query=query)
        if not result.get('ok'):return reply(self.esc(result.get('message') or '操作未完成，请稍后 /lastfm 重试。'),keyboard=[[{'text':'返回 Last.fm 状态','callback_data':'acct:lastfm:status'}]])
        keyboard=[]
        if result.get('url'):
            keyboard.append([{'text':'打开 Last.fm 官方授权','url':result['url']}])
            keyboard.append([{'text':'已授权，检查绑定','callback_data':'acct:lastfm:check'}])
        else:
            keyboard.append([{'text':'授权绑定 / 重新授权','callback_data':'acct:lastfm:start'},{'text':'刷新状态','callback_data':'acct:lastfm:status'}])
            keyboard.extend([[{'text':'最近播放','callback_data':'acct:lastfm:recent'},{'text':'歌曲榜','callback_data':'acct:lastfm:tracks'}],
                             [{'text':'艺人榜','callback_data':'acct:lastfm:artists'},{'text':'专辑榜','callback_data':'acct:lastfm:albums'}],
                             [{'text':'个人风格','callback_data':'acct:lastfm:tags'},{'text':'好友','callback_data':'acct:lastfm:friends'},{'text':'周榜','callback_data':'acct:lastfm:weekly'}],
                             [{'text':'个人档案','callback_data':'acct:lastfm:profile'},{'text':'补传近14天记录','callback_data':'acct:lastfm:backfill'}],
                             [{'text':'解除 Last.fm 绑定','callback_data':'acct:lastfm:unlink'}]])
        text=result.get('text','Last.fm')
        if operation=='status':text+='\n\n更多：/lastfm info 歌手 | 歌名；artist 歌手；album 歌手 | 专辑；similar 歌手 | 歌名；search 搜索词；tag 或 untag 歌手 | 歌名 | 标签。\nLast.fm 旧电台/歌单 API 已停止提供；每日推荐仍在 Plex 和 Navi 的私人歌单中更新。'
        reply(self.esc(text),keyboard=keyboard)
    PLAYLIST_HOSTS=('music.163.com','y.music.163.com','163cn.tv','163cn.link',
                    'y.qq.com','c.y.qq.com','c6.y.qq.com','i.y.qq.com',
                    'kugou.com','t1.kugou.com','t2.kugou.com','kuwo.cn','m.kuwo.cn',
                    'qishui.douyin.com','music.douyin.com','v.douyin.com','douyin.com','luna.music.douyin.com',
                    'music.migu.cn','migu.cn','bilibili.com','b23.tv','music.apple.com','itunes.apple.com',
                    'open.spotify.com','spotify.com','spotify.link',
                    'music.youtube.com','youtube.com','youtu.be',
                    'qobuz.com','open.qobuz.com','deezer.com','deezer.page.link','link.deezer.com')
    def playlist_link(self,text):
        match=re.search(r'(?:https?://)?[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s<>]*',text or '')
        if not match:return None
        url=match.group(0).rstrip('.,;!?)]}\'\"\u3001\u3002\uff0c\uff1b\uff1a\uff09\uff3d\uff5d\u3011\u300b\u3009\u300d\u201d')
        if not re.match(r'^https?://', url, re.I):
            url='https://'+url
        from urllib.parse import urlparse
        host=(urlparse(url).hostname or '').lower().rstrip('.')
        if not host:return None
        return url if any(host==h or host.endswith('.'+h) for h in self.PLAYLIST_HOSTS) else None
    def _normalize_playlist_import_url(self, target, platform=''):
        """将歌单 URL 或纯数字歌单 ID 规范化为 playlist_import 可识别的标准 URL。"""
        link = self.playlist_link(target)
        if link:
            try:
                import musicops_bridge
                return musicops_bridge._normalize_netease_playlist_url(link)
            except Exception:
                return link
        raw = str(target or '').strip()
        if re.fullmatch(r'\d{4,15}', raw):
            plat = str(platform or '').strip().lower()
            if plat in ('qq', 'qqmusic'):
                return f'https://y.qq.com/n/ryqq/playlist/{raw}'
            return f'https://music.163.com/playlist?id={raw}'
        return raw
    def offer_login(self,uid,url,platform):
        """聊天内扫码/Cookie 登录链路未接入底层实现，统一降级为 MusicOps 网页端登录提示。"""
        label={'netease':'网易云音乐','qqmusic':'QQ 音乐','qishui':'汽水音乐','kugou':'酷狗音乐',
               'kuwo':'酷我音乐','migu':'咪咕音乐','bilibili':'bilibili','applemusic':'Apple Music',
               'spotify':'Spotify','youtube':'YouTube Music'}.get(platform,platform)
        self.send(uid,'这个歌单需要登录 <b>'+self.esc(label)+'</b>。请先在 MusicOps 网页端登录对应平台，再回来重新发送歌单链接。')
    _MERGE_PAGE_SIZE = 8
    def _default_merge_name(self):
        return '合并歌单 ' + time.strftime('%m-%d')
    def _merge_session_key(self, uid):
        return 'merge:' + str(uid)
    def _get_merge_session(self, uid):
        value = self.state.get(self._merge_session_key(uid))
        return value if isinstance(value, dict) else {}
    def _save_merge_session(self, uid, data):
        self.state.put(self._merge_session_key(uid), data, ttl=3600)
    def _clear_merge_session(self, uid):
        self.state.remove(self._merge_session_key(uid))
        self.state.remove('merge:missing:' + str(uid))
    def _extract_merge_online_urls(self, raw):
        urls = []
        seen = set()
        for token in re.split(r'[\s,;]+', str(raw or '').strip()):
            link = self.playlist_link(token)
            if link and link not in seen:
                seen.add(link)
                urls.append(link)
        return urls
    def _show_merge_menu(self, uid):
        self.clear(uid, tombstone=False)
        self._clear_merge_session(uid)
        text = (
            '🔀 <b>合并歌单</b>\n'
            '选择合并方式，或直接发 <code>/merge 链接1 链接2</code>。'
        )
        keyboard = [
            [{'text': '📂 合并我的已有歌单', 'callback_data': 'merge:mode:local'}],
            [{'text': '🌐 在线歌单 + 本地歌单合并', 'callback_data': 'merge:mode:online'}],
            [{'text': '❌ 取消', 'callback_data': 'merge:cancel'}],
        ]
        self.send(uid, text, keyboard=keyboard)
    def _load_merge_lists(self, uid):
        result = self.client.call(uid, 'playlist_import', stage='list_nav')
        if not result.get('ok'):
            self.error(uid, result)
            return None
        return [pl for pl in (result.get('playlists') or []) if isinstance(pl, dict) and str(pl.get('id') or '').strip()]
    def _merge_page_keyboard(self, session, prefix, action_prefix, page):
        lists = session.get('lists') or []
        page_size = self._MERGE_PAGE_SIZE
        page_count = max(1, (len(lists) + page_size - 1) // page_size)
        page = max(0, min(page, page_count - 1))
        start = page * page_size
        rows = []
        selected = set(session.get('selected') or [])
        for idx in range(start, min(start + page_size, len(lists))):
            pl = lists[idx]
            checked = idx in selected
            mark = '✅' if checked else '⬜'
            label = f'{mark} {str(pl.get("name") or "")} ({pl.get("song_count", 0)}首)'
            rows.append([{'text': label, 'callback_data': f'{prefix}:{idx}'}])
        nav_row = []
        if page > 0:
            nav_row.append({'text': '⬅️ 上一页', 'callback_data': f'{action_prefix}:{page - 1}'})
        if page + 1 < page_count:
            nav_row.append({'text': '下一页 ➡️', 'callback_data': f'{action_prefix}:{page + 1}'})
        if nav_row:
            rows.append(nav_row)
        return page, rows
    def _show_merge_local_select(self, uid, page=0):
        lists = self._load_merge_lists(uid)
        if lists is None:
            return
        if len(lists) < 2:
            self._clear_merge_session(uid)
            self.send(
                uid,
                '当前只有 ' + str(len(lists)) + ' 个本地歌单，无法多选合并。\n可以先用下方模式把在线歌单和本地歌单合并，或直接发送外部歌单链接。',
                keyboard=[[{'text': '🌐 在线歌单 + 本地歌单合并', 'callback_data': 'merge:mode:online'}],
                          [{'text': '❌ 取消', 'callback_data': 'merge:cancel'}]],
            )
            return
        session = self._get_merge_session(uid)
        session.update({'mode': 'local', 'lists': lists, 'selected': session.get('selected') or [], 'page': page})
        self._save_merge_session(uid, session)
        page, rows = self._merge_page_keyboard(session, 'merge:toggle', 'merge:page', page)
        selected = set(session.get('selected') or [])
        text = (
            '📂 <b>合并我的已有歌单</b>\n'
            '点击歌单切换选中，至少选择 2 个。\n'
            f'已选：<b>{len(selected)}</b> 个 · 第 {page + 1} 页'
        )
        rows.append([{'text': f'➡️ 下一步：选合并目标 (已选 {len(selected)} 个)', 'callback_data': 'merge:local_next'}])
        rows.append([{'text': '❌ 取消', 'callback_data': 'merge:cancel'}])
        self.send(uid, text, keyboard=rows)
    def _show_merge_online_select(self, uid, page=0, preserve_progress=False):
        lists = self._load_merge_lists(uid)
        if lists is None:
            return
        if not lists:
            self._clear_merge_session(uid)
            self.send(uid, '当前还没有可合并的 Navidrome 歌单。可以先发送外部歌单链接导入，或直接用命令行合并多个在线歌单。')
            return
        session = self._get_merge_session(uid)
        local_idx = session.get('local_idx') if preserve_progress else None
        urls = list(session.get('urls') or []) if preserve_progress else []
        if isinstance(local_idx, int) and not (0 <= local_idx < len(lists)):
            local_idx, urls = None, []
        session.update({
            'mode': 'online', 'lists': lists, 'selected': [], 'page': page,
            'local_idx': local_idx, 'urls': urls,
        })
        self._save_merge_session(uid, session)
        page, rows = self._merge_page_keyboard(session, 'merge:pick_local', 'merge:page', page)
        if isinstance(local_idx, int):
            picked = lists[local_idx]
            text = (
                '🌐 <b>在线歌单 + 本地歌单合并</b>\n'
                '已选本地歌单：<b>' + self.esc(picked.get('name')) + '</b>；可继续发送在线链接，或重新点选。\n'
                f'共 {len(lists)} 个歌单 · 第 {page + 1} 页'
            )
        else:
            text = (
                '🌐 <b>在线歌单 + 本地歌单合并</b>\n'
                '先选择一个要合并的本地歌单。\n'
                f'共 {len(lists)} 个歌单 · 第 {page + 1} 页'
            )
        rows.append([{'text': '❌ 取消', 'callback_data': 'merge:cancel'}])
        self.send(uid, text, keyboard=rows)
    def _show_merge_targets(self, uid):
        session = self._get_merge_session(uid)
        lists = session.get('lists') or []
        selected = [int(i) for i in (session.get('selected') or []) if str(i).isdigit()]
        if len(selected) < 2:
            self.send(uid, '至少需要选择 2 个歌单才能合并。')
            return
        rows = []
        for idx in selected:
            pl = lists[idx] if 0 <= idx < len(lists) else None
            if not pl:
                continue
            rows.append([{
                'text': '📌 合并进「' + str(pl.get('name') or '') + '」',
                'callback_data': f'merge:target:{idx}',
            }])
        rows.append([{'text': '✨ 合并为新歌单', 'callback_data': 'merge:target:new'}])
        rows.append([{'text': '⬅️ 重新选择歌单', 'callback_data': 'merge:mode:local'}])
        rows.append([{'text': '❌ 取消', 'callback_data': 'merge:cancel'}])
        self.send(
            uid,
            '📌 <b>选择合并目标</b>\n选中目标歌单后，其余已选歌单会去重追加进去；也可另存为新歌单。',
            keyboard=rows,
        )
    def _ask_merge_new_name(self, uid, session, online=False):
        step = 'merge_online_new_name' if online else 'merge_new_name'
        default_action = 'merge:online_default_name' if online else 'merge:default_name'
        self.flow(uid, step, merge_mode=session.get('mode') or ('online' if online else 'local'))
        self.send(
            uid,
            '✨ 请输入<b>新歌单名称</b>（不超过 120 字），或点击下方按钮使用默认名。\n/cancel 可取消。',
            keyboard=[[{'text': '⚡ 使用默认名（合并歌单 MM-DD）', 'callback_data': default_action}],
                      [{'text': '❌ 取消', 'callback_data': 'merge:cancel'}]],
        )
    @staticmethod
    def _merge_claim_key(uid, target_name, sources, target_playlist_id):
        payload = json.dumps([str(target_name or ''), list(sources or []),
                              str(target_playlist_id or '')], ensure_ascii=False)
        return 'merge-run:' + str(uid) + ':' + hashlib.sha1(payload.encode('utf-8')).hexdigest()[:16]
    def _execute_merge(self, uid, target_name, sources, target_playlist_id=''):
        claim_key = self._merge_claim_key(uid, target_name, sources, target_playlist_id)
        if not self.state.claim_once(claim_key, ttl=900):
            self.send(uid, '⏳ 该合并正在处理，请勿重复点击。')
            return None
        try:
            self.send(uid, '⏳ 正在合并歌单，请稍候…')
            result = self.client.call(
                uid,
                'playlist_import',
                stage='merge',
                name=target_name or '',
                sources=sources or [],
                target_playlist_id=target_playlist_id or '',
            )
        finally:
            self.state.remove(claim_key)
        self.clear(uid, tombstone=False)
        self._clear_merge_session(uid)
        if not result.get('ok'):
            self.error(uid, result)
            return result
        self._render_merge_result(uid, result)
        return result
    def _render_merge_result(self, uid, result):
        lines = [
            '✅ <b>已合并歌单</b>',
            '<b>' + self.esc(result.get('name')) + '</b>',
            '共 <b>' + str(result.get('total_count', 0)) + '</b> 首'
            '（新增 ' + str(result.get('added_count', 0)) + ' · 去重 ' + str(result.get('skipped_dup_count', 0))
            + ' · 缺失 ' + str(result.get('missing_count', 0)) + '）',
        ]
        plex_status = str(result.get('plex_sync_status') or '').strip()
        if plex_status:
            lines.append('Plex：' + self.esc(plex_status))
        problem_sources = [s for s in (result.get('sources') or []) if isinstance(s, dict) and s.get('error')]
        if problem_sources:
            lines.append('')
            lines.append('<b>部分来源未合并：</b>')
            for src in problem_sources[:5]:
                lines.append('• ' + self.esc(src.get('title') or src.get('source')) + '：' + self.esc(src.get('error')))
            if len(problem_sources) > 5:
                lines.append('…另有 ' + str(len(problem_sources) - 5) + ' 个来源失败')
        missing_urls = [str(x) for x in (result.get('missing_urls') or []) if str(x or '').strip()]
        keyboard = []
        if missing_urls:
            self.state.put('merge:missing:' + str(uid), missing_urls, ttl=3600)
            lines.append('')
            lines.append('有曲库缺失的在线链接，可单次导入或订阅补齐：')
            for idx, url in enumerate(missing_urls[:5]):
                keyboard.append([{
                    'text': '📥 用 /sub 补齐来源 ' + str(idx + 1),
                    'callback_data': f'merge:sub_missing:{idx}',
                }])
            if len(missing_urls) > 5:
                lines.append('…另有 ' + str(len(missing_urls) - 5) + ' 个来源有缺失')
        self.send(uid, '\n'.join(lines), keyboard=keyboard or None)
    def _handle_merge_callback(self, cq, action, chat):
        uid = (cq.get('from') or {}).get('id')
        parts = action.split(':')
        if action == 'merge:menu':
            self._show_merge_menu(uid)
            return True
        if action == 'merge:cancel':
            self.clear(uid, tombstone=False)
            self._clear_merge_session(uid)
            self.send(uid, '已取消合并。')
            return True
        if action == 'merge:mode:local':
            self.clear(uid, tombstone=False)
            self._clear_merge_session(uid)
            self._show_merge_local_select(uid)
            return True
        if action == 'merge:mode:online':
            self.clear(uid, tombstone=False)
            self._clear_merge_session(uid)
            self._show_merge_online_select(uid)
            return True
        if action.startswith('merge:page:'):
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            session = self._get_merge_session(uid)
            mode = session.get('mode')
            if mode == 'local':
                self._show_merge_local_select(uid, page)
            elif mode == 'online':
                self._show_merge_online_select(uid, page, preserve_progress=True)
            else:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
            return True
        if action.startswith('merge:toggle:'):
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            selected = set(int(i) for i in (session.get('selected') or []) if str(i).isdigit())
            if 0 <= idx < len(lists):
                if idx in selected:
                    selected.remove(idx)
                else:
                    selected.add(idx)
                session['selected'] = sorted(selected)
                self._save_merge_session(uid, session)
                self._show_merge_local_select(uid, int(session.get('page') or 0))
            else:
                self.send(uid, '该歌单已过期，请重新 /merge。')
            return True
        if action == 'merge:local_next':
            self._show_merge_targets(uid)
            return True
        if action == 'merge:target:new':
            session = self._get_merge_session(uid)
            self._ask_merge_new_name(uid, session, online=False)
            return True
        if action.startswith('merge:target:'):
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            selected = [int(i) for i in (session.get('selected') or []) if str(i).isdigit()]
            if not (0 <= idx < len(lists)) or idx not in selected:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            sources = [str(lists[i].get('id') or '') for i in selected if i != idx and 0 <= i < len(lists)]
            self._execute_merge(
                uid,
                str(lists[idx].get('name') or ''),
                sources,
                target_playlist_id=str(lists[idx].get('id') or ''),
            )
            return True
        if action == 'merge:default_name':
            session = self._get_merge_session(uid)
            selected = [int(i) for i in (session.get('selected') or []) if str(i).isdigit()]
            lists = session.get('lists') or []
            if len(selected) < 2:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            sources = [str(lists[idx].get('id') or '') for idx in selected if 0 <= idx < len(lists)]
            self._execute_merge(uid, self._default_merge_name(), sources, target_playlist_id='')
            return True
        if action.startswith('merge:pick_local:'):
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            if not (0 <= idx < len(lists)):
                self.send(uid, '该本地歌单列表已过期，请重新 /merge。')
                return True
            session['local_idx'] = idx
            session['urls'] = []
            self._save_merge_session(uid, session)
            self.flow(uid, 'merge_online_url', merge_mode='online')
            self.send(
                uid,
                '🌐 已选择本地歌单：<b>' + self.esc(lists[idx].get('name')) + '</b>\n'
                '请直接发送 1 个或多个在线歌单链接（空格或换行分隔）。\n'
                '支持网易云、QQ、酷狗、酷我、咪咕、汽水、Spotify、Apple Music、YouTube。\n/cancel 可取消。',
            )
            return True
        if action.startswith('merge:online_exec:'):
            choice = parts[2] if len(parts) > 2 else ''
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            local_idx = session.get('local_idx')
            urls = [str(x) for x in (session.get('urls') or [])]
            if not isinstance(local_idx, int) or not (0 <= local_idx < len(lists)) or not urls:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            local = lists[local_idx]
            local_id = str(local.get('id') or '')
            sources = [local_id] + urls
            if choice == 'append':
                self._execute_merge(
                    uid,
                    str(local.get('name') or ''),
                    sources,
                    target_playlist_id=local_id,
                )
            elif choice == 'new':
                self._ask_merge_new_name(uid, session, online=True)
            return True
        if action == 'merge:online_default_name':
            session = self._get_merge_session(uid)
            lists = session.get('lists') or []
            local_idx = session.get('local_idx')
            urls = [str(x) for x in (session.get('urls') or [])]
            if not isinstance(local_idx, int) or not (0 <= local_idx < len(lists)) or not urls:
                self.send(uid, '该合并会话已过期，请重新发送 /merge。')
                return True
            sources = [str(lists[local_idx].get('id') or '')] + urls
            self._execute_merge(uid, self._default_merge_name(), sources, target_playlist_id='')
            return True
        if action.startswith('merge:sub_missing:'):
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            urls = self.state.get('merge:missing:' + str(uid)) or []
            if not (0 <= idx < len(urls)):
                self.send(uid, '该补齐入口已过期，请重新执行合并或手动使用 /sub。')
                return True
            self.clear(uid, tombstone=False)
            self._clear_merge_session(uid)
            self.handle_sub_command(uid, 'once ' + str(urls[idx]))
            return True
        self.send(uid, '未知合并操作，请重新发送 /merge。')
        return True
    def handle_merge_command(self, uid, raw_args=''):
        parsed = parse_merge_command(raw_args)
        if parsed.get('mode') == 'guide':
            self._show_merge_menu(uid)
            return
        self._execute_merge(
            uid,
            parsed.get('name') or '',
            parsed.get('sources') or [],
            target_playlist_id='',
        )

    def start_import(self,uid,url,auto_apply=False,skip_auto_fill=False):
        self.send(uid,'🎧 正在解析歌单…')
        result=self.client.call(uid,'playlist_import',stage='parse',url=url)
        if not result.get('ok'):
            code=str(result.get('code') or '')
            if code.startswith('need_login:'):
                self.offer_login(uid,url,code.split(':',1)[1])
                return None
            self.error(uid,result)
            return None
        if result.get('complete'):
            if auto_apply and result.get('matched_count'):
                mode='overwrite' if result.get('existing') else 'new'
                return self.apply_import(uid,result.get('key') or '',mode,skip_auto_fill=skip_auto_fill)
            self.render_import(uid,result)
            return None
        key=result.get('key') or ''
        total=result.get('total') or 0
        batches=result.get('batches') or 1
        if result.get('truncated'):
            self.send(uid,'这首歌单超过单次上限，只处理前 %d 首。' % total)
        # 进度汇报节奏：1000 首以内只发开始+汇总；超过才每 1000 首报一次
        step=1000 if total>1000 else 0
        next_report=step
        self.send(uid,'《%s》共 %d 首，正在匹配中…' % (self.esc(result.get('name')),total))
        prev_cursor=-1
        while True:
            batch=self.client.call(uid,'playlist_import',stage='match',key=key)
            if not batch.get('ok'):
                self.error(uid,batch)
                return None
            cursor=int(batch.get('cursor') or 0)
            if cursor<=prev_cursor:
                self.error(uid,{'message':'歌单匹配进度异常中断，请稍后重试。'})
                return None
            prev_cursor=cursor
            if step and (cursor>=next_report or cursor>=total):
                miss=batch.get('missing') or []
                lines=['已处理 %d/%d 首 · 已匹配 %d' % (cursor,total,batch.get('cumulative_matched') or 0)]
                if miss:
                    lines.append('本批缺 %d 首，例如：' % len(miss))
                    for track in miss[:3]:
                        lines.append('  · '+self.esc(track.get('title'))+' — '+self.esc(track.get('artist')))
                self.send(uid,'\n'.join(lines))
                next_report=cursor+step
            if cursor>=total:break
        final=self.client.call(uid,'playlist_import',stage='finalize',key=key)
        if not final.get('ok'):
            self.error(uid,final)
            return None
        if auto_apply and final.get('matched_count'):
            mode='overwrite' if final.get('existing') else 'new'
            return self.apply_import(uid,key,mode,skip_auto_fill=skip_auto_fill)
        self.render_import(uid,final)
        return None
    def render_import(self,uid,result,message_id=None):
        key=result.get('key') or ''
        names={'netease':'网易云','qqmusic':'QQ 音乐','qishui':'汽水音乐','kugou':'酷狗音乐',
               'kuwo':'酷我音乐','migu':'咪咕音乐','bilibili':'bilibili','applemusic':'Apple Music',
               'spotify':'Spotify','youtube':'YouTube Music'}
        platform=names.get(result.get('platform'),result.get('platform') or '歌单')
        lines=['<b>'+self.esc(result.get('name'))+'</b>',
               self.esc(platform)+' · 共 '+str(result.get('total',0))+' 首',
               '库内匹配 <b>'+str(result.get('matched_count',0))+'</b> 首 · 缺失 '+str(result.get('missing_count',0))+' 首']
        if result.get('incomplete'):
            lines.append('⚠️ 平台只返回了部分曲目，结果可能不完整。')
        if result.get('truncated'):lines.append('（超过单次上限，仅处理了前部分曲目）')
        missing=result.get('missing') or []
        if missing:
            lines.append('')
            lines.append('<b>缺失曲目：</b>')
            for track in missing[:12]:
                lines.append('• '+self.esc(track.get('title'))+' — '+self.esc(track.get('artist')))
            if len(missing)>12:lines.append('…另有 '+str(len(missing)-12)+' 首')
        keyboard=[]
        existing=result.get('existing')
        if result.get('matched_count'):
            if existing:
                lines.append('')
                lines.append('已有歌单：'+self.esc(existing.get('name'))+'（'+str(existing.get('count'))+' 首）')
                keyboard.append([{'text':'覆盖原歌单','callback_data':'acct:pl|over|'+key},
                                 {'text':'新建歌单','callback_data':'acct:pl|new|'+key}])
            else:
                keyboard.append([{'text':'创建歌单','callback_data':'acct:pl|new|'+key}])
        else:
            lines.append('\n库内暂无匹配曲目，无法创建歌单。')
        ingestible=result.get('ingestible') or 0
        if result.get('matched_count') and result.get('missing_count'):
            lines.append('创建/覆盖后缺失曲目将自动补齐。')
        if ingestible:
            keyboard.append([{'text':'仅补齐缺失 (%d 首)' % ingestible,'callback_data':'acct:pl|ingest|'+key}])
        keyboard.append([{'text':'取消','callback_data':'acct:pl|cancel|'+key}])
        text='\n'.join(lines)
        if message_id:
            return self.tg('editMessageText',chat_id=uid,message_id=message_id,text=text,parse_mode='HTML',reply_markup={'inline_keyboard':keyboard})
        return self.send(uid,text,keyboard=keyboard)
    def apply_import(self,uid,key,mode,skip_auto_fill=False):
        if mode=='cancel':
            self.send(uid,'已取消，这次歌单没有改动。')
            return {'ok':True,'cancelled':True}
        if mode=='ingest':
            self.send(uid,'正在提交缺失曲目入库…')
            result=self.client.call(uid,'playlist_import',stage='ingest',key=key)
            if not result.get('ok'):
                self.error(uid,result)
                return False
            self.send(uid,'✅ 已提交 <b>'+str(result.get('submitted',0))+'</b> 首，入库存后会自动按原顺序加入歌单。',
                      keyboard=[[{'text':'查看我的歌单同步','callback_data':'acct:sync'}]])
            return {'ok':True,'submitted':int(result.get('submitted',0) or 0)}
        self.send(uid,'正在写入你的 Navidrome 私有歌单…')
        apply_mode='overwrite' if mode in ('over','overwrite') else 'new'
        result=self.client.call(uid,'playlist_import',stage='apply',mode=apply_mode,key=key,skip_auto_fill=bool(skip_auto_fill))
        if not result.get('ok'):
            self.error(uid,result)
            return False
        verb='覆盖' if result.get('mode')=='overwrite' else '创建'
        extra=''
        if result.get('deduped'):
            extra+='\n已去重 %d 首' % result['deduped']
        auto_q=int(result.get('auto_queued_missing') or 0)
        if auto_q>0:
            extra+='\n📥 缺失 <b>%d</b> 首已自动补齐，完成后按原顺序加入歌单' % auto_q
        text=('✅ 已'+verb+'歌单：<b>'+self.esc(result.get('name'))+'</b>（'+str(result.get('count',0))+' 首）'
              +extra+'\nPlex 约 5 分钟内同步。')
        self.send(uid,text,keyboard=[[{'text':'查看同步状态','callback_data':'acct:sync'}]])
        return result
    def gate(self,uid,chat_id):
        result=self.client.call(uid,'gate')
        if result.get('ok'):return True
        self.send(chat_id,self.esc(result.get('message') or '请先完成两端账号绑定。'),
                  keyboard=[[{'text':'私聊注册或绑定','url':'https://t.me/'+self.bot_username+'?start=bind'}]])
        return False
    def render_links(self,uid,result):
        if not result.get('ok'):return self.error(uid,result)
        if not result.get('songs'):return self.send(uid,'没有找到可访问的歌曲。')
        for song in result['songs'][:5]:
            buttons=[]
            for key,label in [('plex','在 Plex 中打开'),('navi','在 Navidrome 中打开')]:
                if song.get('links',{}).get(key):buttons.append({'text':label,'url':song['links'][key]})
            self.send(uid,'<b>'+self.esc(song['title'])+'</b> — '+self.esc(song['artist'])+'\n'+self.esc(song.get('album','')),keyboard=[buttons] if buttons else None)
    def render_sync(self,uid,result):
        if not result.get('ok'):return self.error(uid,result)
        self.send(uid,'🔄 <b>双端同步</b>\n已关联 '+str(result.get('pairs',0))+' 份歌单，每 5 分钟自动同步。')
        for item in result.get('unsupported',[])[:10]:
            self.send(uid,'<b>'+self.esc(item['name'])+'</b>\n'+self.esc(item['reason']))
        for item in result.get('conflicts',[])[:10]:
            prefix='acct:resolve:'+str(item['index'])+':'
            suffix=':'+item['version']
            self.send(uid,'<b>两端都修改了：'+self.esc(item['name'])+'</b>\nNavidrome '+str(item['nav_count'])+' 首 · Plex '+str(item['plex_count'])+' 首。两边当前内容已保留，请选择：',keyboard=[
                [{'text':'保留两个版本','callback_data':prefix+'both'+suffix}],
                [{'text':'以 Navi 为准','callback_data':prefix+'nav'+suffix},{'text':'以 Plex 为准','callback_data':prefix+'plex'+suffix}]])
    def poll_events(self):
        try:
            self.poll_manga_updates()
        except Exception as exc:
            LOG.warning('manga subscription poll deferred: %s', type(exc).__name__)
        result=self.client.call(1,'events')
        if not result.get('ok'):return
        for event in result.get('events',[]):
            uid=event['tg_id'];kind=event.get('kind','binding_complete')
            if kind=='plex_authorized':
                current=self.client.call(uid,'plex_confirm',confirm=False)
                if not current.get('ok'):continue
                sent=self.render_plex(uid,current) if current.get('state')=='confirm_invitation' else {'ok':True}
                if sent and sent.get('ok'):self.client.call(uid,'ack_event',event_id=event['id'])
                continue
            status=self.client.call(uid,'status')
            if kind=='plex_bound':
                sent=self.render_status(uid,status) if status.get('ok') else None
                if sent and sent.get('ok'):self.client.call(uid,'ack_event',event_id=event['id'])
                continue
            if not status.get('ready'):continue
            text='✅ <b>Navidrome 与 Plex 已绑定，点歌已解锁</b>\nNavidrome：'+self.esc(status['navi']['username'])+'\nPlex：'+self.esc(status['plex']['username'])+'\n\n'+self.esc(result.get('guide',''))
            sent=self.send(uid,text)
            if isinstance(sent, dict) and sent.get('ok'):self.client.call(uid,'ack_event',event_id=event['id'])

    def _format_admin_user_row(self, u):
        tg_id = u.get('tg_id') or ''
        nav_u = u.get('nav_username') or '-'
        nav_id = u.get('nav_id') or '-'
        plex_u = u.get('plex_username') or '-'
        plex_id = u.get('plex_id') or '-'
        plex_email = u.get('plex_email') or '-'
        state = u.get('pair_state') or ('已绑定' if (u.get('nav_id') and (u.get('plex_id') or u.get('plex_email'))) else '部分绑定')
        return (
            f'• TG: <code>{self.esc(tg_id)}</code>（{self.esc(state)}）\n'
            f'  Navi: <code>{self.esc(nav_u)}</code> / <code>{self.esc(nav_id)}</code>\n'
            f'  Plex: <code>{self.esc(plex_u)}</code> / <code>{self.esc(plex_id)}</code> · {self.esc(plex_email)}'
        )

    def handle_userid_command(self, uid, raw_args=''):
        raw = (raw_args or '').strip()
        parts = raw.split() if raw else []
        if parts and parts[0].lower() in ('bind', '绑定'):
            # 用法：
            # /userid bind <tg_id> navi <nav_username>
            # /userid bind <tg_id> plex <plex_email> [plex_username] [plex_id]
            # /userid bind <tg_id> <nav_username> <plex_email>
            if len(parts) < 4:
                self.send(
                    uid,
                    '<b>手动绑定用法：</b>\n'
                    '• <code>/userid bind TG_ID navi Navi用户名</code>\n'
                    '• <code>/userid bind TG_ID plex Plex邮箱 [Plex用户名] [PlexID]</code>\n'
                    '• <code>/userid bind TG_ID Navi用户名 Plex邮箱</code>',
                )
                return
            target_tg = parts[1]
            mode = parts[2].lower()
            payload = {'op': 'bind', 'target_tg_id': target_tg}
            if mode in ('navi', 'nav', 'navidrome'):
                payload['nav_username'] = parts[3]
            elif mode == 'plex':
                val = parts[3]
                if '@' in val:
                    payload['plex_email'] = val
                    if len(parts) >= 5:
                        payload['plex_username'] = parts[4]
                    if len(parts) >= 6:
                        payload['plex_id'] = parts[5]
                else:
                    payload['plex_username'] = val
                    if len(parts) >= 5:
                        payload['plex_id'] = parts[4]
                    if len(parts) >= 6 and '@' in parts[5]:
                        payload['plex_email'] = parts[5]
            else:
                payload['nav_username'] = parts[2]
                val = parts[3]
                if '@' in val:
                    payload['plex_email'] = val
                else:
                    payload['plex_username'] = val
                if len(parts) >= 5:
                    payload['plex_id'] = parts[4]
            res = self.client.call(uid, 'admin_users', **payload)
            if not res.get('ok'):
                self.error(uid, res)
                return
            u = res.get('user') or {}
            msg_text = '✅ <b>手动绑定已更新</b>\n\n' + self._format_admin_user_row(u)
            if res.get('needs_plex_oauth'):
                msg_text += '\n\n⚠️ 已登记 Plex 资料，尚未拿到授权令牌，需用户私聊 /login plex 完成授权。'
            self.send(uid, msg_text)
            return

        res = self.client.call(uid, 'admin_users', op='list', query=raw)
        if not res.get('ok'):
            self.error(uid, res)
            return
        users = res.get('users') or []
        if not users:
            self.send(uid, '未找到匹配的用户绑定记录。' if raw else '当前暂无用户绑定记录。')
            return
        header = f'👤 <b>用户绑定信息</b>（共 {len(users)} 人' + (f'，筛选：{self.esc(raw)}' if raw else '') + '）'
        footer = '\n手动绑定：<code>/userid bind TG_ID navi 用户名</code> 或 <code>/userid bind TG_ID plex 邮箱</code>'
        max_chars = 3500
        shown_users = users[:30]
        chunks = []
        cur_lines = [header, '']
        cur_len = len(header) + 2
        for u in shown_users:
            entry = self._format_admin_user_row(u)
            min_keep = 3 if not chunks else 1
            if cur_len + len(entry) + 1 > max_chars and len(cur_lines) >= min_keep:
                chunks.append('\n'.join(cur_lines))
                cur_lines = [entry]
                cur_len = len(entry)
            else:
                cur_lines.append(entry)
                cur_len += len(entry) + 1
        tail_notes = []
        if len(users) > len(shown_users):
            tail_notes.append(f'\n…另有 {len(users) - len(shown_users)} 人，请用 <code>/userid 关键词</code> 筛选。')
        tail_notes.append(footer)
        tail_text = '\n'.join(tail_notes)
        if cur_len + len(tail_text) + 1 > max_chars and cur_lines:
            chunks.append('\n'.join(cur_lines))
            chunks.append(tail_text.lstrip('\n'))
        else:
            cur_lines.append(tail_text)
            chunks.append('\n'.join(cur_lines))
        for chunk in chunks:
            self.send(uid, chunk)

    def start_unbind(self, uid, args=''):
        status = self.client.call(uid, 'status')
        if not status.get('ok'):
            return self.error(uid, status)
        n, p = status.get('navi', {}), status.get('plex', {})
        if not n.get('bound') and not p.get('bound'):
            return self.send(uid, '当前没有已绑定的 Navidrome 或 Plex 账号。', keyboard=self.buttons(status))
        if args in ('navi', 'navidrome', 'nav'):
            return self.confirm_unbind(uid, 'navi')
        if args == 'plex':
            return self.confirm_unbind(uid, 'plex')
        if args in ('all', '全部', 'both'):
            return self.confirm_unbind(uid, 'all')
        rows = []
        if n.get('bound'):
            rows.append([{'text': '🔓 解绑 Navidrome（' + str(n.get('username') or '') + '）', 'callback_data': 'acct:unbind_ask:navi'}])
        if p.get('bound'):
            rows.append([{'text': '🔓 解绑 Plex（' + str(p.get('username') or p.get('email') or '') + '）', 'callback_data': 'acct:unbind_ask:plex'}])
        if n.get('bound') and p.get('bound'):
            rows.append([{'text': '🔓 全部解绑（Navidrome + Plex）', 'callback_data': 'acct:unbind_ask:all'}])
        rows.append([{'text': '取消', 'callback_data': 'acct:cancel'}])
        self.send(uid, '<b>解绑账号</b>\n仅解除机器人绑定，不删账号与曲库。请选择：', keyboard=rows)

    def confirm_unbind(self, uid, target):
        label = {'navi': 'Navidrome', 'plex': 'Plex', 'all': 'Navidrome + Plex'}.get(target, target)
        self.send(
            uid,
            f'⚠️ 确认解绑 <b>{self.esc(label)}</b>？之后可随时 /login 重绑。',
            keyboard=[
                [{'text': f'✅ 确认解绑', 'callback_data': f'acct:unbind_do:{target}'}, {'text': '取消', 'callback_data': 'acct:cancel'}]
            ],
        )

    def _parse_album_query(self, raw):
        s = (raw or '').strip()
        year_re = re.compile(r'(?:^|[\s\(\[（【])((?:19|20)\d{2})(?:[\)\]）】]?)$')

        def _strip_trailing_year(text):
            m_yr = year_re.search(text)
            if not m_yr:
                return text, ''
            rem = text[:m_yr.start()].strip()
            # 只有剥离年份后仍保留非空专辑名时，才把末尾 4 位数字视为发行年；
            # 否则（如「Taylor Swift - 1989」「1989」）把数字本身作为专辑名保留。
            if not rem:
                return text, ''
            return rem, m_yr.group(1)

        for sep in (' - ', ' — ', ' – ', ' | ', ' / ', '|', '—'):
            if sep in s:
                a, b = s.split(sep, 1)
                a = a.strip()
                b_clean, year = _strip_trailing_year(b.strip())
                return a, b_clean, year

        s_clean, year = _strip_trailing_year(s)
        parts = s_clean.split(None, 1)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip(), year
        return '', s_clean, year

    def handle_sub_command(self, uid, raw_args=''):
        if not raw_args:
            return self.render_subscriptions(uid)
        raw = raw_args.strip()
        parts = raw.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ''
        if head in ('list', 'ls', '列表'):
            return self.render_subscriptions(uid)
        if head in ('del', 'delete', 'rm', 'remove', '取消'):
            if not rest:
                return self.send(uid, '用法：<code>/sub del 订阅ID</code>，或点 /sub 管理列表中的「🗑 取消」。')
            res = self.client.call(uid, 'musicops_sub', op='delete', playlist_id=rest)
            if res.get('ok'):
                _, sub_name = self._resolve_sub_ref(uid, rest)
                lbl = self._sub_display_label(uid, rest, sub_name)
                unreg = self.client.call(uid, 'playlist_import', stage='unregister_sync', playlist_id=rest)
                if not isinstance(unreg, dict) or not unreg.get('ok'):
                    self.send(uid, '⚠️ 已取消订阅，但关闭个人歌单自动同步失败，请稍后重试或联系管理员。')
                else:
                    self.send(uid, '🗑 已取消订阅：' + lbl)
                return self.render_subscriptions(uid)
            return self.error(uid, res)
        if head in ('pause', 'resume', '暂停', '恢复'):
            if not rest:
                return self.send(uid, '用法：<code>/sub pause 订阅ID</code> 或 <code>/sub resume 订阅ID</code>，也可在 /sub 管理列表中点击按钮。')
            paused = head in ('pause', '暂停')
            res = self.client.call(uid, 'musicops_sub', op='pause', playlist_id=rest, paused=paused)
            if res.get('ok'):
                _, sub_name = self._resolve_sub_ref(uid, rest)
                lbl = self._sub_display_label(uid, rest, sub_name)
                self.send(uid, ('⏸ 已暂停订阅：' if paused else '▶️ 已恢复订阅：') + lbl)
                return self.render_sub_manage(uid)
            return self.error(uid, res)
        if head in ('check', 'run', '检查'):
            if not rest:
                return self.send(uid, '用法：<code>/sub check 订阅ID</code>，或在 /sub 管理列表中点击「🔄 检查」。')
            self.send(uid, '⏳ 正在检查订阅…')
            res = self.client.call(uid, 'musicops_sub', op='check', playlist_id=rest)
            if res.get('ok'):
                checked = res.get('checked') or {}
                detail = str(checked.get('message') or '').strip()
                _, sub_name = self._resolve_sub_ref(uid, rest)
                lbl = self._sub_display_label(uid, rest, sub_name)
                msg_txt = '✅ 检查完成：' + lbl + '（新增入库 ' + str(checked.get('queued', 0)) + ' 项）'
                if detail:
                    msg_txt += '\n详情：' + self.esc(detail[:160])
                self.send(uid, msg_txt)
                self._async_sync_user_sub_playlists(uid, playlist_id=rest)
                return
            return self.error(uid, res)
        subscribe = True
        if head in ('once', 'import', '单次', '入库'):
            if not rest:
                return self.send(uid, '用法：<code>/sub once 歌单链接 / 歌手名 / album 歌手 - 专辑</code>')
            subscribe = False
            raw = rest
            parts = raw.split(None, 1)
            head = parts[0].lower()
            rest = parts[1].strip() if len(parts) > 1 else ''
        if head in ('album', '专辑'):
            if not rest:
                return self.send(uid, '用法：<code>/sub album 歌手 - 专辑名</code>（可选年份）')
            return self.do_sub_album_flow(uid, rest, subscribe=subscribe)
        if head in ('artist', 'singer', '歌手'):
            if not rest:
                return self.send(uid, '用法：<code>/sub artist 歌手名</code>')
            return self.do_sub_artist_flow(uid, rest, subscribe=subscribe)
        if head in ('playlist', '歌单'):
            if not rest:
                return self.send(uid, '用法：<code>/sub playlist 歌单链接</code>')
            return self.ask_playlist_scope(uid, rest, subscribe=subscribe)
        if head in ('chart', 'charts', 'rank', '排行', '排行榜', '榜单'):
            return self.do_sub_chart_flow(uid, rest, subscribe=subscribe)
        raw_link = self.playlist_link(raw)
        low_raw = raw.lower()
        is_playlist_url = bool(raw_link) and any(
            k in low_raw for k in ('/playlist', 'pl.', '/special/single/', '/songlist/', 'list=pl', 'disstid=')
        )
        if '/artist' in low_raw and not is_playlist_url:
            return self.do_sub_artist_flow(uid, raw, subscribe=subscribe)
        if raw_link or re.fullmatch(r'\d{4,15}', raw):
            return self.ask_playlist_scope(uid, raw, subscribe=subscribe)
        return self.do_sub_artist_flow(uid, raw, subscribe=subscribe)

    def do_sub_artist_flow(self, uid, target, subscribe=True):
        raw = (target or '').strip()
        if re.fullmatch(r'\d{2,15}', raw) or 'music.163.com' in raw.lower():
            return self.do_sub_add(uid, 'artist', raw, subscribe=subscribe)
        self.send(uid, f'🔎 正在搜索歌手「{self._preview(raw)}」…')
        res = self.client.call(uid, 'musicops_sub', op='search_artist', target=raw)
        if not res.get('ok'):
            return self.error(uid, res)
        cands = res.get('candidates') or []
        if not cands:
            return self.send(uid, f'未找到歌手「{self._preview(raw)}」，可尝试其他名称或用「🎵 单曲搜索」按歌名查找。')
        import hashlib, time as _t
        key = hashlib.sha1(f'{uid}:artist:{raw}:{_t.time()}'.encode()).hexdigest()[:10]
        self.state.put('sub-pick:' + key, {'kind': 'artist', 'subscribe': bool(subscribe), 'candidates': cands, 'raw': raw}, 900)
        mode_txt = '周期订阅' if subscribe else '单次入库'
        lines = [f'🎤 <b>请确认要{mode_txt}的歌手：</b>']
        kb = []
        for idx, c in enumerate(cands[:5]):
            meta_parts = _artist_meta_parts(c)
            meta_txt = ' · '.join(meta_parts)
            lines.append(f'{idx+1}. <b>{self.esc(c.get("name"))}</b>' + (f'（{self.esc(meta_txt)}）' if meta_txt else ''))
            btn_meta = ''
            region = str(_pick_field(c, 'country', 'area', default='')).strip()
            album_n = _candidate_album_count(c)
            rep_one = _candidate_track_samples(c, 1)
            short = [x for x in (region, (f'{album_n}张专辑' if album_n else ''), (rep_one[:12] if rep_one else '')) if x]
            if short:
                btn_meta = ' · ' + ' '.join(short)
            kb.append([{'text': (f'{idx+1}. {str(c.get("name"))[:22]}' + btn_meta)[:60], 'callback_data': f'acct:sub:pick:{key}:{idx}'}])
        kb.append([{'text': '取消', 'callback_data': 'acct:cancel'}])
        self.send(uid, '\n'.join(lines), keyboard=kb)

    def do_sub_album_flow(self, uid, raw, subscribe=True):
        artist, album, year = self._parse_album_query(raw)
        if not album:
            return self.send(uid, '请按格式发送：<code>歌手名 - 专辑名</code> 或 <code>歌手名 - 专辑名 2024</code>')
        yr_txt = f' ({year})' if year else ''
        self.send(uid, f'🔎 正在搜索专辑「{self._preview((artist + " - " if artist else "") + album)}{yr_txt}」…')
        res = self.client.call(uid, 'musicops_sub', op='search_album', artist=artist, album=album, year=year)
        if not res.get('ok'):
            return self.error(uid, res)
        cands = res.get('candidates') or []
        import hashlib, time as _t
        key = hashlib.sha1(f'{uid}:album:{raw}:{_t.time()}'.encode()).hexdigest()[:10]
        self.state.put('sub-pick:' + key, {
            'kind': 'album', 'subscribe': bool(subscribe),
            'candidates': cands, 'artist': artist, 'album': album, 'year': year
        }, 900)
        mode_txt = '订阅并入库' if subscribe else '单次入库'
        lines = [f'💿 <b>请确认要{mode_txt}的专辑：</b>']
        kb = []
        for idx, c in enumerate(cands[:5]):
            meta = ' · '.join(_album_meta_parts(c))
            lines.append(f'{idx+1}. <b>{self.esc(c.get("album"))}</b> — {self.esc(c.get("artist"))}' + (f'（{self.esc(meta)}）' if meta else ''))
            btn_bits = [str(c.get("album"))[:16], str(c.get("year") or '')]
            try:
                tc = int(c.get('track_count') or 0)
            except (TypeError, ValueError):
                tc = 0
            if tc > 0:
                btn_bits.append(f'{tc}首')
            btn_txt = f'{idx+1}. ' + ' '.join(x for x in btn_bits if x)
            kb.append([{'text': btn_txt[:60], 'callback_data': f'acct:sub:pick:{key}:{idx}'}])
        if not cands:
            lines.append('未找到精确匹配的专辑，可直接按原词提交入库：')
        kb.append([{'text': f'⚡ 直接{mode_txt}', 'callback_data': f'acct:sub:pick:{key}:raw'}])
        kb.append([{'text': '取消', 'callback_data': 'acct:cancel'}])
        self.send(uid, '\n'.join(lines), keyboard=kb)

    def handle_sub_pick(self, uid, key, choice):
        saved = self.state.get('sub-pick:' + key)
        if not saved:
            return self.send(uid, '⚠️ 该确认卡片已过期，请重新发送 /sub 命令。')
        kind = saved.get('kind')
        sub = bool(saved.get('subscribe'))
        cands = saved.get('candidates') or []
        choice_str = str(choice)
        if kind == 'artist':
            if not choice_str.isdigit():
                return self.send(uid, '选项无效。')
            idx = int(choice_str)
            if idx < 0 or idx >= len(cands):
                return self.send(uid, '选项无效。')
            if not self.state.claim_once('sub-pick-used:' + key, ttl=900):
                return self.send(uid, '⚠️ 该确认已提交处理，请勿重复点击。')
            self.state.remove('sub-pick:' + key)
            c = cands[idx]
            return self.do_sub_add(uid, 'artist', str(c.get('id')), subscribe=sub, display_name=c.get('name'))
        if kind == 'album':
            if choice_str == 'raw':
                if not self.state.claim_once('sub-pick-used:' + key, ttl=900):
                    return self.send(uid, '⚠️ 该确认已提交处理，请勿重复点击。')
                self.state.remove('sub-pick:' + key)
                return self.do_sub_album_commit(uid, saved.get('artist',''), saved.get('album',''), saved.get('year',''), '', subscribe=sub)
            if not choice_str.isdigit():
                return self.send(uid, '选项无效。')
            idx = int(choice_str)
            if idx < 0 or idx >= len(cands):
                return self.send(uid, '选项无效。')
            if not self.state.claim_once('sub-pick-used:' + key, ttl=900):
                return self.send(uid, '⚠️ 该确认已提交处理，请勿重复点击。')
            self.state.remove('sub-pick:' + key)
            c = cands[idx]
            return self.do_sub_album_commit(uid, c.get('artist',''), c.get('album',''), c.get('year',''), c.get('mbid',''), subscribe=sub)

    def do_sub_album_commit(self, uid, artist, album, year, mbid, subscribe=False):
        mode_txt = '订阅并入库' if subscribe else '单次入库'
        self.send(uid, f'⏳ 正在提交专辑{mode_txt}…')
        res = self.client.call(uid, 'musicops_sub', op='add_album', artist=artist, album=album, year=year, mbid=mbid, subscribe=subscribe)
        if not res.get('ok'):
            return self.error(uid, res)
        added = res.get('added') or {}
        name = added.get('name') or f'{artist} - {album}'
        pid = added.get('playlist_id') or ''
        lines = [
            f'✅ <b>已提交专辑{mode_txt}</b>',
            f'专辑：{self._preview(name, 160)}',
        ]
        if pid and self._is_admin(uid):
            lines.append(f'任务/订阅 ID：<code>{self.esc(pid)}</code>')
        lines.append('已提交入库，完成后会自动加入订阅。')
        kb = [[{'text': '📡 查看全部订阅', 'callback_data': 'acct:sub:list'}]]
        self.send(uid, '\n'.join(lines), keyboard=kb)

    def _parse_chart_request(self, raw):
        text = (raw or '').strip().lower()
        if any(k in text for k in ('netease', '网易云', '网易', '热歌榜', '3778678')):
            return 'netease', '', 0
        chart_kind = 'songs' if any(k in text for k in ('songs', 'song', '歌曲', '热歌')) else 'albums'
        if any(k in text for k in ('jp', '日', 'j-pop', 'jpop', 'japan')):
            region = 'jp'
        elif any(k in text for k in ('us', '美', 'usa', 'united')):
            region = 'us'
        else:
            region = 'us'
        m = re.search(r'(\d{1,3})', text)
        try:
            top = int(m.group(1)) if m else (50 if chart_kind == 'songs' else 25)
        except (TypeError, ValueError):
            top = 50 if chart_kind == 'songs' else 25
        return chart_kind, region, max(5, min(top, 100))

    def _parse_chart_args(self, raw):
        chart_kind, region, top = self._parse_chart_request(raw)
        if chart_kind == 'netease':
            return 'netease', top
        return region, top

    def _sub_chart_keyboard(self):
        return [
            [
                {'text': '🏆 美区热门专辑', 'callback_data': 'acct:sub:chart:us'},
                {'text': '🏆 日区热门专辑', 'callback_data': 'acct:sub:chart:jp'},
            ],
            [
                {'text': '🎵 美区热歌专辑', 'callback_data': 'acct:sub:chart:us:songs'},
                {'text': '🎵 日区热歌专辑', 'callback_data': 'acct:sub:chart:jp:songs'},
            ],
            [
                {'text': '🔥 网易云热歌榜', 'callback_data': 'acct:sub:chart:netease'},
            ],
        ]

    def do_sub_chart_flow(self, uid, raw='', subscribe=True):
        chart_kind, region, top = self._parse_chart_request(raw)
        mode_txt = '订阅并入库' if subscribe else '单次入库'
        if chart_kind == 'netease':
            self.send(uid, '🔥 正在获取网易云音乐热歌榜…')
            res = self.client.call(
                uid, 'musicops_sub', op='add_chart',
                region='netease', subscribe=subscribe, complete_album=True,
            )
            if not res.get('ok'):
                return self.error(uid, res)
            added = res.get('added') or {}
            qty = int(added.get('track_count') or added.get('queued') or 0)
            lines = [
                '✅ <b>已提交网易云音乐热歌榜</b>',
                (f'数量：{qty} 首（{mode_txt}）' if qty else f'已提交（{mode_txt}）'),
            ]
            pid = added.get('playlist_id') or ''
            if pid and self._is_admin(uid):
                lines.append(f'订阅 ID：<code>{self.esc(pid)}</code>')
            lines.append('已提交入库，完成后会自动加入订阅。')
            kb = [[{'text': '📡 查看订阅', 'callback_data': 'acct:sub:list'}]]
            self.send(uid, '\n'.join(lines), keyboard=kb)
            return
        label = '美区' if region == 'us' else '日区'
        is_songs = chart_kind == 'songs'
        self.send(uid, f'🏆 正在获取 Apple Music {label}热门{"歌曲所属专辑" if is_songs else "专辑"}榜…')
        res = self.client.call(
            uid, 'musicops_sub', op='add_chart',
            region=region, top=top, subscribe=subscribe, chart_kind=chart_kind,
        )
        if not res.get('ok'):
            return self.error(uid, res)
        added = res.get('added') or {}
        if is_songs:
            lines = [
                f'✅ <b>已提交 Apple Music {label}热门歌曲所属专辑榜</b>',
                f'数量：Top {int(added.get("queued") or top)} 张专辑（{mode_txt}）',
            ]
        else:
            lines = [
                f'✅ <b>已提交 Apple Music {label}排行榜专辑</b>',
                f'数量：Top {int(added.get("queued") or top)} 张（{mode_txt}）',
            ]
        pid = added.get('playlist_id') or ''
        if pid and self._is_admin(uid):
            lines.append(f'订阅 ID：<code>{self.esc(pid)}</code>')
        lines.append('已提交入库，完成后会自动加入订阅。')
        kb = [[{'text': '📡 查看订阅', 'callback_data': 'acct:sub:list'}]]
        self.send(uid, '\n'.join(lines), keyboard=kb)

    def ask_playlist_scope(self, uid, target, subscribe=True):
        raw = (target or '').strip()
        # 专辑或单曲链接直接入库，只有歌单链接才二选一「仅单曲 vs 所属整专」
        low = raw.lower()
        if any(k in low for k in ('songdetail', '/song?', '/song/', 'song_id=', '/track/', 'track_id=', '/album/', '/album?', 'albumdetail', 'album_id=', '/mv/')):
            return self.do_sub_add(uid, 'playlist', raw, subscribe=subscribe, complete_album=False)
        import hashlib, time as _t
        pkey = hashlib.sha1(f'{uid}:pl:{raw}:{_t.time()}'.encode()).hexdigest()[:10]
        self.state.put('pl-scope:' + pkey, {'target': raw, 'subscribe': bool(subscribe)}, ttl=3600)
        mode_txt = '订阅歌单' if subscribe else '入库歌单'
        kb = [
            [{'text': '🎵 仅单曲（推荐）', 'callback_data': f'acct:sub:pl_scope:single:{pkey}'}],
            [{'text': '💿 整张专辑', 'callback_data': f'acct:sub:pl_scope:album:{pkey}'}],
            [{'text': '取消', 'callback_data': 'acct:cancel'}],
        ]
        self.send(uid, f'📋 <b>{mode_txt}（1/2）</b>：选择下载范围', keyboard=kb)

    def _async_sync_user_sub_playlists(self, uid, playlist_id=''):
        """后台增量同步该用户已开启跟随的订阅歌单，有新增曲目时主动发回执（带去重与并发上限）。"""
        key = (int(uid), str(playlist_id or '').strip())
        with self._sync_pl_lock:
            if key in self._sync_pl_running:
                return False
            if not self._sync_pl_sem.acquire(blocking=False):
                return False
            self._sync_pl_running.add(key)

        def _worker():
            try:
                res = self.client.call(uid, 'playlist_import', stage='sync_subscribed', playlist_id=playlist_id, lock_wait_seconds=5.0)
                if not res.get('ok'):
                    return
                if res.get('skipped') and res.get('reason') == 'busy':
                    self.send(uid, '⏳ 后台同步任务正在运行中，本次同步已顺延到下一轮。')
                    return
                total_added = int(res.get('total_added') or 0)
                if total_added > 0:
                    names = [
                        f"《{self.esc(d.get('name'))}》+{int(d.get('added') or 0)} 首"
                        for d in (res.get('details') or [])
                        if int(d.get('added') or 0) > 0
                    ]
                    detail_txt = ('：' + '、'.join(names[:5])) if names else ''
                    self.send(uid, f'🔄 已同步新增 <b>{total_added}</b> 首到你的私有歌单{detail_txt}（Plex 约 5 分钟同步）。')
            except Exception:
                pass
            finally:
                with self._sync_pl_lock:
                    self._sync_pl_running.discard(key)
                self._sync_pl_sem.release()
        threading.Thread(target=_worker, daemon=True).start()
        return True

    def do_sub_add(self, uid, kind, target, subscribe=True, display_name='', complete_album=False, auto_import_playlist=False):
        label = '歌单' if kind == 'playlist' else '歌手'
        mode_txt = '周期订阅并入库' if subscribe else '单次入库（不订阅）'
        self.send(uid, f'⏳ 正在提交{label}{mode_txt}…')
        op = 'add_playlist' if kind == 'playlist' else 'add_artist'
        res = self.client.call(uid, 'musicops_sub', op=op, target=target, subscribe=subscribe, display_name=display_name, complete_album=bool(complete_album))
        if not res.get('ok'):
            self.error(uid, res)
            return False
        added = res.get('added') or {}
        name = display_name or added.get('name') or target
        pid = added.get('playlist_id') or ''
        queued = added.get('queued') or 0
        sub_failed = bool(subscribe) and (added.get('subscribed') is False or bool(added.get('subscribe_error')))
        header = f'✅ <b>已完成{label}{mode_txt}</b>'
        if sub_failed:
            header = f'⚠️ <b>{label}已入库，但周期订阅创建失败</b>'
        lines = [
            header,
            f'名称：{self._preview(name, 160)}',
        ]
        if sub_failed:
            lines.append('订阅未建立原因：' + self.esc(str(added.get('subscribe_error') or '上游未确认订阅')) + '。可稍后重新发送链接重试周期订阅。')
        if not sub_failed and (added.get('static_subscription') or added.get('remote_subscribe_skipped')):
            static_reason = str(added.get('static_subscription_reason') or added.get('remote_subscribe_skipped') or '仅按当前已保存列表周期检查，不会自动拉取远端新增曲目。')
            lines.append('📌 静态订阅（不追新）：' + self.esc(static_reason))
        if pid and self._is_admin(uid):
            lines.append(f'ID：<code>{self.esc(pid)}</code>')
        if added.get('track_count'):
            lines.append(f'解析曲目：{self.esc(added.get("track_count"))} 首')
        if added.get('async_enqueue'):
            scope_lbl = '整张专辑' if complete_album else '仅单曲'
            lines.append(f'歌单较大，已转入后台分批入库（{scope_lbl}），完成后会通知你入库数量。')
        else:
            lines.append(f'已提交入库（本次 {self.esc(queued)} 首）。')
        kb = [[{'text': '📡 查看我的/全部订阅', 'callback_data': 'acct:sub:list'}]]
        if subscribe and pid and not sub_failed:
            cb_ref = self._sub_cb_ref(uid, pid, name)
            kb.insert(0, [{'text': '🔄 立即再次检查入库', 'callback_data': 'acct:sub:check:' + cb_ref}])
        is_playlist_media = (kind == 'playlist' and added.get('media_kind', 'playlist') == 'playlist')
        sub_plat = str(added.get('platform') or '')
        norm_url = self._normalize_playlist_import_url(target, platform=sub_plat)
        if is_playlist_media and not auto_import_playlist:
            import hashlib, time as _t
            ikey = hashlib.sha1(f'{uid}:{target}:{_t.time()}'.encode()).hexdigest()[:10]
            self.state.put('sub-import:' + ikey, {'url': norm_url, 'playlist_id': pid, 'subscribe': bool(subscribe), 'name': name, 'platform': sub_plat}, ttl=86400)
            lines.append('\n💡 如需同步到你自己的 <b>Navidrome & Plex</b> 歌单，可点击下方按钮：')
            kb.insert(0, [
                {'text': '📂 同步创建到我的 Navidrome / Plex 歌单', 'callback_data': 'acct:sub:import_pl:' + ikey},
            ])
        self.send(uid, '\n'.join(lines), keyboard=kb)
        if is_playlist_media and auto_import_playlist:
            url = norm_url
            self.send(uid, '📂 正在自动创建/更新你的 <b>Navidrome</b> 私有歌单（<b>Plex</b> 约 5 分钟同步）…')
            applied = self.start_import(uid, url, auto_apply=True, skip_auto_fill=True)
            if subscribe and not sub_failed and isinstance(applied, dict) and applied.get('nav_id'):
                reg = self.client.call(
                    uid, 'playlist_import', stage='register_sync',
                    url=url, playlist_id=pid,
                    name=applied.get('name') or name,
                    nav_pl_id=applied.get('nav_id') or '',
                )
                if reg.get('ok'):
                    self.send(uid, '🔄 已开启自动同步：后续新增及补齐的曲目会自动加入你的 Navidrome & Plex 私有歌单。')

    def render_subscriptions(self, uid):
        res = self.client.call(uid, 'musicops_sub', op='list')
        if not res.get('ok'):
            return self.error(uid, res)
        items = res.get('subscriptions') or []
        is_admin = self._is_admin(uid, res)
        scope_txt = '全部订阅' if is_admin else '我的订阅'
        lines = [
            f'<b>📡 入库与订阅</b>（{scope_txt}：<b>{len(items)}</b> 项）',
            '点击下方按钮，或直接发 <code>/sub 链接/歌手</code>。',
        ]
        kb = [
            [
                {'text': '📥 入库歌单', 'callback_data': 'acct:sub:once_playlist'},
                {'text': '📡 订阅歌单', 'callback_data': 'acct:sub:add_playlist'},
            ],
            [
                {'text': '📥 入库歌手', 'callback_data': 'acct:sub:once_artist'},
                {'text': '🎤 订阅歌手', 'callback_data': 'acct:sub:add_artist'},
            ],
            [
                {'text': '💿 入库专辑', 'callback_data': 'acct:sub:once_album'},
                {'text': '📀 订阅专辑', 'callback_data': 'acct:sub:add_album'},
            ],
            [
                {'text': '🎵 单曲入库', 'callback_data': 'acct:sub:once_track'},
                {'text': '⬇️ 无损直下', 'callback_data': 'acct:sub:direct_dl'},
            ],
            [
                {'text': '🏆 美区热门专辑', 'callback_data': 'acct:sub:chart:us'},
                {'text': '🏆 日区热门专辑', 'callback_data': 'acct:sub:chart:jp'},
            ],
            [
                {'text': '🎵 美区热歌专辑', 'callback_data': 'acct:sub:chart:us:songs'},
                {'text': '🎵 日区热歌专辑', 'callback_data': 'acct:sub:chart:jp:songs'},
            ],
            [
                {'text': '🔥 网易云热歌榜', 'callback_data': 'acct:sub:chart:netease'},
                {'text': '🏆 更多排行榜', 'callback_data': 'acct:sub:charts'},
            ],
            [
                {'text': f'📋 管理{scope_txt} ({len(items)})', 'callback_data': 'acct:sub:manage'},
            ],
        ]
        self.send(uid, '\n'.join(lines), keyboard=kb)

    def render_sub_manage(self, uid, page=0):
        res = self.client.call(uid, 'musicops_sub', op='list')
        if not res.get('ok'):
            return self.error(uid, res)
        items = res.get('subscriptions') or []
        is_admin = self._is_admin(uid, res)
        title = '全部订阅（管理员）' if is_admin else '我的订阅'
        page_size = 6
        total_pages = max(1, (len(items) + page_size - 1) // page_size)
        page = max(0, min(int(page or 0), total_pages - 1))
        page_items = items[page * page_size:(page + 1) * page_size]
        page_hint = f' · 第 {page + 1}/{total_pages} 页' if total_pages > 1 else ''
        lines = [f'<b>📋 {title}</b>（{len(items)} 项{page_hint}）']
        kb = []
        if not items:
            lines.append('\n暂无订阅。')
        else:
            lines.append('')
            for offset, it in enumerate(page_items):
                idx = page * page_size + offset + 1
                plat_low = str(it.get('platform') or '').strip().lower()
                if plat_low == 'album':
                    kind = '📀'
                elif plat_low in ('apple_chart', 'applemusic-charts') or plat_low.startswith('applemusic-charts-'):
                    kind = '🏆'
                elif it.get('artist_id'):
                    kind = '🎤'
                else:
                    kind = '🎧'
                is_paused = bool(it.get('paused'))
                st = '⏸ 暂停' if is_paused else '✅'
                static_txt = ' · 静态订阅（不追新）' if it.get('static_subscription') else ''
                lines.append(f'{idx}. {kind} <b>{self.esc(it.get("name"))}</b> {st}{static_txt}')
                if it.get('static_subscription_reason'):
                    lines.append(f'   说明：{self.esc(str(it.get("static_subscription_reason"))[:80])}')
                if is_admin:
                    lines.append(f'   ID: <code>{self.esc(it.get("playlist_id"))}</code> · 每 {self.esc(it.get("interval_hours", 6))}h')
                if it.get('last_result'):
                    lines.append(f'   最近：{self.esc(str(it.get("last_result"))[:60])}')
                pid = str(it.get('playlist_id') or '')
                if pid:
                    sub_name = str(it.get('name') or '')
                    cb_ref = self._sub_cb_ref(uid, pid, sub_name)
                    short = (sub_name or pid)[:10]
                    toggle_btn = (
                        {'text': f'▶️ 恢复', 'callback_data': f'acct:sub:resume:{cb_ref}'}
                        if is_paused else
                        {'text': f'⏸ 暂停', 'callback_data': f'acct:sub:pause:{cb_ref}'}
                    )
                    kb.append([
                        {'text': f'🔄 检查 {short}', 'callback_data': f'acct:sub:check:{cb_ref}'},
                        toggle_btn,
                        {'text': '🗑 取消', 'callback_data': f'acct:sub:del_ask:{cb_ref}'},
                    ])
        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append({'text': '⬅️ 上一页', 'callback_data': f'acct:sub:manage:{page - 1}'})
            if page + 1 < total_pages:
                nav.append({'text': '下一页 ➡️', 'callback_data': f'acct:sub:manage:{page + 1}'})
            if nav:
                kb.append(nav)
        kb.append([{'text': '⚡ 一键刷新全部订阅', 'callback_data': 'acct:sub:checkall'}])
        kb.append([
            {'text': '🔄 刷新列表', 'callback_data': f'acct:sub:manage:{page}'},
            {'text': '⬅️ 返回主菜单', 'callback_data': 'acct:sub:list'},
        ])
        self.send(uid, '\n'.join(lines), keyboard=kb)

class PersistentMapping:
    def __init__(self,state,prefix,ttl=86400):self.state,self.prefix,self.ttl=state,prefix,ttl
    def get(self,key,default=None):return self.state.get(self.prefix+str(key),default)
    def __setitem__(self,key,value):self.state.put(self.prefix+str(key),value,self.ttl)
