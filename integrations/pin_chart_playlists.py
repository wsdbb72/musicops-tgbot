#!/usr/bin/env python3
"""排行榜歌单置顶 + 自定义封面（Navidrome / Plex 幂等维护）。

定时任务运行：确保已存在的排行榜歌单使用 ASCII 置顶名称/排序、封面为统一高清图；
尚未生成的 Apple Music 排行榜歌单在首次出现后会自动纳管，不会重复建单。
"""
import base64
import concurrent.futures
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

PLUGIN_DIR = '/opt/navidrome-plex'
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

CONFIG_PATH = Path(PLUGIN_DIR) / 'account-config.json'
PRESENTED_SIGNATURE = '- Presented by MusicOps'
COVER_DIR = Path(PLUGIN_DIR) / 'chart-covers'
COVER_VERSION = 3
STATE_PATH = Path(PLUGIN_DIR) / 'state/chart-pin-state.json'
NAV_URL = 'http://127.0.0.1:4533'
PLEX_URL = 'http://127.0.0.1:32400'

ZH_FONT_CANDIDATES = (
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',
)
LATIN_FONT_CANDIDATES = (
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
)
LATIN_REGULAR_CANDIDATES = (
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
)

# 内置目标排行榜：覆盖现有网易云热歌榜与 4 个 Apple Music 排行榜订阅（未来建单后自动纳管）。
TARGETS = [
    {
        'key': 'netease_hot',
        'new_name': '# 网易云热歌榜',
        'plex_name': '网易云热歌榜',
        'plex_sort': '000_01',
        'cover': '01-netease-hot.png',
        'bg': 'netease-hot.jpg',
        'pill': 'NETEASE CLOUD',
        'main_title': '热歌榜',
        'subtitle': 'TOP SONGS · DAILY',
        'aliases': (
            '热歌榜 · 每日更新', '热歌榜·每日更新', '网易云热歌榜', '网易云音乐热歌榜',
            '网易云音乐热歌榜 · 每日更新', '01 · 网易云热歌榜', '# 网易云热歌榜',
        ),
    },
    {
        'key': 'apple_us_songs',
        'new_name': '# Apple Music 美区热门歌曲',
        'plex_name': 'Apple Music 美区热门歌曲',
        'plex_sort': '000_02',
        'cover': '02-apple-us-songs.png',
        'bg': 'apple-us-songs.jpg',
        'pill': 'APPLE MUSIC · US',
        'main_title': '美区热歌榜',
        'subtitle': 'TOP SONGS · DAILY',
        'aliases': (
            'Apple Music 美区热门歌曲', 'Apple Music 美区热歌榜', '02 · Apple Music 美区热歌榜',
            'Apple Music 热门歌曲所属专辑榜 · US · 每日', 'Apple Music 热门歌曲所属专辑榜 US',
            '02 · Apple Music 美区热门歌曲',
        ),
    },
    {
        'key': 'apple_jp_songs',
        'new_name': '# Apple Music 日区热门歌曲',
        'plex_name': 'Apple Music 日区热门歌曲',
        'plex_sort': '000_03',
        'cover': '03-apple-jp-songs.png',
        'bg': 'apple-jp-songs.jpg',
        'pill': 'APPLE MUSIC · JP',
        'main_title': '日区热歌榜',
        'subtitle': 'TOP SONGS · DAILY',
        'aliases': (
            'Apple Music 日区热门歌曲', 'Apple Music 日区热歌榜', '03 · Apple Music 日区热歌榜',
            'Apple Music 热门歌曲所属专辑榜 · JP · 每日', 'Apple Music 热门歌曲所属专辑榜 JP',
            '03 · Apple Music 日区热门歌曲',
        ),
    },
    {
        'key': 'apple_us_albums',
        'new_name': '# Apple Music 美区热门专辑',
        'plex_name': 'Apple Music 美区热门专辑',
        'plex_sort': '000_04',
        'cover': '04-apple-us-albums.png',
        'bg': 'apple-us-albums.jpg',
        'pill': 'APPLE MUSIC · US',
        'main_title': '美区热门专辑',
        'subtitle': 'TOP ALBUMS · DAILY',
        'aliases': (
            'Apple Music 美区热门专辑', '04 · Apple Music 美区热门专辑',
            'Apple Music 排行榜 · US · 每日', 'Apple Music 排行榜 US',
        ),
    },
    {
        'key': 'apple_jp_albums',
        'new_name': '# Apple Music 日区热门专辑',
        'plex_name': 'Apple Music 日区热门专辑',
        'plex_sort': '000_05',
        'cover': '05-apple-jp-albums.png',
        'bg': 'apple-jp-albums.jpg',
        'pill': 'APPLE MUSIC · JP',
        'main_title': '日区热门专辑',
        'subtitle': 'TOP ALBUMS · DAILY',
        'aliases': (
            'Apple Music 日区热门专辑', '05 · Apple Music 日区热门专辑',
            'Apple Music 排行榜 · JP · 每日', 'Apple Music 排行榜 JP',
        ),
    },
]

