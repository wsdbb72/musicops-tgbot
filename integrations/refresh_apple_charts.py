#!/usr/bin/env python3
"""Apple Music 4 个排行榜 -> Navidrome 公共歌单 + Plex 多用户镜像（幂等）。

特性：
- 拉取 Apple Marketing Tools 新域名榜单（us/jp songs & albums），只在内存匹配，不长期占用 integration.lock。
- 以 catalog-map 投影索引（Nav 曲目 id <-> Plex ratingKey）做归一化匹配，避免误匹配与重复曲目。
- Navidrome 侧更新/创建 public 歌单（owner=madun，与网易云热歌榜一致），Plex 侧为所有绑定用户镜像。
- 完成后默认触发 pin_chart_playlists.py，为全部 5 个排行榜恢复置顶 titleSort 与自定义封面。
"""
import concurrent.futures
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

PLUGIN_DIR = '/opt/navidrome-plex'
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

CONFIG_PATH = Path(PLUGIN_DIR) / 'account-config.json'
STATE_PATH = Path(PLUGIN_DIR) / 'state/apple-charts-state.json'
LOCK_PATH = Path(PLUGIN_DIR) / 'state/apple-charts.lock'
PIN_SCRIPT = Path(PLUGIN_DIR) / 'pin_chart_playlists.py'
NAV_URL = 'http://127.0.0.1:4533'
PLEX_URL = 'http://127.0.0.1:32400'
OWNER = 'madun'
APPLE_API = 'https://rss.marketingtools.apple.com/api/v2/%s/music/most-played/50/%s.json'
USER_AGENT = 'MusicOps-Charts/1.0 (+pin-chart-playlists)'
PLEX_BATCH = 100
CHART_MIN_MATCH = 10
FULL_CHART_ENTRIES = 20  # Apple 正式榜单 50 条；仅在完整榜单时启用绝对命中阈值保护

CHARTS = [
    {'key': 'us_songs', 'name': '# Apple Music 美区热门歌曲', 'plex_name': 'Apple Music 美区热门歌曲',
     'region': 'us', 'kind': 'songs',
     'aliases': ('Apple Music 美区热门歌曲', 'Apple Music 美区热歌榜',
                 '02 · Apple Music 美区热歌榜', '02 · Apple Music 美区热门歌曲',
                 'Apple Music 热门歌曲所属专辑榜 · US · 每日', 'Apple Music 热门歌曲所属专辑榜 US')},
    {'key': 'jp_songs', 'name': '# Apple Music 日区热门歌曲', 'plex_name': 'Apple Music 日区热门歌曲',
     'region': 'jp', 'kind': 'songs',
     'aliases': ('Apple Music 日区热门歌曲', 'Apple Music 日区热歌榜',
                 '03 · Apple Music 日区热歌榜', '03 · Apple Music 日区热门歌曲',
                 'Apple Music 热门歌曲所属专辑榜 · JP · 每日', 'Apple Music 热门歌曲所属专辑榜 JP')},
    {'key': 'us_albums', 'name': '# Apple Music 美区热门专辑', 'plex_name': 'Apple Music 美区热门专辑',
     'region': 'us', 'kind': 'albums',
     'aliases': ('Apple Music 美区热门专辑', '04 · Apple Music 美区热门专辑',
                 'Apple Music 排行榜 · US · 每日', 'Apple Music 排行榜 US')},
    {'key': 'jp_albums', 'name': '# Apple Music 日区热门专辑', 'plex_name': 'Apple Music 日区热门专辑',
     'region': 'jp', 'kind': 'albums',
     'aliases': ('Apple Music 日区热门专辑', '05 · Apple Music 日区热门专辑',
                 'Apple Music 排行榜 · JP · 每日', 'Apple Music 排行榜 JP')},
]
CHART_BY_KEY = {chart['key']: chart for chart in CHARTS}


def playlist_key(value):
    text = unicodedata.normalize('NFKC', str(value or '')).strip().casefold()
    text = re.sub(r'^[#!•·]+\s*', '', text)
    text = re.sub(r'^\d{1,2}\s*[·.\-–—]\s*', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def chart_for_playlist_name(name):
    key = playlist_key(name)
    for chart in CHARTS:
        if key in (playlist_key(chart['name']), playlist_key(chart['plex_name'])):
            return chart
        if any(key == playlist_key(alias) for alias in chart['aliases']):
            return chart
    return None

def log(message):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), message, flush=True)


# ───────────────────────────── 归一化与匹配 ─────────────────────────────

_BRACKET_RE = re.compile(r'[\(\[\{（【〔〈].*?[\)\]\}）】〕〉]')
_VERSION_SUFFIX_RE = re.compile(
    r'\s*[-–—]\s*(?:single|ep|album|deluxe(?:\s+edition)?|remaster(?:ed)?|'
    r'radio\s*edit|edit|version|mono|stereo|explicit|clean|bonus\s*track)\b.*$')
_VERSION_WORD_RE = re.compile(
    r'(?<![a-z0-9])(?:single|ep|album\s+version|deluxe(?:\s+edition)?|'
    r'remaster(?:ed)?|radio\s*edit|edit|version|mono|stereo|explicit|clean|'
    r'live|acoustic|instrumental|demo|bonus\s*track)(?![a-z0-9])', re.IGNORECASE)

# 常见日文/罗马音艺人别名组（两侧均经 norm 归一化）；用于提升跨语言歌手匹配命中率。
_ARTIST_ALIAS_PAIRS = (
    ('米津玄師', 'Kenshi Yonezu'), ('米津玄師', 'Yonezu Kenshi'),
    ('あいみょん', 'Aimyon'), ('藤井風', 'Fujii Kaze'),
    ('宇多田ヒカル', 'Hikaru Utada'), ('宇多田ヒカル', 'Utada Hikaru'),
    ('椎名林檎', 'Sheena Ringo'), ('優里', 'Yuuri'),
    ('ヨルシカ', 'Yorushika'), ('ずっと真夜中でいいのに。', 'ZUTOMAYO'),
    ('Official髭男dism', 'Official HIGE DANdism'), ('Official髭男dism', 'Official Higedandism'),
    ('back number', 'backnumber'), ('King Gnu', 'KingGnu'),
    ('SEKAI NO OWARI', 'Sekai no Owari'), ('サカナクション', 'Sakanaction'),
    ('星野源', 'Gen Hoshino'), ('中島美嘉', 'Mika Nakashima'),
    ('福山雅治', 'Masaharu Fukuyama'), ('松任谷由実', 'Yumi Matsutoya'),
    ('坂本龍一', 'Ryuichi Sakamoto'), ('Ado', 'Ado'),
    ('YOASOBI', 'YOASOBI'), ('Vaundy', 'Vaundy'),
    ('Mrs. GREEN APPLE', 'Mrs GREEN APPLE'), ('RADWIMPS', 'Radwimps'),
    ('DAOKO', 'Daoko'), ('Aimer', 'Aimer'),
)

def _kana_fold(text):
    out = []
    for ch in str(text or ''):
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        elif ch == 'ヶ':
            out.append('け')
        else:
            out.append(ch)
    return ''.join(out)


def norm(value, strip_suffix=True):
    text = unicodedata.normalize('NFKC', str(value or '')).lower()
    text = text.replace('&', ' and ').replace('×', ' x ').replace('✕', ' x ')
    text = _BRACKET_RE.sub(' ', text)
    if strip_suffix:
        text = _VERSION_SUFFIX_RE.sub(' ', text)
        text = re.sub(r'\s+(?:feat\.?|ft\.?|featuring|with)\s+.*$', ' ', text)
    return re.sub(r'[^\w\u3040-\u30ff\u4e00-\u9fff]+', '', text)


def norm_loose(value):
    """更宽松的标题/专辑归一化：去括号、常见版本词、连接符差异，用于补充匹配。"""
    text = unicodedata.normalize('NFKC', str(value or '')).lower()
    text = text.replace('&', ' and ').replace('×', ' x ').replace('✕', ' x ')
    text = _BRACKET_RE.sub(' ', text)
    text = re.sub(r'\s+(?:feat\.?|ft\.?|featuring|with)\s+.*$', ' ', text)
    text = _VERSION_WORD_RE.sub(' ', text)
    return re.sub(r'[^\w\u3040-\u30ff\u4e00-\u9fff]+', '', text)


