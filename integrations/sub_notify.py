#!/usr/bin/env python3
"""订阅歌曲入库完成 Telegram 私聊通知模块（Issue #16）。

追踪专辑、歌手、歌单及榜单订阅的 MusicOps 任务状态：
  - 专辑 / 歌单：该批曲目全部到达终态（已入库或确认失败）后发送一条汇总，不逐首轰炸；
  - 歌手订阅 / 歌单追更：每次有新增曲目入库按批次发送一条汇总，无新增不发；
  - 部分失败：标记为「部分完成」，列出已入库数 / 总数、失败数及脱敏简要原因；
  - 多人订阅同一内容：分别私聊发送给每一位订阅者，绝不发往群聊；
  - 持久化去重（SQLite）：同一批次只通知一次，重启或重复扫描不重复发送；
  - 发送失败记日志并有限次重试，不静默丢弃；
  - 用户通知开关：读取 account.sqlite `user_prefs.sub_notify_enabled`（默认开启）。
"""
import base64
import hashlib
import html
import ipaddress
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _THIS_DIR.parent
for _p in (str(_THIS_DIR), str(_ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

LOG = logging.getLogger('sub-notify')

DEFAULT_CONFIG_PATH = '/opt/navidrome-plex/account-config.json'
DEFAULT_PASSWORD_PATH = '/opt/stack/musicops/config/web-password'
DEFAULT_MUSICOPS_URL = 'http://127.0.0.1:8080'
DEFAULT_STATE_DIR = '/opt/navidrome-plex/state'
DEFAULT_NOTIFY_DB = 'sub-notify.sqlite'

MAX_SEND_ATTEMPTS = 3
TG_RETRY_BACKOFF = (0.5, 1.5)
TG_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

_IN_PROGRESS_STATES = frozenset({
    'queued', 'running', 'pending', 'downloading', 'processing', 'retrying', 'starting', 'active',
})
_IN_PROGRESS_STAGES = frozenset({
    'queued', 'searching', 'downloading', 'importing', 'fallback', 'review', 'needs_review',
    'pending', 'processing', 'preparing', 'identifying', 'snapshotting', 'metadata',
    'requesting', 'validating', 'publishing', 'notifying',
})
_IMPORTED_STAGES = frozenset({
    'published', 'imported', 'archived', 'done',
})
_FAILED_STATES = frozenset({
    'failed', 'error', 'cancelled', 'canceled', 'aborted', 'skipped',
})
_PENDING_PROGRESS_HINTS = (
    '已排队', '等待', '尚未下载', '进行中', '排队流媒体', 'queued', 'pending', 'waiting',
)
_IMPORTED_PROGRESS_HINTS = (
    '已入库', '入库完成', '已归档', '已发布', 'imported', 'published', 'archived',
)

_REDACT_PATTERNS = (
    re.compile(r'https?://\S+', re.I),
    re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b'),
    re.compile(r'(?:/(?:opt|data|etc|var|home|root|tmp|music|srv|mnt|app)/[^\s，,。；;）)]*)'),
    re.compile(r'\bmops_[A-Za-z0-9_\-]+\b'),
    re.compile(r'\bbot\d+:[A-Za-z0-9_\-]+\b'),
    re.compile(r'(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._\-+/=]+\b'),
    re.compile(r'(?i)\b(?:token|password|cookie|secret|api[_-]?key)\s*[:=]\s*\S+'),
)


def load_config(config_path=None) -> dict:
    path = Path(config_path or os.environ.get('ACCOUNT_CONFIG_PATH', '') or DEFAULT_CONFIG_PATH)
    cfg = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if isinstance(data, dict):
                cfg = data
        except Exception as exc:
            LOG.warning('读取配置文件失败 %s: %s', path, exc)
    cfg.setdefault('state_dir', os.environ.get('STATE_DIR', '').strip() or DEFAULT_STATE_DIR)
    return cfg


def read_tg_bot_token() -> str:
    """复用与 bot_accounts / musicops_bridge 完全一致的 Bot Token 来源。"""
    try:
        from musicops_bridge import _read_tg_bot_token  # type: ignore
        tok = _read_tg_bot_token()
        if tok:
            return tok
    except Exception:
        pass
    for env_key in ('MUSIC_TELEGRAM_TOKEN', 'TG_TOKEN', 'TELEGRAM_BOT_TOKEN'):
        val = os.environ.get(env_key, '').strip()
        if val:
            return val
    env_p = '/opt/navidrome-plex/telegram.env'
    if os.path.isfile(env_p):
        try:
            with open(env_p, encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    for prefix in ('MUSIC_TELEGRAM_TOKEN=', 'TG_TOKEN=', 'TELEGRAM_BOT_TOKEN='):
                        if line.startswith(prefix):
                            val = line.split('=', 1)[1].strip().strip('"').strip("'")
                            if val:
                                return val
        except OSError:
            pass
    return ''


def read_musicops_password(password_path=None) -> str:
    env_tok = os.environ.get('MUSICOPS_TOKEN', '').strip()
    if env_tok:
        return env_tok
    path = Path(password_path or os.environ.get('MUSICOPS_PASSWORD_FILE', '') or DEFAULT_PASSWORD_PATH)
    return path.read_text(encoding='utf-8').strip()


def _musicops_get(path: str, musicops_url=None, password_path=None, timeout: int = 20) -> dict:
    base = str(musicops_url or os.environ.get('MUSICOPS_URL', '') or DEFAULT_MUSICOPS_URL).strip().rstrip('/')
    password = read_musicops_password(password_path)
    auth = 'Basic ' + base64.b64encode(('musicops:' + password).encode('utf-8')).decode('ascii')
    req = urllib.request.Request(
        base + path,
        headers={'Authorization': auth, 'Accept': 'application/json'},
        method='GET',
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8', 'replace')
        body = json.loads(raw) if raw.strip() else {}
    return body if isinstance(body, dict) else {}


def _tg_safe_log(value, token: str = '', max_len: int = 260) -> str:
    text = str(value or '')
    if token:
        text = text.replace(token, '<redacted>')
    text = re.sub(r'(?i)(https?://api\.telegram\.org/(?:file/)?bot)[^/\s]+', r'\1<redacted>', text)
    text = re.sub(r'bot\d+:[A-Za-z0-9_-]+', 'bot<redacted>', text)
    text = re.sub(r'[\r\n\x00-\x1f\x7f]+', ' ', text)
    return text.strip()[:max_len]


def sanitize_reason(raw: str, max_len: int = 60) -> str:
    """脱敏失败原因：严禁泄露服务器地址、内部路径、IP 或令牌。"""
    text = str(raw or '').strip()
    if not text:
        return ''
    for pat in _REDACT_PATTERNS:
        text = pat.sub('', text)
    text = re.sub(r'\s+', ' ', text).strip(' ：:；;，,-')
    if len(text) > max_len:
        text = text[:max_len - 1].rstrip() + '…'
    return text


def _is_safe_cover_url(url: str) -> bool:
    raw = str(url or '').strip()
    if not raw or any(ch in raw for ch in ('\r', '\n', '\x00')):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return False
    if parsed.scheme.lower() not in ('http', 'https'):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host or host in ('localhost', 'localhost.localdomain') or host.endswith(('.local', '.internal')):
        return False
    try:
        ip = ipaddress.ip_address(host.split('%', 1)[0])
    except ValueError:
        return True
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
    return True


def _normalize_owner_ids(value) -> list[int]:
    out = []
    items = value if isinstance(value, (list, tuple, set)) else [value]
    for item in items:
        try:
            uid = int(item)
        except (TypeError, ValueError):
            continue
        if uid > 0 and uid not in out:
            out.append(uid)
    return out


def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(data, type(default)):
            return data
    except Exception as exc:
        LOG.warning('读取状态文件失败 %s: %s', path, exc)
    return default


def _normalize_root_job_id(job: dict) -> str:
    raw = str(job.get('root_id') or job.get('job_id') or '').strip()
    while raw.startswith(('process:', 'search:')):
        if raw.startswith('process:'):
            raw = raw[len('process:'):]
        elif raw.startswith('search:'):
            raw = raw[len('search:'):]
    return raw


def _job_updated_ts(job: dict) -> float:
    for key in ('updated_ns', 'completed_ns', 'created_ns'):
        val = job.get(key)
        if val:
            try:
                num = float(val)
                if num > 1e15:
                    return num / 1e9
                if num > 1e12:
                    return num / 1e3
                return num
            except (TypeError, ValueError):
                pass
    for key in ('updated_at', 'completed_at', 'created_at'):
        val = job.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    return 0.0


def _extract_failure_reason(rec: dict) -> str:
    res_obj = rec.get('result') if isinstance(rec.get('result'), dict) else {}
    for cand in (
        rec.get('error'),
        res_obj.get('message'),
        rec.get('message'),
        rec.get('headline'),
        rec.get('progress'),
    ):
        cleaned = sanitize_reason(cand)
        if cleaned:
            return cleaned
    return '未匹配或下载失败'


def classify_item_jobs(records: list[dict]) -> tuple[str, str, str, float]:
    """根据同一逻辑任务的全部 job 记录（root / search / process）判定状态。

    返回 (outcome, label, reason, latest_ts)，其中 outcome ∈ {'in_progress', 'imported', 'failed'}。
    """
    label = ''
    latest_ts = 0.0
    any_in_progress = False
    any_imported = False
    any_failed = False
    any_clean_completed = False
    fail_reason = ''

    for rec in records:
        if not isinstance(rec, dict):
            continue
        ts = _job_updated_ts(rec)
        if ts > latest_ts:
            latest_ts = ts
        if not label:
            label = str(rec.get('label') or rec.get('title') or '').strip()

        exec_state = str(rec.get('execution_state') or rec.get('status') or '').strip().lower()
        stage = str(rec.get('stage') or '').strip().lower()
        progress = str(rec.get('progress') or '').strip()
        headline = str(rec.get('headline') or '').strip()
        res_obj = rec.get('result') if isinstance(rec.get('result'), dict) else {}
        res_state = str(res_obj.get('state') or '').strip().lower()
        combined_low = f'{progress} {headline}'.lower()

        # 优先判定显式进行中阶段与执行状态，置于 _IMPORTED_PROGRESS_HINTS 之前
        if exec_state in _IN_PROGRESS_STATES or stage in _IN_PROGRESS_STAGES:
            any_in_progress = True
            continue

        # 优先兼容 MusicOps jobView.library_published == True
        if rec.get('library_published') is True:
            any_imported = True
            continue

        # 失败终态（含 result.state == 'failed'）
        if exec_state in _FAILED_STATES or stage in _FAILED_STATES or res_state in _FAILED_STATES:
            any_failed = True
            if not fail_reason:
                fail_reason = _extract_failure_reason(rec)
            continue

        if (
            stage in _IMPORTED_STAGES
            or rec.get('imported') is True
            or rec.get('published') is True
            or any(h in combined_low for h in _IMPORTED_PROGRESS_HINTS)
        ):
            any_imported = True
            continue

        if stage == 'completed' and exec_state in ('', 'completed'):
            if any(h in combined_low for h in _PENDING_PROGRESS_HINTS):
                any_in_progress = True
            else:
                any_clean_completed = True
            continue

        # 未知非终态保守视为处理中，避免误报完成
        any_in_progress = True

    if any_in_progress:
        return 'in_progress', label, '', latest_ts
    if any_imported or any_clean_completed:
        return 'imported', label, '', latest_ts
    if any_failed:
        return 'failed', label, fail_reason or '未匹配或下载失败', latest_ts
    return 'in_progress', label, '', latest_ts


def _infer_sub_kind(sub: dict) -> str:
    plat = str(sub.get('platform') or '').strip().lower()
    pid = str(sub.get('playlist_id') or sub.get('id') or '').strip().lower()
    if sub.get('album_sub') or plat == 'album' or pid.startswith('album-'):
        return 'album'
    if plat in ('apple_chart', 'applemusic-charts') or plat.startswith('applemusic-charts-') or pid.startswith('applemusic-charts-'):
        return 'chart'
    if sub.get('artist_id') or plat == 'musicbrainz' or pid.startswith(('mbartist-', 'netease-artist-', 'artist-')):
        return 'artist'
    return 'playlist'


def _match_sub_for_root(root_id: str, batch_id: str, subs_by_id: dict[str, dict], job_id_to_sub: dict[str, str]) -> str:
    if root_id in job_id_to_sub:
        return job_id_to_sub[root_id]
    if batch_id and batch_id in job_id_to_sub:
        return job_id_to_sub[batch_id]
    if batch_id and batch_id in subs_by_id:
        return batch_id
    if batch_id.startswith('sub-') and batch_id[4:] in subs_by_id:
        return batch_id[4:]

    # 匹配 MusicOps 原生订阅与首次入库任务前缀：sub-<pid> / pl-<pid> / trk-<pid>
    # 按 playlist_id 长度倒序匹配，避免短前缀误吞长 ID
    for pid in sorted(subs_by_id.keys(), key=len, reverse=True):
        for prefix in (f'sub-{pid}', f'pl-{pid}', f'trk-{pid}'):
            if root_id == prefix or root_id.startswith(prefix + '-') or root_id.startswith(prefix + ':'):
                return pid
            if batch_id == prefix or batch_id.startswith(prefix + '-') or batch_id.startswith(prefix + ':'):
                return pid
    return ''


class SubNotifyStore:
    """持久化通知去重与有限次重试存储（SQLite）。"""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.db_path), timeout=10.0)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=5000')
        return db

    def _init_schema(self):
        with self._connect() as db:
            db.executescript('''
              CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
              );
              CREATE TABLE IF NOT EXISTS sent_notifications (
                batch_key TEXT NOT NULL,
                tg_id INTEGER NOT NULL,
                sub_id TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT DEFAULT '',
                sent_at REAL DEFAULT 0,
                updated_at REAL DEFAULT 0,
                PRIMARY KEY (batch_key, tg_id)
              );
              CREATE TABLE IF NOT EXISTS notified_items (
                sub_id TEXT NOT NULL,
                tg_id INTEGER NOT NULL DEFAULT 0,
                item_key TEXT NOT NULL,
                outcome TEXT NOT NULL,
                notified_at REAL NOT NULL,
                PRIMARY KEY (sub_id, tg_id, item_key)
              );
            ''')
            cols = {r['name'] for r in db.execute('PRAGMA table_info(notified_items)').fetchall()}
            if 'tg_id' not in cols:
                db.executescript('''
                  CREATE TABLE IF NOT EXISTS notified_items_v2 (
                    sub_id TEXT NOT NULL,
                    tg_id INTEGER NOT NULL DEFAULT 0,
                    item_key TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    notified_at REAL NOT NULL,
                    PRIMARY KEY (sub_id, tg_id, item_key)
                  );
                  INSERT OR IGNORE INTO notified_items_v2(sub_id, tg_id, item_key, outcome, notified_at)
                    SELECT sub_id, 0, item_key, outcome, notified_at FROM notified_items;
                  DROP TABLE notified_items;
                  ALTER TABLE notified_items_v2 RENAME TO notified_items;
                ''')
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass

    def get_meta(self, key: str, default: str = '') -> str:
        with self._connect() as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return str(row['value']) if row and row['value'] is not None else default

    def set_meta(self, key: str, value: str):
        with self._connect() as db:
            db.execute('INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)', (key, str(value)))

    def get_notified_items(self, sub_id: str, tg_id: int | None = None) -> set[str]:
        with self._connect() as db:
            if tg_id is None:
                rows = db.execute('SELECT item_key FROM notified_items WHERE sub_id=?', (sub_id,)).fetchall()
            else:
                rows = db.execute(
                    'SELECT item_key FROM notified_items WHERE sub_id=? AND tg_id IN (0, ?)',
                    (sub_id, int(tg_id)),
                ).fetchall()
        return {str(r['item_key']) for r in rows}

    def has_any_sent_for_sub(self, sub_id: str, tg_id: int | None = None) -> bool:
        with self._connect() as db:
            if tg_id is None:
                row = db.execute(
                    "SELECT 1 FROM sent_notifications WHERE sub_id=? AND status='sent' LIMIT 1",
                    (sub_id,),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT 1 FROM sent_notifications WHERE sub_id=? AND tg_id=? AND status='sent' LIMIT 1",
                    (sub_id, int(tg_id)),
                ).fetchone()
        return row is not None

    def mark_items_notified(self, sub_id: str, items: list[tuple[str, str]], now: float, tg_id: int = 0):
        if not items:
            return
        uid = int(tg_id or 0)
        with self._connect() as db:
            db.executemany(
                'INSERT OR IGNORE INTO notified_items(sub_id, tg_id, item_key, outcome, notified_at) VALUES (?, ?, ?, ?, ?)',
                [(sub_id, uid, k, outcome, now) for k, outcome in items],
            )

    def get_delivery(self, batch_key: str, tg_id: int) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                'SELECT status, attempts, last_error, sent_at FROM sent_notifications WHERE batch_key=? AND tg_id=?',
                (batch_key, int(tg_id)),
            ).fetchone()
        return dict(row) if row else None

    def record_delivery(self, batch_key: str, tg_id: int, sub_id: str, ok: bool, error: str = '', now: float = 0.0):
        now = now or time.time()
        with self._connect() as db:
            cur = db.execute(
                'SELECT attempts, status FROM sent_notifications WHERE batch_key=? AND tg_id=?',
                (batch_key, int(tg_id)),
            ).fetchone()
            attempts = (int(cur['attempts']) if cur else 0) + 1
            if ok:
                db.execute(
                    '''INSERT OR REPLACE INTO sent_notifications
                       (batch_key, tg_id, sub_id, status, attempts, last_error, sent_at, updated_at)
                       VALUES (?, ?, ?, 'sent', ?, '', ?, ?)''',
                    (batch_key, int(tg_id), sub_id, attempts, now, now),
                )
            else:
                db.execute(
                    '''INSERT OR REPLACE INTO sent_notifications
                       (batch_key, tg_id, sub_id, status, attempts, last_error, sent_at, updated_at)
                       VALUES (?, ?, ?, 'failed', ?, ?, 0, ?)''',
                    (batch_key, int(tg_id), sub_id, attempts, str(error or '')[:240], now),
                )


def is_user_notify_enabled(account_db_path, tg_id: int) -> bool:
    """检查用户是否开启「入库完成通知」（默认开启）。"""
    if not account_db_path:
        return True
    p = Path(account_db_path)
    if not p.exists():
        return True
    try:
        db = sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=2.0)
        try:
            row = db.execute(
                'SELECT sub_notify_enabled FROM user_prefs WHERE tg_id=?',
                (int(tg_id),),
            ).fetchone()
            if row is None:
                return True
            return bool(int(row[0]))
        except sqlite3.OperationalError:
            # 旧表尚未迁移 user_prefs 时默认开启
            return True
        finally:
            db.close()
    except Exception:
        return True


