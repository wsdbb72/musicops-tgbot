#!/usr/bin/env python3
"""定时刷新「热歌榜」公共歌单（Navidrome public playlist + Plex 全账号镜像）。

- 源：网易云热歌榜
- 所有者：管理员 madun（账号稳定，不会因普通用户注销而丢失）
- 只取前 LIMIT 首：榜单尾部多为新歌，库内命中率低，写入意义不大
- 每日严格按当天抓取到的真实榜单曲目与排名顺序覆盖（新上榜加入、掉榜移除）；
  命中数低于安全阈值或上游失败时跳过覆盖，绝不清空原榜；自然月切换自动归档为
  `网易云热歌榜（YYYY年M月）`（Navidrome + Plex，不置顶，保留封面/署名）。
- 支持 `--archive-month YYYY-MM` 手动归档验证/补档。
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, '/opt/navidrome-plex')

from daily import Client, accounts          # noqa: E402
import playlist_import as pi               # noqa: E402

CONFIG = '/opt/navidrome-plex/account-config.json'
SOURCE = 'https://music.163.com/playlist?id=3778678'
OWNER = 'madun'
PLAYLIST_NAME = '# 网易云热歌榜'
PLEX_BASE_NAME = '网易云热歌榜'
LEGACY_NAMES = {'热歌榜 · 每日更新', '网易云热歌榜', '01 · 网易云热歌榜'}
LIMIT = 100
MIN_MATCH = 10
CHART_KEY = 'netease_hot'
PIN_SCRIPT = Path('/opt/navidrome-plex/pin_chart_playlists.py')


def _pin_module():
    import pin_chart_playlists as pin
    return pin


def _rac_module():
    import refresh_apple_charts as rac
    return rac


def merge_unique(latest, previous):
    """兼容旧调用：按顺序合并去重（当前活跃榜已改为严格按当日榜单覆盖，不再使用）。"""
    seen, out = set(), []
    for value in list(latest or []) + list(previous or []):
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def select_active_ids(matched, threshold=MIN_MATCH):
    """严格采用当日榜单顺序；命中数低于安全阈值返回 None，保留原榜不做覆盖。"""
    rows = list(matched or [])
    if len(rows) < max(1, int(threshold or 0)):
        return None
    return rows


def load_projection(config):
    path = Path(config.get('state_dir', '')) / 'catalog-map.json'
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _load_nav_db_projection(nav_db):
    """只读加载 Navidrome 最新入库的 3000 首曲目，补齐 catalog-map 尚未刷新的新歌（避免全表扫描拖慢定时任务）。"""
    if not nav_db or not Path(nav_db).exists():
        return {}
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
        return {}
    projection = {'nav_tracks': {}, 'items': {}}
    for row in rows:
        sid, title, artist, album, album_artist, compilation, duration = row
        if not title:
            continue
        artist_name = artist or album_artist or ''
        key = 'nav:' + str(sid)
        projection['nav_tracks'][str(sid)] = key
        projection['items'][key] = {
            'title': title, 'artist': artist_name, 'album': album or '',
            'duration': duration or 0, 'guid': 'nav:' + str(sid),
            'compilation': compilation or 0,
        }
    return projection


def merge_live_nav_projection(projection, nav_db):
    """Overlay read-only Navidrome rows onto catalog-map projection."""
    projection = projection or {}
    base_nav = projection.get('nav_tracks') or {}
    base_items = projection.get('items') or {}
    live = _load_nav_db_projection(nav_db)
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


def match_hot_tracks(tracks, projection, client=None, nav_db=None):
    """用共享 catalog-map 做归一化匹配（标题/歌手/日文/括号/专辑/时长）；
    仅当 catalog-map 缺失/为空时回退 search3，避免慢盘全表扫描或每首打爆 Navidrome。"""
    rac = _rac_module()
    projection = merge_live_nav_projection(projection, nav_db)
    index = rac.build_catalog_index(projection)
    has_catalog = bool(index.get('tracks'))
    used_guids = set()
    seen_nav = set()
    matched, missing = [], []
    for track in tracks:
        title = str(track.get('title') or track.get('name') or '')
        artist = str(track.get('artist') or '')
        entry = {'name': title, 'artistName': artist}
        hit = rac.match_song_entry(
            entry, index, used_guids,
            album=track.get('album') or '', duration=track.get('duration'))
        nav_id = None
        if hit:
            used_guids.add(hit['guid'])
            nav_id = str(hit['nav'])
        elif not has_catalog and client is not None:
            found = pi.search_one(client, track)
            if found and found.get('id'):
                nav_id = str(found['id'])
        if nav_id and nav_id not in seen_nav:
            seen_nav.add(nav_id)
            matched.append(nav_id)
        elif not nav_id:
            missing.append(track)
    return matched, missing


def _missing_lines(tracks):
    """把缺失的网易云曲目转成 MusicOps 可解析的 "艺人 - 标题" 行。"""
    rac = _rac_module()
    lines = []
    for track in tracks or []:
        artist = str(track.get('artist') or '').strip()
        title = str(track.get('title') or track.get('name') or '').strip()
        if not artist or not title:
            continue
        artist = re.sub(r'\s+-\s+', ' – ', artist)
        title = re.sub(r'\s+-\s+', ' – ', title)
        lines.append('%s - %s' % (artist, title))
    return list(dict.fromkeys(lines))


def ingest_missing(config, missing):
    """只把榜单里库里没有的少量曲目按高优 p2 提交 MusicOps 入库。

    历史实现调用 process_playlist(SOURCE) 重拉并全量入队 200 首热歌榜，
    在 MusicOps 队列积压时必然触发 /v1/playlists/enqueue 超时并记入 failed-enqueue-batches；
    这里改为仅提交缺失曲目的小清单（同 Apple 榜补单路径），避免全量入队超时。
    """
    import musicops_bridge
    ids = ['netease:' + str(t.get('id')) for t in missing if t.get('id')]
    state_path = Path(config['state_dir']) / 'hot-playlist-ingest.json'
    try:
        state = json.loads(state_path.read_text(encoding='utf-8'))
    except Exception:
        state = {}
    todo = list(dict.fromkeys((state.get('pending') or []) + ids))
    if not todo:
        print('ingest: 无可提交曲目（榜单条目缺少 song id）')
        return
    today = time.strftime('%Y-%m-%d')
    if state.get('date') == today and set(state.get('ids') or []) == set(todo) and not state.get('pending'):
        print('ingest: 今日已提交同样 %d 首，跳过' % len(todo))
        return
    try:
        lines = _missing_lines(missing)
        if not lines:
            raise RuntimeError('缺失曲目缺少艺人/标题，无法构造补单清单')
        result = musicops_bridge._save_and_enqueue_lines(
            '网易云热歌榜缺失补单 %s (%d首)' % (today, len(lines)),
            lines, 'netease', subscribe=False, interval_hours=24,
            complete_album=True, priority=2, remote_id='3778678')
    except Exception as error:
        state['pending'] = todo
        state['last_error'] = str(error)[:120]
        state['at'] = time.time()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        print('ingest: 提交失败，%d 首已记入待提交（下次重试）：%s' % (len(todo), str(error)[:70]))
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        'date': today, 'ids': todo, 'at': time.time(),
        'submitted': len(todo), 'pending': [],
        'playlist_id': str(result.get('playlist_id') or ''),
        'job': str(result.get('playlist_id') or ''),
        'queued': result.get('queued'),
    }, ensure_ascii=False), encoding='utf-8')
    print('ingest: 已提交 %d 首（p2 优先，全专辑入库）-> %s queued=%s' % (
        len(todo), str(result.get('playlist_id') or '')[:60], result.get('queued')))


def retry_pending(config):
    """只重试上次未提交成功的曲目（由每小时 timer 调用）。"""
    state_path = Path(config['state_dir']) / 'hot-playlist-ingest.json'
    if not state_path.exists():
        return
    try:
        state = json.loads(state_path.read_text(encoding='utf-8'))
    except Exception:
        return
    pending = [str(x).split(':', 1)[1] for x in (state.get('pending') or []) if ':' in str(x)]
    if not pending:
        return
    # 待提交记录只含 netease id，按当前榜单补全艺人/标题后走同一高优小清单路径。
    by_id = {str(t.get('id')): t for t in pi.fetch_netease(SOURCE).get('tracks') or []}
    found = [by_id[sid] for sid in pending if sid in by_id]
    if len(found) != len(pending):
        print('retry_pending: %d/%d 首已不在当前热歌榜，跳过旧待提交' % (
            len(pending) - len(found), len(pending)))
    if found:
        ingest_missing(config, found)


class PlaylistLookupError(RuntimeError):
    pass


def _find_active_row(client, attempts=3):
    """定位活跃热歌榜；getPlaylists 瞬时超时按指数退避重试，耗尽抛错，只有确认未命中才返回 None。"""
    rows = None
    for attempt in range(attempts):
        try:
            rows = client.call('getPlaylists')['playlists'].get('playlist', [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError('invalid playlist list')
            break
        except Exception as error:
            if attempt + 1 >= attempts:
                raise PlaylistLookupError('getPlaylists failed after %d attempts' % attempts) from error
            time.sleep(2.0 * (2 ** attempt))
    for row in rows:
        if row.get('name') in ({PLAYLIST_NAME} | LEGACY_NAMES) and row.get('owner') == OWNER:
            if not row.get('id'):
                raise PlaylistLookupError('active playlist has no id')
            return row
    return None


def _nav_playlist_ids(config, client, pid):
    try:
        import sqlite3
        db = sqlite3.connect('file:' + config['nav_db'] + '?mode=ro', uri=True, timeout=5)
        try:
            rows = db.execute(
                'SELECT media_file_id FROM playlist_tracks WHERE playlist_id=? ORDER BY id',
                (pid,)).fetchall()
        finally:
            db.close()
        return [str(row[0]) for row in rows]
    except Exception:
        try:
            data = client.call('getPlaylist', id=pid)['playlist']
            return [str(entry.get('id')) for entry in (data.get('entry') or []) if entry.get('id')]
        except Exception as error:
            raise PlaylistLookupError('cannot read active playlist') from error


def mirror_hot_plex(config, projection, chart_keys, preserve=False, active_count=None):
    """把活跃热歌榜按当日真实排名镜像到 Plex 全部账号（掉榜曲目同步移除）。"""
    pin = _pin_module()
    cleanup_stale_tmp_playlists(config)
    latest = [str(k) for k in (chart_keys or []) if k]
    if active_count is not None and int(active_count) > 0 and not latest:
        msg = 'projection missing: active_ids=%d but chart_keys empty; skip plex deletion' % int(active_count)
        print('plex mirror ERROR %s' % msg)
        return {'updated': 0, 'created': 0, 'unchanged': 0, 'errors': [msg]}
    try:
        _owner_token, tokens, _plex_db = pin.load_plex_config(config)
    except Exception as error:
        print('plex mirror warning: %s' % str(error)[:120])
        return {'updated': 0, 'created': 0, 'unchanged': 0, 'errors': [str(error)[:120]]}
    counts = {'updated': 0, 'created': 0, 'unchanged': 0, 'errors': []}
    canonical_title = PLEX_BASE_NAME
    for label, token in tokens:
        try:
            items = pin.plex_all_playlists(token)
            old_sources = [it for it in items
                           if it.get('target') and it['target']['key'] == CHART_KEY]
            current = []
            for item in old_sources:
                found = pin.plex_item_ids(token, item['ratingKey'])
                if found:
                    current = found
                    break
            keys = list(latest)
            if len(old_sources) == 1 and current == keys:
                counts['unchanged'] += 1
                continue
            if not keys and not old_sources:
                counts['unchanged'] += 1
                continue
            machine = pin.plex_machine_identifier(token)
            if not machine:
                counts['errors'].append('%s: Plex identity unavailable' % label)
                continue
            if not keys:
                for item in old_sources:
                    pin.plex_request(token, 'DELETE', '/playlists/' + str(item['ratingKey']))
                counts['updated'] += 1
                continue
            import urllib.parse
            if old_sources:
                # 安全替换：先建临时歌单并严格确认曲目顺序完全一致，再删旧歌单并改回正式名。
                tmp_title = '%s [tmp-%d]' % (canonical_title, int(time.time()))
                rid = pin.plex_create_playlist(token, machine, tmp_title, keys)
                verified = pin.plex_item_ids(token, rid)
                if [str(x) for x in verified] != [str(k) for k in keys]:
                    counts['errors'].append('%s: order verification failed' % label)
                    try:
                        pin.plex_request(token, 'DELETE', '/playlists/' + str(rid), timeout=20)
                    except Exception:
                        pass
                    continue
                for item in old_sources:
                    pin.plex_request(token, 'DELETE', '/playlists/' + str(item['ratingKey']))
                params = urllib.parse.urlencode({
                    'title': canonical_title, 'title.locked': '1',
                    'summary': pin.apply_presented_signature(''), 'summary.locked': '1'})
                pin.plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, params), timeout=20)
                counts['updated'] += 1
            else:
                rid = pin.plex_create_playlist(token, machine, canonical_title, keys)
                verified = pin.plex_item_ids(token, rid)
                if [str(x) for x in verified] != [str(k) for k in keys]:
                    counts['errors'].append('%s: order verification failed' % label)
                    try:
                        pin.plex_request(token, 'DELETE', '/playlists/' + str(rid), timeout=20)
                    except Exception:
                        pass
                    continue
                params = urllib.parse.urlencode({
                    'summary': pin.apply_presented_signature(''), 'summary.locked': '1'})
                pin.plex_request(token, 'PUT', '/playlists/%s?%s' % (rid, params), timeout=20)
                counts['created'] += 1
        except Exception as error:
            counts['errors'].append('%s: %s: %s' % (label, type(error).__name__, str(error)[:100]))
    for error in counts['errors'][:10]:
        print('plex mirror ERROR %s' % error)
    print('plex mirror users=%d created=%d updated=%d unchanged=%d errors=%d' % (
        len(tokens), counts['created'], counts['updated'], counts['unchanged'], len(counts['errors'])))
    return counts


def run_pin():
    if not PIN_SCRIPT.exists():
        return 0
    try:
        completed = subprocess.run([sys.executable, str(PIN_SCRIPT)], timeout=1800)
        return completed.returncode
    except subprocess.TimeoutExpired:
        print('pin warning: timeout after 1800s')
        return 124
    except Exception as error:
        print('pin warning: %s' % str(error)[:120])
        return 1


def _archive_active(config, month, client, pin, covers):
    """归档当前活跃热歌榜（Navidrome + Plex 全账号），幂等。"""
    try:
        row = _find_active_row(client)
        old_ids = _nav_playlist_ids(config, client, row['id']) if row else []
    except PlaylistLookupError as error:
        return {'navidrome': {'action': 'error', 'retryable': True, 'error': str(error)},
                'plex': {'errors': []}}
    cover_path = covers.get(CHART_KEY) if covers else None
    nav_result = pin.archive_navidrome_chart(
        config, PLEX_BASE_NAME, month, old_ids,
        comment=(row or {}).get('comment') or '', cover_path=cover_path)
    plex_result = pin.archive_plex_chart(
        config, PLEX_BASE_NAME, month, cover_path=cover_path)
    return {'navidrome': nav_result, 'plex': plex_result}


def run_archive_month_cli(config, month):
    pin = _pin_module()
    pin.month_label(month)
    covers = pin.ensure_covers()
    owner = next((u for u in accounts(config) if u[1] == OWNER), None)
    if not owner:
        raise SystemExit('owner %s not found' % OWNER)
    client = Client(config.get('nav_url', 'http://127.0.0.1:4533'), owner[1], owner[2])
    result = _archive_active(config, month, client, pin, covers)
    state = pin.load_monthly_state(config)
    entry = pin.chart_month_state(state, CHART_KEY)
    entry['archives'][month] = {
        'name': pin.archive_playlist_name(PLEX_BASE_NAME, month),
        'at': int(time.time()),
        'navidrome': result['navidrome'],
        'plex': {
            'created': len(result['plex'].get('created') or []),
            'existing': len(result['plex'].get('existing') or []),
            'errors': len(result['plex'].get('errors') or []),
        },
    }
    state['active_month'] = pin.current_month()
    pin.save_monthly_state(config, state, changed_keys=[CHART_KEY])
    ok = result['navidrome'].get('action') != 'error' and not result['plex'].get('errors')
    print(json.dumps({'archived_month': month, 'ok': ok}, ensure_ascii=False))
    return 0 if ok else 1


def cleanup_stale_tmp_playlists(config, stale_seconds=1800):
    """删除历史中断运行遗留的 ' [tmp-<ts>]' / ' [sync-tmp-<ns>]' Plex 临时歌单（仅清理过期残留）。"""
    import xml.etree.ElementTree as _ET
    from pin_chart_playlists import stale_tmp_playlist
    cutoff_ns = time.time_ns() - stale_seconds * 10 ** 9
    _pin = _pin_module()
    tokens = []
    try:
        _prefs = _ET.parse(config['plex_preferences']).getroot()
        if _prefs.get('PlexOnlineToken'):
            tokens.append(('owner', _prefs.get('PlexOnlineToken')))
    except Exception:
        pass
    try:
        import bindings as _bindings
        for _nid, _ent in (_bindings.load(config) or {}).items():
            _enc = _ent.get('token_enc')
            if not _enc:
                continue
            try:
                tokens.append((str(_ent.get('plex_name') or _nid), _bindings.decrypt_token(config, _nid, _enc)))
            except Exception:
                continue
    except Exception:
        pass
    removed = 0
    for _label, _token in tokens:
        try:
            _status, _body = _pin.plex_request(_token, 'GET', '/playlists', timeout=20)
            if _status != 200:
                continue
            for _pl in _ET.fromstring(_body).iter('Playlist'):
                if not stale_tmp_playlist(_pl.attrib.get('title'), cutoff_ns):
                    continue
                try:
                    _pin.plex_request(_token, 'DELETE', '/playlists/' + str(_pl.attrib.get('ratingKey')), timeout=20)
                    removed += 1
                except Exception:
                    pass
        except Exception:
            continue
    if removed:
        print(time.strftime('%Y-%m-%d %H:%M:%S'), 'stale tmp playlist janitor removed=%d' % removed, flush=True)
    return removed


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    config = json.loads(Path(CONFIG).read_text(encoding='utf-8'))
    pin = _pin_module()
    if '--archive-month' in argv:
        idx = argv.index('--archive-month')
        if idx + 1 >= len(argv):
            print('--archive-month requires YYYY-MM')
            return 2
        return run_archive_month_cli(config, argv[idx + 1])
    owner = next((u for u in accounts(config) if u[1] == OWNER), None)
    if not owner:
        raise SystemExit('owner %s not found' % OWNER)
    client = Client(config.get('nav_url', 'http://127.0.0.1:4533'), owner[1], owner[2])

    now_month = pin.current_month()
    month_state = pin.load_monthly_state(config)
    entry = pin.chart_month_state(month_state, CHART_KEY)
    prev_month = entry.get('active_month') or now_month
    switched = prev_month < now_month
    if switched:
        covers = pin.ensure_covers()
        archive_result = _archive_active(config, prev_month, client, pin, covers)
        ok = archive_result['navidrome'].get('action') != 'error' and not archive_result['plex'].get('errors')
        entry['archives'][prev_month] = {
            'name': pin.archive_playlist_name(PLEX_BASE_NAME, prev_month),
            'at': int(time.time()),
            'navidrome': archive_result['navidrome'],
            'plex': {
                'created': len(archive_result['plex'].get('created') or []),
                'existing': len(archive_result['plex'].get('existing') or []),
                'errors': len(archive_result['plex'].get('errors') or []),
            },
        }
        pin.save_monthly_state(config, month_state, changed_keys=[CHART_KEY])
        if not ok:
            print('archive failed for %s; keep current active playlist' % prev_month)
            print(json.dumps(archive_result, ensure_ascii=False)[:800])
            return 1

    try:
        playlist = pi.fetch_netease(SOURCE)
        tracks = list((playlist or {}).get('tracks') or [])[:LIMIT]
    except Exception as error:
        print('skip: fetch failed, keep current chart: %s' % str(error)[:120])
        return 1
    projection = load_projection(config)
    matched, missing = match_hot_tracks(tracks, projection, client=client,
                                         nav_db=config.get('nav_db'))
    matched, removed = pi.dedupe_by_plex(config, matched)
    active_ids = select_active_ids(matched, MIN_MATCH)
    if active_ids is None:
        print('skip: only %d/%d matched (threshold %d), keep current chart' % (
            len(matched), len(tracks), MIN_MATCH))
        return 1
    # 严格按当日真实榜单顺序写入；不再合并本月历史曲目（掉榜即移除）。
    active_ids, deduped_extra = pi.dedupe_by_plex(config, active_ids)
    if len(active_ids) < MIN_MATCH:
        print('skip: after dedupe only %d matched (threshold %d), keep current chart' % (
            len(active_ids), MIN_MATCH))
        return 1

    try:
        existing_row = _find_active_row(client)
    except PlaylistLookupError as error:
        print('skip: %s; keep current chart' % error)
        return 1
    existing = existing_row['id'] if existing_row else None
    existing_comment = (existing_row or {}).get('comment') or ''

    # 缺失曲目自动提交 MusicOps 入库（Qobuz→AM→流媒体回退）
    ingest_missing(config, missing)

    args = {'name': PLAYLIST_NAME, 'songId': active_ids, 'public': 'true'}
    if existing:
        args['playlistId'] = existing
    result = None
    last_err = None
    for attempt in range(3):
        try:
            result = client.call('createPlaylist', **args)
            break
        except Exception as error:
            last_err = error
            print('createPlaylist retry %d/3: %s' % (attempt + 1, str(error)[:100]), flush=True)
            if attempt + 1 < 3:
                time.sleep(2.0 * (2 ** attempt))
    if result is None:
        print('failed: navidrome createPlaylist after 3 attempts: %s' % str(last_err)[:120])
        return 1
    pid = (result.get('playlist') or {}).get('id')
    if not pid:
        print('failed: navidrome did not confirm')
        return 1
    try:
        client.call('updatePlaylist', playlistId=pid, public='true')
    except Exception:
        pass
    try:
        client.call('updatePlaylist', playlistId=pid,
                    comment=pin.apply_presented_signature(existing_comment))
    except Exception as error:
        print('comment warning: %s' % str(error)[:120])

    # 镜像活跃热歌榜到 Plex 全部账号（月度切换时先归档旧月副本）
    nav_tracks = (projection or {}).get('nav_tracks') or {}
    chart_keys = [str(nav_tracks[song_id]) for song_id in active_ids if nav_tracks.get(song_id)]
    plex_result = mirror_hot_plex(config, projection, chart_keys, preserve=False, active_count=len(active_ids))

    if switched:
        if not plex_result.get('errors'):
            entry = pin.chart_month_state(month_state, CHART_KEY)
            entry['active_month'] = now_month
            entry['month'] = now_month
            month_state['active_month'] = now_month
            pin.save_monthly_state(config, month_state, changed_keys=[CHART_KEY])
        else:
            print('month switch deferred for %s: plex mirror had %d errors' % (
                now_month, len(plex_result.get('errors') or [])))
    else:
        entry = pin.chart_month_state(month_state, CHART_KEY, now=time.time())
        month_state['active_month'] = now_month
        pin.save_monthly_state(config, month_state, changed_keys=[CHART_KEY])

    actual = client.call('getPlaylist', id=pid).get('playlist') or {}
    pin_code = run_pin()
    print('ok: %s -> %s, %d tracks (deduped %d, from %d, missing %d, plex errors %d, pin %s)' % (
        'updated' if existing else 'created', pid, len(actual.get('entry') or []),
        removed + deduped_extra, len(tracks), len(missing), len(plex_result.get('errors') or []), pin_code))
    return 0 if not (plex_result.get('errors') or pin_code) else 1


if __name__ == '__main__':
    if '--ingest-only' in sys.argv:
        import json as _json
        from pathlib import Path as _Path
        _cfg = _json.loads(_Path(CONFIG).read_text(encoding='utf-8'))
        retry_pending(_cfg)
        sys.exit(0)
    sys.exit(main())