def _title_lookup_keys(value):
    keys = []
    for fn in (norm, norm_loose):
        key = fn(value)
        for variant in (key, _kana_fold(key)):
            if variant and variant not in keys:
                keys.append(variant)
    return keys


def _build_artist_alias_map():
    parent = {}
    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    for left, right in _ARTIST_ALIAS_PAIRS:
        a, b = norm(left), norm(right)
        if a and b:
            union(a, b)
    groups = defaultdict(set)
    for key in list(parent) + list(parent.values()):
        root = find(key)
        groups[root].add(key)
    return {key: groups[find(key)] for key in list(parent) + list(parent.values()) if key}


_ARTIST_ALIAS_MAP = _build_artist_alias_map()


def _artist_variants(token):
    variants = {token}
    if token.startswith('the') and len(token) > 4:
        variants.add(token[3:])
    for alias in list(variants):
        variants.update(_ARTIST_ALIAS_MAP.get(alias, ()))
    # 常见全角/符号差异已由 norm 归一；额外允许 remove 'and'/'the' 粘连。
    for item in list(variants):
        if len(item) > 5 and item.startswith('the'):
            variants.add(item[3:])
    return variants


def artist_tokens(value):
    text = unicodedata.normalize('NFKC', str(value or '')).lower()
    text = _BRACKET_RE.sub(' ', text)
    parts = re.split(
        r'\s*(?:,|，|&|＆|/|／|、|;|；|・|×|✕|＋|\+|｜|\||:|：|'
        r'\bx\b|\bwith\b|\band\b|\bvs\.?\b|'
        r'\bfeat\.?\b|\bft\.?\b|\bfeaturing\b)\s*',
        text,
    )
    tokens = set()
    for part in parts:
        cleaned = re.sub(r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$', ' ', part)
        token = norm(cleaned, strip_suffix=False)
        if token:
            tokens.add(token)
    return tokens


def _artists_match(want_tokens, have_tokens):
    if not want_tokens or not have_tokens:
        return True
    want_all, have_all = set(), set()
    for token in want_tokens:
        want_all.update(_artist_variants(token))
    for token in have_tokens:
        have_all.update(_artist_variants(token))
    if want_all & have_all:
        return True
    # 只允许足够长的整词包含（如 "fujii kaze" / "fujiikazeyonezu"），
    # 禁止短子串误命中（如 "lang" 命中 "ella langley" → case/lang/veirs）。
    for want in want_all:
        if len(want) < 5:
            continue
        for have in have_all:
            if len(have) < 5:
                continue
            shorter, longer = (want, have) if len(want) <= len(have) else (have, want)
            if shorter in longer and len(shorter) * 10 >= len(longer) * 6:
                return True
    return False


def _track_identity(track):
    return str(track.get('guid') or '') or ('nav:' + str(track.get('nav') or ''))


def merge_live_nav_projection(projection, nav_db):
    """Overlay read-only Navidrome rows onto catalog-map projection.

    Newly ingested tracks that have not reached catalog-map.json yet are still
    matched and written back to Navidrome; Plex-only keys remain untouched so
    callers can keep mirroring the subset Plex already knows."""
    projection = projection or {}
    base_nav = projection.get('nav_tracks') or {}
    base_items = projection.get('items') or {}
    live = _load_nav_live_projection(nav_db)
    live_nav = live.get('nav_tracks') or {}
    if not live_nav:
        return projection
    nav_tracks = dict(base_nav)
    items = dict(base_items)
    added = 0
    for nav_id, key in live_nav.items():
        if nav_tracks.get(nav_id):
            continue
        nav_tracks[nav_id] = key
        items[key] = live['items'][key]
        added += 1
    if not added:
        return projection
    return dict(projection, nav_tracks=nav_tracks, items=items)


def _load_nav_live_projection(nav_db):
    if not nav_db or not Path(nav_db).exists():
        return {'nav_tracks': {}, 'items': {}}
    try:
        import sqlite3
        db = sqlite3.connect('file:' + str(nav_db) + '?mode=ro', uri=True, timeout=5)
        try:
            rows = db.execute(
                'SELECT id,title,artist,album,album_artist,compilation,duration '
                'FROM media_file WHERE missing=0 ORDER BY rowid DESC LIMIT 3000').fetchall()
        finally:
            db.close()
    except Exception:
        return {'nav_tracks': {}, 'items': {}}
    projection = {'nav_tracks': {}, 'items': {}}
    for sid, title, artist, album, album_artist, compilation, duration in rows:
        if not title:
            continue
        key = 'nav:' + str(sid)
        projection['nav_tracks'][str(sid)] = key
        projection['items'][key] = {
            'title': title, 'artist': artist or album_artist or '',
            'album': album or '', 'duration': duration or 0,
            'guid': key, 'compilation': compilation or 0,
        }
    return projection


def build_catalog_index(projection):
    """从 catalog-map.json 构建按标题/专辑分组的可匹配曲目列表。"""
    nav_tracks = projection.get('nav_tracks') or {}
    items = projection.get('items') or {}
    tracks = []
    by_title = defaultdict(list)
    by_title_fuzzy = defaultdict(list)
    by_album = defaultdict(list)
    by_album_fuzzy = defaultdict(list)
    for nav_id, plex_id in nav_tracks.items():
        info = items.get(str(plex_id))
        if not isinstance(info, dict):
            continue
        track = {
            'nav': str(nav_id), 'plex': str(plex_id),
            'title': str(info.get('title') or ''), 'artist': str(info.get('artist') or ''),
            'album': str(info.get('album') or ''),
            'duration': info.get('duration') or 0,
            'guid': str(info.get('guid') or ('key:' + str(plex_id))),
        }
        tracks.append(track)
        exact_key = norm(track['title'])
        if exact_key:
            by_title[exact_key].append(track)
        for key in _title_lookup_keys(track['title']):
            by_title_fuzzy[key].append(track)
        for key in _title_lookup_keys(track['album']):
            by_album_fuzzy[key].append(track)
        if norm(track['album']):
            by_album[norm(track['album'])].append(track)
    return {'tracks': tracks, 'by_title': by_title, 'by_title_fuzzy': by_title_fuzzy,
            'by_album': by_album, 'by_album_fuzzy': by_album_fuzzy,
            'nav_tracks': nav_tracks, 'items': items}


def _text_contains_allow(needle, key, min_len=4, ratio=0.6):
    """允许前缀扩展（Echo -> Echoes Deluxe）或足够长的近似包含，拒绝短子串错配。

    例如 HANA 不该命中 Los Thuthanaka；Star 不该命中 RAPSTAR 2026 RAPSTAR CAMP。
    """
    if not needle or not key or needle == key:
        return False
    short, long_ = (needle, key) if len(needle) <= len(key) else (key, needle)
    if len(short) < min_len:
        return False
    if key.startswith(needle) or needle.startswith(key):
        return True
    return len(short) >= 6 and len(short) >= len(long_) * ratio


def _title_candidate_tracks(entry_name, index):
    seen, result = set(), []
    fuzzy = index.get('by_title_fuzzy') or index.get('by_title') or {}
    for key in _title_lookup_keys(entry_name):
        for track in fuzzy.get(key, []):
            ident = _track_identity(track)
            if ident not in seen:
                seen.add(ident)
                result.append((track, 4))
    if result:
        return result
    needle_keys = [k for k in _title_lookup_keys(entry_name) if len(k) >= 4]
    if not needle_keys:
        return result
    scan = fuzzy if index.get('by_title_fuzzy') is not None else (index.get('by_title') or {})
    for key, tracks in scan.items():
        if len(key) < 4:
            continue
        if not any(_text_contains_allow(q, key) for q in needle_keys):
            continue
        for track in tracks:
            ident = _track_identity(track)
            if ident not in seen:
                seen.add(ident)
                result.append((track, 1))
    return result


def _song_candidates(entry, index, used_guids, album='', duration=None):
    title_key = norm(entry.get('name'))
    title_loose = norm_loose(entry.get('name'))
    artist_key = norm(entry.get('artistName'))
    want_tokens = artist_tokens(entry.get('artistName'))
    want_tokens_all = set()
    for token in want_tokens:
        want_tokens_all.update(_artist_variants(token))
    want_album = norm(album or '')
    want_album_loose = norm_loose(album or '')
    try:
        want_duration = float(duration or 0)
    except (TypeError, ValueError):
        want_duration = 0.0
    scored = []
    for order, (track, title_level) in enumerate(_title_candidate_tracks(entry.get('name'), index)):
        have_tokens = artist_tokens(track['artist'])
        if not _artists_match(want_tokens, have_tokens):
            continue
        if track['guid'] in used_guids:
            continue
        have_tokens_all = set()
        for token in have_tokens:
            have_tokens_all.update(_artist_variants(token))
        track_title = norm(track['title'])
        track_title_loose = norm_loose(track['title'])
        score = 0
        if title_key and track_title == title_key:
            score += 6
        elif title_loose and track_title_loose == title_loose:
            score += 4
        elif title_level:
            score += title_level
        if artist_key and (norm(track['artist']) == artist_key or want_tokens_all & have_tokens_all):
            score += 4
        elif want_tokens_all & have_tokens_all:
            score += 2
        if str(track['title']).strip().casefold() == str(entry.get('name') or '').strip().casefold():
            score += 2
        if want_album:
            track_album = norm(track['album'])
            if track_album == want_album:
                score += 3
            elif want_album_loose and norm_loose(track['album']) == want_album_loose:
                score += 2
            elif track_album and (want_album in track_album or track_album in want_album):
                score += 1
        if want_duration and track.get('duration'):
            try:
                diff = abs(want_duration - float(track['duration']))
                if diff <= 3:
                    score += 2
                elif diff <= 15:
                    score += 1
            except (TypeError, ValueError):
                pass
        scored.append((score, -len(track['title']), -order, track))
    if not scored:
        return None
    scored.sort(key=lambda item: item[:3], reverse=True)
    return scored[0][3]


def match_song_entry(entry, index, used_guids=None, album='', duration=None):
    return _song_candidates(entry, index, used_guids or set(), album=album, duration=duration)


def match_song_entries(entries, index):
    """按榜单顺序匹配歌曲榜；同一 Plex 曲目去重，保留首次（最高排名）出现。"""
    used_guids = set()
    matched = []
    for entry in entries:
        track = _song_candidates(entry, index, used_guids)
        if not track:
            continue
        used_guids.add(track['guid'])
        matched.append(track)
    return matched


def match_album_entries(entries, index):
    """按榜单排名匹配专辑榜（支持专辑名包含匹配、多歌手拆分与 Various Artists 合辑）。"""
    used_guids = set()
    matched = []
    by_album_fuzzy = index.get('by_album_fuzzy')
    if by_album_fuzzy is None:
        by_album_fuzzy = {key: value for key, value in (index.get('by_album') or {}).items()}
    album_keys = list(by_album_fuzzy.keys())
    for entry in entries:
        album_key = norm(entry.get('name'))
        album_loose = norm_loose(entry.get('name'))
        artist_key = norm(entry.get('artistName'))
        want_tokens = artist_tokens(entry.get('artistName'))
        groups = []
        seen_groups = set()
        def add_group(flag, tracks):
            marker = tuple(sorted(_track_identity(t) for t in tracks))
            if not tracks or marker in seen_groups:
                return
            seen_groups.add(marker)
            groups.append((flag, tracks))
        for key in _title_lookup_keys(entry.get('name')):
            if key in (index.get('by_album') or {}):
                add_group(3 if key == album_key else 2, index['by_album'][key])
            if key in by_album_fuzzy:
                add_group(3 if key == album_key else 2, by_album_fuzzy[key])
        if artist_key != 'variousartists' and (len(album_key) >= 4 or len(album_loose) >= 4):
            # 合辑（Various Artists）不做子串放宽，只接受精确专辑名匹配，
            # 避免 "Star" 污染 "RAPSTAR 2026 RAPSTAR CAMP" 等任意合辑。
            needles = [k for k in (album_key, album_loose) if len(k) >= 4]
            for key in album_keys:
                if key == album_key or len(key) < 4:
                    continue
                if any(_text_contains_allow(n, key) for n in needles):
                    add_group(1, by_album_fuzzy[key])
        scored = []
        for exact_flag, tracks in groups:
            if artist_key == 'variousartists' and exact_flag < 2:
                continue
            if artist_key == 'variousartists':
                # 合辑：不限制单曲艺人，保留整张专辑全部曲目作为同一候选。
                clusters = {'': tracks}
            else:
                clusters = defaultdict(list)
                for track in tracks:
                    clusters[track['artist']].append(track)
            for artist, cluster in clusters.items():
                if artist_key != 'variousartists':
                    have_tokens = artist_tokens(artist)
                    if not _artists_match(want_tokens, have_tokens):
                        continue
                score = (6 if exact_flag == 3 else (3 if exact_flag == 2 else 1))
                if norm(artist) == artist_key:
                    score += 3
                elif want_tokens and artist_tokens(artist) & want_tokens:
                    score += 1
                scored.append((score, len(cluster), cluster))
        if not scored:
            continue
        scored.sort(key=lambda item: (-item[0], -item[1]))
        album_tracks = []
        seen_local = set()
        for track in scored[0][2]:
            if track['guid'] in used_guids or track['guid'] in seen_local:
                continue
            seen_local.add(track['guid'])
            album_tracks.append(track)
        if not album_tracks:
            continue
        used_guids.update(seen_local)
        matched.append((entry, album_tracks))
    return matched


def order_album_tracks(plex_db, albums):
    """用 Plex metadata_items 的 track index 为每张专辑内部排序；失败时保持原顺序。"""
    plex_ids = sorted({int(t['plex']) for _, tracks in albums for t in tracks if str(t['plex']).isdigit()})
    order = {}
    if plex_ids:
        try:
            db = sqlite3.connect('file:' + plex_db + '?mode=ro', uri=True, timeout=5)
            try:
                db.create_collation('icu_root', lambda a, b: (a > b) - (a < b))
            except Exception:
                pass
            for start in range(0, len(plex_ids), 400):
                chunk = plex_ids[start:start + 400]
                placeholders = ','.join('?' for _ in chunk)
                rows = db.execute(
                    'SELECT id,parent_id,"index" FROM metadata_items WHERE id IN (%s)' % placeholders, chunk
                ).fetchall()
                for item_id, parent_id, index_value in rows:
                    try:
                        idx = int(index_value)
                    except (TypeError, ValueError):
                        idx = 10 ** 6
                    order[int(item_id)] = (parent_id or 0, idx, int(item_id))
            db.close()
        except Exception as error:
            log('album track order warning: %s: %s' % (type(error).__name__, str(error)[:100]))
    ordered = []
    for entry, tracks in albums:
        def sort_key(track):
            key = order.get(int(track['plex'])) if str(track['plex']).isdigit() else None
            return key if key is not None else (10 ** 6, 10 ** 6, 0)
        tracks = sorted(tracks, key=sort_key)
        ordered.append((entry, tracks))
    return ordered


# ───────────────────────────── Apple API ─────────────────────────────

def fetch_chart(region, kind, timeout=20, attempts=2):
    url = APPLE_API % (region, kind)
    last_error = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            results = payload.get('feed', {}).get('results')
            if not isinstance(results, list) or not results:
                raise ValueError('empty chart results')
            clean = []
            for row in results:
                if not isinstance(row, dict):
                    continue
                name = str(row.get('name') or '').strip()
                artist = str(row.get('artistName') or '').strip()
                if name and artist:
                    clean.append({'name': name, 'artistName': artist, 'id': row.get('id')})
            if not clean:
                raise ValueError('no usable chart rows')
            return clean, None
        except Exception as error:
            last_error = '%s: %s' % (type(error).__name__, str(error)[:100])
            if attempt + 1 < attempts:
                time.sleep(1.0)
    return [], last_error


def fetch_all_charts():
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(fetch_chart, chart['region'], chart['kind']): chart['key']
            for chart in CHARTS
        }
        for future in concurrent.futures.as_completed(futures):
            key = futures[future]
            try:
                results[key] = future.result()
            except Exception as error:
                results[key] = ([], '%s: %s' % (type(error).__name__, str(error)[:100]))
    return results