def format_notification(
    *,
    name: str,
    kind: str,
    imported: int,
    failed: int,
    total: int,
    incremental: bool = False,
    reasons: list[str] | None = None,
) -> tuple[str, list[list[dict]]]:
    """构造通知文案（HTML）与内联按钮；严禁包含服务器地址、内部路径或令牌。"""
    safe_name = html.escape(sanitize_reason(name, max_len=100) or '未命名订阅')
    kind_meta = {
        'album': ('💿', '专辑'),
        'artist': ('🎤', '歌手订阅'),
        'playlist': ('🎧', '歌单'),
        'chart': ('🏆', '榜单'),
    }
    icon, kind_label = kind_meta.get(kind, ('🎧', '订阅'))

    partial = imported > 0 and failed > 0
    all_failed = imported == 0 and failed > 0

    if partial:
        title = f'{icon} <b>{kind_label}部分完成</b>'
    elif all_failed:
        title = f'⚠️ <b>{kind_label}入库未完成</b>'
    elif incremental:
        title = f'{icon} <b>{kind_label}有新曲目入库</b>'
    else:
        title = f'{icon} <b>{kind_label}入库完成</b>'

    lines = [
        title,
        f'订阅：{safe_name}（{kind_label}）',
    ]

    if incremental and failed == 0:
        lines.append(f'结果：新增 <b>{imported}</b> 首已入库，现可在曲库播放。')
    elif partial:
        lines.append(f'状态：部分完成 · 已入库 <b>{imported}</b> 首 / 共 <b>{total}</b> 首，失败/未匹配 <b>{failed}</b> 首')
    elif all_failed:
        lines.append(f'结果：共 <b>{total}</b> 首未能入库（失败/未匹配 <b>{failed}</b> 首）')
    else:
        lines.append(f'结果：已入库 <b>{imported}</b> 首 / 共 <b>{total}</b> 首，现可在曲库播放。')

    clean_reasons = []
    for r in (reasons or []):
        sr = sanitize_reason(r, max_len=60)
        if sr and sr not in clean_reasons:
            clean_reasons.append(sr)
        if len(clean_reasons) >= 3:
            break
    if clean_reasons and failed > 0:
        lines.append('失败原因：' + '；'.join(html.escape(r) for r in clean_reasons))

    keyboard = [[{'text': '📋 查看订阅', 'callback_data': 'acct:sub:manage'}]]
    return '\n'.join(lines), keyboard


