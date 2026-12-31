"""Navidrome 歌单写入意图（recovery journal）持久化。

写入前落盘意图 → 写后强校验通过才清除；进程被超时 SIGTERM、网络抖动或即时恢复
也失败时，意图文件保留在 state/playlist-write-intents/，下一轮同步启动时自动把
残缺歌单补全/恢复到 expected_ids（幂等自愈）。library_sync 也会读取意图目录，
在 Navidrome 侧处于写入中断态时跳过该歌单的 Plex 镜像写入，防止残缺态污染 Plex。
"""
import json
import os
import re
import time
from pathlib import Path

INTENT_DIR_NAME = 'playlist-write-intents'


def intents_dir(config):
    state_dir = Path((config or {}).get('state_dir') or '')
    return state_dir / INTENT_DIR_NAME


def intent_path(config, key):
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', str(key or '')).strip('._')[:120]
    return intents_dir(config) / ((safe or 'intent') + '.json')


def save_intent(config, key, payload):
    """原子落盘写入意图（tmp + os.replace，进程任意时刻被杀都不留半截 JSON）。"""
    path = intent_path(config, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(payload or {})
    data.setdefault('key', str(key))
    data.setdefault('updated_at', time.time())
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, path)
    return path


def load_intent(config, key):
    try:
        data = json.loads(intent_path(config, key).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_intent(config, key):
    """只有写入完成并通过数量/顺序校验后才调用；文件不存在视为已清除。"""
    try:
        intent_path(config, key).unlink()
        return True
    except OSError:
        return False


def load_intents(config):
    """列出全部未完成意图；损坏/半截文件跳过（写入是原子的，理论上不会出现）。"""
    out = {}
    directory = intents_dir(config)
    try:
        paths = sorted(directory.glob('*.json'))
    except OSError:
        return out
    for path in paths:
        if path.name.endswith('.tmp'):
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out[str(data.get('key') or path.stem)] = data
    return out


def pending_nav_ids_and_names(config):
    """供 library_sync 判断：存在未完成意图的 nav 歌单 ID 与名称集合。"""
    nav_ids, names = set(), set()
    for data in load_intents(config).values():
        if data.get('nav_pl_id'):
            nav_ids.add(str(data['nav_pl_id']))
        name = str(data.get('name') or '').strip()
        if name:
            names.add(name)
    return nav_ids, names