def log(message):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), message, flush=True)


def apply_presented_signature(value):
    """幂等追加歌单署名：空注释直接写入；已有其他内容换行追加；重复签名去重保留末尾 1 次。"""
    text = str(value or '').strip()
    if not text:
        return PRESENTED_SIGNATURE
    count = text.count(PRESENTED_SIGNATURE)
    if count == 0:
        return text + '\n' + PRESENTED_SIGNATURE
    if count == 1:
        return text
    lines = [line for line in text.splitlines() if PRESENTED_SIGNATURE not in line]
    while lines and not lines[-1].strip():
        lines.pop()
    body = '\n'.join(lines).strip()
    return (body + '\n' + PRESENTED_SIGNATURE) if body else PRESENTED_SIGNATURE


def strip_presented_signature(value):
    """移除误加的歌单署名行并保留原有其他注释内容（用于清理非托管歌单）。"""
    text = str(value or '')
    lines = [line for line in text.splitlines() if line.strip() != PRESENTED_SIGNATURE]
    return '\n'.join(lines).strip()


def norm_name(value):
    text = unicodedata.normalize('NFKC', str(value or '')).strip().casefold()
    text = re.sub(r'^[#!•·]+\s*', '', text)
    text = re.sub(r'^\d{1,2}\s*[·.\-–—]\s*', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def target_for_name(name):
    key = norm_name(name)
    for target in TARGETS:
        if key in (norm_name(target['new_name']), norm_name(target['plex_name'])):
            return target
        if any(key == norm_name(alias) for alias in target['aliases']):
            return target
    return None

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return default


def _state_dir(cfg):
    value = str((cfg or {}).get('state_dir') or '').strip()
    return Path(value) if value else STATE_PATH.parent


def load_managed_playlist_ids(cfg):
    """读取 bot 导入/订阅同步/每日推荐状态，返回应带署名的 (nav_ids, plex_ids)。

    仅覆盖 5 个排行榜歌单（名称匹配 TARGETS）与 bot 状态中有记录的歌单；
    用户手动创建且无状态记录的歌单不在此集合中。
    """
    state_dir = _state_dir(cfg)
    nav_ids, plex_ids = set(), set()

    def read(path):
        try:
            return json.loads(Path(path).read_text(encoding='utf-8'))
        except Exception:
            return None

    for path in sorted(state_dir.glob('playlist-imports*.json')):
        if path.name.endswith('.lock'):
            continue
        data = read(path)
        if not isinstance(data, dict):
            continue
        for uid, entries in data.items():
            if str(uid).startswith('_') or not isinstance(entries, dict):
                continue
            for entry in entries.values():
                if not isinstance(entry, dict):
                    continue
                for key in ('nav_id', 'nav_playlist_id'):
                    if entry.get(key):
                        nav_ids.add(str(entry[key]))
                for key in ('plex_id', 'plex_playlist_id'):
                    if entry.get(key):
                        plex_ids.add(str(entry[key]))

    data = read(state_dir / 'sub-playlist-sync.json')
    if isinstance(data, dict):
        items = data.get('items') if isinstance(data.get('items'), dict) else data
        for entry in items.values():
            if isinstance(entry, dict) and entry.get('nav_pl_id'):
                nav_ids.add(str(entry['nav_pl_id']))

    data = read(state_dir / 'daily-playlists.json')
    if isinstance(data, dict):
        for entry in data.values():
            if isinstance(entry, dict):
                if entry.get('nav_id'):
                    nav_ids.add(str(entry['nav_id']))
                if entry.get('plex_id'):
                    plex_ids.add(str(entry['plex_id']))

    data = read(state_dir / 'chart-pin-state.json')
    if isinstance(data, dict):
        for pid in (data.get('navidrome') or {}):
            nav_ids.add(str(pid))
    data = read(state_dir / 'apple-charts-state.json')
    if isinstance(data, dict):
        for entry in data.get('navidrome') or []:
            if isinstance(entry, dict) and entry.get('playlist_id'):
                nav_ids.add(str(entry['playlist_id']))

    # library_sync 双向同步的 Plex 副本：仅当 Navidrome 端属于 bot 托管时才算托管，
    # 避免把用户自建歌单在另一端同步出的副本误纳入。
    for path in sorted(state_dir.glob('library-sync-*.json')):
        data = read(path)
        if not isinstance(data, dict):
            continue
        for pair in data.get('pairs') or []:
            if not isinstance(pair, dict) or pair.get('deleted'):
                continue
            nav_id = str(pair.get('nav') or '')
            plex_id = str(pair.get('plex') or '')
            if nav_id in nav_ids and plex_id:
                plex_ids.add(plex_id)
    return nav_ids, plex_ids


def nav_playlist_is_managed(row, managed_nav_ids=()):
    pid = str((row or {}).get('id') or '')
    return pid in {str(x) for x in managed_nav_ids} or target_for_name((row or {}).get('name') or '') is not None


def plex_playlist_is_managed(item, managed_plex_ids=()):
    rid = str((item or {}).get('ratingKey') or '')
    return rid in {str(x) for x in managed_plex_ids} or target_for_name((item or {}).get('title') or '') is not None


def save_json_atomic(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


# ───────────────────────────── 封面生成 ─────────────────────────────

def _font_path(candidates):
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    raise RuntimeError('no usable font found: %s' % (candidates,))


def _blend(c1, c2, ratio):
    return tuple(int(round(c1[i] + (c2[i] - c1[i]) * ratio)) for i in range(3))


def _gradient_image(size, colors):
    from PIL import Image
    a, b, c = colors
    # 2D 三色渐变：左上 a → 右上/左下 b → 右下 c；小图放大获得平滑过渡。
    small = Image.new('RGB', (64, 64))
    px = small.load()
    for y in range(64):
        fy = y / 63.0
        for x in range(64):
            fx = x / 63.0
            top = _blend(a, b, fx)
            bottom = _blend(b, c, fx)
            px[x, y] = _blend(top, bottom, fy)
    return small.resize((size, size), Image.BICUBIC)


def _draw_spaced(draw, xy, text, font, fill, spacing=0):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        width = draw.textlength(ch, font=font)
        x += width + spacing


def _fit_font(draw, text, font_path, max_size, max_width, index=0):
    from PIL import ImageFont
    size = max_size
    while size > 28:
        font = ImageFont.truetype(font_path, size, index=index)
        if draw.textlength(text, font=font) <= max_width:
            return font
        size -= 4
    return ImageFont.truetype(font_path, 28, index=index)


def render_cover(target, path):
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    size = 1000
    zh_path = _font_path(ZH_FONT_CANDIDATES)
    latin_path = _font_path(LATIN_REGULAR_CANDIDATES)
    bg_path = COVER_DIR / 'bg' / target['bg']
    if bg_path.exists():
        with Image.open(bg_path) as image:
            base = image.convert('RGB').resize((size, size), Image.LANCZOS)
    else:
        base = _gradient_image(size, ((18, 18, 28), (44, 32, 82), (12, 12, 20)))
    canvas = base.convert('RGBA')

    # 左侧/左下角柔和深色渐变遮罩：只提升文字可读性，右侧艺术主体保持原始亮度。
    mask = Image.new('L', (100, 100))
    pixels = mask.load()
    for y in range(100):
        fy = y / 99.0
        for x in range(100):
            fx = x / 99.0
            left = (max(0.0, 1.0 - fx / 0.62) ** 1.25) * 205.0
            bottom = (max(0.0, (fy - 0.44) / 0.56) ** 1.3) * 180.0 * (max(0.0, 1.0 - fx / 0.80) ** 0.9)
            pixels[x, y] = int(min(222, left + bottom))
    mask = mask.resize((size, size), Image.BICUBIC)
    shade = Image.new('RGBA', (size, size), (4, 6, 14, 255))
    shade.putalpha(mask)
    canvas = Image.alpha_composite(canvas, shade)

    # 左上角毛玻璃小胶囊标签
    pill_font = ImageFont.truetype(latin_path, 24)
    label = target['pill']
    label_w = sum(pill_font.getlength(ch) for ch in label) + 3 * (len(label) - 1)
    x0, y0 = 64, 64
    x1, y1 = int(x0 + label_w + 48), y0 + 54
    region = canvas.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(9))
    pill_mask = Image.new('L', (x1 - x0, y1 - y0), 0)
    ImageDraw.Draw(pill_mask).rounded_rectangle((0, 0, x1 - x0 - 1, y1 - y0 - 1), radius=27, fill=255)
    canvas.paste(region, (x0, y0), pill_mask)
    glass = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glass)
    gdraw.rounded_rectangle((x0, y0, x1, y1), radius=27, fill=(255, 255, 255, 34),
                            outline=(255, 255, 255, 130), width=2)
    canvas = Image.alpha_composite(canvas, glass)
    draw = ImageDraw.Draw(canvas)
    cursor = x0 + 24
    for ch in label:
        draw.text((cursor, y0 + 13), ch, font=pill_font, fill=(255, 255, 255, 236))
        cursor += pill_font.getlength(ch) + 3

    # 左下角杂志风大标题（粗体/柔和投影）+ 细英文副标题，保留底部留白
    title = target['main_title']
    title_font = _fit_font(draw, title, zh_path, 176, 820)
    title_bbox = draw.textbbox((0, 0), title, font=title_font, stroke_width=2)
    title_y = 836 - title_bbox[3]
    tx = 72
    draw.text((tx + 4, title_y + 6), title, font=title_font, fill=(0, 0, 0, 105), stroke_width=2,
              stroke_fill=(0, 0, 0, 105))
    draw.text((tx, title_y), title, font=title_font, fill=(255, 255, 255, 255), stroke_width=2,
              stroke_fill=(255, 255, 255, 255))

    sub_font = ImageFont.truetype(latin_path, 27)
    sub_bbox = draw.textbbox((0, 0), target['subtitle'], font=sub_font)
    sub_y = 894 - sub_bbox[3]
    _draw_spaced(draw, (76, sub_y), target['subtitle'], sub_font, (255, 255, 255, 215), spacing=4)

    final = canvas.convert('RGB')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.png', dir=str(path.parent))
    os.close(fd)
    try:
        final.save(tmp, format='PNG', optimize=True)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return path