# ───────────────────────────── Navidrome ─────────────────────────────

def load_nav_owner(cfg):
    from daily import Client, accounts
    creds = next((user for user in accounts(cfg) if user[1] == OWNER), None)
    if not creds:
        raise RuntimeError('Navidrome owner %s not found' % OWNER)
    return Client(cfg.get('nav_url', NAV_URL), creds[1], creds[2], timeout=60, read_attempts=2)


def nav_existing_ids(cfg, playlist_id):
    try:
        db = sqlite3.connect('file:' + cfg['nav_db'] + '?mode=ro', uri=True, timeout=5)
        try:
            rows = db.execute('SELECT media_file_id FROM playlist_tracks WHERE playlist_id=? ORDER BY id',
                              (playlist_id,)).fetchall()
        finally:
            db.close()
        return [str(row[0]) for row in rows]
    except Exception:
        return None


def merge_unique(latest, previous):
    """兼容旧调用：按顺序合并去重（当前活跃榜已改为严格按当日榜单覆盖，不再使用）。"""
    seen, out = set(), []
    for value in list(latest or []) + list(previous or []):
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def chart_payload_safe(payload):
    """防上游异常抓空/命中暴跌：返回 (safe, matched_entries)。
    失败、空结果或完整榜单命中数低于安全阈值时跳过覆盖，绝不清空原榜。"""
    if not isinstance(payload, dict) or payload.get('error'):
        return False, 0
    nav_ids = [str(x) for x in (payload.get('nav_ids') or []) if x]
    if not nav_ids:
        return False, 0
    try:
        entries = int(payload.get('entries') or 0)
        matched = payload.get('matched_entries')
        matched = int(len(nav_ids) if matched is None else matched)
    except (TypeError, ValueError):
        return False, 0
    if entries >= FULL_CHART_ENTRIES and matched < CHART_MIN_MATCH:
        return False, matched
    return matched > 0, matched


