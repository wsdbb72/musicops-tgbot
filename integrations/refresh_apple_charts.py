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

def norm(value, strip_suffix=True):
    text = unicodedata.normalize('NFKC', str(value or '')).lower()
    text = re.sub(r'[\(\[\{（【].*?[\)\]\}）】]', ' ', text)
    if strip_suffix:
        text = re.sub(r'\s*[-–—]\s*(single|ep)\b.*$', ' ', text)
        text = re.sub(r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$', ' ', text)
    return re.sub(r'[^\w\u3040-\u30ff\u4e00-\u9fff]+', '', text)


def artist_tokens(value):
    text = unicodedata.normalize('NFKC', str(value or '')).lower()
    text = re.sub(r'[\(\[（【].*?[\)\]）】]', ' ', text)
    parts = re.split(
        r'\s*(?:,|，|&|＆|/|／|、|;|；|・|×|\bx\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b|\band\b|\bvs\.?\b)\s*',
        text,
    )
    return {norm(part, strip_suffix=False) for part in parts if norm(part, strip_suffix=False)}


def _artists_match(want_tokens, have_tokens):
    if not want_tokens or not have_tokens:
        return True
    if want_tokens & have_tokens:
        return True
    for want in want_tokens:
        if len(want) < 3:
            continue
        for have in have_tokens:
            if len(have) >= 3 and (want in have or have in want):
                return True
    return False

def build_catalog_index(projection):
    """从 catalog-map.json 构建按标题/专辑分组的可匹配曲目列表。"""
    nav_tracks = projection.get('nav_tracks') or {}
    items = projection.get('items') or {}
    tracks = []
    by_title = defaultdict(list)
    by_album = defaultdict(list)
    for nav_id, plex_id in nav_tracks.items():
        info = items.get(str(plex_id))
        if not isinstance(info, dict):
            continue
        track = {
            'nav': str(nav_id), 'plex': str(plex_id),
            'title': str(info.get('title') or ''), 'artist': str(info.get('artist') or ''),
            'album': str(info.get('album') or ''), 'guid': str(info.get('guid') or ('key:' + str(plex_id))),
        }
        tracks.append(track)
        by_title[norm(track['title'])].append(track)
        if norm(track['album']):
            by_album[norm(track['album'])].append(track)
    return {'tracks': tracks, 'by_title': by_title, 'by_album': by_album,
            'nav_tracks': nav_tracks, 'items': items}


def _song_candidates(entry, index, used_guids):
    title_key = norm(entry.get('name'))
    artist_key = norm(entry.get('artistName'))
    want_tokens = artist_tokens(entry.get('artistName'))
    scored = []
    for order, track in enumerate(index['by_title'].get(title_key, [])):
        have_tokens = artist_tokens(track['artist'])
        if not _artists_match(want_tokens, have_tokens):
            continue
        if track['guid'] in used_guids:
            continue
        score = 0
        if artist_key and norm(track['artist']) == artist_key:
            score += 3
        if str(track['title']).strip().casefold() == str(entry.get('name') or '').strip().casefold():
            score += 2
        if want_tokens & have_tokens:
            score += 1
        scored.append((score, -len(track['title']), -order, track))
    if not scored:
        return None
    scored.sort(key=lambda item: item[:3], reverse=True)
    return scored[0][3]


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
    album_keys = list(index['by_album'].keys())
    for entry in entries:
        album_key = norm(entry.get('name'))
        artist_key = norm(entry.get('artistName'))
        want_tokens = artist_tokens(entry.get('artistName'))
        groups = []
        exact = index['by_album'].get(album_key)
        if exact:
            groups.append((2, exact))
        if len(album_key) >= 4:
            for key in album_keys:
                if key == album_key or len(key) < 4:
                    continue
                if album_key in key or key in album_key:
                    groups.append((1, index['by_album'][key]))
        scored = []
        for exact_flag, tracks in groups:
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
                score = (6 if exact_flag == 2 else 2)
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
    return Client(cfg.get('nav_url', NAV_URL), creds[1], creds[2], timeout=30, read_attempts=1)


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


def update_navidrome_charts(cfg, payloads, client):
    """payloads: key -> {'entries':..., 'nav_ids':[...], 'tracks':[...]}. 返回结果列表。"""
    results = []
    try:
        rows = client.call('getPlaylists').get('playlists', {}).get('playlist', [])
    except Exception as error:
        log('navidrome list ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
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
        payload = payloads.get(chart['key']) or {}
        if payload.get('error'):
            results.append({'key': chart['key'], 'name': chart['name'], 'action': 'skip_error',
                            'error': payload['error'], 'count': 0})
            continue
        nav_ids = payload.get('nav_ids') or []
        pids = existing.get(chart['key']) or []
        pid = pids[0] if pids else None
        if pid and not nav_ids:
            ensure_comment(pid, (existing_rows.get(pid) or {}).get('comment') or '')
            results.append({'key': chart['key'], 'name': chart['name'], 'action': 'kept_empty_guard',
                            'playlist_id': pid, 'count': 0})
            log('navidrome %-28s kept (0 matched, keep existing)' % chart['name'])
            continue
        current = nav_existing_ids(cfg, pid) if pid else None
        if pid and current is not None and current == nav_ids:
            action = 'unchanged'
        else:
            args = {'name': chart['name'], 'public': 'true'}
            if nav_ids:
                args['songId'] = nav_ids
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
                        'playlist_id': pid, 'count': len(nav_ids)})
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


