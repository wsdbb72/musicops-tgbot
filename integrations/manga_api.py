#!/usr/bin/env python3
"""smanga 宿主机受限 API 服务（127.0.0.1:9700，供 tg-dj 容器调用）。

接口：
  GET  /health
  POST /manga/user          {"username": "...", "password": "...", "token": "..."}
  POST /manga/bind          {"username": "...", "password": "...", "token": "..."}
  POST /manga/search        {"query": "...", "token": "..."}
  POST /manga/add           {"target": "<url_or_uuid>", "token": "..."}
  POST /manga/update        {"token": "..."}
  POST /manga/status        {"token": "..."}
  POST /manga/library/search{"query": "...", "token": "..."}
  POST /manga/library/check {"mangaIds": [...], "token": "..."}
"""
import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, "/opt/manga-ops")
import md_core as C
import md_add_one

PORT = 9700
MAX_BODY_BYTES = 65536
CONTAINER = 'smanga-mysql'
DB = 'wsdbb72'
TOKEN_FILE = Path('/opt/navidrome-plex/state/manga-api-token')
LOG = Path('/var/log/manga-api.log')
_active_tasks_lock = threading.Lock()
_active_tasks = {}


def log(msg):
    line = '%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        with LOG.open('a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass


def mysql(sql, timeout=30):
    return subprocess.run(
        [
            'docker', 'exec', '-i', CONTAINER,
            'sh', '-c', 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot -N "$1"',
            '--', DB,
        ],
        input=sql, capture_output=True, text=True, timeout=timeout)


def create_user(username, password):
    if not re.fullmatch(r'[A-Za-z0-9_.\-]{3,20}', username):
        return False, '账号只能包含字母/数字/下划线/点/横线，3-20 位'
    if len(password) < 6 or len(password) > 64:
        return False, '密码长度需 6-64 位'

    pw_md5 = hashlib.md5(password.encode()).hexdigest()
    esc_user = C.esc(username)
    check = mysql("SELECT COUNT(*) FROM user WHERE userName=%s;" % esc_user)
    if check.returncode != 0:
        log('check failed: %s' % check.stderr[:200])
        return False, '数据库查询失败'
    if (check.stdout or '').strip() not in ('', '0'):
        return False, '账号 %s 已存在' % username

    sql = ("START TRANSACTION;\n"
           "INSERT INTO user (userName, passWord, role, mediaPermit) "
           "VALUES (%s, %s, 'user', 'all');\n"
           "SET @uid = LAST_INSERT_ID();\n"
           "INSERT INTO mediaPermisson (userId, mediaId) SELECT @uid, mediaId FROM media;\n"
           "COMMIT;\n"
           % (esc_user, C.esc(pw_md5)))
    result = mysql(sql)
    if result.returncode != 0:
        log('insert failed: %s' % result.stderr[:300])
        return False, '创建失败，请稍后重试或联系管理员'

    verify = mysql("SELECT userId, role, mediaPermit FROM user WHERE userName=%s;" % esc_user)
    log('created %s -> %s' % (username, verify.stdout.strip()[:80]))
    count = mysql("SELECT COUNT(*) FROM mediaPermisson p JOIN user u ON u.userId=p.userId "
                  "WHERE u.userName=%s;" % esc_user)
    return True, '已创建，可访问 %s 个媒体库' % (count.stdout or '0').strip()


def bind_user(username, password):
    """只读校验已有 smanga 账号密码，不修改漫画库数据。"""
    username = str(username or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.\-]{3,20}', username):
        return False, '账号格式不正确', None
    if not password:
        return False, '请输入密码', None
    pw_md5 = hashlib.md5(str(password).encode()).hexdigest()
    try:
        rows = C.rows(
            "SELECT userId, userName, passWord, role, mediaPermit FROM user "
            "WHERE userName=%s LIMIT 1;" % C.esc(username), timeout=30)
    except Exception as error:
        log('bind query failed: %s' % error)
        return False, '数据库查询失败', None
    if not rows:
        return False, '账号不存在', None
    row = rows[0]
    stored = str(row.get('passWord') or '').strip().lower()
    if not hmac.compare_digest(stored, pw_md5):
        return False, '账号或密码错误', None
    return True, '绑定成功', {
        'username': str(row.get('userName') or username),
        'role': str(row.get('role') or 'user'),
    }


def _to_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _clean_manga_ids(raw, limit=500):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:limit]:
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in out:
            out.append(val)
    return out


def _latest_chapters(chapter_ids):
    ids = [int(x) for x in chapter_ids if _to_int(x) > 0]
    if not ids:
        return {}
    rows = C.rows(
        "SELECT chapterId, mangaId, chapterName, chapterNumber FROM chapter "
        "WHERE deleteFlag=0 AND chapterId IN (%s);" % ','.join(str(x) for x in sorted(set(ids))),
        timeout=30)
    out = {}
    for row in rows:
        cid = _to_int(row.get('chapterId'))
        if cid:
            out[cid] = row
    return out