def ensure_covers():
    from PIL import Image
    result = {}
    manifest_path = COVER_DIR / '.manifest.json'
    manifest = load_json(manifest_path, {})
    force = manifest.get('version') != COVER_VERSION
    changed = False
    for target in TARGETS:
        path = COVER_DIR / target['cover']
        valid = False
        if path.exists() and not force:
            try:
                with Image.open(path) as image:
                    valid = image.format == 'PNG' and image.size == (1000, 1000)
            except Exception:
                valid = False
        if not valid:
            render_cover(target, path)
            changed = True
            log('cover generated: %s' % path)
        result[target['key']] = path
    if force or changed or manifest.get('version') != COVER_VERSION:
        save_json_atomic(manifest_path, {'version': COVER_VERSION})
    return result


# ───────────────────────────── Navidrome ─────────────────────────────

def _nav_key(cfg):
    return hashlib.sha256(cfg.get('nav_password_key', 'just for obfuscation').encode()).digest()


def _decrypt_nav(cfg, encrypted):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(encrypted or '')
    return AESGCM(_nav_key(cfg)).decrypt(raw[:12], raw[12:], None).decode()


def nav_admin_credentials(cfg):
    with sqlite3.connect('file:' + cfg['nav_db'] + '?mode=ro', uri=True, timeout=5) as db:
        rows = list(db.execute("SELECT user_name,password FROM user WHERE is_admin=1 AND user_name='madun'"))
        if not rows:
            rows = list(db.execute("SELECT user_name,password FROM user WHERE is_admin=1"))
    for username, encrypted in rows:
        try:
            return username, _decrypt_nav(cfg, encrypted)
        except Exception:
            continue
    raise RuntimeError('no decryptable Navidrome admin account')