def mirror_plex_for_user(cfg, token, label, machine, chart_keys, nav_tracks, items):
    """为一个 Plex 账号创建/更新 4 个 Apple 榜单歌单，返回 (created, updated, unchanged, errors)。"""
    counts = {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': []}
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
        keys = chart_keys.get(chart['key']) or []
        try:
            old_ids = existing.get(chart['key'], [])
            keep = None
            if len(old_ids) == 1:
                current = plex_playlist_item_ids(token, old_ids[0])
                if current == keys:
                    keep = old_ids[0]
                    counts['unchanged'] += 1
                    continue
            if old_ids and not keys:
                counts['unchanged'] += 1
                continue
            for rid in old_ids:
                plex_request(token, 'DELETE', '/playlists/' + str(rid))
            if not keys:
                # 无匹配曲目时保留歌单存在性：尝试创建空歌单（Plex 允许时成功，否则记录跳过）。
                status, body = plex_request(token, 'POST', '/playlists?type=audio&smart=0&title=' +
                                            urllib.parse.quote(chart['plex_name']))
                if status not in (200, 201):
                    counts['errors'].append('%s %s: empty playlist create HTTP %s' % (label, chart['plex_name'], status))
                    continue
                try:
                    empty_root = ET.fromstring(body) if body.strip() else None
                    for child in list(empty_root or []):
                        if child.attrib.get('ratingKey'):
                            set_plex_playlist_summary(token, child.attrib['ratingKey'])
                            break
                except Exception:
                    pass
                counts['created'] += 1
                continue
            def uri(batch):
                return ('server://' + machine + '/com.plexapp.plugins.library/library/metadata/' + ','.join(batch))
            status, body = plex_request(
                token, 'POST', '/playlists?type=audio&smart=0&title=' + urllib.parse.quote(chart['plex_name'])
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
                    break
            set_plex_playlist_summary(token, new_id)
            if old_ids:
                counts['updated'] += 1
            else:
                counts['created'] += 1
        except Exception as error:
            counts['errors'].append('%s %s: %s: %s' % (label, chart['plex_name'], type(error).__name__, str(error)[:100]))
    return counts


def mirror_plex_all(cfg, chart_keys, projection):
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
        return {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': [str(error)[:120]]}
    if not bindings_data:
        return {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': ['no bound Plex tokens']}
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
        return {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': ['Plex identity unavailable']}
    nav_tracks = projection.get('nav_tracks') or {}
    items = projection.get('items') or {}
    total = {'created': 0, 'updated': 0, 'unchanged': 0, 'errors': []}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(mirror_plex_for_user, cfg, token, label, machine, chart_keys, nav_tracks, items): label
            for token, label in bindings_data.values()
        }
        for future in concurrent.futures.as_completed(futures):
            label = futures[future]
            try:
                counts = future.result()
            except Exception as error:
                counts = {'created': 0, 'updated': 0, 'unchanged': 0,
                          'errors': ['%s: %s: %s' % (label, type(error).__name__, str(error)[:100])]}
            for key in ('created', 'updated', 'unchanged'):
                total[key] += counts.get(key, 0)
            total['errors'].extend(counts.get('errors') or [])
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
        completed = subprocess.run([sys.executable, str(PIN_SCRIPT)], timeout=90)
        return completed.returncode
    except subprocess.TimeoutExpired:
        log('pin_chart_playlists.py timeout after 90s')
        return 124
    except Exception as error:
        log('pin_chart_playlists.py ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
        return 1


def main():
    started = time.time()
    lock = acquire_lock()
    if lock is None:
        log('another refresh_apple_charts.py is running; skip')
        return 0
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        # 1) 拉取 + 匹配阶段：不占用 integration.lock，也不长时间占用任何数据库写事务。
        fetched = fetch_all_charts()
        projection_path = Path(cfg['state_dir']) / 'catalog-map.json'
        projection = json.loads(projection_path.read_text(encoding='utf-8'))
        index = build_catalog_index(projection)
        log('catalog tracks=%d' % len(index['tracks']))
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
            else:
                albums = order_album_tracks(cfg['plex_db'], match_album_entries(entries, index))
                tracks = [track for _, album_tracks in albums for track in album_tracks]
            # Plex 不允许重复 guid；Navidrome 也按同一去重顺序写入。
            payloads[chart['key']] = {
                'entries': len(entries), 'tracks': tracks,
                'nav_ids': [track['nav'] for track in tracks],
                'plex_ids': [track['plex'] for track in tracks],
                'album_count': len(albums),
            }
            chart_keys[chart['key']] = [track['plex'] for track in tracks]
            log('%s matched=%d/%d%s' % (
                chart['name'], len(tracks), len(entries),
                (' albums=%d' % len(albums)) if chart['kind'] == 'albums' else ''))
        # 2) 短写临界区：Navidrome 公共歌单 + Plex 全部绑定账号镜像。
        try:
            nav_client = load_nav_owner(cfg)
            nav_results = update_navidrome_charts(cfg, payloads, nav_client)
        except Exception as error:
            nav_results = []
            log('navidrome ERROR %s: %s' % (type(error).__name__, str(error)[:120]))
        plex_results = mirror_plex_all(cfg, chart_keys, projection)
        # 3) 立刻恢复置顶与封面（内部也会校验/修复多用户副本）。
        pin_code = run_pin()
        state = {
            'updated_at': int(time.time()),
            'charts': {
                chart['key']: {
                    'name': chart['name'], 'matched': len((payloads.get(chart['key']) or {}).get('tracks') or []),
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