def search_library(query):
    """只读搜索 smanga 库内漫画（按名称匹配），返回最新话基线用于订阅。"""
    q = re.sub(r'[\\%_]+', ' ', str(query or '').strip())[:60].strip()
    if not q:
        return False, '请输入漫画名称', []
    like = C.esc('%' + q + '%')
    exact = C.esc(q)
    rows = C.rows(
        "SELECT m.mangaId AS mangaId, m.mangaName AS mangaName, "
        "COALESCE(m.author, '') AS author, "
        "(SELECT COUNT(*) FROM chapter c WHERE c.mangaId=m.mangaId AND c.deleteFlag=0) AS chapterCount, "
        "(SELECT COALESCE(MAX(c.chapterId), 0) FROM chapter c WHERE c.mangaId=m.mangaId AND c.deleteFlag=0) AS latestChapterId "
        "FROM manga m WHERE m.deleteFlag=0 "
        "AND (m.mangaName LIKE %s OR m.title LIKE %s) "
        "ORDER BY (m.mangaName = %s) DESC, chapterCount DESC, m.mangaId DESC LIMIT 8;"
        % (like, like, exact), timeout=30)
    latest_ids = [_to_int(r.get('latestChapterId')) for r in rows]
    chapter_map = _latest_chapters([x for x in latest_ids if x > 0])
    items = []
    for row in rows:
        mid = _to_int(row.get('mangaId'))
        if not mid:
            continue
        cid = _to_int(row.get('latestChapterId'))
        ch = chapter_map.get(cid, {})
        items.append({
            'mangaId': mid,
            'mangaName': str(row.get('mangaName') or '').strip(),
            'author': str(row.get('author') or '').strip(),
            'chapterCount': _to_int(row.get('chapterCount')),
            'latestChapterId': cid,
            'latestChapterName': str(ch.get('chapterName') or '').strip(),
            'latestChapterNumber': str(ch.get('chapterNumber') or '').strip(),
        })
    return True, '', items


def check_library(manga_ids):
    """只读查询指定漫画当前章节数与最新章节 ID，用于增量推送。"""
    ids = _clean_manga_ids(manga_ids)
    if not ids:
        return []
    stats = C.rows(
        "SELECT mangaId, COUNT(*) AS chapterCount, COALESCE(MAX(chapterId), 0) AS latestChapterId "
        "FROM chapter WHERE deleteFlag=0 AND mangaId IN (%s) GROUP BY mangaId;"
        % ','.join(str(x) for x in ids), timeout=30)
    chapter_map = _latest_chapters([_to_int(r.get('latestChapterId')) for r in stats])
    items = []
    for row in stats:
        mid = _to_int(row.get('mangaId'))
        cid = _to_int(row.get('latestChapterId'))
        if not mid:
            continue
        ch = chapter_map.get(cid, {})
        items.append({
            'mangaId': mid,
            'chapterCount': _to_int(row.get('chapterCount')),
            'latestChapterId': cid,
            'latestChapterName': str(ch.get('chapterName') or '').strip(),
            'latestChapterNumber': str(ch.get('chapterNumber') or '').strip(),
        })
    return items


def get_manga_status():
    rows = C.rows(
        "SELECT m.mediaId, m.mediaName, COUNT(x.mangaId) AS cnt "
        "FROM media m LEFT JOIN manga x ON x.mediaId=m.mediaId AND x.deleteFlag=0 "
        "WHERE m.deleteFlag=0 GROUP BY m.mediaId, m.mediaName ORDER BY m.mediaId;"
    )
    total = sum(int(r.get("cnt") or 0) for r in rows)
    last_upd = {}
    if os.path.isfile("/root/md_update_state.json"):
        try:
            with open("/root/md_update_state.json", encoding="utf-8") as f:
                last_upd = json.load(f)
        except Exception:
            pass
    with _active_tasks_lock:
        running = list(_active_tasks.keys())
    return {
        "ok": True,
        "total": total,
        "free_gb": round(C.free_gb(), 1),
        "media": [{"id": int(r["mediaId"]), "name": r["mediaName"], "count": int(r["cnt"] or 0)} for r in rows],
        "last_update": last_upd,
        "running": running,
    }


def trigger_add_async(target: str):
    mid = C.mid_of(target)
    if not mid:
        return False, "无效的 MangaDex 链接或 UUID"
    key = "add:" + mid
    with _active_tasks_lock:
        if key in _active_tasks:
            return True, "该漫画已在后台下载入库队列中，完成后会自动通知。"
        _active_tasks[key] = time.time()

    def _run():
        try:
            log(f"start add {mid}")
            res = md_add_one.add_manga_by_id(mid, notify_tg=True)
            log(f"done add {mid}: {res}")
            if not res.get("ok"):
                err_msg = html.escape(str(res.get('error') or '未知错误'))
                C.send_tg_report(f"⚠️ <b>漫画入库失败</b>\nID: <code>{html.escape(str(mid))}</code>\n原因：{err_msg}")
        except Exception as e:
            log(f"add {mid} exc: {e}")
            C.send_tg_report(f"⚠️ <b>漫画入库异常</b>\nID: <code>{html.escape(str(mid))}</code>\n原因：{html.escape(str(e))}")
        finally:
            with _active_tasks_lock:
                _active_tasks.pop(key, None)

    threading.Thread(target=_run, daemon=True).start()
    return True, f"已提交后台下载入库（{mid}），下载完会自动入库 sManga、生成封面并纳入每日追更。"