def _tg_call(method: str, token: str, payload: dict, timeout: int = 20, sleep_fn=time.sleep) -> dict:
    url = f'https://api.telegram.org/bot{token}/{method}'
    raw_body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    last_err = ''
    for attempt in range(MAX_SEND_ATTEMPTS):
        req = urllib.request.Request(
            url,
            data=raw_body,
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
                if isinstance(data, dict) and data.get('ok'):
                    return data
                last_err = _tg_safe_log(data.get('description') if isinstance(data, dict) else data, token)
                return {'ok': False, 'error': last_err}
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, 'code', 0) or 0)
            body_txt = ''
            try:
                body_txt = exc.read().decode('utf-8', 'replace')
            except Exception:
                pass
            last_err = _tg_safe_log(f'HTTP {code}: {body_txt}', token)
            if code in TG_RETRYABLE_STATUS and attempt + 1 < MAX_SEND_ATTEMPTS:
                delay = TG_RETRY_BACKOFF[min(attempt, len(TG_RETRY_BACKOFF) - 1)]
                sleep_fn(delay)
                continue
            return {'ok': False, 'error': last_err, 'status': code}
        except Exception as exc:
            last_err = _tg_safe_log(f'{type(exc).__name__}: {exc}', token)
            if attempt + 1 < MAX_SEND_ATTEMPTS:
                delay = TG_RETRY_BACKOFF[min(attempt, len(TG_RETRY_BACKOFF) - 1)]
                sleep_fn(delay)
                continue
            return {'ok': False, 'error': last_err}
    return {'ok': False, 'error': last_err or 'unknown'}