def update_navidrome_charts(cfg, payloads, client, preserve=None):
    """payloads: key -> {'entries':..., 'nav_ids':[...], 'tracks':[...]}. 返回结果列表。
    活跃榜严格按当日 payload 顺序覆盖（掉榜移除），异常/低命中时保留原榜。
    preserve 参数仅为兼容旧调用保留。"""
    preserve = preserve or {}
    results = []
    rows = None
    last_err = None
    for attempt in range(3):
        try:
            rows = client.call('getPlaylists').get('playlists', {}).get('playlist', [])
            break
        except Exception as error:
            last_err = error
            log('navidrome list retry %d/3 ERROR %s: %s' % (
                attempt + 1, type(error).__name__, str(error)[:120]))
            if attempt + 1 < 3:
                time.sleep(2.0 * (2 ** attempt))
    if rows is None:
        # 明确回报错误而非静默返回空：否则调用方会把失败误判成“无需更新”。
        for chart in CHARTS:
            if chart['key'] in payloads:
                results.append({'key': chart['key'], 'name': chart['name'], 'action': 'error',
                                'retryable': True, 'count': 0,
                                'error': 'navidrome getPlaylists failed: %s' % str(last_err)[:120]})
        return results
    existing = {}
    existing_rows = {}
    for row in rows:
        if row.get('owner') != OWNER:
            continue
        chart = chart_for_playlist_name(row.get('name') or '')
        if chart:
            existing.setdefault(chart['key'], []).append(row['id'])
            existing_rows[row['id']] = row
    from pin_chart_playlists import apply_presented_signature

    def ensure_comment(pid, current_comment, force=False):
        if not pid:
            return
        desired = apply_presented_signature(current_comment)
        if not force and desired == current_comment:
            return
        try:
            client.call('updatePlaylist', playlistId=pid, comment=desired)
        except Exception as error:
            log('navidrome comment ERROR %s: %s' % (pid, str(error)[:120]))
    for chart in CHARTS:
        if chart['key'] not in payloads:
            continue
        payload = payloads.get(chart['key']) or {}
        if payload.get('error'):
            results.append({'key': chart['key'], 'name': chart['name'], 'action': 'skip_error',
                            'error': payload['error'], 'count': 0})
            continue
        nav_ids = [str(value) for value in (payload.get('nav_ids') or []) if value]
        pids = existing.get(chart['key']) or []
        pid = pids[0] if pids else None
        current = nav_existing_ids(cfg, pid) if pid else None
        safe, _matched = chart_payload_safe(payload)
        if not safe:
            if pid:
                if current is None:
                    results.append({"key": chart["key"], "name": chart["name"], "action": "error",
                                    "playlist_id": pid, "count": 0, "retryable": True,
                                    "error": "无法读取原歌单，已跳过替换，请稍后重试"})
                    log("navidrome %s ERROR %s" % (chart["name"], results[-1]["error"]))
                    continue
                ensure_comment(pid, (existing_rows.get(pid) or {}).get('comment') or '')
                action = 'kept_empty_guard' if not nav_ids else 'kept_low_match'
                results.append({'key': chart['key'], 'name': chart['name'], 'action': action,
                                'playlist_id': pid, 'count': len(current), 'nav_ids': list(current)})
                log('navidrome %-28s kept (unsafe/empty payload, keep existing)' % chart['name'])
            else:
                results.append({'key': chart['key'], 'name': chart['name'], 'action': 'skip_unsafe',
                                'count': 0, 'nav_ids': []})
                log('navidrome %-28s skip (unsafe/empty payload, no playlist)' % chart['name'])
            continue
        if pid and current is None:
            results.append({"key": chart["key"], "name": chart["name"], "action": "error",
                            "playlist_id": pid, "count": 0, "retryable": True,
                            "error": "无法读取原歌单，已跳过替换，请稍后重试"})
            log("navidrome %s ERROR %s" % (chart["name"], results[-1]["error"]))
            continue
        if pid and current == nav_ids:
            action = 'unchanged'
        else:
            args = {'name': chart['name'], 'public': 'true', 'songId': nav_ids}
            if pid:
                args['playlistId'] = pid
            try:
                result = client.call('createPlaylist', **args)
                new_pid = (result.get('playlist') or {}).get('id') or pid
                if not new_pid:
                    raise RuntimeError('Navidrome createPlaylist returned no id')
                pid = new_pid
                if current is not None or nav_ids:
                    try:
                        client.call('updatePlaylist', playlistId=pid, public='true')
                    except Exception:
                        pass
                action = 'updated' if pids else 'created'
            except Exception as error:
                results.append({'key': chart['key'], 'name': chart['name'], 'action': 'error',
                                'error': '%s: %s' % (type(error).__name__, str(error)[:120]), 'count': len(nav_ids)})
                log('navidrome %s ERROR %s' % (chart['name'], results[-1]['error']))
                continue
        current_comment = (existing_rows.get(pid) or {}).get('comment') or ''
        ensure_comment(pid, current_comment, force=(action != 'unchanged'))
        results.append({'key': chart['key'], 'name': chart['name'], 'action': action,
                        'playlist_id': pid, 'count': len(nav_ids), 'nav_ids': list(nav_ids)})
        log('navidrome %-28s %-9s id=%s tracks=%d' % (chart['name'], action, pid, len(nav_ids)))
    return results


# ───────────────────────────── Plex 镜像 ─────────────────────────────

