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
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_DIR = '/opt/navidrome-plex'
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

CONFIG_PATH = Path(PLUGIN_DIR) / 'account-config.json'
PRESENTED_SIGNATURE = '- Presented by MusicOps'
COVER_DIR = Path(PLUGIN_DIR) / 'chart-covers'
COVER_VERSION = 3
STATE_PATH = Path(PLUGIN_DIR) / 'state/chart-pin-state.json'
ARCHIVE_STATE_NAME = 'chart-monthly-archive.json'
SHANGHAI_TZ = timezone(timedelta(hours=8))
ARCHIVE_SUFFIX_RE = re.compile(r'\(\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*\)\s*$')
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


def shanghai_now(now=None):
    if now is None:
        return datetime.now(SHANGHAI_TZ)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, SHANGHAI_TZ)
    if getattr(now, 'tzinfo', None) is None:
        return now.replace(tzinfo=SHANGHAI_TZ)
    return now.astimezone(SHANGHAI_TZ)


def current_month(now=None):
    """按 Asia/Shanghai 自然月返回 YYYY-MM。"""
    dt = shanghai_now(now)
    return '%04d-%02d' % (dt.year, dt.month)


def month_label(month):
    text = str(month or '').strip()
    match = re.fullmatch(r'(\d{4})-(\d{1,2})', text)
    if not match:
        raise ValueError('month must be YYYY-MM: %r' % (month,))
    year, mon = int(match.group(1)), int(match.group(2))
    if not 1 <= mon <= 12:
        raise ValueError('month out of range: %r' % (month,))
    return '%d年%d月' % (year, mon)


def archive_playlist_name(base_name, month):
    """归档歌单正式命名：<正式榜名>（YYYY年M月），不带置顶 # 前缀。"""
    base = re.sub(r'^[#!•·]+\s*', '', str(base_name or '').strip()).strip()
    return '%s（%s）' % (base, month_label(month))


def archived_target_for_name(name):
    """识别历史月度归档榜名称，返回 (target, 'YYYY-MM')；不匹配活跃榜。"""
    key = norm_name(name)
    match = ARCHIVE_SUFFIX_RE.search(key)
    if not match:
        return None, None
    month = '%04d-%02d' % (int(match.group(1)), int(match.group(2)))
    try:
        month_label(month)
    except ValueError:
        return None, None
    base_key = key[:match.start()].strip()
    if not base_key:
        return None, None
    for target in TARGETS:
        if base_key in (norm_name(target['new_name']), norm_name(target['plex_name'])):
            return target, month
        if any(base_key == norm_name(alias) for alias in target['aliases']):
            return target, month
    return None, None


def is_archived_chart_name(name):
    return archived_target_for_name(name)[0] is not None


ARCHIVE_PLEX_SORT_PREFIX = 'zzz_archive_'
ARCHIVE_NAV_SINK_TIMESTAMP = '2000-01-01 00:00:00.000000000+00:00'


def archive_plex_sort(month, base_name=''):
    """Stable ASCII tail sort key; display title stays the clean archive name."""
    month = re.sub(r'[^0-9A-Za-z-]+', '_', str(month or '').strip()) or 'unknown'
    slug = re.sub(r'[^0-9A-Za-z]+', '_', str(base_name or '')).strip('_')[:48]
    if not slug:
        slug = hashlib.md5(str(base_name or '').encode('utf-8')).hexdigest()[:8]
    return ARCHIVE_PLEX_SORT_PREFIX + month + '_' + slug


def nav_sink_archive(cfg, playlist_id, expected_name=None):
    """Move a Navidrome archive playlist to the end by stripping # and setting
    an ancient updated_at while keeping the clean visible name."""
    db_path = str((cfg or {}).get('nav_db') or '')
    if not db_path or not Path(db_path).exists():
        return False
    last_error = None
    for attempt in range(5):
        con = None
        try:
            con = sqlite3.connect(db_path, timeout=15)
            con.execute('PRAGMA busy_timeout=15000')
            cur = con.execute('SELECT name,updated_at FROM playlist WHERE id=?', (playlist_id,)).fetchone()
            if not cur:
                return False
            cur_name, cur_updated = cur[0] or '', cur[1] or ''
            if cur_updated == ARCHIVE_NAV_SINK_TIMESTAMP and (not expected_name or cur_name == expected_name):
                return True
            if expected_name:
                con.execute('UPDATE playlist SET name=?, updated_at=? WHERE id=?', (expected_name, ARCHIVE_NAV_SINK_TIMESTAMP, playlist_id))
            else:
                con.execute('UPDATE playlist SET updated_at=? WHERE id=?', (ARCHIVE_NAV_SINK_TIMESTAMP, playlist_id))
            changed = con.total_changes
            con.commit()
            return changed > 0
        except sqlite3.OperationalError as error:
            last_error = error
            try:
                if con is not None:
                    con.rollback()
            except Exception:
                pass
            time.sleep(0.2 * (attempt + 1))
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass
    if last_error is not None:
        log('navidrome archive sink warning %s: %s' % (playlist_id, str(last_error)[:100]))
    return False