def send_telegram_notification(
    chat_id: int,
    text: str,
    keyboard: list[list[dict]],
    *,
    cover_url: str = '',
    token: str = '',
    tg_call_fn=None,
) -> tuple[bool, str]:
    """向指定私聊发送通知；有有效封面图时优先 sendPhoto，失败优雅降级为纯文本 sendMessage。"""
    uid = int(chat_id or 0)
    if uid <= 0:
        return False, 'invalid_private_chat_id'
    tok = str(token or '').strip() or read_tg_bot_token()
    if not tok:
        return False, 'missing_bot_token'
    caller = tg_call_fn or _tg_call
    markup = {'inline_keyboard': keyboard} if keyboard else None

    if cover_url and _is_safe_cover_url(cover_url):
        photo_payload = {
            'chat_id': uid,
            'photo': cover_url,
            'caption': text[:1024],
            'parse_mode': 'HTML',
        }
        if markup:
            photo_payload['reply_markup'] = markup
        res = caller('sendPhoto', tok, photo_payload)
        if isinstance(res, dict) and res.get('ok'):
            return True, ''
        LOG.warning('sendPhoto 失败，降级为纯文本发送 uid=%s err=%s', uid, _tg_safe_log(res.get('error') if isinstance(res, dict) else res, tok))

    msg_payload = {
        'chat_id': uid,
        'text': text,
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
    }
    if markup:
        msg_payload['reply_markup'] = markup
    res = caller('sendMessage', tok, msg_payload)
    if isinstance(res, dict) and res.get('ok'):
        return True, ''
    err = _tg_safe_log(res.get('error') if isinstance(res, dict) else res, tok)
    LOG.warning('发送订阅入库通知失败 uid=%s err=%s', uid, err)
    return False, err or 'send_failed'


