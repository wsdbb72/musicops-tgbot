"""Unique-name account binding using existing Plex sharing authorizations."""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def plex_xml(url, token, method='GET'):
    request = urllib.request.Request(url, method=method, headers={
        'X-Plex-Token': token, 'Accept': 'application/xml',
        'X-Plex-Client-Identifier': 'MusicOps-Navidrome-Daily', 'X-Plex-Product': 'MusicOps'})
    with urllib.request.urlopen(request, timeout=25) as response:
        return ET.fromstring(response.read())


try:
    from service import norm
except ImportError:  # 独立运行/测试环境没有顶层 service.py 时使用本地实现
    import re as _re
    import unicodedata as _unicodedata

    def norm(value):
        text = _unicodedata.normalize('NFKC', value or '').lower()
        text = _re.sub(r'[\(\[\{（【].*?[\)\]\}）】]', ' ', text)
        return _re.sub(r'[^\w\u4e00-\u9fff]+', '', text)


def candidates(nav_users, plex_users):
    """Require a unique 1:1 match strictly by username (never by mutable display name)."""
    possibilities = {}
    for user in nav_users:
        uname = norm(user.get('username'))
        if not uname:
            possibilities[user['id']] = set()
            continue
        possibilities[user['id']] = {
            str(p['id'])
            for p in plex_users
            if norm(p.get('username')) == uname
        }
    reverse = {}
    for user_id, values in possibilities.items():
        for value in values:
            reverse.setdefault(value, set()).add(user_id)
    return {
        user_id: next(iter(values))
        for user_id, values in possibilities.items()
        if len(values) == 1 and len(reverse[next(iter(values))]) == 1
    }


def cipher(config):
    return AESGCM(hashlib.sha256(config['image_signing_key'].encode()).digest())


def encrypt_token(config, user_id, token):
    nonce = secrets.token_bytes(12)
    return base64.b64encode(nonce + cipher(config).encrypt(nonce, token.encode(), user_id.encode())).decode()


def decrypt_token(config, user_id, encrypted):
    raw = base64.b64decode(encrypted)
    return cipher(config).decrypt(raw[:12], raw[12:], user_id.encode()).decode()


def save(config, bindings):
    path = Path(config['state_dir']) / 'plex-bindings.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / (f'.{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp')
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(bindings, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        for attempt in range(5):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load(config):
    path = Path(config['state_dir']) / 'plex-bindings.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def bot_managed_accounts(config):
    paths = []
    if config.get('account_db'):
        paths.append(Path(config['account_db']))
    if config.get('state_dir'):
        default_path = Path(config['state_dir']) / 'telegram-accounts.sqlite'
        if default_path not in paths:
            paths.append(default_path)
    ids, names = set(), set()
    for path in paths:
        if not path.exists():
            continue
        with closing(sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True)) as db:
            names.update(r[0].casefold() for r in db.execute('SELECT username FROM registrations') if r[0])
            ids.update(r[0] for r in db.execute('SELECT nav_id FROM accounts WHERE nav_id IS NOT NULL'))
    return ids, names


def auto_bind(config):
    prefs = ET.parse(config['plex_preferences']).getroot()
    token = prefs.get('PlexOnlineToken')
    identity = plex_xml(config.get('plex_url', 'http://127.0.0.1:32400') + '/identity', token)
    machine = identity.get('machineIdentifier')
    if not machine:
        raise RuntimeError('Plex server identity unavailable')
    owner = plex_xml('https://plex.tv/api/v2/user', token)
    accounts = {str(owner.get('id')): {'id': str(owner.get('id')),
        'username': owner.get('username'), 'name': owner.get('title') or owner.get('friendlyName'),
        'token': token, 'provenance': 'owner'}}
    # Read existing sharing grants, not a shared owner token impersonating other users.
    friends = plex_xml('https://plex.tv/api/users', token)
    for user in friends:
        key = str(user.get('id'))
        accounts[key] = {'id': key, 'username': user.get('username'), 'name': user.get('title')}
    grants_error = None
    try:
        grants = plex_xml('https://plex.tv/api/servers/' + machine + '/shared_servers', token)
    except Exception as exc:
        grants_error = type(exc).__name__
        grants = []
    for grant in grants:
        key = str(grant.get('userID'))
        if key in accounts and grant.get('accessToken'):
            accounts[key].update(token=grant.get('accessToken'), provenance='existing_server_share')
    homes = plex_xml('https://plex.tv/api/home/users', token)
    for user in homes:
        key = str(user.get('id'))
        entry = accounts.setdefault(key, {'id': key})
        entry['name'] = user.get('title') or entry.get('name')
        entry['home'] = True
        entry['protected'] = user.get('protected') == '1'
    with closing(sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True)) as db:
        users = [{'id': r[0], 'username': r[1], 'name': r[2]}
                 for r in db.execute('SELECT id,user_name,name FROM user')]
    matches, stored, report = candidates(users, list(accounts.values())), load(config), []
    bot_ids, bot_names = bot_managed_accounts(config)
    for user in users:
        if user['id'] in bot_ids or user['username'].casefold() in bot_names:
            report.append({'username': user['username'], 'status': 'explicit_bot_binding_required_or_managed'})
            continue
        if user['id'] in stored:
            continue
        key = matches.get(user['id'])
        if key is None:
            report.append({'username': user['username'], 'status': 'no_unique_match'})
            continue
        target = accounts[key]
        access = target.get('token')
        switch_error = None
        if not access and target.get('home') and not target.get('protected'):
            try:
                reply = plex_xml('https://plex.tv/api/home/users/' + key + '/switch', token, 'POST')
                if str(reply.get('id')) == str(key):
                    access = reply.get('authenticationToken')
                    target['provenance'] = 'authorized_home_switch'
            except Exception as exc:
                switch_error = type(exc).__name__
                access = None
        if not access:
            if switch_error:
                report.append({'username': user['username'], 'status': 'plex_home_switch_failed', 'error': switch_error})
            elif grants_error:
                report.append({'username': user['username'], 'status': 'plex_share_lookup_failed', 'error': grants_error})
            else:
                report.append({'username': user['username'], 'status': 'user_authorization_required'})
            continue
        try:
            sections = plex_xml(config.get('plex_url', 'http://127.0.0.1:32400') + '/library/sections', access)
            if not any(s.get('key') == str(config.get('section', 1)) for s in sections):
                raise PermissionError()
            if any(str(record.get('plex_id')) == str(key) for record in stored.values()):
                raise ValueError('Plex user already bound')
            stored[user['id']] = {'plex_id': str(key), 'plex_name': target.get('username') or target.get('name'),
                'token_enc': encrypt_token(config, user['id'], access), 'provenance': target['provenance']}
            save(config, stored)
            report.append({'username': user['username'], 'status': 'bound'})
        except Exception:
            report.append({'username': user['username'], 'status': 'authorization_not_verified'})
    return report


if __name__ == '__main__':
    import sys
    config = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    from job_lock import acquire
    lockfile = open(Path(config['state_dir']) / 'integration.lock', 'a', encoding='utf-8')
    if not acquire(lockfile):
        print('Account auto-binding deferred while another integration job runs.')
        raise SystemExit(0)
    print(json.dumps(auto_bind(config), ensure_ascii=False))
