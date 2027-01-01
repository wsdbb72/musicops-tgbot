"""Private, loopback-only Telegram account gateway. No Navidrome passwords are stored."""
from __future__ import annotations
import contextlib
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from bindings import encrypt_token, decrypt_token, load as load_bindings, save as save_bindings
from daily import accounts as nav_credentials, save_state

LOG = logging.getLogger('music-account')
_INTEGRATION_FALLBACK_LOCKS_GUARD = threading.Lock()
_INTEGRATION_FALLBACK_LOCKS = {}
USERNAME = re.compile(r'^[A-Za-z0-9_.-]{3,32}$')
EMAIL = re.compile(r'^[^\s@<>]{1,64}@[^\s@<>]+\.[^\s@<>]+$')
MIN_SECRET_LENGTH = 8
MAX_REQUEST_BODY_BYTES = 65536
MAX_EVENT_ATTEMPTS = 10
EVENT_RETENTION_SECONDS = 7 * 86400
ADMIN_TOKEN_TTL_SECONDS = 3600
REQUEST_TIMEOUT_SECONDS = 35
NAV_READ_TIMEOUT_SECONDS = 10
DB_BUSY_TIMEOUT_MS = 15000
DB_BUSY_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0)
REQUEST_RETRY_DELAYS = (0.5, 1.5)


class AccountError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(code)


def _is_db_locked_error(error):
    return isinstance(error, sqlite3.OperationalError) and any(
        token in str(error).lower() for token in ('locked', 'busy')
    )


def _is_transient_error(error):
    """区分短暂上游/存储抖动与业务失败，避免把超时当密码错误计入限流。"""
    if isinstance(error, AccountError):
        return error.code in ('registration_unavailable', 'registration_pending', 'temporary', 'upstream_http')
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (502, 503, 504)
    if isinstance(error, urllib.error.URLError):
        return True
    return _is_db_locked_error(error)


def validate_secret(config):
    """校验 account_api_secret 非空且长度不低于 8 字符，避免空密钥裸奔。"""
    secret = str((config or {}).get('account_api_secret') or '').strip()
    if len(secret) < MIN_SECRET_LENGTH:
        raise ValueError(f'account_api_secret 不能为空且长度至少为 {MIN_SECRET_LENGTH} 个字符')
    return secret