def plex_request(token, method, path, timeout=25):
    request = urllib.request.Request(PLEX_URL + path, method=method, headers={
        'X-Plex-Token': token, 'Accept': 'application/xml',
        'X-Plex-Client-Identifier': 'MusicOps-Chart-Pin', 'X-Plex-Product': 'MusicOps'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except Exception as error:
        return 0, str(error).encode()


def plex_xml(token, path, method='GET'):
    status, body = plex_request(token, method, path)
    if status not in (200, 201) or not body.strip():
        return None
    try:
        return ET.fromstring(body)
    except Exception:
        return None


def plex_playlist_item_ids(token, rid):
    root = plex_xml(token, '/playlists/%s/items' % rid)
    if root is None:
        return None
    return [str(node.attrib.get('ratingKey')) for node in list(root) if node.attrib.get('ratingKey')]


def set_plex_playlist_summary(token, rid):
    """新建 Plex 歌单时默认写入统一署名并锁定 summary，防止被重置。"""
    from pin_chart_playlists import apply_presented_signature
    params = urllib.parse.urlencode({
        'summary': apply_presented_signature(''), 'summary.locked': '1'})
    status, body = plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, params))
    if status not in (200, 201):
        log('plex summary %s HTTP %s %s' % (rid, status, body[:80].decode('utf-8', 'replace')))


