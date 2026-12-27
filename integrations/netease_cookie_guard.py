#!/usr/bin/env python3
"""网易云音乐 Cookie 健康巡检与连续失败防抖告警守卫。

定期查询 MusicOps `/v1/settings/streaming/netease/status`：
  - 保留与生产环境完全兼容的配置/密码/状态文件路径；
  - 单次检测 `logged_in=False` 时先短间隔复检，且仅累计 `consecutive_failures=1` 不立即误报；
  - 连续 >= 2 轮确认失效才通过 `Activity.alert('netease-cookie', ...)` 通知管理员，
    并指引私聊机器人发送 `/ncm_auth` 扫码一键刷新；
  - 检测到恢复（`logged_in=True`）时立即归零 `consecutive_failures` 并调用
    `activity.recovered('netease-cookie', ..., notify=False)`。
"""
import base64
import json
import logging
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

try:
    from activity import Activity  # noqa: E402
except ImportError:  # 兼容以包方式导入（integrations.netease_cookie_guard）
    from integrations.activity import Activity  # noqa: E402

LOG = logging.getLogger('netease-cookie-guard')

DEFAULT_CONFIG_PATH = '/opt/navidrome-plex/account-config.json'
DEFAULT_PASSWORD_PATH = '/opt/stack/musicops/config/web-password'
DEFAULT_STATUS_URL = 'http://127.0.0.1:8080/v1/settings/streaming/netease/status'
DEFAULT_STATE_FILE = '/opt/navidrome-plex/state/netease-cookie-status.json'
ALERT_KEY = 'netease-cookie'
FAILURE_THRESHOLD = 2
RECHECK_DELAY_SECONDS = 3.0


def load_config(config_path=None) -> dict:
    path = Path(config_path or os.environ.get('ACCOUNT_CONFIG_PATH', '') or DEFAULT_CONFIG_PATH)
    cfg = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if isinstance(data, dict):
                cfg = data
        except Exception as exc:
            LOG.warning('读取配置文件失败 %s: %s', path, exc)
    cfg.setdefault('state_dir', os.environ.get('STATE_DIR', '').strip() or '/opt/navidrome-plex/state')
    return cfg


def read_musicops_password(password_path=None) -> str:
    env_tok = os.environ.get('MUSICOPS_TOKEN', '').strip()
    if env_tok:
        return env_tok
    path = Path(password_path or os.environ.get('MUSICOPS_PASSWORD_FILE', '') or DEFAULT_PASSWORD_PATH)
    return path.read_text(encoding='utf-8').strip()