def request_json(url, method='GET', data=None, headers=None, form=False):
    h = dict(headers or {})
    body = None
    if data is not None:
        body = (urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode())
        h['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        raw = response.read(4 * 1024 * 1024)
    return json.loads(raw) if raw.strip() else {}


def request_json_retry(url, method='GET', data=None, headers=None, form=False, attempts=3, delay=None):
    """仅用于登录等幂等只读/上游请求：对瞬时超时和连接错误有限重试（指数退避）。"""
    for attempt in range(attempts):
        try:
            return request_json(url, method, data, headers, form)
        except Exception as error:
            if not _is_transient_error(error) or attempt + 1 >= attempts:
                raise
            wait = (delay if delay is not None else
                    REQUEST_RETRY_DELAYS[min(attempt, len(REQUEST_RETRY_DELAYS) - 1)])
            LOG.warning('Navidrome 上游请求暂时失败，%.1fs 后重试（%s/%s）: %s',
                        wait, attempt + 2, attempts, type(error).__name__)
            time.sleep(wait)


def join_link(document):
    """Use only the invitation URL/token Plex actually returned, never an access token."""
    for node in document.iter():
        for key in ('inviteUrl', 'inviteURL', 'invite_url', 'invitationUrl', 'acceptUrl'):
            value = node.get(key)
            if value:
                parsed = urllib.parse.urlsplit(value)
                if parsed.scheme == 'https' and parsed.hostname in ('plex.tv', 'www.plex.tv', 'app.plex.tv') and not parsed.username:
                    return value, True
        token = node.get('inviteToken') or node.get('invite_token')
        if token:
            return 'https://plex.tv/servers/shared_servers/accept?' + urllib.parse.urlencode({'invite_token': token}), True
    return 'https://app.plex.tv/desktop/#!/settings/manage-library-access', False


def _integration_fallback_lock(config):
    raw_state_dir = str((config or {}).get('state_dir') or '').strip()
    state_dir = str(Path(raw_state_dir).resolve()) if raw_state_dir else ''
    with _INTEGRATION_FALLBACK_LOCKS_GUARD:
        lock = _INTEGRATION_FALLBACK_LOCKS.get(state_dir)
        if lock is None:
            lock = threading.Lock()
            _INTEGRATION_FALLBACK_LOCKS[state_dir] = lock
        return lock


class Gateway:
    def __init__(self, config):
        self.config = config
        self._admin = None
        self._admin_at = 0
        self._machine = None
        self._lock = threading.RLock()
        self._admin_login_lock = threading.Lock()

    def _nav_read(self):
        db = sqlite3.connect('file:' + self.config['nav_db'] + '?mode=ro', uri=True,
                             timeout=NAV_READ_TIMEOUT_SECONDS)
        try:
            db.row_factory = sqlite3.Row
            db.execute(f'PRAGMA busy_timeout={NAV_READ_TIMEOUT_SECONDS * 1000}')
        except Exception:
            db.close()
            raise
        return db

    def native_user(self, username=None, user_id=None):
        with contextlib.closing(self._nav_read()) as db:
            row = db.execute('SELECT id,user_name,is_admin,token_epoch FROM user WHERE ' +
                             ('id=?' if user_id else 'user_name=? COLLATE NOCASE'), (user_id or username,)).fetchone()
        if row:
            user = dict(row)
            with contextlib.closing(self._nav_read()) as db:
                user['library_access'] = bool(user['is_admin'] or db.execute('SELECT 1 FROM user_library WHERE user_id=? LIMIT 1', (user['id'],)).fetchone())
            return user
        return None

    def native_login(self, username, password):
        try:
            result = request_json_retry(self.config.get('nav_url', 'http://127.0.0.1:4533') + '/auth/login',
                                        'POST', {'username': username, 'password': password})
        except urllib.error.HTTPError as error:
            if error.code in (400, 401, 403):
                raise AccountError('nav_credentials', 'Navidrome 用户名或密码不正确，请重新输入。') from None
            raise
        user = self.native_user(username=username)
        if not result.get('token') or not user or str(result.get('id', user['id'])) != str(user['id']):
            raise AccountError('nav_credentials', 'Navidrome 登录验证未通过。')
        return user

    def admin_token(self):
        with self._lock:
            if self._admin and time.time() - self._admin_at < ADMIN_TOKEN_TTL_SECONDS:
                return self._admin
        # 单飞管理员登录：并发注册只触发一次 Navidrome /auth/login，避免繁忙时重复登录堆积。
        with self._admin_login_lock:
            with self._lock:
                if self._admin and time.time() - self._admin_at < ADMIN_TOKEN_TTL_SECONDS:
                    return self._admin
            with contextlib.closing(self._nav_read()) as db:
                admins = {row[0] for row in db.execute('SELECT id FROM user WHERE is_admin=1')}
            admin_name = str(self.config.get('admin_username') or '').strip()
            credentials = None
            try:
                creds = nav_credentials(self.config)
            except sqlite3.OperationalError as error:
                if _is_db_locked_error(error):
                    raise AccountError('registration_unavailable', 'Navidrome 账号库暂时繁忙，请稍等几秒后重试；本次未创建账号。') from None
                raise
            if admin_name:
                credentials = next(
                    (r for r in creds if r[0] in admins and str(r[1]) == admin_name), None
                )
            if credentials is None:
                credentials = next((r for r in creds if r[0] in admins), None)
            if credentials is None:
                raise AccountError('registration_unavailable', '注册服务暂时不可用，请联系管理员检查管理员账号配置。')
            try:
                result = request_json_retry(self.config.get('nav_url', 'http://127.0.0.1:4533') + '/auth/login', 'POST',
                                            {'username': credentials[1], 'password': credentials[2]})
            except urllib.error.HTTPError as error:
                if error.code in (400, 401, 403):
                    raise AccountError('registration_unavailable', '注册服务管理员登录校验失败，请联系管理员核对账号配置；本次未创建账号。') from None
                raise
            token = (result or {}).get('token')
            if not token:
                raise AccountError('registration_unavailable', '注册服务暂时不可用，请稍后重试；本次未创建账号。')
            with self._lock:
                self._admin, self._admin_at = token, time.time()
            return token

    def native_admin(self, path, method='GET', data=None):
        url = self.config.get('nav_url', 'http://127.0.0.1:4533') + '/api/' + path
        def _send(token):
            headers = {'X-ND-Authorization': 'Bearer ' + token}
            # GET/PUT/DELETE 幂等，可安全对瞬时超时重试；POST 建号由 signup 二次核对兜底，避免重复创建。
            if method.upper() in ('GET', 'PUT', 'DELETE'):
                return request_json_retry(url, method, data, headers)
            return request_json(url, method, data, headers)
        try:
            return _send(self.admin_token())
        except urllib.error.HTTPError as error:
            if error.code != 401:
                raise
            # Navidrome 重启或令牌失效时清空缓存并自动重登重试一次
            with self._lock:
                self._admin = None
                self._admin_at = 0
            return _send(self.admin_token())

    def native_create(self, username, password):
        result = self.native_admin('user', 'POST', {'userName': username, 'name': username,
                                                   'password': password, 'isAdmin': False})
        return self.native_user(user_id=result['id'])

    def native_libraries(self, user_id):
        with contextlib.closing(self._nav_read()) as db:
            ids = self.config.get('signup_library_ids') or [r[0] for r in db.execute('SELECT id FROM library')]
        if not ids:
            raise AccountError('registration_unavailable', '音乐资料库暂不可用，账号已保留，请稍后重新登录。')
        self.native_admin('user/' + urllib.parse.quote(user_id, safe='') + '/library', 'PUT', {'libraryIds': ids})

    def owner_token(self):
        return ET.parse(self.config['plex_preferences']).getroot().get('PlexOnlineToken')

    def plex_xml(self, path, token, method='GET', data=None):
        url = path if path.startswith('https://plex.tv/') else self.config.get('plex_url', 'http://127.0.0.1:32400') + path
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(url, data=body, method=method, headers={
            'X-Plex-Token': token, 'X-Plex-Client-Identifier': 'MusicOps-Telegram-Accounts',
            'X-Plex-Product': 'MusicOps Telegram', 'Accept': 'application/xml', 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=25) as response:
            return ET.fromstring(response.read(4 * 1024 * 1024))

    def machine(self):
        if not self._machine:
            self._machine = self.plex_xml('/identity', self.owner_token()).get('machineIdentifier')
        if not self._machine:
            raise AccountError('plex_unavailable', 'Plex 服务器暂时不可用，请稍后再试。')
        return self._machine

    @staticmethod
    def pin_headers(client):
        return {'X-Plex-Client-Identifier': client, 'X-Plex-Product': 'MusicOps Telegram', 'Accept': 'application/json'}

    def pin_start(self, client):
        return request_json('https://plex.tv/api/v2/pins', 'POST', {'strong': 'true'}, self.pin_headers(client), form=True)

    def pin_poll(self, client, pin_id, code):
        return request_json('https://plex.tv/api/v2/pins/' + str(int(pin_id)) + '?' + urllib.parse.urlencode({'code': code}),
                            headers=self.pin_headers(client))

    def plex_user(self, token):
        return request_json('https://plex.tv/api/v2/user', headers={
            **self.pin_headers('MusicOps-Telegram-Accounts'), 'X-Plex-Token': token})

    def server_token(self, token):
        resources = request_json('https://plex.tv/api/v2/resources?includeHttps=1', headers={
            **self.pin_headers('MusicOps-Telegram-Accounts'), 'X-Plex-Token': token})
        resource = next((r for r in resources if r.get('clientIdentifier') == self.machine()), None)
        if not resource:
            return None
        access = resource.get('accessToken') or (token if resource.get('owned') else None)
        if not access:
            return None
        return access if self.verify_access(access) else None

    def verify_access(self, token):
        try:
            sections = self.plex_xml('/library/sections', token)
            return any(s.get('key') == str(self.config.get('section', 1)) for s in sections)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                return False
            raise

    def invite(self, email, plex_id):
        owner, machine = self.owner_token(), self.machine()
        shares = self.plex_xml('https://plex.tv/api/servers/' + machine + '/shared_servers', owner)
        existing = next((n for n in shares.iter() if (n.get('userID') or n.get('userId') or n.get('user_id')) == str(plex_id)
                         or (n.get('email') or n.get('invitedEmail') or '').casefold() == email.casefold()), None)
        # Reuse a pending invitation. No repeated email after a lost response or button double-click.
        has_music = existing is not None and ((existing.get('allLibraries') or '').lower() in ('1', 'true') or any(n.get('key') == str(self.config.get('section', 1)) and n.get('shared') in ('1', 'true') for n in existing))
        if existing is not None and has_music:
            url, specific = join_link(existing)
            return {'join_url': url, 'specific_join_url': specific, 'email_sent': False, 'existing_invitation': True, 'access_already_granted': bool((existing.get('acceptedAt') or '').strip())}
        cloud = self.plex_xml('https://plex.tv/api/servers/' + machine, owner)
        wanted = {str(self.config.get('section', 1))}
        section_ids = {int(n.get('id')) for n in cloud.iter() if n.tag.lower() == 'section' and n.get('key') in wanted and n.get('id')}
        if not section_ids:
            raise AccountError('plex_unavailable', '没有找到可邀请的 Plex 音乐库，请联系管理员。')
        # The user ID was verified by OAuth and email comparison. Address an
        # existing registered user by that immutable ID, not another email lookup.
        share = {'library_section_ids': sorted(section_ids), 'invited_id': int(plex_id)}
        payload = {'server_id': machine, 'shared_server': share}
        method, path = 'POST', 'https://plex.tv/api/servers/' + machine + '/shared_servers'
        if existing is not None and existing.get('id'):
            share['library_section_ids'] = sorted(section_ids | {int(s.get('id')) for s in existing if s.get('shared') == '1' and s.get('id')})
            method, path = 'PUT', path + '/' + existing.get('id')
        else:
            payload['sharing_settings'] = {'allowSync': '0', 'allowCameraUpload': '0', 'allowChannels': '0'}
        try:
            response = self.plex_xml(path, owner, method, payload)
        except urllib.error.HTTPError as error:
            if error.code == 429:
                raise AccountError('plex_rate_limit', 'Plex 暂时限制邀请频率，请稍后再试；不会自动重复发送邮件。') from None
            if error.code in (400, 403, 409, 422):
                LOG.warning('Plex sharing rejected: HTTP %s method %s; authorized identity retained', error.code, method)
                message = 'Plex 已核对你的注册账号，但暂未接受音乐库共享请求。授权进度已保留，请先检查是否已有邀请，再重试。'
                if error.code == 403:
                    message = 'Plex 已核对你的账号，但服务器的共享请求被拒绝。请联系管理员检查服务器共享权限或邀请额度，无需重新注册账号。'
                if error.code == 409:
                    message = 'Plex 提示已有共享或邀请记录，请先检查官方邀请页面并接受，再检查绑定；不会重复发送邮件。'
                raise AccountError('plex_invite_rejected', message) from None
            raise
        url, specific = join_link(response)
        return {'join_url': url, 'specific_join_url': specific, 'email_sent': method == 'POST', 'existing_invitation': existing is not None, 'updated_share': method == 'PUT'}


class AccountService:
    def __init__(self, config, gateway=None, require_secret=False):
        self.config = config
        if require_secret and not config.get('allow_insecure_secret'):
            validate_secret(config)
        self.db_path = Path(config['account_db'])
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.gateway = gateway or Gateway(config)
        self.locks = [threading.RLock() for _ in range(64)]
        self._integration_fallback_lock = _integration_fallback_lock(config)
        def setup(db):
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
              CREATE TABLE IF NOT EXISTS accounts (
                tg_id INTEGER PRIMARY KEY, nav_id TEXT UNIQUE, nav_username TEXT, nav_epoch INTEGER,
                plex_id TEXT UNIQUE, plex_username TEXT, plex_email TEXT, plex_auth_enc TEXT,
                server_token_enc TEXT, plex_verified_at REAL, pair_state TEXT, pair_error TEXT);
              CREATE TABLE IF NOT EXISTS pins (tg_id INTEGER PRIMARY KEY, email TEXT, client TEXT,
                pin_id TEXT, code TEXT, expires REAL, auth_enc TEXT, invite_json TEXT, invite_at REAL,
                checked_at REAL DEFAULT 0, rejected TEXT);
              CREATE TABLE IF NOT EXISTS registrations (tg_id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, created_at REAL, completed INTEGER DEFAULT 0);
              CREATE TABLE IF NOT EXISTS failures (tg_id INTEGER PRIMARY KEY, window REAL, attempts INTEGER);
              CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY,value REAL);
              CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT,tg_id INTEGER,kind TEXT,delivered INTEGER DEFAULT 0,
                attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0, created_at REAL DEFAULT 0,
                UNIQUE(tg_id,kind));
              CREATE TABLE IF NOT EXISTS api_tokens (
                tg_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'listening',
                user_id TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
                token_prefix TEXT, scopes TEXT NOT NULL DEFAULT '["listening:read"]',
                token_enc TEXT NOT NULL DEFAULT '',
                created_at REAL, last_used_at REAL,
                PRIMARY KEY (tg_id, kind));
              CREATE TABLE IF NOT EXISTS user_prefs (
                tg_id INTEGER PRIMARY KEY, sub_notify_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at REAL);
              CREATE TABLE IF NOT EXISTS pending_token_revocations (
                user_id TEXT NOT NULL,
                slot TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, slot));
            ''')
            token_cols = {r[1] for r in db.execute('PRAGMA table_info(api_tokens)')}
            if 'kind' not in token_cols or 'scopes' not in token_cols:
                db.executescript('''
                  CREATE TABLE IF NOT EXISTS api_tokens_v2 (
                    tg_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'listening',
                    user_id TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
                    token_prefix TEXT, scopes TEXT NOT NULL DEFAULT '["listening:read"]',
                    token_enc TEXT NOT NULL DEFAULT '',
                    created_at REAL, last_used_at REAL,
                    PRIMARY KEY (tg_id, kind));
                  INSERT OR IGNORE INTO api_tokens_v2(tg_id,kind,user_id,token_hash,token_prefix,scopes,created_at,last_used_at)
                    SELECT tg_id,'listening',user_id,token_hash,token_prefix,'["listening:read"]',created_at,last_used_at FROM api_tokens;
                  DROP TABLE api_tokens;
                  ALTER TABLE api_tokens_v2 RENAME TO api_tokens;
                ''')
            token_cols = {r[1] for r in db.execute('PRAGMA table_info(api_tokens)')}
            if 'token_enc' not in token_cols:
                # 兼容旧库：新增加密完整令牌列；既有 token_hash 保持不变，既有令牌继续有效。
                db.execute("ALTER TABLE api_tokens ADD COLUMN token_enc TEXT NOT NULL DEFAULT ''")
            db.execute('CREATE INDEX IF NOT EXISTS idx_api_tokens_user_id ON api_tokens(user_id)')
            pin_cols = {r[1] for r in db.execute('PRAGMA table_info(pins)')}
            if 'checked_at' not in pin_cols:
                db.execute('ALTER TABLE pins ADD COLUMN checked_at REAL DEFAULT 0')
            if 'rejected' not in pin_cols:
                db.execute('ALTER TABLE pins ADD COLUMN rejected TEXT')
            if 'completed' not in {r[1] for r in db.execute('PRAGMA table_info(registrations)')}:
                db.execute('ALTER TABLE registrations ADD COLUMN completed INTEGER DEFAULT 0')
                db.execute('UPDATE registrations SET completed=1 WHERE tg_id IN (SELECT tg_id FROM accounts WHERE nav_id IS NOT NULL)')
            event_cols = {r[1] for r in db.execute('PRAGMA table_info(events)')}
            if 'attempts' not in event_cols:
                db.execute('ALTER TABLE events ADD COLUMN attempts INTEGER DEFAULT 0')
            if 'next_at' not in event_cols:
                db.execute('ALTER TABLE events ADD COLUMN next_at REAL DEFAULT 0')
            if 'created_at' not in event_cols:
                db.execute('ALTER TABLE events ADD COLUMN created_at REAL DEFAULT 0')
        self._write(setup, immediate=False)
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass

    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=DB_BUSY_TIMEOUT_MS / 1000)
        try:
            db.row_factory = sqlite3.Row
            # 先设置 busy_timeout，避免并发开连接时 PRAGMA 自身即报锁竞争；WAL 仅在初始化时切换一次。
            db.execute(f'PRAGMA busy_timeout={DB_BUSY_TIMEOUT_MS}')
            db.execute('PRAGMA synchronous=NORMAL')
        except Exception:
            db.close()
            raise
        return db

    def db(self, immediate=False):
        return DatabaseContext(self._connect(), immediate=immediate)

    def _write(self, operation, immediate=True):
        """写事务显式 BEGIN IMMEDIATE，遇 SQLite 短暂锁竞争时回滚后重试；每次操作本身可安全重放。"""
        total = len(DB_BUSY_RETRY_DELAYS) + 1
        for attempt in range(total):
            try:
                with self.db() as db:
                    if immediate and not db.in_transaction:
                        db.execute('BEGIN IMMEDIATE')
                    return operation(db)
            except sqlite3.OperationalError as error:
                if not _is_db_locked_error(error) or attempt + 1 >= total:
                    raise
                time.sleep(DB_BUSY_RETRY_DELAYS[attempt])

    def row(self, tg_id):
        with self.db() as db:
            return dict(db.execute('SELECT * FROM accounts WHERE tg_id=?', (tg_id,)).fetchone() or {})

    def patch(self, tg_id, **fields):
        def operation(db):
            db.execute('INSERT OR IGNORE INTO accounts(tg_id) VALUES (?)', (tg_id,))
            try:
                db.execute('UPDATE accounts SET ' + ','.join(k + '=?' for k in fields) + ' WHERE tg_id=?', (*fields.values(), tg_id))
            except sqlite3.IntegrityError:
                raise AccountError('claimed', '这个账号已绑定到另一个 Telegram 用户，请联系管理员核对。') from None
        return self._write(operation)

    def check_throttle(self, tg_id):
        now = time.time()
        with self.db() as db:
            row = db.execute('SELECT * FROM failures WHERE tg_id=?', (tg_id,)).fetchone()
            if row and now - row['window'] < 600 and row['attempts'] >= 6:
                raise AccountError('rate_limit', '验证尝试过多，请 10 分钟后再试。')

    def record_failure(self, tg_id, error=None):
        if error is not None and _is_transient_error(error):
            return
        now = time.time()
        def operation(db):
            row = db.execute('SELECT * FROM failures WHERE tg_id=?', (tg_id,)).fetchone()
            if row and now - row['window'] < 600:
                db.execute('UPDATE failures SET attempts=attempts+1 WHERE tg_id=?', (tg_id,))
            else:
                db.execute('INSERT OR REPLACE INTO failures VALUES (?,?,1)', (tg_id, now))
        self._write(operation)

    def clear_throttle(self, tg_id):
        self._write(lambda db: db.execute('DELETE FROM failures WHERE tg_id=?', (tg_id,)))

    def throttle(self, tg_id, record=True):
        """区分检查与计次：record=False 仅检查限流，record=True 同时记录一次尝试。"""
        self.check_throttle(tg_id)
        if record:
            self.record_failure(tg_id)

    def _release_registration(self, tg_id, username):
        self._write(lambda db: db.execute(
            "DELETE FROM registrations WHERE tg_id=? AND username=? COLLATE NOCASE AND COALESCE(completed,0)=0",
            (tg_id, username),
        ))

    def _lookup_created_user(self, username):
        """建号响应不确定时复核远端账号是否存在；返回 (user, lookup_error)。"""
        last_error = None
        for attempt in range(3):
            try:
                return self.gateway.native_user(username=username), None
            except Exception as error:
                last_error = error
                if not _is_transient_error(error) or attempt >= 2:
                    break
                time.sleep(DB_BUSY_RETRY_DELAYS[attempt])
        return None, last_error

    def signup(self, tg_id, username, password):
        if not USERNAME.fullmatch(username) or not 8 <= len(password) <= 128:
            raise AccountError('signup_input', '用户名需为 3–32 位字母、数字、_、-、.；密码需为 8–128 位。')
        row = self.row(tg_id)
        if row.get('nav_id'):
            raise AccountError('already_bound', '已经绑定 Navidrome，无需重复注册；/status 查看。')
        self.throttle(tg_id, record=False)
        try:
            with self.db() as db:
                journal = db.execute('SELECT username FROM registrations WHERE tg_id=?', (tg_id,)).fetchone()
            journal_username = journal[0] if journal else None
            if journal_username and journal_username.casefold() != username.casefold():
                raise AccountError(
                    'signup_pending',
                    f'上次注册尚未完成，用户名是 {journal_username}。请使用该用户名重试，或 /login navi 用该用户名和密码登录恢复，避免重复占用新用户名。',
                )
            existed = self.gateway.native_user(username=username)
            if existed and not journal_username:
                raise AccountError('name_taken', '该用户名已存在。已有账号请 /login navi，或换一个用户名注册。')

            def reserve(db):
                owned = db.execute('SELECT username FROM registrations WHERE tg_id=?', (tg_id,)).fetchone()
                if owned and owned[0].casefold() != username.casefold():
                    raise AccountError(
                        'signup_pending',
                        f'上次注册尚未完成，用户名是 {owned[0]}。请使用该用户名重试或 /login navi 登录恢复。',
                    )
                try:
                    db.execute('INSERT OR IGNORE INTO registrations(tg_id,username,created_at) VALUES (?,?,?)',
                               (tg_id, username, time.time()))
                except sqlite3.IntegrityError:
                    raise AccountError('name_taken', '该用户名正在注册，请换一个用户名。') from None
                owned = db.execute('SELECT username FROM registrations WHERE tg_id=?', (tg_id,)).fetchone()
                if owned is None or owned[0].casefold() != username.casefold():
                    raise AccountError('name_taken', '该用户名正在注册，请换一个用户名。')
            self._write(reserve)

            conflict_existing = False
            if not existed:
                try:
                    self.gateway.native_create(username, password)
                    existed = True
                except urllib.error.HTTPError as error:
                    if error.code == 409:
                        created, lookup_error = self._lookup_created_user(username)
                        if created:
                            existed = True
                            conflict_existing = not bool(journal_username)
                        elif lookup_error is not None:
                            raise AccountError(
                                'registration_pending',
                                f'创建账号时上游暂时无法确认结果。请稍后点击「重试注册」，或用 /login navi 以用户名 {username} 和刚才的密码登录恢复；不要更换用户名。',
                            ) from error
                        else:
                            self._release_registration(tg_id, username)
                            raise AccountError('name_taken', '该用户名已存在或被占用。已有账号请 /login navi，或换一个用户名注册。') from None
                    else:
                        created, lookup_error = self._lookup_created_user(username)
                        if created:
                            LOG.warning('Navidrome create response uncertain but account exists; continuing signup')
                            existed = True
                        elif lookup_error is not None:
                            raise AccountError(
                                'registration_pending',
                                f'创建账号时上游响应超时，暂时无法确认是否已创建。请稍后点击「重试注册」，或用 /login navi 以用户名 {username} 和刚才的密码登录恢复；不要更换用户名。',
                            ) from error
                        else:
                            self._release_registration(tg_id, username)
                            raise
                except Exception as error:
                    # 建号响应超时/中断时二次确认远端是否已落库：已创建则继续完成绑定；确认未创建才释放占位。
                    created, lookup_error = self._lookup_created_user(username)
                    if created:
                        LOG.warning('Navidrome create response uncertain but account exists; continuing signup')
                        existed = True
                    elif lookup_error is not None:
                        raise AccountError(
                            'registration_pending',
                            f'创建账号时上游响应超时，暂时无法确认是否已创建。请稍后点击「重试注册」，或用 /login navi 以用户名 {username} 和刚才的密码登录恢复；不要更换用户名。',
                        ) from error
                    else:
                        self._release_registration(tg_id, username)
                        if isinstance(error, AccountError):
                            raise
                        raise
            try:
                user = self.gateway.native_login(username, password)
            except AccountError as error:
                if conflict_existing and error.code == 'nav_credentials':
                    # 并发抢注导致 409 且密码不匹配：说明该用户名归他人所有，立即释放占位避免锁死当前用户重试。
                    self._release_registration(tg_id, username)
                    raise AccountError('name_taken', '该用户名已被占用。已有账号请 /login navi，或换一个用户名注册。') from None
                raise
            if user.get('is_admin'):
                raise AccountError('signup_role', '注册权限校验未通过，请联系管理员。')
            self.gateway.native_libraries(user['id'])
            user = self.gateway.native_user(user_id=user['id'])
            if not user.get('library_access', True):
                raise AccountError('library_permission', '账号已创建，但音乐库授权未完成，请稍后 /login navi 登录恢复，无需重复注册。')
            self._write(lambda db: db.execute('UPDATE registrations SET completed=1 WHERE tg_id=?', (tg_id,)))
            self.patch(tg_id, nav_id=user['id'], nav_username=user['user_name'], nav_epoch=user.get('token_epoch', 0), pair_state='pending', pair_error=None)
            self.clear_throttle(tg_id)
            self.trigger_daily()
            self.commit_pair(tg_id)
            return self.status(tg_id)
        except Exception as error:
            self.record_failure(tg_id, error)
            raise

    def login(self, tg_id, username, password):
        self.throttle(tg_id, record=False)
        try:
            user = self.gateway.native_login(username, password)
            old = self.row(tg_id)
            if old.get('nav_id') and old['nav_id'] != user['id']:
                raise AccountError('already_bound', '已绑定另一个 Navidrome 账号。为避免串号，请联系管理员处理改绑。')
            with self.db() as db:
                registered = db.execute('SELECT username,completed FROM registrations WHERE tg_id=?', (tg_id,)).fetchone()
            if registered and not registered['completed'] and registered[0].casefold() == username.casefold() and not user.get('is_admin'):
                self.gateway.native_libraries(user['id'])
                user = self.gateway.native_user(user_id=user['id'])
                self._write(lambda db: db.execute('UPDATE registrations SET completed=1 WHERE tg_id=?', (tg_id,)))
            if not user.get('library_access', True):
                raise AccountError('library_permission', '该 Navidrome 账号没有音乐库权限，请联系管理员恢复；重新登录不会擅自开通权限。')
            self.patch(tg_id, nav_id=user['id'], nav_username=user['user_name'], nav_epoch=user.get('token_epoch', 0), pair_state='pending', pair_error=None)
            self.clear_throttle(tg_id)
            self.trigger_daily()
            self.commit_pair(tg_id)
            return self.status(tg_id)
        except Exception as error:
            self.record_failure(tg_id, error)
            raise

    @staticmethod
    def _plex_bound(row):
        return bool(row.get('plex_id') and row.get('server_token_enc') and (row.get('plex_verified_at') or 0) >= 0)

    def plex_start(self, tg_id, email, restart=False):
        email = email.strip()
        if len(email) > 254 or not EMAIL.fullmatch(email):
            raise AccountError('email', '请输入注册 Plex 时使用的完整邮箱，例如 name@example.com。')
        if self._plex_bound(self.row(tg_id)):
            raise AccountError('already_bound', 'Plex 已绑定。/status 查看当前账号。')
        if not restart:
            with self.db() as db:
                existing = db.execute('SELECT * FROM pins WHERE tg_id=?', (tg_id,)).fetchone()
            if existing and not existing['rejected'] and existing['email'].casefold() == email.casefold() and existing['expires'] > time.time():
                pin = dict(existing)
                if pin.get('auth_enc'):
                    return self.plex_confirm(tg_id, confirm=False)
                return {'email': pin['email'], 'oauth_url': self.pin_url(pin), 'expires_in': int(pin['expires'] - time.time()), 'state': 'authorize_plex', 'reused': True}
        self.throttle(tg_id, record=False)
        try:
            client = 'MusicOps-TG-' + str(uuid.uuid4())
            pin = self.gateway.pin_start(client)
            expires = time.time() + min(int(pin.get('expiresIn') or 900), 1800)
            def _save_pin(db):
                db.execute('INSERT OR REPLACE INTO pins(tg_id,email,client,pin_id,code,expires,rejected) VALUES (?,?,?,?,?,?,NULL)',
                           (tg_id, email, client, str(pin['id']), pin['code'], expires))
                db.execute("DELETE FROM events WHERE tg_id=? AND kind IN ('plex_authorized','plex_bound')", (tg_id,))
            self._write(_save_pin)
            self.clear_throttle(tg_id)
            url = 'https://app.plex.tv/auth#?' + urllib.parse.urlencode({
                'clientID': client, 'code': pin['code'], 'context[device][product]': 'MusicOps Telegram',
                'forwardUrl': 'https://t.me/' + self.config.get('bot_username', 'your_musicops_bot')})
            return {'email': email, 'oauth_url': url, 'expires_in': int(expires - time.time()), 'state': 'authorize_plex'}
        except Exception as error:
            self.record_failure(tg_id, error)
            raise

    @staticmethod
    def _rejected_pin_error(reason):
        if reason == 'plex_email_mismatch':
            return AccountError('plex_email_mismatch', '授权的 Plex 账号邮箱与填写的不同。请先在浏览器退出错误的 Plex 账号，再点「重开官方授权链接」登录正确账号，或更改填写的邮箱。旧链接不能切换到另一个账号。')
        if reason == 'claimed':
            return AccountError('claimed', '该 Plex 账号已经绑定其他 Telegram 用户，请联系管理员核对。')
        return AccountError(str(reason or 'plex_rejected'), '当前 Plex 授权已终止，请点「重开官方授权链接」重新开始。')

    def pin(self, tg_id):
        with self.db() as db:
            row = db.execute('SELECT * FROM pins WHERE tg_id=?', (tg_id,)).fetchone()
        if not row:
            raise AccountError('no_plex_flow', '请先 /login 选择 Plex 并填写邮箱。')
        if row['rejected']:
            raise self._rejected_pin_error(row['rejected'])
        if row['expires'] < time.time() and not row['auth_enc']:
            raise AccountError('plex_expired', 'Plex 授权链接已过期，请 /login plex 重新开始。')
        return dict(row)

    def authorize_plex(self, tg_id, pin):
        token = decrypt_token(self.config, 'tg:' + str(tg_id), pin['auth_enc']) if pin.get('auth_enc') else None
        if not token:
            result = self.gateway.pin_poll(pin['client'], pin['pin_id'], pin['code'])
            token = result.get('authToken')
        if not token:
            return None, None
        user = self.gateway.plex_user(token)
        if (user.get('email') or '').casefold() != pin['email'].casefold():
            # 标记该 PIN 已拒绝，终止后台每 20 秒的无效轮询
            self._write(lambda db: db.execute("UPDATE pins SET rejected='plex_email_mismatch' WHERE tg_id=?", (tg_id,)))
            raise self._rejected_pin_error('plex_email_mismatch')
        if user.get('confirmed') is False:
            raise AccountError('plex_email_unverified', '请先完成 Plex 的邮箱验证，然后返回重试。')
        with self.db() as db:
            claimed = db.execute('SELECT tg_id FROM accounts WHERE plex_id=? AND tg_id<>?', (str(user['id']), tg_id)).fetchone()
        if claimed:
            self._write(lambda db: db.execute("UPDATE pins SET rejected='claimed' WHERE tg_id=?", (tg_id,)))
            raise self._rejected_pin_error('claimed')
        encrypted = encrypt_token(self.config, 'tg:' + str(tg_id), token)
        self._write(lambda db: db.execute('UPDATE pins SET auth_enc=?,expires=?,rejected=NULL WHERE tg_id=?', (encrypted, time.time() + 86400, tg_id)))
        return user, token

    def plex_confirm(self, tg_id, confirm=False):
        if self._plex_bound(self.row(tg_id)):
            self.commit_pair(tg_id)
            return self.status(tg_id)
        pin = self.pin(tg_id)
        user, token = self.authorize_plex(tg_id, pin)
        if not token:
            return {'state': 'authorization_pending', 'message': '暂未收到这条链接对应的 Plex 授权。请重新打开当前授权链接，使用填写邮箱对应的账号登录；官网若直接返回，不一定会再弹确认框，后台会继续检查。',
                    'oauth_url': self.pin_url(pin), 'email': pin['email']}
        access = self.gateway.server_token(token)
        if access:
            self.patch(tg_id, plex_id=str(user['id']), plex_username=user.get('username') or user.get('title') or user['email'],
                       plex_email=user['email'], plex_auth_enc=encrypt_token(self.config, 'tg:' + str(tg_id), token),
                       server_token_enc=encrypt_token(self.config, 'tg:' + str(tg_id), access), plex_verified_at=time.time(),
                       pair_state='pending', pair_error=None)
            self._write(lambda db: db.execute('DELETE FROM pins WHERE tg_id=?', (tg_id,)))
            self.clear_throttle(tg_id)
            self.commit_pair(tg_id)
            return self.status(tg_id)
        if pin.get('invite_json'):
            return {'state': 'invitation_pending', 'email': pin['email'], **json.loads(pin['invite_json'])}
        if not confirm:
            return {'state': 'confirm_invitation', 'email': pin['email']}
        if pin.get('invite_at') and time.time() - pin['invite_at'] < 60:
            return {'state': 'invitation_check_pending', 'message': '邀请发送结果正在确认，请稍后检查；当前不会重复发送邮件。'}
        # Journal before sending; on an uncertain response subsequent attempts re-check Plex pending shares.
        self._write(lambda db: db.execute('UPDATE pins SET invite_at=? WHERE tg_id=?', (time.time(), tg_id)))
        invitation = self.gateway.invite(pin['email'], str(user['id']))
        self._write(lambda db: db.execute('UPDATE pins SET invite_json=? WHERE tg_id=?', (json.dumps(invitation), tg_id)))
        return {'state': 'invitation_pending', 'email': pin['email'], **invitation}

    def pin_url(self, pin):
        return 'https://app.plex.tv/auth#?' + urllib.parse.urlencode({'clientID': pin['client'], 'code': pin['code'], 'context[device][product]': 'MusicOps Telegram', 'forwardUrl': 'https://t.me/' + self.config.get('bot_username', 'your_musicops_bot')})

    # ── 个人 API Token（仅保存 SHA-256 摘要，支持只读统计与播放器订阅两类令牌） ──
    TOKEN_KIND_SCOPES = {
        'listening': ['listening:read'],
        'player': ['track_requests:read', 'track_requests:write'],
    }

    @classmethod
    def _normalize_token_kind(cls, kind):
        raw = str(kind or 'listening').strip().lower()
        if raw in ('player', 'track_requests', 'sub', 'subscribe'):
            return 'player'
        return 'listening'

    @staticmethod
    def _parse_token_scopes(raw, kind='listening'):
        if isinstance(raw, list):
            return [str(s).strip() for s in raw if str(s).strip()]
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    cleaned = [str(s).strip() for s in parsed if str(s).strip()]
                    if cleaned:
                        return cleaned
            except Exception:
                pass
        return list(AccountService.TOKEN_KIND_SCOPES.get(kind, ['listening:read']))

    def _public_api_base_url(self, kind='listening'):
        keys = (
            ('player_api_public_url', 'musicops_public_url', 'open_api_public_url', 'listening_api_public_url')
            if kind == 'player'
            else ('listening_api_public_url', 'open_api_public_url', 'musicops_public_url')
        )
        for key in keys:
            val = str(self.config.get(key) or '').strip().rstrip('/')
            if val.startswith(('https://', 'http://')):
                return val
        img_base = str(self.config.get('public_image_base') or '').strip()
        if img_base.startswith(('https://', 'http://')):
            parsed = urllib.parse.urlsplit(img_base)
            if parsed.scheme and parsed.netloc:
                return f'{parsed.scheme}://{parsed.netloc}'
        return ''

    _DEFAULT_MUSICOPS_PW_FILE = Path('/opt/stack/musicops/config/web-password')

    def _musicops_token_endpoint_config(self):
        base = str(self.config.get('musicops_url') or os.environ.get('MUSICOPS_URL', '') or '').strip().rstrip('/')
        pw_file = str(self.config.get('musicops_password_file') or os.environ.get('MUSICOPS_PASSWORD_FILE', '') or '').strip()
        token_env = str(self.config.get('musicops_token') or os.environ.get('MUSICOPS_TOKEN', '') or '').strip()
        default_pw = Path(self._DEFAULT_MUSICOPS_PW_FILE)
        if not base and not pw_file and not token_env and not default_pw.is_file():
            return '', ''
        if not base:
            base = 'http://127.0.0.1:8080'
        secret = token_env
        if not secret and pw_file and Path(pw_file).is_file():
            try:
                secret = Path(pw_file).read_text(encoding='utf-8').strip()
            except OSError:
                secret = ''
        if not secret:
            if default_pw.is_file():
                try:
                    secret = default_pw.read_text(encoding='utf-8').strip()
                except OSError:
                    secret = ''
        return base, secret

    def _musicops_issue_token(self, user_id, username, display_name, scopes, rotate=False):
        base, secret = self._musicops_token_endpoint_config()
        if not base or not secret:
            return None
        import base64 as _b64
        auth = 'Basic ' + _b64.b64encode(('musicops:' + secret).encode('utf-8')).decode('ascii')
        payload = json.dumps({
            'user_id': user_id,
            'username': username or '',
            'display_name': display_name or username or '',
            'rotate': bool(rotate),
            'scopes': list(scopes),
        }, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            base + '/v1/open/listening/tokens',
            data=payload,
            headers={'Authorization': auth, 'Content-Type': 'application/json', 'Accept': 'application/json'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode('utf-8', 'replace'))
                if isinstance(body, dict) and body.get('ok') and str(body.get('token') or '').startswith('mops_'):
                    return str(body['token']).strip()
        except Exception as exc:
            LOG.warning('Sync player token to MusicOps deferred: %s', type(exc).__name__)
        return None

    def _enqueue_pending_revocation(self, user_id, slot='', error=''):
        uid = str(user_id or '').strip()
        if not uid:
            return
        slot_str = str(slot or '').strip()
        err_str = str(error or '')[:200]
        now = time.time()

        def _op(db):
            db.execute(
                '''INSERT INTO pending_token_revocations(user_id, slot, attempts, last_error, created_at, updated_at)
                   VALUES (?, ?, 1, ?, ?, ?)
                   ON CONFLICT(user_id, slot) DO UPDATE SET
                     attempts = attempts + 1,
                     last_error = excluded.last_error,
                     updated_at = excluded.updated_at''',
                (uid, slot_str, err_str, now, now),
            )

        self._write(_op)

    def _clear_pending_revocation(self, user_id, slot=None):
        uid = str(user_id or '').strip()
        if not uid:
            return
        if slot is None:
            self._write(lambda db: db.execute('DELETE FROM pending_token_revocations WHERE user_id=?', (uid,)))
        else:
            self._write(
                lambda db: db.execute(
                    'DELETE FROM pending_token_revocations WHERE user_id=? AND slot=?',
                    (uid, str(slot or '').strip()),
                )
            )

    def _musicops_revoke_token(self, user_id, slot='', enqueue_on_failure=True):
        uid = str(user_id or '').strip()
        slot_str = str(slot or '').strip()
        if not uid:
            return True
        base, secret = self._musicops_token_endpoint_config()
        if not base or not secret:
            if enqueue_on_failure and (slot_str == 'track_requests' or base):
                self._enqueue_pending_revocation(uid, slot_str, 'musicops_not_configured')
            return False
        import base64 as _b64
        auth = 'Basic ' + _b64.b64encode(('musicops:' + secret).encode('utf-8')).decode('ascii')
        path = '/v1/open/listening/tokens/' + urllib.parse.quote(uid, safe='')
        if slot_str:
            path += '?' + urllib.parse.urlencode({'slot': slot_str})
        req = urllib.request.Request(
            base + path,
            headers={'Authorization': auth, 'Accept': 'application/json'},
            method='DELETE',
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                return True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return True
            LOG.warning('Revoke token on MusicOps deferred: HTTPError %s', exc.code)
            if enqueue_on_failure:
                self._enqueue_pending_revocation(uid, slot_str, f'HTTP {exc.code}')
            return False
        except Exception as exc:
            LOG.warning('Revoke token on MusicOps deferred: %s', type(exc).__name__)
            if enqueue_on_failure:
                self._enqueue_pending_revocation(uid, slot_str, type(exc).__name__)
            return False

    def process_pending_revocations(self, limit=20):
        with self.db() as db:
            rows = db.execute(
                'SELECT user_id, slot FROM pending_token_revocations ORDER BY updated_at ASC LIMIT ?',
                (int(limit),),
            ).fetchall()
        for r in rows:
            uid = str(r['user_id'] or '').strip()
            slot_str = str(r['slot'] or '').strip()
            ok = self._musicops_revoke_token(uid, slot=slot_str, enqueue_on_failure=False)
            if ok:
                self._clear_pending_revocation(uid, slot=slot_str)
            else:
                self._enqueue_pending_revocation(uid, slot_str, 'retry_failed')

    @staticmethod
    def _personal_token_hash(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    @staticmethod
    def _personal_token_aad(tg_id, kind):
        return f'tg:{tg_id}:token:{kind}'

    def _personal_token_enc_config(self):
        if str(self.config.get('image_signing_key') or '').strip():
            return self.config
        fallback = str(self.config.get('secret') or '').strip()
        if not fallback:
            return None
        return {**self.config, 'image_signing_key': fallback}

    def _encrypt_personal_token(self, tg_id, kind, token):
        cfg = self._personal_token_enc_config()
        if not cfg:
            return ''
        try:
            return encrypt_token(cfg, self._personal_token_aad(tg_id, kind), str(token))
        except Exception as exc:
            LOG.warning('Encrypt personal token for storage failed: %s', type(exc).__name__)
            return ''

    def _decrypt_personal_token(self, tg_id, kind, encrypted):
        encrypted = str(encrypted or '').strip()
        if not encrypted:
            return ''
        cfg = self._personal_token_enc_config()
        if not cfg:
            return ''
        try:
            return decrypt_token(cfg, self._personal_token_aad(tg_id, kind), encrypted)
        except Exception:
            return ''

    def personal_token_info(self, tg_id, kind='listening'):
        norm_kind = self._normalize_token_kind(kind)
        default_scopes = list(self.TOKEN_KIND_SCOPES[norm_kind])
        service_url = self._public_api_base_url(norm_kind)
        with self.db() as db:
            row = db.execute(
                'SELECT token_hash, token_prefix, scopes, token_enc, created_at, last_used_at FROM api_tokens WHERE tg_id=? AND kind=?',
                (tg_id, norm_kind),
            ).fetchone()
        if not row:
            return {
                'configured': False,
                'kind': norm_kind,
                'scopes': default_scopes,
                'service_url': service_url,
                'token_prefix': '',
                'created_at': None,
                'last_used_at': None,
            }
        full_token = ''
        try:
            candidate = self._decrypt_personal_token(tg_id, norm_kind, row['token_enc'])
        except Exception:
            candidate = ''
        if candidate and self._personal_token_hash(candidate) == (row['token_hash'] or ''):
            full_token = candidate
        return {
            'configured': True,
            'kind': norm_kind,
            'scopes': self._parse_token_scopes(row['scopes'], norm_kind),
            'service_url': service_url,
            'token_prefix': row['token_prefix'] or '',
            'token': full_token,
            'full_token_available': bool(full_token),
            'created_at': row['created_at'],
            'last_used_at': row['last_used_at'],
        }

    def issue_personal_token(self, tg_id, rotate=False, kind='listening'):
        norm_kind = self._normalize_token_kind(kind)
        scopes = list(self.TOKEN_KIND_SCOPES[norm_kind])
        row = self.row(tg_id)
        user_id = str(row.get('nav_id') or '').strip()
        plex_id = str(row.get('plex_id') or '').strip()
        # Tokens are owned by the Telegram user id; unbound users may still
        # issue a personal token and log in to complete binding later.
        if not user_id and not plex_id:
            user_id = 'tg_' + str(int(tg_id))
        else:
            user_id = user_id or ('plex_' + plex_id)
        username = str(row.get('nav_username') or row.get('plex_username') or row.get('plex_email') or '').strip()
        if not username:
            username = 'user_' + str(int(tg_id))

        with self.db() as db:
            existing = db.execute(
                'SELECT token_hash FROM api_tokens WHERE tg_id=? AND kind=?', (tg_id, norm_kind)
            ).fetchone()
        if existing and not rotate:
            raise AccountError('token_exists', '已有同类型 API 令牌，请重新生成或吊销。')

        token = ''
        if norm_kind == 'player':
            # 强制同步签发到 MusicOps 共享令牌库；未配置或同步失败时绝不静默发放不可用假令牌
            synced = self._musicops_issue_token(
                user_id, username, username, scopes, rotate=bool(rotate or existing)
            )
            if not synced:
                raise AccountError('temporary', '同步播放器订阅令牌到 MusicOps 失败，请稍后重试')
            token = synced
            self._clear_pending_revocation(user_id)
        else:
            token = 'mops_' + secrets.token_urlsafe(32)
        digest = self._personal_token_hash(token)
        prefix = token[:10] + '…'
        scopes_json = json.dumps(scopes, ensure_ascii=False)
        token_enc = self._encrypt_personal_token(tg_id, norm_kind, token)
        now = time.time()

        def _issue(db):
            cur = db.execute(
                'SELECT token_hash FROM api_tokens WHERE tg_id=? AND kind=?', (tg_id, norm_kind)
            ).fetchone()
            if cur and not rotate:
                raise AccountError('token_exists', '已有同类型 API 令牌，请重新生成或吊销。')
            db.execute(
                'INSERT OR REPLACE INTO api_tokens(tg_id,kind,user_id,token_hash,token_prefix,scopes,token_enc,created_at,last_used_at) VALUES (?,?,?,?,?,?,?,?,NULL)',
                (tg_id, norm_kind, user_id, digest, prefix, scopes_json, token_enc, now),
            )
            return bool(cur)

        rotated = self._write(_issue)
        return {
            'ok': True,
            'token': token,
            'rotated': rotated,
            'prefix': prefix,
            'kind': norm_kind,
            'scopes': scopes,
            'service_url': self._public_api_base_url(norm_kind),
        }

    def revoke_personal_token(self, tg_id, kind='listening'):
        raw_kind = str(kind or 'listening').strip().lower()
        if raw_kind == 'all':
            with self.db() as db:
                rows = db.execute('SELECT DISTINCT user_id FROM api_tokens WHERE tg_id=?', (tg_id,)).fetchall()
            revoked = self._write(lambda db: db.execute('DELETE FROM api_tokens WHERE tg_id=?', (tg_id,)).rowcount > 0)
            for r in rows:
                self._musicops_revoke_token(r['user_id'], slot='')
            return {'ok': True, 'revoked': revoked, 'kind': 'all'}
        norm_kind = self._normalize_token_kind(raw_kind)
        with self.db() as db:
            row = db.execute(
                'SELECT user_id FROM api_tokens WHERE tg_id=? AND kind=?', (tg_id, norm_kind)
            ).fetchone()
        revoked = self._write(
            lambda db: db.execute('DELETE FROM api_tokens WHERE tg_id=? AND kind=?', (tg_id, norm_kind)).rowcount > 0
        )
        if row and norm_kind == 'player':
            self._musicops_revoke_token(row['user_id'], slot='track_requests')
        return {'ok': True, 'revoked': revoked, 'kind': norm_kind}

    def authenticate_personal_token(self, token, required_scope=None):
        token = str(token or '').strip()
        if not token.startswith('mops_') or len(token) < 40:
            return None
        digest = self._personal_token_hash(token)
        now = time.time()

        def _auth(db):
            row = db.execute(
                'SELECT tg_id, kind, user_id, scopes FROM api_tokens WHERE token_hash=?', (digest,)
            ).fetchone()
            if not row:
                return None
            tg_id = row['tg_id']
            acct = db.execute(
                'SELECT nav_id, plex_id, nav_username, plex_username FROM accounts WHERE tg_id=?',
                (tg_id,),
            ).fetchone()
            token_uid = str(row['user_id'] or '').strip()
            nav_id = str(acct['nav_id'] or '').strip() if acct else ''
            plex_id = str(acct['plex_id'] or '').strip() if acct else ''
            tg_uid = 'tg_' + str(int(tg_id))
            allowed_uids = {tg_uid}
            if nav_id:
                allowed_uids.add(nav_id)
            if plex_id:
                allowed_uids.add('plex_' + plex_id)
            # Token ownership is rooted at tg_id; bound ids stay accepted for
            # backwards compatibility, and unbound tg_<id> tokens work as-is.
            if not token_uid or token_uid not in allowed_uids:
                return None
            kind = str(row['kind'] or 'listening')
            scopes = self._parse_token_scopes(row['scopes'], kind)
            if required_scope and required_scope not in scopes:
                return None
            db.execute('UPDATE api_tokens SET last_used_at=? WHERE token_hash=?', (now, digest))
            username = ''
            if acct:
                username = acct['nav_username'] or acct['plex_username'] or ''
            if not username:
                username = 'user_' + str(int(tg_id))
            return {
                'tg_id': tg_id,
                'user_id': row['user_id'],
                'kind': kind,
                'scopes': scopes,
                'username': username,
                'display_name': username,
            }

        return self._write(_auth)

    # ── 用户通知开关（订阅入库完成通知，默认开启） ────────────────────
    def get_sub_notify_enabled(self, tg_id):
        with self.db() as db:
            row = db.execute('SELECT sub_notify_enabled FROM user_prefs WHERE tg_id=?', (tg_id,)).fetchone()
        if row is None:
            return True
        return bool(int(row['sub_notify_enabled']))

    def set_sub_notify_enabled(self, tg_id, enabled):
        val = 1 if enabled else 0
        now = time.time()
        self._write(
            lambda db: db.execute(
                'INSERT OR REPLACE INTO user_prefs(tg_id, sub_notify_enabled, updated_at) VALUES (?, ?, ?)',
                (tg_id, val, now),
            )
        )
        return {'sub_notify_enabled': bool(val)}

    def unbind(self, tg_id, target='all'):
        target = str(target or 'all').strip().lower()
        if target in ('navidrome', 'nav'):
            target = 'navi'
        if target not in ('navi', 'plex', 'all'):
            raise AccountError('invalid', '请指定要解绑的平台：navi、plex 或 all。')
        row = self.row(tg_id)
        old_nav_id = row.get('nav_id')
        old_nav_user = row.get('nav_username')
        old_plex_id = row.get('plex_id')
        old_plex_user = row.get('plex_username')
        removed = []
        if target in ('navi', 'all') and old_nav_id:
            removed.append('Navidrome（' + (old_nav_user or old_nav_id) + '）')
        if target in ('plex', 'all') and (old_plex_id or row.get('plex_email')):
            removed.append('Plex（' + (old_plex_user or row.get('plex_email') or old_plex_id) + '）')
        if not removed:
            raise AccountError('not_bound', '当前没有可解绑的对应账号。')
        def _do_unbind_db():
            def _op(db):
                if target == 'navi':
                    db.execute(
                        'UPDATE accounts SET nav_id=NULL, nav_username=NULL, nav_epoch=NULL, pair_state=NULL, pair_error=NULL WHERE tg_id=?',
                        (tg_id,),
                    )
                    db.execute('DELETE FROM registrations WHERE tg_id=?', (tg_id,))
                elif target == 'plex':
                    db.execute(
                        'UPDATE accounts SET plex_id=NULL, plex_username=NULL, plex_email=NULL, plex_auth_enc=NULL, server_token_enc=NULL, plex_verified_at=NULL, pair_state=NULL, pair_error=NULL WHERE tg_id=?',
                        (tg_id,),
                    )
                    db.execute('DELETE FROM pins WHERE tg_id=?', (tg_id,))
                else:
                    db.execute(
                        'UPDATE accounts SET nav_id=NULL, nav_username=NULL, nav_epoch=NULL, plex_id=NULL, plex_username=NULL, plex_email=NULL, plex_auth_enc=NULL, server_token_enc=NULL, plex_verified_at=NULL, pair_state=NULL, pair_error=NULL WHERE tg_id=?',
                        (tg_id,),
                    )
                    db.execute('DELETE FROM pins WHERE tg_id=?', (tg_id,))
                    db.execute('DELETE FROM registrations WHERE tg_id=?', (tg_id,))
                if target == 'all':
                    db.execute('DELETE FROM api_tokens WHERE tg_id=?', (tg_id,))
                if target in ('navi', 'all') and old_nav_id:
                    db.execute('DELETE FROM api_tokens WHERE user_id=?', (str(old_nav_id),))
                if target in ('plex', 'all') and old_plex_id:
                    db.execute('DELETE FROM api_tokens WHERE user_id=?', ('plex_' + str(old_plex_id),))
                db.execute("DELETE FROM events WHERE tg_id=? AND kind IN ('binding_complete','plex_authorized')", (tg_id,))
            self._write(_op)
            if target in ('navi', 'all') and old_nav_id:
                self._musicops_revoke_token(str(old_nav_id), slot='')
            if target in ('plex', 'all') and old_plex_id:
                self._musicops_revoke_token('plex_' + str(old_plex_id), slot='')

        if old_nav_id:
            with self.integration_lock() as held:
                if not held:
                    raise AccountError('busy', '后台同步正在运行，请几秒后再重试解绑。')
                # 先提交账号库，避免先删外部绑定文件后数据库失败无补偿
                _do_unbind_db()
                stored = load_bindings(self.config)
                entry = stored.get(old_nav_id)
                if entry and (not old_plex_id or str(entry.get('plex_id')) == str(old_plex_id) or entry.get('provenance') == 'telegram_oauth_verified'):
                    stored.pop(old_nav_id, None)
                    save_bindings(self.config, stored)
                if target in ('navi', 'all'):
                    try:
                        import playlist_import as _pi
                        _pi.unregister_all_syncs_for_user(self.config, tg_id)
                    except Exception:
                        pass
        else:
            _do_unbind_db()
        res = self.status(tg_id)
        res['unbound'] = removed
        res['message'] = '已解绑：' + '、'.join(removed) + '。可随时使用 /login 重新绑定。'
        return res

    def status(self, tg_id, validate=False):
        row = self.row(tg_id)
        native = self.gateway.native_user(user_id=row['nav_id']) if row.get('nav_id') else None
        if native and native['user_name'] != row.get('nav_username'):
            self.patch(tg_id, nav_username=native['user_name'])
            row['nav_username'] = native['user_name']
        nav_ok = bool(native and native.get('library_access', True) and native.get('token_epoch', 0) == (row.get('nav_epoch') or 0))
        plex_ok = self._plex_bound(row)
        if plex_ok and nav_ok and validate and time.time() - (row.get('plex_verified_at') or 0) > 300:
            access = decrypt_token(self.config, 'tg:' + str(tg_id), row['server_token_enc'])
            plex_ok = self.gateway.verify_access(access)
            if plex_ok:
                self.patch(tg_id, plex_verified_at=time.time())
            else:
                self.patch(tg_id, plex_verified_at=-1)
        return {'state': 'accounts', 'navi': {'bound': nav_ok, 'username': row.get('nav_username'), 'access_removed': bool(native and not native.get('library_access', True))},
                'plex': {'bound': plex_ok, 'username': row.get('plex_username'), 'email': row.get('plex_email')},
                'ready': bool(nav_ok and plex_ok and row.get('pair_state') != 'conflict'),
                'pair_pending': bool(nav_ok and plex_ok and row.get('pair_state') != 'linked'),
                'pair_error': row.get('pair_error'), 'daily_time': '北京时间每天 06:00',
                'sub_notify_enabled': self.get_sub_notify_enabled(tg_id)}

    @staticmethod
    def _enqueue_event(db, tg_id, kind):
        """入队通知事件：若同类事件此前因超期/重试耗尽被淘汰（delivered=-1），重新入队时重置为待投递。"""
        now = time.time()
        db.execute(
            'INSERT INTO events(tg_id,kind,delivered,attempts,next_at,created_at) VALUES (?,?,0,0,0,?) '
            'ON CONFLICT(tg_id,kind) DO UPDATE SET delivered=0,attempts=0,next_at=0,created_at=excluded.created_at '
            'WHERE events.delivered=-1',
            (tg_id, kind, now),
        )

    def commit_pair(self, tg_id):
        row = self.row(tg_id)
        if not row.get('nav_id') or not row.get('plex_id') or not row.get('server_token_enc'):
            return False
        stored = load_bindings(self.config)
        if (stored.get(row['nav_id']) and str(stored[row['nav_id']]['plex_id']) != str(row['plex_id'])) or any(k != row['nav_id'] and str(v['plex_id']) == str(row['plex_id']) for k, v in stored.items()):
            self.patch(tg_id, pair_state='conflict', pair_error='现有两端关联与本次账号不同，请联系管理员核对；不会覆盖已有关联。')
            return False
        with self.integration_lock() as held:
            if not held:
                # Identity verification and song access do not wait for recommendation I/O.
                if self.status(tg_id)['ready']:
                    self._write(lambda db: self._enqueue_event(db, tg_id, 'binding_complete'))
                return False
            stored = load_bindings(self.config)
            old = stored.get(row['nav_id'])
            if (old and str(old['plex_id']) != str(row['plex_id'])) or any(
                    key != row['nav_id'] and str(value['plex_id']) == str(row['plex_id']) for key, value in stored.items()):
                self.patch(tg_id, pair_state='conflict', pair_error='现有两端关联与本次账号不同，请联系管理员核对；不会覆盖已有关联。')
                return False
            token = decrypt_token(self.config, 'tg:' + str(tg_id), row['server_token_enc'])
            stored[row['nav_id']] = {'plex_id': str(row['plex_id']), 'plex_name': row['plex_username'],
                'token_enc': encrypt_token(self.config, row['nav_id'], token), 'provenance': 'telegram_oauth_verified'}
            save_bindings(self.config, stored)
            if old is None:
                path = Path(self.config['state_dir']) / 'daily-playlists.json'
                state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
                if row['nav_id'] in state:
                    state[row['nav_id']]['needs_regeneration'] = True
                    save_state(path, state)
            def _mark_linked(db):
                db.execute("UPDATE accounts SET pair_state='linked',pair_error=NULL WHERE tg_id=?", (tg_id,))
                self._enqueue_event(db, tg_id, 'binding_complete')
            self._write(_mark_linked)
        self.trigger_daily()
        return True

    @contextlib.contextmanager
    def integration_lock(self):
        """复用 playlist_import 的 integration.lock 语义；无 fcntl（Windows）时自动回退进程内线程锁。"""
        try:
            from playlist_import import _integration_lock
        except Exception:
            _integration_lock = None
        if _integration_lock is not None:
            with _integration_lock(self.config['state_dir'], wait_seconds=0.0) as acquired:
                yield acquired
            return
        lock = getattr(self, '_integration_fallback_lock', None)
        if lock is None:
            lock = _integration_fallback_lock(getattr(self, 'config', None))
            try:
                self._integration_fallback_lock = lock
            except Exception:
                pass
        acquired = lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()

    def trigger_daily(self):
        if self.config.get('trigger_daily', True):
            self._write(lambda db: db.execute("INSERT OR REPLACE INTO jobs VALUES ('daily_requested',?)", (time.time(),)))

    def start_requested_daily(self):
        if not self.config.get('trigger_daily', True):
            return
        with self.db() as db:
            row = db.execute("SELECT value FROM jobs WHERE key='daily_requested'").fetchone()
            previous = db.execute("SELECT value FROM jobs WHERE key='daily_last_start'").fetchone()
        if row is None or (previous and time.time() - previous[0] < 120):
            return
        state = subprocess.run(['systemctl', 'show', 'navidrome-daily.service', '-p', 'ActiveState', '--value'], capture_output=True, text=True, timeout=5)
        if state.returncode or state.stdout.strip() in ('active', 'activating', 'deactivating'):
            return
        result = subprocess.run(['systemctl', 'start', '--no-block', 'navidrome-daily.service'], capture_output=True, timeout=5)
        if result.returncode == 0:
            def _mark_started(db):
                db.execute("DELETE FROM jobs WHERE key='daily_requested' AND value=?", (row[0],))
                db.execute("INSERT OR REPLACE INTO jobs VALUES ('daily_last_start',?)", (time.time(),))
            self._write(_mark_started)

    def action(self, tg_id, action, data):
        if action == 'events':
            now = time.time()
            def operation(db):
                # 淘汰超期或已达最大重试次数的不可投递事件，防止永久阻塞全局通知队列
                db.execute(
                    'UPDATE events SET delivered=-1 WHERE delivered=0 AND (COALESCE(attempts,0)>=? OR (COALESCE(created_at,0)>0 AND created_at<?))',
                    (MAX_EVENT_ATTEMPTS, now - EVENT_RETENTION_SECONDS),
                )
                rows = db.execute(
                    'SELECT id,tg_id,kind,COALESCE(attempts,0) AS attempts FROM events '
                    'WHERE delivered=0 AND COALESCE(next_at,0)<=? '
                    'ORDER BY COALESCE(next_at,0) ASC, id ASC LIMIT 20',
                    (now,),
                ).fetchall()
                for r in rows:
                    next_attempts = int(r['attempts']) + 1
                    backoff = min(3600, 30 * (2 ** min(int(r['attempts']), 6)))
                    new_delivered = -1 if next_attempts >= MAX_EVENT_ATTEMPTS else 0
                    db.execute(
                        'UPDATE events SET attempts=?, next_at=?, delivered=?, created_at=CASE WHEN COALESCE(created_at,0)=0 THEN ? ELSE created_at END WHERE id=? AND delivered=0',
                        (next_attempts, now + backoff, new_delivered, now, r['id']),
                    )
                return rows
            rows = self._write(operation)
            return {
                'events': [{'id': r['id'], 'tg_id': r['tg_id'], 'kind': r['kind']} for r in rows],
                'guide': self.config.get('service_guide', ''),
            }
        if action == 'ack_event':
            event_id = int(data['event_id'])
            self._write(lambda db: db.execute('UPDATE events SET delivered=1 WHERE id=? AND tg_id=?', (event_id, tg_id)))
            return {'acked': True}
        buckets = {tg_id % len(self.locks)}
        if action == 'admin_users' and isinstance(data, dict) and str(data.get('op') or '').strip().lower() == 'bind':
            try:
                _target_tg = int(str(data.get('target_tg_id') or '').strip())
                if _target_tg > 0:
                    buckets.add(_target_tg % len(self.locks))
            except (TypeError, ValueError):
                pass
        with contextlib.ExitStack() as _lock_stack:
            for _bucket in sorted(buckets):
                _lock_stack.enter_context(self.locks[_bucket])
            from account_extras import ACTIONS, dispatch
            if action in ACTIONS:
                return dispatch(self, tg_id, action, data)
            if action == 'cancel':
                self._write(lambda db: db.execute('DELETE FROM pins WHERE tg_id=?', (tg_id,)))
                return {'cancelled': True}
            if action == 'daily':
                status = self.status(tg_id)
                if not status['navi']['bound']:
                    raise AccountError('binding_required', '先注册或登录 Navidrome，才能查看自己的每日推荐。')
                row = self.row(tg_id)
                path = Path(self.config['state_dir']) / 'daily-playlists.json'
                state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
                record = state.get(row['nav_id'], {})
                return {'name': '每日推荐 · ' + row['nav_username'], 'date': record.get('date'),
                        'count': record.get('count', 0), 'plex_ready': record.get('plex') == 'published_private'}
            if action == 'signup':
                return self.signup(tg_id, str(data.get('username', '')).strip(), str(data.get('password', '')))
            if action == 'login':
                return self.login(tg_id, str(data.get('username', '')).strip(), str(data.get('password', '')))
            if action == 'unbind':
                return self.unbind(tg_id, data.get('target', 'all'))
            if action == 'plex_start':
                return self.plex_start(tg_id, str(data.get('email', '')))
            if action == 'plex_restart':
                with self.db() as db:
                    pin = db.execute('SELECT email FROM pins WHERE tg_id=?', (tg_id,)).fetchone()
                if not pin:
                    raise AccountError('no_plex_flow', '请 /login plex 重新填写邮箱。')
                return self.plex_start(tg_id, pin['email'], restart=True)
            if action == 'plex_confirm':
                result = self.plex_confirm(tg_id, data.get('confirm') is True)
                if result.get('state') not in ('authorization_pending',):
                    self._write(lambda db: db.execute(
                        "INSERT INTO events(tg_id,kind,delivered) VALUES (?,'plex_authorized',1) ON CONFLICT(tg_id,kind) DO UPDATE SET delivered=1",
                        (tg_id,),
                    ))
                return result
            if action == 'status':
                row = self.row(tg_id)
                if row.get('pair_state') == 'pending':
                    self.commit_pair(tg_id)
                return self.status(tg_id)
            if action == 'gate':
                if self.row(tg_id).get('pair_state') == 'pending':
                    self.commit_pair(tg_id)
                result = self.status(tg_id, validate=True)
                if not result['ready']:
                    message = result.get('pair_error')
                    if not message and result['navi'].get('access_removed'):
                        message = 'Navidrome 音乐库权限已被撤回，请联系管理员恢复。'
                    if not message and not result['navi']['bound'] and result['navi'].get('username'):
                        message = 'Navidrome 登录验证已失效，请 /login navi 重新登录。'
                    if not message and not result['plex']['bound'] and result['plex'].get('username'):
                        message = 'Plex 音乐库授权已失效，请 /login plex 重新授权或接收邀请。'
                    if not message and result.get('pair_pending'):
                        message = '两端已验证，正在建立同步关联，完成后会自动通知。/status 可查看进度。'
                    raise AccountError('binding_required', message or '点歌前请先完成 Navidrome 和 Plex 两端绑定。/login 可分别绑定，/signup 可注册 Navidrome。')
                return result
            if action == 'services':
                result = self.status(tg_id, validate=True)
                if not result['ready']:
                    raise AccountError('binding_required', '两端绑定完成后可查看服务指南，请先 /login。')
                return {'guide': self.config.get('service_guide', '')}
            if action == 'token_info':
                return self.personal_token_info(tg_id, kind=data.get('kind', 'listening'))
            if action == 'token_issue':
                return self.issue_personal_token(tg_id, rotate=False, kind=data.get('kind', 'listening'))
            if action == 'token_rotate':
                return self.issue_personal_token(tg_id, rotate=True, kind=data.get('kind', 'listening'))
            if action == 'token_revoke':
                return self.revoke_personal_token(tg_id, kind=data.get('kind', 'listening'))
            if action == 'sub_notify_status':
                return {'sub_notify_enabled': self.get_sub_notify_enabled(tg_id)}
            if action == 'sub_notify_toggle':
                if 'enabled' in data and data.get('enabled') is not None:
                    nxt = bool(data.get('enabled'))
                else:
                    nxt = not self.get_sub_notify_enabled(tg_id)
                return self.set_sub_notify_enabled(tg_id, nxt)
        raise AccountError('unknown_action', '无法识别该操作，请 /help 查看。')

    def _check_pending_pin_unlocked(self, tg_id):
        """后台巡检单个待确认 PIN：Plex 网络调用在用户锁外执行，仅状态读写持短锁。"""
        with self.locks[tg_id % len(self.locks)]:
            self._write(lambda db: db.execute('UPDATE pins SET checked_at=? WHERE tg_id=?', (time.time(), tg_id)))
            acct = self.row(tg_id)
            if self._plex_bound(acct):
                self.commit_pair(tg_id)
                return self.status(tg_id)
            pin = self.pin(tg_id)

        # 以下网络请求在锁外执行，避免阻塞同一用户或哈希桶内其他用户的交互请求
        token = decrypt_token(self.config, 'tg:' + str(tg_id), pin['auth_enc']) if pin.get('auth_enc') else None
        if not token:
            result = self.gateway.pin_poll(pin['client'], pin['pin_id'], pin['code'])
            token = result.get('authToken')
        if not token:
            return {'state': 'authorization_pending'}
        user = self.gateway.plex_user(token)
        access = None
        email_ok = (user.get('email') or '').casefold() == pin['email'].casefold()
        confirmed_ok = user.get('confirmed') is not False
        if email_ok and confirmed_ok:
            access = self.gateway.server_token(token)

        # 拿到远端结果后再持短锁核对 PIN 未被替换，并执行本地落库
        with self.locks[tg_id % len(self.locks)]:
            with self.db() as db:
                cur_pin = db.execute('SELECT * FROM pins WHERE tg_id=?', (tg_id,)).fetchone()
            if not cur_pin or cur_pin['pin_id'] != pin['pin_id'] or cur_pin['rejected']:
                return {'state': 'stale'}
            if not email_ok:
                self._write(lambda db: db.execute("UPDATE pins SET rejected='plex_email_mismatch' WHERE tg_id=?", (tg_id,)))
                raise self._rejected_pin_error('plex_email_mismatch')
            if not confirmed_ok:
                raise AccountError('plex_email_unverified', '请先完成 Plex 的邮箱验证，然后返回重试。')
            with self.db() as db:
                claimed = db.execute('SELECT tg_id FROM accounts WHERE plex_id=? AND tg_id<>?', (str(user['id']), tg_id)).fetchone()
            if claimed:
                self._write(lambda db: db.execute("UPDATE pins SET rejected='claimed' WHERE tg_id=?", (tg_id,)))
                raise self._rejected_pin_error('claimed')
            encrypted = encrypt_token(self.config, 'tg:' + str(tg_id), token)
            self._write(lambda db: db.execute('UPDATE pins SET auth_enc=?,expires=?,rejected=NULL WHERE tg_id=?', (encrypted, time.time() + 86400, tg_id)))
            if access:
                self.patch(tg_id, plex_id=str(user['id']), plex_username=user.get('username') or user.get('title') or user['email'],
                           plex_email=user['email'], plex_auth_enc=encrypted,
                           server_token_enc=encrypt_token(self.config, 'tg:' + str(tg_id), access), plex_verified_at=time.time(),
                           pair_state='pending', pair_error=None)
                self._write(lambda db: db.execute('DELETE FROM pins WHERE tg_id=?', (tg_id,)))
                self.clear_throttle(tg_id)
                self.commit_pair(tg_id)
                return self.status(tg_id)
            if cur_pin['invite_json']:
                return {'state': 'invitation_pending'}
            return {'state': 'confirm_invitation', 'email': pin['email']}

    def work_pending(self):
        # Only already-confirmed invitations are checked automatically; never send an invitation here.
        with self.db() as db:
            pins = [r[0] for r in db.execute(
                'SELECT tg_id FROM pins WHERE expires>? AND coalesce(checked_at,0)<? AND rejected IS NULL ORDER BY checked_at LIMIT 4',
                (time.time(), time.time() - 20),
            )]
        for tg_id in pins:
            try:
                result = self._check_pending_pin_unlocked(tg_id)
                if result.get('state') == 'confirm_invitation':
                    self._write(lambda db, _tg=tg_id: self._enqueue_event(db, _tg, 'plex_authorized'))
                elif result.get('state') == 'accounts' and result.get('plex', {}).get('bound') and not result.get('ready'):
                    self._write(lambda db, _tg=tg_id: self._enqueue_event(db, _tg, 'plex_bound'))
            except Exception as error:
                LOG.warning('Invitation acceptance check deferred: %s', type(error).__name__)
        with self.db() as db:
            ids = [r[0] for r in db.execute("SELECT tg_id FROM accounts WHERE pair_state='pending' AND nav_id IS NOT NULL AND plex_id IS NOT NULL")]
        for tg_id in ids:
            try:
                with self.locks[tg_id % len(self.locks)]:
                    self.commit_pair(tg_id)
            except Exception as error:
                LOG.warning('Deferred account link: %s', type(error).__name__)
        self.process_pending_revocations()
        self.start_requested_daily()


class DatabaseContext:
    def __init__(self, db, immediate=False):
        self.db = db
        self.immediate = immediate

    def __enter__(self):
        if self.immediate and not self.db.in_transaction:
            self.db.execute('BEGIN IMMEDIATE')
        return self.db

    def __exit__(self, kind, value, trace):
        try:
            if kind:
                if self.db.in_transaction:
                    self.db.rollback()
            else:
                if self.db.in_transaction:
                    self.db.commit()
        finally:
            self.db.close()


class Handler(BaseHTTPRequestHandler):
    service: AccountService

    def log_message(self, *args):
        pass

    def do_POST(self):
        secret = str(self.service.config.get('account_api_secret') or '').strip()
        if (
            self.path != '/account'
            or len(secret) < MIN_SECRET_LENGTH
            or not hmac.compare_digest(self.headers.get('Authorization', '').encode(), ('Bearer ' + secret).encode())
        ):
            return self.reply(401, {'ok': False, 'message': 'Unauthorized'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_REQUEST_BODY_BYTES:
                return self.reply(413, {'ok': False, 'message': 'Request too large'})
            data = json.loads(self.rfile.read(length))
            tg_id = int(data.get('tg_id', 0))
            if not 0 < tg_id < 2**53:
                raise AccountError('identity', '无法确认 Telegram 身份。')
            result = self.service.action(tg_id, data.get('action'), data)
            self.reply(200, {'ok': True, **result})
        except AccountError as error:
            if _is_transient_error(error):
                act = data.get('action') if 'data' in locals() and isinstance(data, dict) else '?'
                LOG.warning('Account operation temporarily deferred: %s action=%s code=%s', type(error).__name__, act, error.code)
                self.reply(503, {'ok': False, 'code': error.code, 'message': error.message})
                return
            self.reply(400, {'ok': False, 'code': error.code, 'message': error.message})
        except (ValueError, TypeError, KeyError):
            self.reply(400, {'ok': False, 'message': '请求格式不正确，请重新操作。'})
        except Exception as error:
            if type(error).__name__ == 'AccountError' and hasattr(error, 'message'):
                self.reply(400, {'ok': False, 'code': getattr(error, 'code', 'error'), 'message': error.message})
                return
            act = data.get('action') if 'data' in locals() and isinstance(data, dict) else '?'
            if _is_transient_error(error):
                LOG.warning('Account operation temporarily deferred: %s action=%s', type(error).__name__, act)
                if act == 'signup':
                    msg = '音乐服务暂时繁忙（可能正在索引或同步音乐库），注册暂未确认完成。请稍后点击「重试注册」，或先 /status 查看；不要更换用户名，系统不会重复创建账号。'
                elif act == 'login':
                    msg = '音乐服务暂时繁忙（可能正在索引或同步音乐库），登录验证暂未完成。请稍等几秒后重新发送密码重试，不要重复提交其他操作。'
                else:
                    msg = '音乐服务暂时繁忙（可能正在索引或同步音乐库），本次操作未完成；请稍等几秒后重试，系统不会重复创建账号或重复发送邀请。'
                self.reply(503, {'ok': False, 'code': 'temporary', 'message': msg})
                return
            LOG.exception('Account operation deferred: %s action=%s', type(error).__name__, act)
            if type(error).__name__ == 'HTTPError' and hasattr(error, 'code'):
                self.reply(502, {'ok': False, 'code': 'upstream_http', 'message': f'上游音乐服务暂时不可用（HTTP {error.code}），请稍后重试或换用其他链接/关键词。'})
                return
            self.reply(503, {'ok': False, 'code': 'temporary', 'message': '账号服务暂时不可用，请稍后重试；如持续出现可 /status 查看进度或联系管理员。'})

    def reply(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    import sys
    config = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    validate_secret(config)
    service = AccountService(config, require_secret=True)
    Handler.service = service

    def maintain():
        while True:
            try:
                service.work_pending()
            except Exception as error:
                LOG.warning('Account maintenance deferred: %s', type(error).__name__)
            time.sleep(20)

    threading.Thread(target=maintain, daemon=True).start()
    try:
        from listening_api import start_listening_server
        start_listening_server(config)
    except Exception as error:
        LOG.warning('Listening API deferred: %s', type(error).__name__)
    server = ThreadingHTTPServer(('127.0.0.1', int(config.get('account_port', 4538))), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == '__main__':
    main()
