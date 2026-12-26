"""v1.0.34 管理员命令 /userid 查询与手动绑定测试。"""

import sqlite3
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / 'integrations')):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _make_service(tmp_path):
    import account_service

    nav_db = tmp_path / 'nav.db'
    with sqlite3.connect(nav_db) as con:
        con.executescript('''
            CREATE TABLE user(id TEXT PRIMARY KEY, user_name TEXT, is_admin INT, token_epoch INT);
            CREATE TABLE user_library(user_id TEXT, library_id INT);
            INSERT INTO user VALUES('nav-101', 'alice', 0, 1);
            INSERT INTO user VALUES('nav-202', 'bob', 0, 2);
            INSERT INTO user_library VALUES('nav-101', 1);
            INSERT INTO user_library VALUES('nav-202', 1);
        ''')

    cfg = {
        'state_dir': str(tmp_path),
        'account_db': str(tmp_path / 'accounts.sqlite'),
        'nav_db': str(nav_db),
        'account_api_secret': 'test-secret-123456',
        'admin_tg_id': 9999,
    }
    svc = account_service.AccountService(cfg)
    svc.commit_pair = lambda _tg: None
    with svc.db() as db:
        db.execute(
            'INSERT INTO accounts(tg_id, nav_id, nav_username, nav_epoch, plex_id, plex_username, plex_email, plex_auth_enc, pair_state) '
            'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (1001, 'nav-101', 'alice', 1, 'plex-101', 'alice_p', 'alice@example.com', 'SECRET_ENC', 'ready'),
        )
    return svc


def test_admin_users_backend_list_filter_and_bind(tmp_path):
    import account_extras
    from account_service import AccountError

    svc = _make_service(tmp_path)

    # 非管理员拒绝
    with pytest.raises(AccountError) as exc:
        account_extras.dispatch(svc, 1001, 'admin_users', {'op': 'list'})
    assert exc.value.code == 'admin_required'

    # 管理员查询全部（不泄露加密 token）
    res = account_extras.dispatch(svc, 9999, 'admin_users', {'op': 'list'})
    assert res['total'] == 1
    u = res['users'][0]
    assert u['tg_id'] == 1001
    assert u['nav_id'] == 'nav-101'
    assert u['plex_id'] == 'plex-101'
    assert u['plex_email'] == 'alice@example.com'
    assert 'plex_auth_enc' not in u

    # 关键词筛选
    filtered = account_extras.dispatch(svc, 9999, 'admin_users', {'op': 'list', 'query': 'alice@example'})
    assert filtered['total'] == 1
    empty = account_extras.dispatch(svc, 9999, 'admin_users', {'op': 'list', 'query': 'nobody'})
    assert empty['total'] == 0

    # 管理员手动绑定新用户（Navi + Plex）
    bound = account_extras.dispatch(svc, 9999, 'admin_users', {
        'op': 'bind',
        'target_tg_id': 2002,
        'nav_username': 'bob',
        'plex_email': 'bob@example.com',
        'plex_username': 'bob_p',
        'plex_id': 'plex-202',
    })
    bu = bound['user']
    assert bu['tg_id'] == 2002
    assert bu['nav_id'] == 'nav-202'
    assert bu['nav_username'] == 'bob'
    assert bu['plex_id'] == 'plex-202'
    assert bu['plex_email'] == 'bob@example.com'

    # 已被他人占用的 Navidrome 账号应拒绝冲突覆盖
    with pytest.raises(AccountError) as conflict_exc:
        account_extras.dispatch(svc, 9999, 'admin_users', {
            'op': 'bind',
            'target_tg_id': 3003,
            'nav_username': 'alice',
        })
    assert conflict_exc.value.code == 'conflict'


def test_bot_userid_command_permissions_and_flow(tmp_path, monkeypatch):
    import bot_accounts as ba
    import account_extras
    from account_service import AccountError

    svc = _make_service(tmp_path)
    monkeypatch.setenv('ADMIN_TG_ID', '9999')

    class _LocalClient:
        def call(self, uid, action, **data):
            try:
                res = account_extras.dispatch(svc, uid, action, data)
                return {'ok': True, **res}
            except AccountError as err:
                return {'ok': False, 'code': err.code, 'message': err.message}

    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append((chat, text)),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=_LocalClient(),
    )

    # 非管理员私聊拒绝
    assert ui.handle_message({'text': '/userid', 'from': {'id': 1001}, 'chat': {'id': 1001, 'type': 'private'}}) is True
    assert '仅管理员可用' in sent[-1][1]

    # 管理员群聊拒绝
    assert ui.handle_message({'text': '/userid', 'from': {'id': 9999}, 'chat': {'id': -100, 'type': 'group'}}) is True
    assert '私聊' in sent[-1][1]

    # 管理员查询
    assert ui.handle_message({'text': '/userid', 'from': {'id': 9999}, 'chat': {'id': 9999, 'type': 'private'}}) is True
    txt = sent[-1][1]
    assert '1001' in txt and 'nav-101' in txt and 'plex-101' in txt and 'alice@example.com' in txt

    # 管理员一步手动绑定 Navi + Plex
    assert ui.handle_message({
        'text': '/userid bind 2002 bob bob@example.com plex-202',
        'from': {'id': 9999},
        'chat': {'id': 9999, 'type': 'private'},
    }) is True
    bind_txt = sent[-1][1]
    assert '手动绑定已更新' in bind_txt and 'nav-202' in bind_txt and 'bob@example.com' in bind_txt