def nav_login(cfg):
    username, password = nav_admin_credentials(cfg)
    body = json.dumps({'username': username, 'password': password}).encode()
    request = urllib.request.Request(NAV_URL + '/auth/login', data=body,
                                     headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)
    token = payload.get('token')
    if not token:
        raise RuntimeError('Navidrome login returned no token')
    return token


def nav_request(token, method, path, data=None, headers=None, timeout=20):
    request_headers = {'X-ND-Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(NAV_URL + path, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except Exception as error:
        return 0, str(error).encode()


def nav_list_playlists(token):
    status, body = nav_request(token, 'GET', '/api/playlist?_sort=name&_order=ASC&_start=0&_end=1000')
    if status != 200:
        raise RuntimeError('Navidrome playlist list failed HTTP %s' % status)
    payload = json.loads(body.decode('utf-8', 'replace'))
    if isinstance(payload, dict):
        payload = payload.get('data') or payload.get('playlists') or []
    return payload


def nav_upload_cover(token, playlist_id, cover_path):
    boundary = '----ChartPin%s' % hashlib.md5(os.urandom(16)).hexdigest()
    image = Path(cover_path).read_bytes()
    head = (
        '--%s\r\nContent-Disposition: form-data; name="image"; filename="%s"\r\n'
        'Content-Type: image/png\r\n\r\n' % (boundary, Path(cover_path).name)
    ).encode('utf-8')
    body = head + image + ('\r\n--%s--\r\n' % boundary).encode('utf-8')
    status, payload = nav_request(
        token, 'POST', '/api/playlist/%s/image' % urllib.parse.quote(playlist_id),
        data=body, headers={'Content-Type': 'multipart/form-data; boundary=' + boundary}, timeout=30,
    )
    return status, payload[:120].decode('utf-8', 'replace')


def nav_update_comment(token, playlist_id, comment):
    body = json.dumps({'comment': comment}).encode('utf-8')
    status, payload = nav_request(
        token, 'PUT', '/api/playlist/%s' % urllib.parse.quote(playlist_id),
        data=body, headers={'Content-Type': 'application/json'}, timeout=20,
    )
    return status, payload


def nav_uploaded_image(cfg, playlist_id):
    try:
        with sqlite3.connect('file:' + cfg['nav_db'] + '?mode=ro', uri=True, timeout=5) as db:
            row = db.execute('SELECT uploaded_image FROM playlist WHERE id=?', (playlist_id,)).fetchone()
            return (row[0] or '') if row else ''
    except Exception:
        return ''


def nav_rename(cfg, playlist_id, owner, new_name):
    try:
        from daily import Client, accounts
    except Exception as error:
        raise RuntimeError('cannot import daily.Client: %s' % error)
    creds = {name: password for _, name, password in accounts(cfg)}
    username = owner if owner in creds else 'madun'
    password = creds.get(username)
    if not password:
        username, password = nav_admin_credentials(cfg)
    client = Client(cfg.get('nav_url', NAV_URL), username, password, timeout=30, read_attempts=1)
    client.call('updatePlaylist', playlistId=playlist_id, name=new_name)


def pin_navidrome(cfg, covers, state):
    result = {'renamed': [], 'covers': [], 'comments': [], 'comments_cleaned': [],
              'comments_skipped': 0, 'skipped': [], 'errors': []}
    try:
        token = nav_login(cfg)
        rows = nav_list_playlists(token)
    except Exception as error:
        result['errors'].append('login/list failed: %s: %s' % (type(error).__name__, str(error)[:120]))
        log('navidrome ERROR %s' % result['errors'][-1])
        return result

    managed_nav_ids, _managed_plex_ids = load_managed_playlist_ids(cfg)
    for row in rows:
        pid = row.get('id')
        if not pid:
            continue
        current = row.get('comment') or ''
        if nav_playlist_is_managed(row, managed_nav_ids):
            desired = apply_presented_signature(current)
            action = 'comment'
        elif PRESENTED_SIGNATURE in current:
            desired = strip_presented_signature(current)
            action = 'clean'
        else:
            result['comments_skipped'] += 1
            continue
        if desired == current:
            result['comments_skipped'] += 1
            continue
        status, payload = nav_update_comment(token, pid, desired)
        if status == 200:
            if action == 'clean':
                result['comments_cleaned'].append((pid, row.get('name') or ''))
                log('navidrome clean comment %s (%s)' % (pid, row.get('name') or ''))
            else:
                result['comments'].append((pid, row.get('name') or ''))
                log('navidrome comment %s (%s)' % (pid, row.get('name') or ''))
        else:
            result['errors'].append('%s %s HTTP %s %s' % (
                action, pid, status, payload[:80].decode('utf-8', 'replace')))
            log('navidrome ERROR %s' % result['errors'][-1])

    nav_state = state.setdefault('navidrome', {})
    managed_ids = None
    try:
        with sqlite3.connect('file:' + cfg['nav_db'] + '?mode=ro', uri=True, timeout=5) as db:
            managed_ids = {r[0] for r in db.execute(
                "SELECT p.id FROM playlist p JOIN user u ON u.id=p.owner_id "
                "WHERE p.public=1 AND u.user_name='madun'")}
    except Exception:
        managed_ids = None
    if managed_ids is not None:
        for stale in list(nav_state):
            if stale not in managed_ids:
                nav_state.pop(stale, None)
    for row in rows:
        pid = row.get('id')
        name = row.get('name') or ''
        if managed_ids is not None and pid not in managed_ids:
            continue
        target = target_for_name(name)
        if not target:
            continue
        # 重名保护：同一目标若已存在置顶名，避免把旧名副本也改成同名。
        if name != target['new_name']:
            try:
                nav_rename(cfg, pid, row.get('owner') or '', target['new_name'])
                result['renamed'].append((pid, name, target['new_name']))
                log('navidrome renamed %s: %s -> %s' % (pid, name, target['new_name']))
            except Exception as error:
                result['errors'].append('rename %s failed: %s: %s' % (pid, type(error).__name__, str(error)[:120]))
                log('navidrome ERROR %s' % result['errors'][-1])
                continue
        cover_path = covers[target['key']]
        cover_hash = file_sha256(cover_path)
        entry = nav_state.get(pid) or {}
        if entry.get('cover_hash') == cover_hash and nav_uploaded_image(cfg, pid):
            result['skipped'].append((pid, target['new_name']))
            continue
        status, text = nav_upload_cover(token, pid, cover_path)
        if status == 200:
            nav_state[pid] = {'name': target['new_name'], 'cover_hash': cover_hash, 'at': int(time.time())}
            result['covers'].append((pid, target['new_name'], status))
            log('navidrome cover %s (%s) HTTP %s' % (pid, target['new_name'], status))
        else:
            result['errors'].append('cover %s HTTP %s %s' % (pid, status, text[:80]))
            log('navidrome ERROR %s' % result['errors'][-1])
    return result


# ───────────────────────────── Plex ─────────────────────────────

def load_plex_config(cfg):
    prefs = ET.parse(cfg['plex_preferences']).getroot()
    owner_token = prefs.get('PlexOnlineToken')
    tokens = []
    seen = set()
    if owner_token:
        tokens.append(('owner', owner_token))
        seen.add(hashlib.sha256(owner_token.encode()).hexdigest())
    try:
        from bindings import load as load_bindings, decrypt_token
        bindings = load_bindings(cfg)
        for nav_id, entry in bindings.items():
            encrypted = entry.get('token_enc')
            if not encrypted:
                continue
            try:
                token = decrypt_token(cfg, nav_id, encrypted)
            except Exception:
                continue
            digest = hashlib.sha256(token.encode()).hexdigest()
            if token and digest not in seen:
                seen.add(digest)
                name = entry.get('plex_name') or nav_id
                tokens.append((str(name), token))
    except Exception as error:
        log('plex bindings warning: %s' % str(error)[:120])
    return owner_token or '', tokens, cfg['plex_db']


def plex_request(token, method, path, data=None, headers=None, timeout=20):
    request_headers = {'X-Plex-Token': token, 'Accept': 'application/xml'}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(PLEX_URL + path, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except Exception as error:
        return 0, str(error).encode()


def plex_all_playlists(token):
    status, body = plex_request(token, 'GET', '/playlists?playlistType=audio', timeout=20)
    if status != 200:
        return []
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    items = []
    for node in list(root):
        if node.tag not in ('Playlist', 'Metadata'):
            continue
        if not node.attrib.get('ratingKey'):
            continue
        title = node.attrib.get('title') or ''
        items.append({
            'ratingKey': str(node.attrib['ratingKey']), 'title': title,
            'summary': node.attrib.get('summary') or '',
            'titleSort': node.attrib.get('titleSort') or '',
            'leafCount': node.attrib.get('leafCount') or '0',
            'thumb': node.attrib.get('thumb') or '',
            'target': target_for_name(title),
        })
    return items


def plex_playlists(token):
    return [item for item in plex_all_playlists(token) if item.get('target')]


def list_plex_all(tokens):
    found = {}
    def worker(item):
        label, token = item
        return label, token, plex_all_playlists(token)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for label, token, items in pool.map(worker, tokens):
            for item in items:
                rid = item['ratingKey']
                if rid not in found:
                    found[rid] = dict(item, token=token, owner_label=label)
    return found


def list_plex_targets(tokens):
    found = {}
    def worker(item):
        label, token = item
        return label, token, plex_playlists(token)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for label, token, items in pool.map(worker, tokens):
            for item in items:
                rid = item['ratingKey']
                if rid not in found:
                    found[rid] = dict(item, token=token, owner_label=label)
    return found


def _update_plex_comment(item, managed=None):
    rid = item['ratingKey']
    current = item.get('summary') or ''
    if managed is None:
        managed = plex_playlist_is_managed(item)
    if managed:
        desired = apply_presented_signature(current)
        if desired == current:
            return 'skipped', None
        params = urllib.parse.urlencode({'summary': desired, 'summary.locked': '1'})
        outcome = 'updated'
    else:
        if PRESENTED_SIGNATURE not in current:
            return 'skipped', None
        desired = strip_presented_signature(current)
        params = urllib.parse.urlencode({'summary': desired, 'summary.locked': '0'})
        outcome = 'cleaned'
    status, body = plex_request(item['token'], 'PUT', '/playlists/%s?%s' % (rid, params), timeout=20)
    if status not in (200, 201):
        return 'error', 'plex %s comment %s HTTP %s %s' % (
            'managed' if managed else 'cleanup', rid, status, body[:80].decode('utf-8', 'replace'))
    return outcome, {'rid': rid, 'title': item.get('title') or ''}


def _plex_connect(plex_db, read_only=False, timeout=15):
    target = ('file:' + plex_db + '?mode=ro') if read_only else plex_db
    db = sqlite3.connect(target, uri=read_only, timeout=timeout)
    for collation in ('icu_root', 'icu'):
        try:
            db.create_collation(collation, lambda a, b: (a > b) - (a < b))
        except Exception:
            pass
    return db


def plex_db_row(plex_db, rid):
    with _plex_connect(plex_db, read_only=True, timeout=5) as db:
        row = db.execute(
            'SELECT id,title,title_sort,user_thumb_url FROM metadata_items WHERE id=?', (int(rid),)
        ).fetchone()
    if not row:
        return {}
    return {'id': row[0], 'title': row[1] or '', 'title_sort': row[2] or '', 'user_thumb_url': row[3] or ''}


def plex_update_title_tsort(plex_db, rid, token, title, title_sort):
    row = plex_db_row(plex_db, rid)
    if row.get('title') == title and row.get('title_sort') == title_sort:
        return 304, row
    params = {'title': title, 'titleSort': title_sort, 'titleSort.locked': '1'}
    status, _ = plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, urllib.parse.urlencode(params)), timeout=20)
    row = plex_db_row(plex_db, rid)
    if row.get('title') != title or row.get('title_sort') != title_sort:
        # 幂等重试：部分 Plex 版本需分两次提交 title 与锁定后的 titleSort。
        plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, urllib.parse.urlencode(
            {'title': title, 'titleSort': title_sort, 'title.locked': '1', 'titleSort.locked': '1'})), timeout=20)
        row = plex_db_row(plex_db, rid)
    return status, row