def _load_subscriptions_snapshot(state_dir: Path, musicops_subs: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    subs_by_id: dict[str, dict] = {}
    job_id_to_sub: dict[str, str] = {}

    for row in (musicops_subs or []):
        if not isinstance(row, dict):
            continue
        pid = str(row.get('playlist_id') or '').strip()
        if not pid:
            continue
        subs_by_id[pid] = {
            'id': pid,
            'name': str(row.get('name') or pid).strip(),
            'kind': _infer_sub_kind(row),
            'cover_url': str(row.get('cover_url') or row.get('artwork_url') or '').strip(),
        }

    for alb in _load_json(state_dir / 'album-subscriptions.json', []):
        if not isinstance(alb, dict):
            continue
        sid = str(alb.get('id') or '').strip()
        if not sid:
            continue
        artist = str(alb.get('artist') or '').strip()
        album = str(alb.get('album') or '').strip()
        year = str(alb.get('year') or '').strip()
        name = f'{artist} - {album}'.strip(' -') + (f' ({year})' if year else '')
        subs_by_id[sid] = {
            'id': sid,
            'name': name or sid,
            'kind': 'album',
            'cover_url': str(alb.get('cover_url') or alb.get('artwork_url') or '').strip(),
        }
        last_job = str(alb.get('last_job_id') or '').strip()
        if last_job:
            job_id_to_sub[last_job] = sid

    for art in _load_json(state_dir / 'artist-mb-subscriptions.json', []):
        if not isinstance(art, dict):
            continue
        sid = str(art.get('id') or '').strip()
        if not sid:
            continue
        subs_by_id[sid] = {
            'id': sid,
            'name': str(art.get('name') or sid).strip(),
            'kind': 'artist',
            'cover_url': str(art.get('cover_url') or art.get('artwork_url') or '').strip(),
        }

    return subs_by_id, job_id_to_sub


def _fetch_jobs_paginated(base_query: str, fetch, *, max_pages: int = 20) -> list[dict]:
    all_jobs: list[dict] = []
    seen_cursors: set[str] = set()
    path = f'/v1/jobs?{base_query}'
    for _ in range(max(1, int(max_pages))):
        page = fetch(path)
        if not isinstance(page, dict):
            break
        jobs = page.get('jobs') or []
        if isinstance(jobs, list):
            all_jobs.extend(j for j in jobs if isinstance(j, dict))
        nxt = str(page.get('next') or '').strip()
        if not nxt or nxt in seen_cursors:
            break
        seen_cursors.add(nxt)
        if nxt.startswith('/'):
            path = nxt
        else:
            path = f'/v1/jobs?{base_query}&cursor={urllib.parse.quote(nxt, safe="")}'
    return all_jobs


def _fetch_all_live_root_jobs(
    *,
    musicops_url=None,
    password_path=None,
    limit: int = 100,
    max_pages: int = 20,
    getter=None,
    live_timeout: int = 8,
) -> list[dict]:
    """沿 MusicOps GET /v1/jobs?roots=1&live=1 的 next 游标分页拉取根任务；若 live 查询超时则降级为 /v1/jobs 分页。"""
    lim = int(limit)
    if getter is not None:
        try:
            return _fetch_jobs_paginated(f'roots=1&live=1&limit={lim}', getter, max_pages=max_pages)
        except Exception as exc:
            LOG.warning('拉取 /v1/jobs?roots=1&live=1 失败，降级为 /v1/jobs 分页: %s', exc)
            return _fetch_jobs_paginated(f'limit={lim}', getter, max_pages=max_pages)

    live_fetch = lambda path: _musicops_get(
        path, musicops_url=musicops_url, password_path=password_path, timeout=live_timeout
    )
    fallback_fetch = lambda path: _musicops_get(
        path, musicops_url=musicops_url, password_path=password_path, timeout=20
    )
    try:
        return _fetch_jobs_paginated(f'roots=1&live=1&limit={lim}', live_fetch, max_pages=max_pages)
    except Exception as exc:
        LOG.warning('拉取 /v1/jobs?roots=1&live=1 超时或失败，降级为 /v1/jobs 游标分页: %s', exc)
        return _fetch_jobs_paginated(f'limit={lim}', fallback_fetch, max_pages=max_pages)


def check_and_notify(
    *,
    config=None,
    config_path=None,
    state_dir=None,
    account_db=None,
    notify_db=None,
    musicops_url=None,
    password_path=None,
    bot_token: str = '',
    subs_fetcher=None,
    jobs_fetcher=None,
    tg_call_fn=None,
    seed_baseline: bool = True,
    now_fn=time.time,
) -> dict:
    """扫描一次订阅入库任务并向对应订阅者发送私聊汇总通知。"""
    cfg = dict(config) if isinstance(config, dict) else load_config(config_path)
    sdir = Path(state_dir or cfg.get('state_dir') or DEFAULT_STATE_DIR)
    acct_db = account_db or cfg.get('account_db') or str(sdir / 'account.sqlite')
    store = SubNotifyStore(Path(notify_db) if notify_db else (sdir / DEFAULT_NOTIFY_DB))
    now = float(now_fn())

    baseline_raw = store.get_meta('baseline_ts', '')
    if not baseline_raw:
        if seed_baseline:
            store.set_meta('baseline_ts', str(now))
            LOG.info('首次初始化订阅通知基线时间 baseline_ts=%.0f，忽略历史存量任务', now)
            return {'ok': True, 'seeded': True, 'sent': 0, 'skipped': 0, 'failed': 0}
        baseline_ts = 0.0
    else:
        try:
            baseline_ts = float(baseline_raw)
        except ValueError:
            baseline_ts = 0.0

    owners_map = _load_json(sdir / 'sub-owners.json', {})
    if not owners_map:
        return {'ok': True, 'sent': 0, 'skipped': 0, 'failed': 0}

    try:
        if subs_fetcher is not None:
            raw_subs = subs_fetcher()
        else:
            raw_subs = (_musicops_get('/v1/subscriptions', musicops_url=musicops_url, password_path=password_path).get('subscriptions') or [])
    except Exception as exc:
        LOG.warning('拉取 MusicOps 订阅列表失败: %s', exc)
        return {'ok': False, 'error': str(exc), 'sent': 0, 'skipped': 0, 'failed': 0}

    try:
        if jobs_fetcher is not None:
            raw_jobs = jobs_fetcher()
        else:
            raw_jobs = _fetch_all_live_root_jobs(musicops_url=musicops_url, password_path=password_path)
    except Exception as exc:
        LOG.warning('拉取 MusicOps 任务列表失败: %s', exc)
        return {'ok': False, 'error': str(exc), 'sent': 0, 'skipped': 0, 'failed': 0}

    subs_by_id, job_id_to_sub = _load_subscriptions_snapshot(sdir, raw_subs)

    # 按订阅归类逻辑任务（先按 normalized root_id 聚合 root/search/process 记录）
    grouped_records: dict[str, dict[str, list[dict]]] = {}
    cover_by_sub: dict[str, str] = {}
    for job in (raw_jobs or []):
        if not isinstance(job, dict):
            continue
        root_id = _normalize_root_job_id(job)
        if not root_id:
            continue
        batch_id = str(job.get('batch_id') or '').strip()
        sub_id = _match_sub_for_root(root_id, batch_id, subs_by_id, job_id_to_sub)
        if not sub_id:
            continue
        grouped_records.setdefault(sub_id, {}).setdefault(root_id, []).append(job)
        if sub_id not in cover_by_sub:
            c = str(job.get('cover_url') or job.get('artwork_url') or '').strip()
            if _is_safe_cover_url(c):
                cover_by_sub[sub_id] = c

    sent_count = 0
    skipped_count = 0
    failed_count = 0

    for sub_id, item_map in grouped_records.items():
        owners = _normalize_owner_ids(owners_map.get(sub_id))
        if not owners:
            continue
        sub_meta = subs_by_id.get(sub_id) or {'id': sub_id, 'name': sub_id, 'kind': 'playlist', 'cover_url': ''}
        kind = sub_meta['kind']
        cover_url = sub_meta.get('cover_url') or cover_by_sub.get(sub_id, '')

        # 先对每个 item 统一分类一次，避免按用户重复计算
        classified_items = []
        for item_key, records in sorted(item_map.items()):
            outcome, label, reason, latest_ts = classify_item_jobs(records)
            if latest_ts > 0 and baseline_ts > 0 and latest_ts < baseline_ts:
                continue
            classified_items.append((item_key, outcome, label, reason))

        for uid in owners:
            already_notified = store.get_notified_items(sub_id, uid)
            pending_items = []
            in_progress_count = 0
            for item_key, outcome, label, reason in classified_items:
                if item_key in already_notified:
                    continue
                if outcome == 'in_progress':
                    in_progress_count += 1
                else:
                    pending_items.append((item_key, outcome, label, reason))

            # 若该订阅对当前用户仍有在途任务，等待整批全部到达终态再统一汇总，避免逐首轰炸
            if in_progress_count > 0 or not pending_items:
                continue

            imported_items = [it for it in pending_items if it[1] == 'imported']
            failed_items = [it for it in pending_items if it[1] == 'failed']

            is_incremental = (kind == 'artist') or (
                kind in ('playlist', 'chart') and store.has_any_sent_for_sub(sub_id, uid)
            )
            # 歌手订阅 / 歌单追更：无新增入库曲目时不发通知
            if is_incremental and len(imported_items) == 0:
                store.mark_items_notified(sub_id, [(it[0], it[1]) for it in pending_items], now, tg_id=uid)
                continue

            if not is_user_notify_enabled(acct_db, uid):
                skipped_count += 1
                continue

            batch_sig = hashlib.sha256(
                (sub_id + '|' + '|'.join(sorted(it[0] for it in pending_items))).encode('utf-8')
            ).hexdigest()[:24]
            batch_key = f'{sub_id}:{batch_sig}'

            delivery = store.get_delivery(batch_key, uid)
            if delivery:
                if delivery['status'] == 'sent':
                    store.mark_items_notified(sub_id, [(it[0], it[1]) for it in pending_items], now, tg_id=uid)
                    continue
                if int(delivery['attempts'] or 0) >= MAX_SEND_ATTEMPTS:
                    store.mark_items_notified(sub_id, [(it[0], it[1]) for it in pending_items], now, tg_id=uid)
                    continue

            reasons = [it[3] for it in failed_items if it[3]]
            text, keyboard = format_notification(
                name=sub_meta['name'],
                kind=kind,
                imported=len(imported_items),
                failed=len(failed_items),
                total=len(pending_items),
                incremental=is_incremental,
                reasons=reasons,
            )

            ok, err = send_telegram_notification(
                uid,
                text,
                keyboard,
                cover_url=cover_url,
                token=bot_token,
                tg_call_fn=tg_call_fn,
            )
            store.record_delivery(batch_key, uid, sub_id, ok=ok, error=err, now=now)
            if ok:
                sent_count += 1
                store.mark_items_notified(sub_id, [(it[0], it[1]) for it in pending_items], now, tg_id=uid)
            else:
                failed_count += 1
                cur = store.get_delivery(batch_key, uid)
                if cur and int(cur['attempts'] or 0) >= MAX_SEND_ATTEMPTS:
                    store.mark_items_notified(sub_id, [(it[0], it[1]) for it in pending_items], now, tg_id=uid)

    return {
        'ok': True,
        'sent': sent_count,
        'skipped': skipped_count,
        'failed': failed_count,
    }


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    res = check_and_notify()
    print(json.dumps(res, ensure_ascii=False))


if __name__ == '__main__':
    main()
