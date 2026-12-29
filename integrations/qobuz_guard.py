#!/usr/bin/env python3
"""Qobuz 登录凭据健康巡检与连续失败防抖告警守卫。

定期调用 MusicOps `POST /v1/settings/streaming/qobuz/test`：
  - 保留与生产环境完全兼容的配置/密码/状态文件路径；
  - 400（尚未配置凭据）与 5xx/网络瞬断不计入认证失效，避免误报；
  - 单次检测到 401 / 认证失效时先短间隔复检，且仅累计 `consecutive_failures=1` 不立即告警；
  - 连续 >= 2 轮确认失效才通过 `Activity.alert('qobuz-auth', ...)` 私聊通知管理员，
    指引私聊机器人发送 `/qobuz_auth` 快捷更新 `user_auth_token`；
  - 检测到恢复正常时立即归零 `consecutive_failures` 并调用
    `activity.recovered('qobuz-auth', ..., notify=False)`。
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
except ImportError:
    from integrations.activity import Activity  # noqa: E402

LOG = logging.getLogger('qobuz-guard')

DEFAULT_CONFIG_PATH = '/opt/navidrome-plex/account-config.json'
DEFAULT_PASSWORD_PATH = '/opt/stack/musicops/config/web-password'
DEFAULT_TEST_URL = 'http://127.0.0.1:8080/v1/settings/streaming/qobuz/test'
DEFAULT_STATE_FILE = '/opt/navidrome-plex/state/qobuz-auth-status.json'
ALERT_KEY = 'qobuz-auth'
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


def test_qobuz_auth(test_url=None, password_path=None, timeout: int = 20) -> tuple[int, dict]:
    """调用 POST /v1/settings/streaming/qobuz/test，返回 (http_status, payload_dict)。"""
    url = str(test_url or '').strip()
    if not url:
        base = os.environ.get('MUSICOPS_URL', '').strip().rstrip('/')
        url = (base + '/v1/settings/streaming/qobuz/test') if base else DEFAULT_TEST_URL
    password = read_musicops_password(password_path)
    auth = 'Basic ' + base64.b64encode(('musicops:' + password).encode('utf-8')).decode('ascii')
    req = urllib.request.Request(
        url,
        data=b'{}',
        headers={
            'Authorization': auth,
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, 'status', 200) or 200)
            raw = resp.read().decode('utf-8', 'replace')
            body = json.loads(raw) if raw.strip() else {}
            return status, body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, 'code', 0) or 0)
        raw = ''
        try:
            raw = exc.read().decode('utf-8', 'replace')
        except Exception:
            raw = ''
        try:
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            body = {'error': raw.strip()[:200]} if raw.strip() else {}
        if not isinstance(body, dict):
            body = {}
        return status, body


def _is_not_configured(status: int, payload: dict) -> bool:
    if status == 400:
        code = str(payload.get('code') or '').strip().upper()
        err = str(payload.get('error') or payload.get('message') or '').strip()
        if code == 'INVALID_REQUEST' or '尚未保存' in err or '未配置' in err:
            return True
    return False


def _is_auth_failure(status: int, payload: dict) -> bool:
    if status == 401:
        return True
    if payload.get('ok') is True:
        return False
    cls = str(payload.get('class') or '').strip().lower()
    if cls == 'auth':
        return True
    msg = ' '.join(
        str(payload.get(k) or '') for k in ('message', 'error', 'reason', 'code')
    ).lower()
    return any(
        kw in msg
        for kw in ('401', 'unauthorized', 'invalid token', 'invalid_token', 'auth failed', '认证失败', '凭据无效', '登录已过期', '已失效')
    )


def _deliver_pending(cfg) -> bool:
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
        LOG.warning('投递 Qobuz 告警队列失败（不影响本次巡检结果）: %s', type(exc).__name__)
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
    test_url=None,
    state_file=None,
    activity=None,
    recheck_delay: float = RECHECK_DELAY_SECONDS,
    failure_threshold: int = FAILURE_THRESHOLD,
    sleep_fn=time.sleep,
) -> dict:
    cfg = dict(config) if isinstance(config, dict) else load_config(config_path)
    cfg.setdefault('state_dir', os.environ.get('STATE_DIR', '').strip() or '/opt/navidrome-plex/state')
    env_state_file = os.environ.get('QOBUZ_AUTH_STATE_FILE', '').strip()
    if state_file is not None:
        state_path = Path(state_file)
    elif env_state_file:
        state_path = Path(env_state_file)
    elif cfg.get('state_dir'):
        state_path = Path(cfg['state_dir']) / 'qobuz-auth-status.json'
    else:
        state_path = Path(DEFAULT_STATE_FILE)

    prev = _load_state(state_path)
    try:
        prev_failures = max(0, int(prev.get('consecutive_failures') or 0))
    except (TypeError, ValueError):
        prev_failures = 0

    now = time.time()
    try:
        status_code, data = test_qobuz_auth(test_url=test_url, password_path=password_path)
    except Exception as exc:
        LOG.warning('检测 Qobuz 登录态网络异常（忽略本次不误报）: %s', exc)
        state = {
            'checked_at': now,
            'reachable': False,
            'valid': prev.get('valid'),
            'consecutive_failures': prev_failures,
            'alerted': False,
            'error': str(exc)[:300],
        }
        _save_state_atomic(state_path, state)
        return state

    if _is_not_configured(status_code, data):
        state = {
            'checked_at': now,
            'reachable': True,
            'configured': False,
            'valid': None,
            'consecutive_failures': 0,
            'alerted': False,
        }
        _save_state_atomic(state_path, state)
        return state

    valid = (status_code == 200 and bool(data.get('ok')))
    auth_failed = (not valid) and _is_auth_failure(status_code, data)

    if not valid and not auth_failed:
        # 502/503 或上游瞬断，不计入认证失效次数
        reason = str(data.get('message') or data.get('error') or f'HTTP {status_code}').strip()
        LOG.warning('Qobuz 巡检返回非认证类异常（忽略不误报）: status=%s reason=%s', status_code, reason[:160])
        state = {
            'checked_at': now,
            'reachable': True,
            'configured': True,
            'valid': prev.get('valid'),
            'consecutive_failures': prev_failures,
            'alerted': False,
            'http_status': status_code,
            'error': reason[:300],
        }
        _save_state_atomic(state_path, state)
        return state

    rechecked = False
    if auth_failed and recheck_delay and float(recheck_delay) > 0:
        rechecked = True
        try:
            sleep_fn(float(recheck_delay))
            retry_status, retry_data = test_qobuz_auth(test_url=test_url, password_path=password_path)
            if retry_status == 200 and bool(retry_data.get('ok')):
                status_code, data = retry_status, retry_data
                valid = True
                auth_failed = False
            elif not _is_auth_failure(retry_status, retry_data):
                # 复检变为非认证瞬断，不计入认证失效
                state = {
                    'checked_at': now,
                    'reachable': True,
                    'configured': True,
                    'valid': prev.get('valid'),
                    'consecutive_failures': prev_failures,
                    'alerted': False,
                    'rechecked': True,
                    'http_status': retry_status,
                }
                _save_state_atomic(state_path, state)
                return state
            else:
                status_code, data = retry_status, retry_data
        except Exception as exc:
            LOG.warning('Qobuz 复检请求异常: %s', exc)

    act = activity if activity is not None else Activity(cfg)
    threshold = max(1, int(failure_threshold or FAILURE_THRESHOLD))
    reason = str(data.get('message') or data.get('error') or '').strip()

    if valid:
        state = {
            'checked_at': now,
            'reachable': True,
            'configured': True,
            'valid': True,
            'consecutive_failures': 0,
            'threshold': threshold,
            'rechecked': rechecked,
            'alerted': False,
            'http_status': status_code,
            'lossless': bool(data.get('lossless')),
            'hires': bool(data.get('hires')),
        }
        _save_state_atomic(state_path, state)
        act.recovered(ALERT_KEY, 'Qobuz 登录凭据已恢复正常。', notify=False)
        _deliver_pending(cfg)
        return state

    failures = prev_failures + 1
    should_alert = failures >= threshold
    state = {
        'checked_at': now,
        'reachable': True,
        'configured': True,
        'valid': False,
        'consecutive_failures': failures,
        'threshold': threshold,
        'rechecked': rechecked,
        'alerted': should_alert,
        'http_status': status_code,
        'reason': reason[:300],
    }
    _save_state_atomic(state_path, state)
    if should_alert:
        msg = (
            f'Qobuz 登录凭据已连续 {failures} 次检测失效（HTTP {status_code}）。'
            + (f'\n原因：{reason[:160]}' if reason else '')
            + '\n请私聊机器人发送 /qobuz_auth 快捷更新 user_auth_token。'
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