def plex_posters(token, rid):
    status, body = plex_request(token, 'GET', '/library/metadata/%s/posters' % rid, timeout=15)
    if status != 200:
        return []
    try:
        root = ET.fromstring(body)
    except Exception:
        return []
    return [dict(node.attrib) for node in list(root)]


def plex_is_custom_poster(photo, rid):
    key = photo.get('key') or ''
    return bool(key) and not key.startswith('/playlists/%s/composite' % rid)


def plex_upload_poster(token, rid, cover_path):
    boundary = '----PlexChartPin%s' % hashlib.md5(os.urandom(16)).hexdigest()
    image = Path(cover_path).read_bytes()
    parts = []
    for field in ('file',):
        parts.append((
            '--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
            'Content-Type: image/png\r\n\r\n' % (boundary, field, Path(cover_path).name)
        ).encode('utf-8') + image + b'\r\n')
    body = b''.join(parts) + ('--%s--\r\n' % boundary).encode('utf-8')
    status, payload = plex_request(
        token, 'POST', '/library/metadata/%s/posters' % rid, data=body,
        headers={'Content-Type': 'multipart/form-data; boundary=' + boundary}, timeout=30,
    )
    return status, payload


def plex_select_lock_poster(token, rid, photos, uploaded_key=None):
    target_photo = None
    for photo in photos:
        if uploaded_key and photo.get('key') == uploaded_key:
            target_photo = photo
            break
    if target_photo is None:
        for photo in photos:
            if plex_is_custom_poster(photo, rid):
                target_photo = photo
                break
    if target_photo is None:
        return None, []
    # 字段锁：确保后续 Plex 自动刷新不会覆盖用户自定义封面（上传后 Plex 自动选中自定义海报）。
    lock_status, _ = plex_request(token, 'PUT', '/library/metadata/%s?thumb.locked=1' % rid, timeout=15)
    results = [('thumb.locked', lock_status)]
    return target_photo, results