def mirror_plex_for_user(cfg, token, label, machine, chart_keys, nav_tracks, items, preserve=None, exact_order=False, skip_charts=None):
    """为一个 Plex 账号按当日真实榜单顺序创建/更新 4 个 Apple 榜单歌单。"""
    preserve = preserve or {}
    skip_charts = set(skip_charts or ())
    counts = {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': [], 'failed_charts': set()}
    root = plex_xml(token, '/playlists?playlistType=audio')
    existing = {}
    if root is not None:
        for node in list(root):
            title = node.attrib.get('title') or ''
            rid = node.attrib.get('ratingKey')
            chart = chart_for_playlist_name(title)
            if rid and chart:
                existing.setdefault(chart['key'], []).append(str(rid))
    for chart in CHARTS:
        if chart['key'] in skip_charts:
            # Navidrome 侧本轮读取/写入失败：保持 Plex 旧歌单不动，避免双端数量漂移。
            counts['unchanged'] += 1
            continue
        keys = list(chart_keys.get(chart['key']) or [])
        try:
            old_ids = existing.get(chart['key'], [])
            current_items = []
            for old_id in old_ids:
                found_items = plex_playlist_item_ids(token, old_id) or []
                if found_items:
                    current_items = found_items
                    break
            if len(old_ids) == 1:
                if current_items == keys:
                    counts['unchanged'] += 1
                    continue
            if old_ids and not keys:
                # 防异常抓空：已有旧榜时绝不清空/删除，保留原榜等待下轮重试。
                counts['unchanged'] += 1
                continue
            if not keys:
                for rid in old_ids:
                    plex_request(token, 'DELETE', '/playlists/' + str(rid))
                # 无匹配曲目时保留歌单存在性：尝试创建空歌单（Plex 允许时成功，否则记录跳过）。
                status, body = plex_request(token, 'POST', '/playlists?type=audio&smart=0&title=' +
                                            urllib.parse.quote(chart['plex_name']))
                if status not in (200, 201):
                    counts['errors'].append('%s %s: empty playlist create HTTP %s' % (label, chart['plex_name'], status))
                    counts['failed_charts'].add(chart['key'])
                    continue
                try:
                    empty_root = ET.fromstring(body) if body.strip() else None
                    for child in (list(empty_root) if empty_root is not None else []):
                        if child.attrib.get('ratingKey'):
                            set_plex_playlist_summary(token, child.attrib['ratingKey'])
                            break
                except Exception:
                    pass
                if old_ids:
                    counts['updated'] += 1
                else:
                    counts['created'] += 1
                continue
            def uri(batch):
                return ('server://' + machine + '/com.plexapp.plugins.library/library/metadata/' + ','.join(batch))
            # 安全替换：存在旧歌单时先创建临时歌单并确认全部分批追加成功，再删旧歌单并改回正式名。
            create_title = ('%s [tmp-%d]' % (chart['plex_name'], int(time.time()))) if old_ids else chart['plex_name']
            status, body = plex_request(
                token, 'POST', '/playlists?type=audio&smart=0&title=' + urllib.parse.quote(create_title)
                + '&uri=' + urllib.parse.quote(uri(keys[:PLEX_BATCH]), safe=''))
            new_id = None
            if status in (200, 201) and body.strip():
                try:
                    created_root = ET.fromstring(body)
                    for child in list(created_root):
                        if child.attrib.get('ratingKey'):
                            new_id = child.attrib.get('ratingKey')
                            break
                except Exception:
                    new_id = None
            if not new_id:
                counts['errors'].append('%s %s: create HTTP %s %s' % (
                    label, chart['plex_name'], status, body[:80].decode('utf-8', 'replace')))
                counts['failed_charts'].add(chart['key'])
                continue
            append_ok = True
            for start in range(PLEX_BATCH, len(keys), PLEX_BATCH):
                put_status, put_body = plex_request(
                    token, 'PUT', '/playlists/%s/items?uri=%s' % (
                        new_id, urllib.parse.quote(uri(keys[start:start + PLEX_BATCH]), safe='')))
                if put_status not in (200, 201):
                    append_ok = False
                    counts['errors'].append('%s %s: append HTTP %s %s' % (
                        label, chart['plex_name'], put_status, put_body[:80].decode('utf-8', 'replace')))
                    counts['failed_charts'].add(chart['key'])
                    break
            if not append_ok:
                # 追加失败时清理半成品临时歌单，保留原歌单不动。
                try:
                    plex_request(token, 'DELETE', '/playlists/' + str(new_id))
                except Exception:
                    pass
                continue
            # 严格顺序校验：新歌单曲目与顺序必须完全等于目标序列后才替换旧歌单。
            verified_items = plex_playlist_item_ids(token, new_id)
            if verified_items is None or verified_items != [str(k) for k in keys]:
                counts['errors'].append('%s %s: order verification failed' % (label, chart['plex_name']))
                counts['failed_charts'].add(chart['key'])
                try:
                    plex_request(token, 'DELETE', '/playlists/' + str(new_id))
                except Exception:
                    pass
                continue
            if old_ids:
                for rid in old_ids:
                    plex_request(token, 'DELETE', '/playlists/' + str(rid))
                rename_params = urllib.parse.urlencode({'title': chart['plex_name'], 'title.locked': '1'})
                ren_status, ren_body = plex_request(token, 'PUT', '/playlists/%s?%s' % (new_id, rename_params))
                if ren_status not in (200, 201):
                    counts['errors'].append('%s %s: rename HTTP %s %s' % (
                        label, chart['plex_name'], ren_status, ren_body[:80].decode('utf-8', 'replace')))
                    counts['failed_charts'].add(chart['key'])
            set_plex_playlist_summary(token, new_id)
            if old_ids:
                counts['updated'] += 1
            else:
                counts['created'] += 1
        except Exception as error:
            counts['errors'].append('%s %s: %s: %s' % (label, chart['plex_name'], type(error).__name__, str(error)[:100]))
            counts['failed_charts'].add(chart['key'])
    return counts


def mirror_plex_all(cfg, chart_keys, projection, preserve=None, exact_order=False, skip_charts=None):
    preserve = preserve or {}
    skip_charts = set(skip_charts or ())
    bindings_data = {}
    try:
        from bindings import load as load_bindings, decrypt_token
        raw_bindings = load_bindings(cfg)
        for nav_id, entry in raw_bindings.items():
            encrypted = entry.get('token_enc')
            if not encrypted:
                continue
            try:
                token = decrypt_token(cfg, nav_id, encrypted)
            except Exception:
                continue
            if token:
                bindings_data[nav_id] = (token, str(entry.get('plex_name') or nav_id))
    except Exception as error:
        log('plex bindings ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
        return {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': [str(error)[:120]], 'global_error': True, 'failed_charts': [c['key'] for c in CHARTS]}
    if not bindings_data:
        return {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': ['no bound Plex tokens'], 'global_error': True, 'failed_charts': [c['key'] for c in CHARTS]}
    # machineIdentifier 为服务器全局值，用任一有效 token 取一次即可（避免 27 次 /identity）。
    machine = None
    owner_token = None
    try:
        prefs = ET.parse(cfg['plex_preferences']).getroot()
        owner_token = prefs.get('PlexOnlineToken')
    except Exception:
        owner_token = None
    for token in ([owner_token] if owner_token else []) + [item[0] for item in bindings_data.values()]:
        identity = plex_xml(token, '/identity')
        if identity is not None and identity.attrib.get('machineIdentifier'):
            machine = identity.attrib['machineIdentifier']
            break
    if not machine:
        return {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': ['Plex identity unavailable'], 'global_error': True, 'failed_charts': [c['key'] for c in CHARTS]}
    nav_tracks = projection.get('nav_tracks') or {}
    items = projection.get('items') or {}
    total = {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': [], 'failed_charts': set(), 'global_error': False}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(mirror_plex_for_user, cfg, token, label, machine, chart_keys, nav_tracks, items,
                        preserve, exact_order, skip_charts): label
            for token, label in bindings_data.values()
        }
        for future in concurrent.futures.as_completed(futures):
            label = futures[future]
            try:
                counts = future.result()
            except Exception as error:
                counts = {'created': 0, 'updated': 0, 'unchanged': 0,
                          'errors': ['%s: %s: %s' % (label, type(error).__name__, str(error)[:100])],
                          'failed_charts': {c['key'] for c in CHARTS}}
            for key in ('created', 'updated', 'unchanged'):
                total[key] += counts.get(key, 0)
            total['errors'].extend(counts.get('errors') or [])
            total['failed_charts'].update(counts.get('failed_charts') or ())
    total['failed_charts'] = sorted(total['failed_charts'])
    log('plex mirror users=%d created=%d updated=%d unchanged=%d errors=%d' % (
        len(bindings_data), total['created'], total['updated'], total['unchanged'], len(total['errors'])))
    for error in total['errors'][:10]:
        log('plex ERROR %s' % error)
    return total


# ───────────────────────────── 主流程 ─────────────────────────────

def acquire_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_PATH, 'w')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def run_pin():
    try:
        completed = subprocess.run([sys.executable, str(PIN_SCRIPT)], timeout=1800)
        return completed.returncode
    except subprocess.TimeoutExpired:
        log('pin_chart_playlists.py timeout after 1800s')
        return 124
    except Exception as error:
        log('pin_chart_playlists.py ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
        return 1


def _chart_state_key(chart):
    import pin_chart_playlists as pin
    target = pin.target_for_name(chart['name'])
    return target['key'] if target else chart['key']


def _chart_cover_path(chart, covers=None):
    import pin_chart_playlists as pin
    target = pin.target_for_name(chart['name'])
    if not target:
        return None
    if covers and covers.get(target['key']):
        return covers[target['key']]
    return pin.COVER_DIR / target['cover']


def nav_active_playlist(client, chart, attempts=3):
    """定位 owner 名下的活跃榜歌单。

    getPlaylists 瞬时超时按指数退避重试；重试耗尽返回 {'_list_error': ...} 哨兵
    （调用方转为 action=error，本轮保留旧月状态、下轮幂等补档），绝不炸掉整轮归档；
    列表成功但无匹配返回 None（真实 missing）。
    """
    rows = None
    last_err = None
    for attempt in range(attempts):
        try:
            rows = client.call('getPlaylists').get('playlists', {}).get('playlist', [])
            break
        except Exception as err:
            last_err = err
            if attempt + 1 < attempts:
                time.sleep(2.0 * (2 ** attempt))
    if rows is None:
        log('nav_active_playlist list failed after %d attempts: %s' % (attempts, str(last_err)[:120]))
        return {'_list_error': str(last_err or 'unknown')[:160]}
    for row in rows:
        if row.get('owner') == OWNER and chart_for_playlist_name(row.get('name') or '') == chart:
            return row
    return None


def archive_navidrome_chart(cfg, client, chart, month, cover_path=None):
    import pin_chart_playlists as pin
    row = nav_active_playlist(client, chart)
    if isinstance(row, dict) and row.get('_list_error'):
        return {'action': 'error', 'error': 'nav list failed: %s' % row['_list_error'],
                'name': pin.archive_playlist_name(chart['plex_name'], month)}
    if not row:
        return {'action': 'missing', 'name': pin.archive_playlist_name(chart['plex_name'], month)}
    pid = row.get('id')
    ids = nav_existing_ids(cfg, pid)
    if ids is None:
        try:
            data = client.call('getPlaylist', id=pid).get('playlist') or {}
        except Exception as error:
            return {'action': 'error', 'error': 'nav read failed: %s' % str(error)[:120],
                    'name': pin.archive_playlist_name(chart['plex_name'], month)}
        ids = [str(entry.get('id')) for entry in (data.get('entry') or []) if entry.get('id')]
    if not ids:
        return {'action': 'skip_empty', 'playlist_id': pid,
                'name': pin.archive_playlist_name(chart['plex_name'], month)}
    return pin.archive_navidrome_chart(
        cfg, chart['plex_name'], month, ids,
        comment=row.get('comment') or '', cover_path=cover_path)


def archive_plex_chart(cfg, chart, month, cover_path=None):
    import pin_chart_playlists as pin
    return pin.archive_plex_chart(cfg, chart['plex_name'], month, cover_path=cover_path)


def archive_month_charts(cfg, month, client=None, covers=None):
    import pin_chart_playlists as pin
    if covers is None:
        covers = pin.ensure_covers()
    if client is None:
        client = load_nav_owner(cfg)
    results = {}
    for chart in CHARTS:
        cover_path = _chart_cover_path(chart, covers)
        try:
            nav_result = archive_navidrome_chart(cfg, client, chart, month, cover_path)
            plex_result = archive_plex_chart(cfg, chart, month, cover_path)
        except Exception as error:
            # 单个榜单归档异常不得炸掉整轮补档；记为 error，下轮幂等重做
            nav_result = {'action': 'error', 'error': '%s: %s' % (type(error).__name__, str(error)[:120])}
            plex_result = {'errors': [str(error)[:120]]}
        results[chart['key']] = {'navidrome': nav_result, 'plex': plex_result}
        log('archive %s -> %s nav=%s plex_created=%d plex_existing=%d errors=%d' % (
            chart['name'], pin.archive_playlist_name(chart['plex_name'], month),
            nav_result.get('action'), len(plex_result.get('created') or []),
            len(plex_result.get('existing') or []), len(plex_result.get('errors') or [])))
    return results


def archive_result_ok(result):
    nav_action = (result.get('navidrome') or {}).get('action')
    return nav_action != 'error' and not (result.get('plex') or {}).get('errors')


def record_archive_state(cfg, month, results, advance_to=None, advance_keys=None):
    import pin_chart_playlists as pin
    state = pin.load_monthly_state(cfg)
    advance_to = advance_to or ''
    advance_keys = set(advance_keys or [])
    for chart in CHARTS:
        key = _chart_state_key(chart)
        entry = pin.chart_month_state(state, key)
        result = results.get(chart['key']) or {}
        if result:
            entry['archives'][month] = {
                'name': pin.archive_playlist_name(chart['plex_name'], month),
                'at': int(time.time()),
                'navidrome': result.get('navidrome') or {},
                'plex': {
                    'created': len((result.get('plex') or {}).get('created') or []),
                    'existing': len((result.get('plex') or {}).get('existing') or []),
                    'errors': len((result.get('plex') or {}).get('errors') or []),
                },
            }
        if advance_to and chart['key'] in advance_keys:
            entry['active_month'] = advance_to
            entry['month'] = advance_to
    state['active_month'] = pin.current_month()
    changed = [_chart_state_key(c) for c in CHARTS if c['key'] in results or c['key'] in advance_keys]
    pin.save_monthly_state(cfg, state, changed_keys=changed)
    return state


def sanitize_apple_chart_lines(albums):
    """清理 Apple 榜单派生专辑行，避免标题内 " - " 造成 MusicOps 行歧义。"""
    lines = []
    for album in albums or []:
        artist = re.sub(r'\s+', ' ', str(album.get('artist') or '').strip())
        name = str(album.get('album') or '').strip()
        name = re.sub(r'\s+-\s+(?:single|ep|album|deluxe(?:\s+edition)?)\s*$', '', name, flags=re.IGNORECASE).strip()
        artist = re.sub(r'\s+-\s+', ' – ', artist)
        name = re.sub(r'\s+-\s+', ' – ', name)
        if artist and name:
            lines.append('%s - %s' % (artist, name))
    return lines


def ingest_missing_charts(cfg, payloads, state_path=None):
    """定时对仍有缺口的 Apple 榜触发 MusicOps 补下入库（Qobuz→AM→流媒体由其内部回退）。"""
    state_path = Path(state_path) if state_path else Path(cfg['state_dir']) / 'chart-ingest-state.json'
    try:
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    today = time.strftime('%Y-%m-%d')
    changed = False
    for chart in CHARTS:
        payload = payloads.get(chart['key']) or {}
        if payload.get('error'):
            continue
        try:
            missing = int(payload.get('missing_count') or 0)
        except (TypeError, ValueError):
            missing = 0
        if missing <= 0:
            continue
        previous = state.get(chart['key']) or {}
        if previous.get('date') == today and int(previous.get('missing_count') or 0) == missing and not previous.get('error'):
            continue
        try:
            import musicops_bridge as mb
            try:
                result = mb.process_apple_chart(
                    chart['region'], top=50, subscribe=False,
                    chart_kind=('songs' if chart['kind'] == 'songs' else 'albums'))
            except Exception as inner:
                if chart['kind'] != 'songs' or '需要明确' not in str(inner):
                    raise
                albums = mb.fetch_apple_chart_song_albums(chart['region'], 50)
                lines = sanitize_apple_chart_lines(albums)
                saved = mb._save_and_enqueue_lines(
                    'Apple Music %s 热门歌曲所属专辑榜 Top %d' % (chart['region'].upper(), len(lines)),
                    lines, 'applemusic-chart', subscribe=False, interval_hours=24, priority=2)
                result = {
                    'playlist_id': (saved or {}).get('playlist_id'),
                    'queued': (saved or {}).get('queued'),
                }
            state[chart['key']] = {
                'date': today, 'missing_count': missing, 'at': int(time.time()),
                'playlist_id': result.get('playlist_id'), 'queued': result.get('queued'),
            }
            log('ingest %s missing=%d -> queued=%s' % (
                chart['name'], missing, result.get('queued')))
        except Exception as error:
            state[chart['key']] = {
                'date': today, 'missing_count': missing, 'at': int(time.time()),
                'error': str(error)[:160],
            }
            log('ingest %s warning: %s' % (chart['name'], str(error)[:120]))
        changed = True
    if changed:
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_path.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
            os.replace(tmp, state_path)
        except Exception as error:
            log('ingest state write warning: %s' % str(error)[:100])
    return state


def run_archive_month_cli(cfg, month):
    """--archive-month YYYY-MM：手动归档/补档指定月份（幂等，不改变活跃歌单）。"""
    import pin_chart_playlists as pin
    pin.month_label(month)
    covers = pin.ensure_covers()
    client = load_nav_owner(cfg)
    results = archive_month_charts(cfg, month, client=client, covers=covers)
    record_archive_state(cfg, month, results)
    ok = all(archive_result_ok(result) for result in results.values())
    print(json.dumps({'archived_month': month, 'ok': ok}, ensure_ascii=False))
    return 0 if ok else 1


def cleanup_stale_tmp_playlists(cfg, stale_seconds=1800):
    """删除历史中断运行遗留的 ' [tmp-<ts>]' / ' [sync-tmp-<ns>]' Plex 临时歌单。

    只清理时间戳早于 stale_seconds 的残留；并发运行中的新临时歌单不会被误删。
    覆盖 owner 与全部绑定账户，同时兜底 library_sync 的 [sync-tmp-...] 残留。
    """
    from pin_chart_playlists import stale_tmp_playlist
    cutoff_ns = time.time_ns() - stale_seconds * 10 ** 9
    tokens = []
    try:
        _prefs = ET.parse(cfg['plex_preferences']).getroot()
        if _prefs.get('PlexOnlineToken'):
            tokens.append(('owner', _prefs.get('PlexOnlineToken')))
    except Exception:
        pass
    try:
        from bindings import load as _load_bindings, decrypt_token as _decrypt_token
        for _nid, _ent in (_load_bindings(cfg) or {}).items():
            _enc = _ent.get('token_enc')
            if not _enc:
                continue
            try:
                tokens.append((str(_ent.get('plex_name') or _nid), _decrypt_token(cfg, _nid, _enc)))
            except Exception:
                continue
    except Exception:
        pass
    removed = 0
    for _label, _token in tokens:
        try:
            _status, _body = plex_request(_token, 'GET', '/playlists', timeout=20)
            if _status != 200:
                continue
            for _pl in ET.fromstring(_body).iter('Playlist'):
                if not stale_tmp_playlist(_pl.attrib.get('title'), cutoff_ns):
                    continue
                try:
                    plex_request(_token, 'DELETE', '/playlists/' + str(_pl.attrib.get('ratingKey')), timeout=20)
                    removed += 1
                except Exception:
                    pass
        except Exception:
            continue
    if removed:
        log('stale tmp playlist janitor removed=%d' % removed)
    return removed


def detect_month_switch_charts(month_state, now_month, charts):
    """跨月归档错过窗口的幂等自愈检测：任何一轮刷新发现某榜单 active_month 落后于
    当前自然月（无论落后几个月、也不管 00:20 窗口是否错过），都返回该榜单需要补做的
    归档月份 {chart_key: old_month}；归档与切换本身幂等，失败下轮自动重试。"""
    import pin_chart_playlists as pin
    switch_old_months = {}
    for chart in charts:
        key = _chart_state_key(chart)
        entry = (month_state.get('charts') or {}).get(key)
        prev_month = entry.get('active_month') if isinstance(entry, dict) else None
        if not prev_month:
            pin.chart_month_state(month_state, key, now=time.time())
        elif prev_month < now_month:
            switch_old_months[chart['key']] = prev_month
    return switch_old_months


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    started = time.time()
    lock = acquire_lock()
    if lock is None:
        log('another refresh_apple_charts.py is running; skip')
        return 0
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        cleanup_stale_tmp_playlists(cfg)
        if '--archive-month' in argv:
            idx = argv.index('--archive-month')
            if idx + 1 >= len(argv):
                log('--archive-month requires YYYY-MM')
                return 2
            return run_archive_month_cli(cfg, argv[idx + 1])
        import pin_chart_playlists as pin
        now_month = pin.current_month()
        month_state = pin.load_monthly_state(cfg)
        switch_old_months = detect_month_switch_charts(month_state, now_month, CHARTS)

        # 1) 拉取 + 匹配阶段：不占用 integration.lock，也不长时间占用任何数据库写事务。
        fetched = fetch_all_charts()
        projection_path = Path(cfg['state_dir']) / 'catalog-map.json'
        projection = json.loads(projection_path.read_text(encoding='utf-8'))
        base_nav_tracks = projection.get('nav_tracks') or {}
        live_projection = merge_live_nav_projection(projection, cfg.get('nav_db'))
        index = build_catalog_index(live_projection)
        log('catalog tracks=%d (catalog=%d live=%d)' % (
            len(index['tracks']), len(projection.get('nav_tracks') or {}), len(live_projection.get('nav_tracks') or {})))
        payloads = {}
        chart_keys = {}
        for chart in CHARTS:
            entries, error = fetched.get(chart['key'], ([], 'missing fetch result'))
            if error:
                log('%s fetch ERROR %s' % (chart['name'], error))
                payloads[chart['key']] = {'error': error}
                chart_keys[chart['key']] = []
                continue
            if chart['kind'] == 'songs':
                tracks = match_song_entries(entries, index)
                albums = []
                matched_entries = len(tracks)
            else:
                albums = order_album_tracks(cfg['plex_db'], match_album_entries(entries, index))
                tracks = [track for _, album_tracks in albums for track in album_tracks]
                matched_entries = len(albums)
            # Plex 不允许重复 guid；Navidrome 也按同一去重顺序写入。
            payloads[chart['key']] = {
                'entries': len(entries), 'matched_entries': matched_entries,
                'missing_count': max(0, len(entries) - matched_entries),
                'tracks': tracks,
                'nav_ids': [track['nav'] for track in tracks],
                'plex_ids': [track['plex'] for track in tracks],
                'album_count': len(albums),
            }
            chart_keys[chart['key']] = [
                str(base_nav_tracks[track['nav']]) for track in tracks
                if base_nav_tracks.get(track['nav'])
            ]
            log('%s matched=%d/%d%s' % (
                chart['name'], len(tracks), len(entries),
                (' albums=%d' % len(albums)) if chart['kind'] == 'albums' else ''))

        # 1.5) 自然月切换：先把上月活跃榜归档为独立月度歌单，再清空重建活跃榜。
        archive_results = {}
        preserve = {chart['key']: True for chart in CHARTS}
        advance_keys = set()
        if switch_old_months:
            covers = pin.ensure_covers()
            try:
                nav_client_archive = load_nav_owner(cfg)
            except Exception as error:
                nav_client_archive = None
                log('archive nav client ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
            for chart in CHARTS:
                old_month = switch_old_months.get(chart['key'])
                if not old_month:
                    continue
                try:
                    cover_path = _chart_cover_path(chart, covers)
                    nav_res = ({'action': 'error', 'error': 'nav client unavailable'} if nav_client_archive is None
                               else archive_navidrome_chart(cfg, nav_client_archive, chart, old_month, cover_path))
                    plex_res = archive_plex_chart(cfg, chart, old_month, cover_path)
                except Exception as error:
                    # 单榜归档异常不得炸掉整轮刷新；记为 error 下轮幂等补档
                    log('month switch %s archive ERROR %s: %s' % (
                        chart['name'], type(error).__name__, str(error)[:120]))
                    nav_res = {'action': 'error', 'retryable': True, 'error': str(error)[:120]}
                    plex_res = {'errors': [str(error)[:120]]}
                result = {'navidrome': nav_res, 'plex': plex_res}
                archive_results[chart['key']] = result
                if archive_result_ok(result):
                    preserve[chart['key']] = False
                    advance_keys.add(chart['key'])
                    log('month switch %s: archived %s (%s)' % (
                        chart['name'], pin.archive_playlist_name(chart['plex_name'], old_month),
                        old_month))
                else:
                    log('month switch %s archive FAILED; keep existing active playlist' % chart['name'])
                    if not (payloads.get(chart['key']) or {}).get('error'):
                        payloads[chart['key']] = {'error': 'archive failed'}
                    chart_keys[chart['key']] = []
            # 归档结果先落盘（即使后续刷新失败，归档也幂等保留）
            record_archive_state(cfg, list(switch_old_months.values())[0], archive_results)

        # 2) 短写临界区：Navidrome 公共歌单 + Plex 全部绑定账号镜像。
        try:
            nav_client = load_nav_owner(cfg)
            nav_results = update_navidrome_charts(cfg, payloads, nav_client, preserve=preserve)
        except Exception as error:
            nav_results = [
                {'key': c['key'], 'name': c['name'], 'action': 'error', 'retryable': True,
                 'count': 0, 'error': 'navidrome refresh failed: ' + type(error).__name__}
                for c in CHARTS
            ]
            log('navidrome ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
        # Plex 镜像以 Navidrome 最终歌单顺序为准，避免各账号保留旧曲目导致双端数量/顺序漂移。
        final_keys = dict(chart_keys)
        for item in nav_results:
            if item.get('nav_ids') is not None:
                mapped = [str(projection['nav_tracks'][nid]) for nid in item['nav_ids']
                          if nid in projection.get('nav_tracks', {})]
                final_keys[item.get('key')] = mapped
        nav_failed = {item.get('key') for item in nav_results if item.get('action') in ('error', 'skip_error')}
        nav_failed.update(k for k, payload in payloads.items() if payload.get('error'))
        for key in nav_failed:
            final_keys.pop(key, None)
        plex_results = mirror_plex_all(cfg, final_keys, projection, preserve=preserve,
                                       exact_order=True, skip_charts=nav_failed)
        # 2.5) 对仍有未入库条目的榜单触发 MusicOps 补下入库。
        if os.environ.get('MUSICOPS_SKIP_INGEST') != '1':
            try:
                ingest_missing_charts(cfg, payloads)
            except Exception as error:
                log('ingest warning: %s' % str(error)[:120])
        # 3) 立刻恢复置顶与封面（内部也会校验/修复多用户副本）。
        pin_code = run_pin()
        # 4) 月度归档状态推进：仅在本月活跃榜 Navidrome 与 Plex 镜像均无错时推进 active_month。
        nav_ok = {r.get('key') for r in nav_results if r.get('action') != 'error'}
        plex_global_err = bool(plex_results.get('global_error'))
        plex_failed = set(plex_results.get('failed_charts') or [])
        if switch_old_months:
            if plex_global_err:
                advanced = set()
            else:
                advanced = {
                    k for k in advance_keys
                    if k in nav_ok and k not in plex_failed and not (payloads.get(k) or {}).get('error')
                }
            if advanced:
                # 每个 chart 的旧月份可能不同（理论上同为上个月），分别记录。
                state = pin.load_monthly_state(cfg)
                for chart in CHARTS:
                    key = chart['key']
                    if key not in advanced:
                        continue
                    state_key = _chart_state_key(chart)
                    entry = pin.chart_month_state(state, state_key)
                    if key in archive_results:
                        result = archive_results[key]
                        entry['archives'][switch_old_months[key]] = {
                            'name': pin.archive_playlist_name(chart['plex_name'], switch_old_months[key]),
                            'at': int(time.time()),
                            'navidrome': result.get('navidrome') or {},
                            'plex': {
                                'created': len((result.get('plex') or {}).get('created') or []),
                                'existing': len((result.get('plex') or {}).get('existing') or []),
                                'errors': len((result.get('plex') or {}).get('errors') or []),
                            },
                        }
                    entry['active_month'] = now_month
                    entry['month'] = now_month
                state['active_month'] = now_month
                changed = [_chart_state_key(c) for c in CHARTS if c['key'] in advanced]
                pin.save_monthly_state(cfg, state, changed_keys=changed)
            for chart in CHARTS:
                if chart['key'] not in advanced and chart['key'] in switch_old_months:
                    # 保持旧月状态，下次重试归档与切换
                    pass
        else:
            # 首次初始化或同月刷新：确保 4 个榜单均已登记当前月份
            state = pin.load_monthly_state(cfg)
            for chart in CHARTS:
                pin.chart_month_state(state, _chart_state_key(chart), now=time.time())
            state['active_month'] = now_month
            pin.save_monthly_state(cfg, state, changed_keys=[_chart_state_key(c) for c in CHARTS])

        state = {
            'updated_at': int(time.time()),
            'active_month': now_month,
            'charts': {
                chart['key']: {
                    'name': chart['name'],
                    'matched': len((payloads.get(chart['key']) or {}).get('tracks') or []),
                    'entries': (payloads.get(chart['key']) or {}).get('entries'),
                    'missing_count': (payloads.get(chart['key']) or {}).get('missing_count'),
                    'error': (payloads.get(chart['key']) or {}).get('error'),
                } for chart in CHARTS
            },
            'navidrome': nav_results, 'plex': {k: v for k, v in plex_results.items() if k != 'errors'},
            'pin_exit': pin_code,
        }
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
            os.replace(tmp, STATE_PATH)
        except Exception as error:
            log('state write warning: %s' % str(error)[:100])
        log('done in %.1fs pin_exit=%s' % (time.time() - started, pin_code))
        has_error = any((payloads.get(c['key']) or {}).get('error') for c in CHARTS) or bool(plex_results.get('errors'))
        has_error = has_error or any(r.get('action') == 'error' for r in nav_results)
        return 0 if (not has_error and pin_code == 0) else 1
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lock.close()


if __name__ == '__main__':
    sys.exit(main())