def target_base_name(target):
    return target['plex_name'] if isinstance(target, dict) else str(target or '')


def monthly_state_path(cfg=None):
    if isinstance(cfg, dict):
        base = _state_dir(cfg)
    elif cfg is None:
        base = STATE_PATH.parent
    else:
        path = Path(cfg)
        if path.suffix == '.json':
            return path
        base = path
    return Path(base) / ARCHIVE_STATE_NAME


def load_monthly_state(cfg=None):
    data = load_json(monthly_state_path(cfg), {})
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get('charts'), dict):
        data['charts'] = {}
    data['timezone'] = 'Asia/Shanghai'
    return data


def chart_month_state(state, chart_key, now=None):
    charts = state.setdefault('charts', {})
    entry = charts.get(chart_key)
    if not isinstance(entry, dict):
        entry = {}
        charts[chart_key] = entry
    if not isinstance(entry.get('archives'), dict):
        entry['archives'] = {}
    if not entry.get('active_month'):
        entry['active_month'] = current_month(now)
    entry['month'] = entry['active_month']
    return entry


def save_monthly_state(cfg, state, *, changed_keys=None):
    """Merge only the caller's charts under a separate, stable lock inode."""
    import fcntl
    path = monthly_state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    charts = state.get('charts', {})
    keys = charts.keys() if changed_keys is None else changed_keys
    with path.with_suffix('.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Never replace unreadable state with an empty snapshot.
        try:
            latest = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            latest = {}
        latest.setdefault('charts', {}).update({key: charts[key] for key in keys})
        latest['timezone'] = 'Asia/Shanghai'
        latest['updated_at'] = int(time.time())
        latest['active_month'] = max(latest.get('active_month') or '',
                                     state.get('active_month') or current_month())
        save_json_atomic(path, latest)


_TMP_SUFFIX = re.compile(r' \[(sync-tmp|tmp)-(\d{1,20})\]\s*$')


def stale_tmp_playlist(title, cutoff_ns):
    match = _TMP_SUFFIX.search(title or '')
    if not match:
        return False
    kind, digits = match.groups()
    return int(digits) < (cutoff_ns if kind == 'sync-tmp' else cutoff_ns // 10**9)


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
    name = (row or {}).get('name') or ''
    return (pid in {str(x) for x in managed_nav_ids}
            or target_for_name(name) is not None
            or is_archived_chart_name(name))


def plex_playlist_is_managed(item, managed_plex_ids=()):
    rid = str((item or {}).get('ratingKey') or '')
    title = (item or {}).get('title') or ''
    return (rid in {str(x) for x in managed_plex_ids}
            or target_for_name(title) is not None
            or is_archived_chart_name(title))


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


NAV_LOGIN_RETRY_SECONDS = 600.0
NAV_LIST_RETRY_SECONDS = 600.0
NAV_REQUEST_TIMEOUT = 30.0
NAV_RETRY_BASE_DELAY = 3.0
NAV_RETRY_MAX_DELAY = 15.0


def _nav_retry_delay(attempt):
    return min(NAV_RETRY_MAX_DELAY, NAV_RETRY_BASE_DELAY * (attempt + 1))


def _nav_retryable_error(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 425, 429) or error.code >= 500
    return isinstance(error, (TimeoutError, OSError, urllib.error.URLError))


def nav_login(cfg):
    username, password = nav_admin_credentials(cfg)
    body = json.dumps({'username': username, 'password': password}).encode()
    deadline = time.monotonic() + NAV_LOGIN_RETRY_SECONDS
    last_error = None
    attempt = 0
    while True:
        remaining = deadline - time.monotonic()
        if attempt > 0 and remaining <= 0:
            break
        timeout = NAV_REQUEST_TIMEOUT if remaining <= 0 else max(1.0, min(NAV_REQUEST_TIMEOUT, remaining))
        try:
            request = urllib.request.Request(NAV_URL + '/auth/login', data=body,
                                             headers={'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            token = payload.get('token')
            if token:
                return token
            last_error = RuntimeError('Navidrome login returned no token')
        except Exception as error:
            last_error = error
            if not _nav_retryable_error(error):
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        delay = min(_nav_retry_delay(attempt), remaining)
        if delay > 0:
            time.sleep(delay)
        attempt += 1
    raise last_error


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
    deadline = time.monotonic() + NAV_LIST_RETRY_SECONDS
    status, body = 0, b''
    attempt = 0
    while True:
        remaining = deadline - time.monotonic()
        timeout = NAV_REQUEST_TIMEOUT if remaining <= 0 else max(1.0, min(NAV_REQUEST_TIMEOUT, remaining))
        status, body = nav_request(token, 'GET', '/api/playlist?_sort=name&_order=ASC&_start=0&_end=1000', timeout=timeout)
        if status == 200:
            break
        if status not in (0, 408, 425, 429) and status < 500:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        delay = min(_nav_retry_delay(attempt), remaining)
        if delay > 0:
            time.sleep(delay)
        attempt += 1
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


def _nav_playlist_client(cfg, owner='madun'):
    from daily import Client, accounts
    creds = {name: password for _, name, password in accounts(cfg)}
    username = owner if owner in creds else 'madun'
    password = creds.get(username)
    if not password:
        username, password = nav_admin_credentials(cfg)
    return Client(cfg.get('nav_url', NAV_URL), username, password, timeout=30, read_attempts=1)


def archive_navidrome_chart(cfg, base_name, month, song_ids, comment='', cover_path=None):
    """幂等归档 Navidrome 活跃榜为 <正式榜名>（YYYY年M月）；已存在则原样保留。"""
    expected = archive_playlist_name(base_name, month)
    ids = [str(x) for x in (song_ids or []) if x]
    if not ids:
        return {'action': 'skip_empty', 'name': expected}
    rows = []
    try:
        token = nav_login(cfg)
        rows = nav_list_playlists(token)
    except Exception as error:
        log('archive navidrome list warning: %s' % str(error)[:120])
    for row in rows:
        if norm_name(row.get('name') or '') == norm_name(expected):
            nav_sink_archive(cfg, row.get('id'), expected)
            return {'action': 'existing', 'playlist_id': row.get('id'), 'name': expected}
    try:
        client = _nav_playlist_client(cfg)
        if not rows:
            try:
                listed = client.call('getPlaylists').get('playlists', {}).get('playlist', [])
                for row in listed:
                    if norm_name(row.get('name') or '') == norm_name(expected):
                        nav_sink_archive(cfg, row.get('id'), expected)
                        return {'action': 'existing', 'playlist_id': row.get('id'), 'name': expected}
            except Exception:
                pass
        created = client.call('createPlaylist', name=expected, songId=ids, public='true')
        pid = (created.get('playlist') or {}).get('id')
        if not pid:
            return {'action': 'error', 'error': 'Navidrome createPlaylist returned no id', 'name': expected}
        try:
            client.call('updatePlaylist', playlistId=pid, public='true')
        except Exception:
            pass
        try:
            client.call('updatePlaylist', playlistId=pid,
                        comment=apply_presented_signature(comment))
        except Exception as error:
            log('archive navidrome comment warning %s: %s' % (pid, str(error)[:100]))
        if cover_path and Path(cover_path).exists():
            try:
                token = nav_login(cfg)
                status, text = nav_upload_cover(token, pid, cover_path)
                if status != 200:
                    log('archive navidrome cover %s HTTP %s %s' % (pid, status, text[:80]))
            except Exception as error:
                log('archive navidrome cover warning %s: %s' % (pid, str(error)[:100]))
        nav_sink_archive(cfg, pid, expected)
        return {'action': 'created', 'playlist_id': pid, 'name': expected}
    except Exception as error:
        return {'action': 'error', 'error': '%s: %s' % (type(error).__name__, str(error)[:120]),
                'name': expected}


def pin_navidrome(cfg, covers, state):
    result = {'renamed': [], 'archived_unpinned': [], 'archived_sunk': [], 'covers': [], 'comments': [], 'comments_cleaned': [],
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
        archived_target, archived_month = archived_target_for_name(name)
        if managed_ids is not None and pid not in managed_ids and not archived_target:
            continue
        if archived_target:
            # 历史月度归档榜：绝不重新置顶；去掉 # 前缀/纠正名称，并把 updated_at
            # 沉到底部，使其在歌单列表中稳定排在所有主榜与普通歌单之后。
            expected = archive_playlist_name(archived_target['plex_name'], archived_month)
            if name != expected:
                try:
                    nav_rename(cfg, pid, row.get('owner') or '', expected)
                    result.setdefault('archived_unpinned', []).append((pid, name, expected))
                    log('navidrome unpinned archive %s: %s -> %s' % (pid, name, expected))
                except Exception as error:
                    result['errors'].append('archive rename %s failed: %s: %s' % (
                        pid, type(error).__name__, str(error)[:120]))
                    log('navidrome ERROR %s' % result['errors'][-1])
                    continue
            if nav_sink_archive(cfg, pid, expected):
                result.setdefault('archived_sunk', []).append((pid, expected))
            elif cfg.get('nav_db') and Path(str(cfg.get('nav_db'))).exists():
                result['errors'].append('archive sink %s failed' % pid)
                log('navidrome ERROR %s' % result['errors'][-1])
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
        archived_target, archived_month = archived_target_for_name(title)
        items.append({
            'ratingKey': str(node.attrib['ratingKey']), 'title': title,
            'summary': node.attrib.get('summary') or '',
            'titleSort': node.attrib.get('titleSort') or '',
            'leafCount': node.attrib.get('leafCount') or '0',
            'thumb': node.attrib.get('thumb') or '',
            'target': target_for_name(title),
            'archived_target': archived_target,
            'archived_month': archived_month,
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


def _plex_xml_root(token, path, method='GET'):
    status, body = plex_request(token, method, path, timeout=25)
    if status not in (200, 201) or not body.strip():
        return None
    try:
        return ET.fromstring(body)
    except Exception:
        return None


def plex_machine_identifier(token):
    root = _plex_xml_root(token, '/identity')
    return root.attrib.get('machineIdentifier') if root is not None else ''


def plex_item_ids(token, rid):
    root = _plex_xml_root(token, '/playlists/%s/items' % rid)
    if root is None:
        return []
    return [str(node.attrib.get('ratingKey')) for node in list(root) if node.attrib.get('ratingKey')]


def plex_create_playlist(token, machine, title, keys):
    """在 Plex 创建音频歌单并分批追加曲目，返回新 ratingKey。"""
    keys = [str(k) for k in keys if k]
    if not keys or not machine:
        return ''
    def uri(batch):
        return ('server://' + machine + '/com.plexapp.plugins.library/library/metadata/' + ','.join(batch))
    status, body = plex_request(
        token, 'POST', '/playlists?type=audio&smart=0&title=' + urllib.parse.quote(title)
        + '&uri=' + urllib.parse.quote(uri(keys[:100]), safe=''), timeout=25)
    rid = ''
    if status in (200, 201) and body.strip():
        try:
            root = ET.fromstring(body)
            for child in list(root):
                if child.attrib.get('ratingKey'):
                    rid = str(child.attrib['ratingKey'])
                    break
        except Exception:
            rid = ''
    if not rid:
        raise RuntimeError('plex create playlist HTTP %s' % status)
    for start in range(100, len(keys), 100):
        put_status, put_body = plex_request(
            token, 'PUT', '/playlists/%s/items?uri=%s' % (
                rid, urllib.parse.quote(uri(keys[start:start + 100]), safe='')), timeout=25)
        if put_status not in (200, 201):
            try:
                plex_request(token, 'DELETE', '/playlists/' + str(rid), timeout=20)
            except Exception:
                pass
            raise RuntimeError('plex append HTTP %s' % put_status)
    return rid


def _plex_set_title_and_sort(token, rid, title, title_sort):
    params = urllib.parse.urlencode({
        'title': title, 'titleSort': title_sort,
        'title.locked': '1', 'titleSort.locked': '1',
    })
    status, body = plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, params), timeout=20)
    if status not in (200, 201):
        raise RuntimeError('plex titleSort HTTP %s %s' % (status, body[:80].decode('utf-8', 'replace')))


def archive_plex_chart(cfg, base_name, month, cover_path=None):
    """在全部 Plex 账号/镜像副本中幂等归档活跃榜；已存在则跳过，归档不置顶但保留封面/署名。"""
    expected = archive_playlist_name(base_name, month)
    owner_token, tokens, plex_db = load_plex_config(cfg)
    summary = {'created': [], 'existing': [], 'skipped': [], 'errors': []}
    for label, token in tokens:
        try:
            items = plex_all_playlists(token)
            if any(norm_name(it['title']) == norm_name(expected) for it in items):
                summary['existing'].append((label, expected))
                continue
            sources = [it for it in items if it.get('target')
                       and norm_name(it['target']['plex_name']) == norm_name(base_name)]
            source = None
            keys = []
            for candidate in sources:
                candidate_keys = plex_item_ids(token, candidate['ratingKey'])
                if candidate_keys:
                    source, keys = candidate, candidate_keys
                    break
            if not source or not keys:
                summary['skipped'].append((label, expected))
                continue
            machine = plex_machine_identifier(token)
            if not machine:
                summary['errors'].append('%s: Plex identity unavailable' % label)
                continue
            rid = plex_create_playlist(token, machine, expected, keys)
            _plex_set_title_and_sort(token, rid, expected, archive_plex_sort(month, base_name))
            params = urllib.parse.urlencode({'summary': apply_presented_signature(''),
                                             'summary.locked': '1'})
            plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, params), timeout=20)
            if cover_path and Path(cover_path).exists():
                up_status, up_body = plex_upload_poster(token, rid, cover_path)
                photos = plex_posters(token, rid)
                new_keys = [p.get('key') for p in photos if plex_is_custom_poster(p, rid)]
                photo, _ = plex_select_lock_poster(token, rid, photos, new_keys[0] if new_keys else None)
                if up_status not in (200, 201) and not photo:
                    summary['errors'].append('%s cover HTTP %s %s' % (
                        label, up_status, up_body[:60].decode('utf-8', 'replace')))
            summary['created'].append((label, rid, expected))
        except Exception as error:
            summary['errors'].append('%s: %s: %s' % (label, type(error).__name__, str(error)[:100]))
    return summary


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
    result = {'updated': [], 'archived_unpinned': [], 'covers': [], 'comments': [], 'comments_cleaned': [],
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
    archived_items = {rid: item for rid, item in all_playlists.items()
                      if item.get('archived_target') and not item.get('target')}

    def _unpin_archive(rid, item):
        target = item['archived_target']
        month = item.get('archived_month') or current_month()
        expected = archive_playlist_name(target['plex_name'], month)
        tail_sort = archive_plex_sort(month, target['plex_name'])
        title_sort = item.get('titleSort') or ''
        if item.get('title') == expected and title_sort == tail_sort:
            return 'skipped', None
        try:
            status, row = plex_update_title_tsort(plex_db, rid, item['token'], expected, tail_sort)
            if row.get('title') != expected or row.get('title_sort') != tail_sort:
                return 'error', 'plex archive %s sink failed status=%s row=%s' % (rid, status, row)
            return 'unpinned', (rid, item.get('title') or '', expected, tail_sort)
        except Exception as error:
            return 'error', 'plex archive %s sink failed: %s: %s' % (
                rid, type(error).__name__, str(error)[:100])

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures = {
            pool.submit(_unpin_archive, rid, item): rid
            for rid, item in sorted(archived_items.items(), key=lambda kv: int(kv[0]))
        }
        for future in concurrent.futures.as_completed(futures):
            outcome, payload = future.result()
            if outcome == 'error':
                result['errors'].append(payload)
                log('plex ERROR %s' % payload)
            elif outcome == 'unpinned':
                result['archived_unpinned'].append(payload)
    log('plex archived unpinned=%d skipped=%d errors=%d' % (
        len(result['archived_unpinned']), len(archived_items) - len(result['archived_unpinned']),
        sum(1 for e in result['errors'] if 'plex archive' in e)))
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