def _pin_one_plex(plex_db, token, rid, item, cover_path, cover_hash, entry):
    target = item['target']
    title = target['plex_name']
    title_sort = target['plex_sort']
    http_status, row = plex_update_title_tsort(plex_db, rid, token, title, title_sort)
    if row.get('title') != title or row.get('title_sort') != title_sort:
        return 'error', 'plex %s update failed status=%s row=%s' % (rid, http_status, row)
    photos = plex_posters(token, rid)
    selected_custom = next((p for p in photos if plex_is_custom_poster(p, rid) and p.get('selected') == '1'), None)
    if entry.get('cover_hash') == cover_hash and selected_custom:
        return 'skipped', None
    up_status, up_body = plex_upload_poster(token, rid, cover_path)
    photos = plex_posters(token, rid)
    new_keys = [p.get('key') for p in photos if plex_is_custom_poster(p, rid)]
    uploaded_key = new_keys[0] if new_keys else None
    if up_status not in (200, 201) and not uploaded_key:
        return 'error', 'plex poster %s HTTP %s %s' % (rid, up_status, up_body[:80].decode('utf-8', 'replace'))
    photo, lock_results = plex_select_lock_poster(token, rid, photos, uploaded_key)
    final_photos = plex_posters(token, rid)
    selected_final = next((p for p in final_photos if plex_is_custom_poster(p, rid) and p.get('selected') == '1'), None)
    if not selected_final and photo and photo.get('selected') == '1':
        selected_final = photo
    if not selected_final:
        return 'error', 'plex poster %s uploaded=%s but not selected (photos=%d)' % (rid, up_status, len(final_photos))
    return 'cover', {
        'rid': rid, 'title': title, 'upload': up_status, 'lock': lock_results,
        'poster_key': selected_final.get('key') or '', 'title_sort': title_sort,
    }


