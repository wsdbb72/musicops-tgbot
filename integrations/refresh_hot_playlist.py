#!/usr/bin/env python3
"""定时刷新「热歌榜」公共歌单（Navidrome public playlist，所有用户可见）。

- 源：网易云热歌榜
- 所有者：管理员 madun（账号稳定，不会因普通用户注销而丢失）
- 只取前 LIMIT 首：榜单尾部多为新歌，库内命中率低，写入意义不大
- 命中数过低时不更新，避免把已有歌单清空
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, '/opt/navidrome-plex')

from daily import Client, accounts          # noqa: E402
import playlist_import as pi               # noqa: E402

CONFIG = '/opt/navidrome-plex/account-config.json'
SOURCE = 'https://music.163.com/playlist?id=3778678'
OWNER = 'madun'
PLAYLIST_NAME = '# 网易云热歌榜'
LEGACY_NAMES = {'热歌榜 · 每日更新', '网易云热歌榜', '01 · 网易云热歌榜'}
LIMIT = 100
MIN_MATCH = 10


def ingest_missing(config, missing):
    """把榜单里库里没有的歌提交 MusicOps 入库，按整张专辑下载。

    MusicOps 队列串行，忙时会返回 POLICY_BLOCKED（已有任务在跑）。
    这种情况把曲目记进 pending，由每小时的 hot-ingest-retry 补提交。
    """
    import musicops_bridge
    ids = ['netease:' + str(t.get('id')) for t in missing if t.get('id')]
    state_path = Path(config['state_dir']) / 'hot-playlist-ingest.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    # 上次没提交成功的曲目优先重试
    todo = list(dict.fromkeys((state.get('pending') or []) + ids))
    if not todo:
        print('ingest: 无可提交曲目（榜单条目缺少 song id）')
        return
    today = time.strftime('%Y-%m-%d')
    if state.get('date') == today and set(state.get('ids') or []) == set(todo):
        print('ingest: 今日已提交同样 %d 首，跳过' % len(todo))
        return
    try:
        result = musicops_bridge.submit_workflow(todo, prefer_full_album=True)
    except Exception as error:
        state['pending'] = todo
        state['last_error'] = str(error)[:120]
        state['at'] = time.time()
        state_path.write_text(json.dumps(state, ensure_ascii=False))
        print('ingest: 队列忙，%d 首已记入待提交（下次重试）：%s' % (len(todo), str(error)[:70]))
        return
    state_path.write_text(json.dumps({'date': today, 'ids': todo, 'at': time.time(),
                                      'submitted': len(todo),
                                      'job': str(result.get('job_id') or '')}, ensure_ascii=False))
    print('ingest: 已提交 %d 首（全专辑）-> %s' % (
        len(todo), str(result.get('job_id') or result)[:60]))


def retry_pending(config):
    """只重试上次未提交成功的曲目（由每小时 timer 调用）。"""
    state_path = Path(config['state_dir']) / 'hot-playlist-ingest.json'
    if not state_path.exists():
        return
    state = json.loads(state_path.read_text())
    pending = state.get('pending') or []
    if not pending:
        return
    ingest_missing(config, [{'id': x.split(':', 1)[1]} for x in pending if ':' in x])



def main():
    config = json.loads(Path(CONFIG).read_text())
    owner = next((u for u in accounts(config) if u[1] == OWNER), None)
    if not owner:
        raise SystemExit('owner %s not found' % OWNER)
    client = Client(config.get('nav_url', 'http://127.0.0.1:4533'), owner[1], owner[2])

    playlist = pi.fetch_netease(SOURCE)
    tracks = playlist['tracks'][:LIMIT]
    matched, missing = [], []
    for track in tracks:
        hit = pi.search_one(client, track)
        if hit:
            matched.append(hit['id'])
        else:
            missing.append(track)
    matched, removed = pi.dedupe_by_plex(config, matched)
    if len(matched) < MIN_MATCH:
        print('skip: only %d/%d matched (threshold %d)' % (len(matched), len(tracks), MIN_MATCH))
        return 1

    # 缺失曲目自动入库（按全专辑下载）
    ingest_missing(config, missing)

    existing = None
    existing_comment = ''
    for row in client.call('getPlaylists').get('playlists', {}).get('playlist', []):
        if row.get('name') in ({PLAYLIST_NAME} | LEGACY_NAMES) and row.get('owner') == OWNER:
            existing = row['id']
            existing_comment = row.get('comment') or ''
            break

    args = {'name': PLAYLIST_NAME, 'songId': matched, 'public': 'true'}
    if existing:
        args['playlistId'] = existing
    result = client.call('createPlaylist', **args)
    pid = (result.get('playlist') or {}).get('id')
    if not pid:
        print('failed: navidrome did not confirm')
        return 1
    # 明确锁定公开可见（部分版本 createPlaylist 不认 public 参数）
    try:
        client.call('updatePlaylist', playlistId=pid, public='true')
    except Exception:
        pass
    from pin_chart_playlists import apply_presented_signature
    try:
        client.call('updatePlaylist', playlistId=pid,
                    comment=apply_presented_signature(existing_comment))
    except Exception as error:
        print('comment warning: %s' % str(error)[:120])
    actual = client.call('getPlaylist', id=pid).get('playlist') or {}
    print('ok: %s -> %s, %d tracks (deduped %d, from %d)' % (
        'updated' if existing else 'created', pid, len(actual.get('entry') or []), removed, len(tracks)))
    return 0


if __name__ == '__main__':
    if '--ingest-only' in sys.argv:
        import json as _json
        from pathlib import Path as _Path
        _cfg = _json.loads(_Path(CONFIG).read_text())
        retry_pending(_cfg)
        sys.exit(0)
    sys.exit(main())