def fetch_netease_status(status_url=None, password_path=None, timeout: int = 15) -> dict:
    url = str(status_url or '').strip()
    if not url:
        base = os.environ.get('MUSICOPS_URL', '').strip().rstrip('/')
        url = (base + '/v1/settings/streaming/netease/status') if base else DEFAULT_STATUS_URL
    password = read_musicops_password(password_path)
    auth = 'Basic ' + base64.b64encode(('musicops:' + password).encode('utf-8')).decode('ascii')
    req = urllib.request.Request(
        url,
        headers={'Authorization': auth, 'Accept': 'application/json'},
        method='GET',
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8', 'replace')
        body = json.loads(raw) if raw.strip() else {}
    return body if isinstance(body, dict) else {}


def _extract_field(payload, *keys):
    if not isinstance(payload, dict):
        return None
    sources = [payload]
    for nest in ('data', 'result', 'status', 'account', 'profile'):
        val = payload.get(nest)
        if isinstance(val, dict):
            sources.append(val)
    for src in sources:
        for key in keys:
            if key in src and src[key] is not None and src[key] != '':
                return src[key]
    return None


def _parse_logged_in(payload) -> bool:
    val = _extract_field(payload, 'logged_in', 'loggedIn', 'valid', 'authenticated')
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ('true', '1', 'yes', 'ok', 'valid', 'logged_in', 'authenticated')
    # 兼容仅返回 saved/expired 的接口形态
    saved = _extract_field(payload, 'saved')
    expired = _extract_field(payload, 'expired')
    if saved is not None and expired is not None:
        return bool(saved) and not bool(expired)
    return False


def _deliver_pending(cfg) -> bool:
    """触发既有 reports.send_pending 投递队列；兼容仓库内 integrations/ 与服务器平铺目录。

    仓库内精简测试环境可能没有 reports.py，此时安静跳过，不影响巡检与状态落盘。
    """
    try:
        try:
            from reports import send_pending  # type: ignore
        except ImportError:
            try:
                from integrations.reports import send_pending  # type: ignore
            except ImportError:
                return False
        send_pending(cfg)
        return True
    except Exception as exc:
        LOG.warning('投递网易云告警队列失败（不影响本次巡检结果）: %s', type(exc).__name__)
        return False


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state_atomic(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=str(path.parent),
            prefix=path.name + '.',
            suffix='.tmp',
            delete=False,
        ) as tf:
            tmp_path = tf.name
            json.dump(state, tf, ensure_ascii=False, indent=2)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def check_once(
    *,
    config=None,
    config_path=None,
    password_path=None,
    status_url=None,
    state_file=None,
    activity=None,
    recheck_delay: float = RECHECK_DELAY_SECONDS,
    failure_threshold: int = FAILURE_THRESHOLD,
    sleep_fn=time.sleep,
) -> dict:
    cfg = dict(config) if isinstance(config, dict) else load_config(config_path)
    cfg.setdefault('state_dir', os.environ.get('STATE_DIR', '').strip() or '/opt/navidrome-plex/state')
    env_state_file = os.environ.get('NETEASE_COOKIE_STATE_FILE', '').strip()
    if state_file is not None:
        state_path = Path(state_file)
    elif env_state_file:
        state_path = Path(env_state_file)
    elif cfg.get('state_dir'):
        state_path = Path(cfg['state_dir']) / 'netease-cookie-status.json'
    else:
        state_path = Path(DEFAULT_STATE_FILE)

    prev = _load_state(state_path)
    try:
        prev_failures = max(0, int(prev.get('consecutive_failures') or 0))
    except (TypeError, ValueError):
        prev_failures = 0

    now = time.time()
    try:
        data = fetch_netease_status(status_url=status_url, password_path=password_path)
    except Exception as exc:
        LOG.warning('查询网易云 Cookie 状态失败（忽略本次不误报）: %s', exc)
        state = {
            'checked_at': now,
            'reachable': False,
            'logged_in': prev.get('logged_in'),
            'consecutive_failures': prev_failures,
            'alerted': False,
            'error': str(exc)[:300],
        }
        _save_state_atomic(state_path, state)
        return state

    logged_in = _parse_logged_in(data)
    rechecked = False
    if not logged_in and recheck_delay and float(recheck_delay) > 0:
        rechecked = True
        try:
            sleep_fn(float(recheck_delay))
            retry_data = fetch_netease_status(status_url=status_url, password_path=password_path)
            if _parse_logged_in(retry_data):
                data = retry_data
                logged_in = True
        except Exception as exc:
            LOG.warning('网易云 Cookie 复检请求异常: %s', exc)

    act = activity if activity is not None else Activity(cfg)
    nickname = str(_extract_field(data, 'nickname', 'user_name', 'username', 'account_name') or '').strip()
    vip_type = _extract_field(data, 'vip_type', 'vipType', 'vip_level', 'vip')
    reason = str(_extract_field(data, 'error', 'reason', 'message') or '').strip()
    threshold = max(1, int(failure_threshold or FAILURE_THRESHOLD))

    if logged_in:
        state = {
            'checked_at': now,
            'reachable': True,
            'logged_in': True,
            'consecutive_failures': 0,
            'threshold': threshold,
            'rechecked': rechecked,
            'alerted': False,
            'nickname': nickname,
            'vip_type': vip_type,
        }
        _save_state_atomic(state_path, state)
        act.recovered(ALERT_KEY, '网易云音乐登录会话已恢复正常。', notify=False)
        _deliver_pending(cfg)
        return state

    failures = prev_failures + 1
    should_alert = failures >= threshold
    state = {
        'checked_at': now,
        'reachable': True,
        'logged_in': False,
        'consecutive_failures': failures,
        'threshold': threshold,
        'rechecked': rechecked,
        'alerted': should_alert,
        'nickname': nickname,
        'vip_type': vip_type,
        'reason': reason,
    }
    _save_state_atomic(state_path, state)
    if should_alert:
        msg = (
            f'网易云音乐登录 Cookie 已连续 {failures} 次检测失效。'
            + (f'\n原因：{reason[:160]}' if reason else '')
            + '\n请私聊机器人发送 /ncm_auth 扫码一键刷新（或更新 MusicOps 设置）。'
        )
        act.alert(ALERT_KEY, msg)
        _deliver_pending(cfg)
    return state


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    res = check_once()
    print(json.dumps(res, ensure_ascii=False))


if __name__ == '__main__':
    main()