def trigger_update_async():
    key = "update"
    with _active_tasks_lock:
        if key in _active_tasks:
            return True, "追更与入库任务正在后台运行中，完成后会自动推送汇总。"
        _active_tasks[key] = time.time()

    def _run():
        try:
            log("start manual update+ingest")
            upd = subprocess.run(
                ["python3", "-u", "/opt/manga-ops/mdup_run.py", "--apply", "--max=100"],
                timeout=14400,
            )
            if upd.returncode != 0:
                log(f"manual update failed rc={upd.returncode}")
                C.send_tg_report(
                    f"⚠️ <b>漫画追更任务失败</b>\n"
                    f"脚本：<code>mdup_run.py</code>\n退出码：<code>{upd.returncode}</code>\n已跳过后续入库步骤，请检查宿主机日志。"
                )
                return
            ing = subprocess.run(["bash", "/opt/manga-ops/md_ingest.sh"], timeout=1800)
            if ing.returncode != 0:
                log(f"manual ingest failed rc={ing.returncode}")
                C.send_tg_report(
                    f"⚠️ <b>漫画入库任务失败</b>\n"
                    f"脚本：<code>md_ingest.sh</code>\n退出码：<code>{ing.returncode}</code>\n请检查宿主机日志。"
                )
                return
            log("done manual update+ingest")
        except Exception as e:
            log(f"manual update exc: {e}")
            try:
                C.send_tg_report(
                    f"⚠️ <b>漫画追更任务异常</b>\n原因：{html.escape(str(e)[:200])}"
                )
            except Exception:
                pass
        finally:
            with _active_tasks_lock:
                _active_tasks.pop(key, None)

    threading.Thread(target=_run, daemon=True).start()
    return True, "⚡ 已触发后台全量追更 + 增量入库 + 补封面，完成后会自动推送精简战报。"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/health':
            self._json(200, {'ok': True})
        else:
            self._json(404, {'ok': False, 'error': 'not found'})

    def do_POST(self):
        expected = TOKEN_FILE.read_text(encoding='utf-8').strip() if TOKEN_FILE.exists() else ''
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            self._json(400, {'ok': False, 'error': 'bad content-length'})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._json(413, {'ok': False, 'error': 'payload too large'})
            return
        try:
            raw_body = self.rfile.read(length) if length > 0 else b'{}'
            data = json.loads(raw_body or b'{}')
        except Exception:
            self._json(400, {'ok': False, 'error': 'bad json'})
            return
        if not isinstance(data, dict):
            self._json(400, {'ok': False, 'error': 'bad json'})
            return
        provided = str(data.get('token') or '')
        if not expected or not hmac.compare_digest(provided, expected):
            self._json(403, {'ok': False, 'error': 'forbidden'})
            return

        try:
            if self.path == '/manga/user':
                ok, message = create_user(str(data.get('username', '')).strip(), str(data.get('password', '')))
                self._json(200 if ok else 400, {'ok': ok, 'message': message})
            elif self.path == '/manga/bind':
                ok, message, info = bind_user(data.get('username'), str(data.get('password', '')))
                payload = {'ok': ok, 'message': message}
                if info:
                    payload.update(info)
                self._json(200 if ok else 400, payload)
            elif self.path == '/manga/library/search':
                ok, message, items = search_library(data.get('query', ''))
                self._json(200 if ok else 400, {'ok': ok, 'message': message, 'items': items})
            elif self.path == '/manga/library/check':
                self._json(200, {'ok': True, 'items': check_library(data.get('mangaIds'))})
            elif self.path == '/manga/search':
                q = str(data.get('query', '')).strip()
                if not q:
                    self._json(400, {'ok': False, 'message': '请输入漫画关键词'})
                    return
                items = md_add_one.search_mangadex(q, limit=6)
                self._json(200, {'ok': True, 'items': items})
            elif self.path == '/manga/add':
                ok, message = trigger_add_async(str(data.get('target', '')).strip())
                self._json(200 if ok else 400, {'ok': ok, 'message': message})
            elif self.path == '/manga/update':
                ok, message = trigger_update_async()
                self._json(200 if ok else 400, {'ok': ok, 'message': message})
            elif self.path == '/manga/status':
                self._json(200, get_manga_status())
            else:
                self._json(404, {'ok': False, 'error': 'not found'})
        except Exception as error:
            log('exception %s: %s' % (self.path, error))
            self._json(500, {'ok': False, 'message': '服务内部异常，请稍后重试'})


def main():
    if not TOKEN_FILE.exists():
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(os.urandom(24).hex(), encoding='utf-8')
        TOKEN_FILE.chmod(0o600)
    log('manga-api v2 started on 127.0.0.1:%d' % PORT)
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()


if __name__ == '__main__':
    sys.exit(main())