def pin_plex(cfg, covers, state):
    result = {'updated': [], 'covers': [], 'comments': [], 'comments_cleaned': [],
              'comments_skipped': 0, 'skipped': [], 'errors': []}
    owner_token, tokens, plex_db = load_plex_config(cfg)
    _managed_nav_ids, managed_plex_ids = load_managed_playlist_ids(cfg)
    all_playlists = list_plex_all(tokens)
    log('plex all playlists: %d' % len(all_playlists))
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        futures = {
            pool.submit(_update_plex_comment, item, plex_playlist_is_managed(item, managed_plex_ids)): item
            for item in all_playlists.values()
        }
        for future in concurrent.futures.as_completed(futures):
            item = futures[future]
            try:
                outcome, payload = future.result()
            except Exception as error:
                outcome, payload = 'error', 'plex comment %s failed: %s: %s' % (
                    item['ratingKey'], type(error).__name__, str(error)[:120])
            if outcome == 'error':
                result['errors'].append(payload)
                log('plex ERROR %s' % payload)
            elif outcome == 'skipped':
                result['comments_skipped'] += 1
            elif outcome == 'cleaned':
                result['comments_cleaned'].append((payload['rid'], payload['title']))
                log('plex clean summary %s (%s)' % (payload['rid'], payload['title']))
            else:
                result['comments'].append((payload['rid'], payload['title']))
                log('plex comment %s (%s)' % (payload['rid'], payload['title']))
    found = {rid: item for rid, item in all_playlists.items() if item.get('target')}
    log('plex matched target playlists: %d' % len(found))
    plex_state = state.setdefault('plex', {})
    cover_hashes = {key: file_sha256(path) for key, path in covers.items()}
    tasks = []
    for rid, item in sorted(found.items(), key=lambda kv: int(kv[0])):
        target = item['target']
        tasks.append((rid, item, dict(plex_state.get(rid) or {})))
    completed = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(_pin_one_plex, plex_db, item['token'], rid, item,
                        covers[item['target']['key']], cover_hashes[item['target']['key']], entry): (rid, item)
            for rid, item, entry in tasks
        }
        for future in concurrent.futures.as_completed(futures):
            rid, item = futures[future]
            try:
                outcome, payload = future.result()
            except Exception as error:
                outcome, payload = 'error', 'plex %s failed: %s: %s' % (rid, type(error).__name__, str(error)[:120])
            target = item['target']
            if outcome == 'error':
                result['errors'].append(payload)
                log('plex ERROR %s' % payload)
                continue
            result['updated'].append((rid, target['plex_name'], target['plex_sort'], item.get('owner_label')))
            if outcome == 'skipped':
                result['skipped'].append((rid, target['plex_name']))
                continue
            plex_state[rid] = {
                'title': payload['title'], 'title_sort': payload['title_sort'],
                'cover_hash': cover_hashes[target['key']], 'poster_key': payload['poster_key'],
                'at': int(time.time()),
            }
            result['covers'].append((rid, payload['title'], payload['upload'], payload['lock'], bool(payload['poster_key'])))
            log('plex cover %s (%s) upload=%s lock=%s selected=True' % (
                rid, payload['title'], payload['upload'], payload['lock']))
    return result

def main():
    state = load_json(STATE_PATH, {})
    covers = ensure_covers()
    log('covers ready: %s' % ', '.join(p.name for p in covers.values()))
    cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    nav_result = pin_navidrome(cfg, covers, state)
    plex_result = pin_plex(cfg, covers, state)
    state['updated_at'] = int(time.time())
    save_json_atomic(STATE_PATH, state)
    log('summary navidrome renamed=%d covers=%d comments=%d comments_cleaned=%d comments_skipped=%d skipped=%d errors=%d; '
        'plex updated=%d covers=%d comments=%d comments_cleaned=%d comments_skipped=%d skipped=%d errors=%d' % (
            len(nav_result['renamed']), len(nav_result['covers']), len(nav_result['comments']),
            len(nav_result['comments_cleaned']), nav_result['comments_skipped'],
            len(nav_result['skipped']), len(nav_result['errors']),
            len(plex_result['updated']), len(plex_result['covers']), len(plex_result['comments']),
            len(plex_result['comments_cleaned']), plex_result['comments_skipped'],
            len(plex_result['skipped']), len(plex_result['errors'])))
    return 0 if not (nav_result['errors'] or plex_result['errors']) else 1


if __name__ == '__main__':
    sys.exit(main())
