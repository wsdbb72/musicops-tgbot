"""v1.0.42 漫画菜单、单账号绑定限制与订阅新话推送测试。"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot_accounts as ba


class _FakeMangaApi:
    def __init__(self, handlers=None):
        self.handlers = handlers or {}
        self.calls = []

    def __call__(self, endpoint, payload=None, timeout=25):
        payload = payload or {}
        self.calls.append((endpoint, dict(payload)))
        handler = self.handlers.get(endpoint)
        if handler:
            return handler(payload)
        return {'ok': False, 'message': 'unexpected endpoint'}


def _make_ui(tmp_path, monkeypatch, client=None):
    monkeypatch.setenv('ADMIN_TG_ID', '9999')
    sent = []
    tg_calls = []

    def send(chat_id, text, keyboard=None):
        sent.append({'chat_id': chat_id, 'text': text, 'keyboard': keyboard})
        return {'ok': True}

    def tg(method, **kwargs):
        tg_calls.append((method, kwargs))
        return {'ok': True}

    class _Client:
        def call(self, uid, action, **data):
            if action == 'status':
                return {'ok': True, 'ready': True, 'navi': {'bound': True}}
            return {'ok': True}

    ui = ba.AccountUI(
        send,
        tg,
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=client or _Client(),
    )
    return ui, sent, tg_calls


def _msg(uid, text, *, chat_type='private', message_id=1):
    return {
        'text': text,
        'from': {'id': uid},
        'chat': {'id': uid, 'type': chat_type},
        'message_id': message_id,
    }


def _callback(uid, data, message_id=10):
    return {
        'id': 'cb-1',
        'data': data,
        'from': {'id': uid},
        'message': {'message_id': message_id, 'chat': {'id': uid, 'type': 'private'}},
    }


def test_manga_menu_route_and_legacy_subcommands(tmp_path, monkeypatch):
    api = _FakeMangaApi({
        '/manga/status': lambda p: {
            'ok': True, 'total': 12, 'free_gb': 88.5,
            'media': [{'name': '主库', 'count': 12}], 'last_update': {},
        },
        '/manga/search': lambda p: {'ok': True, 'items': [
            {'id': 'mid-1', 'title': '测试漫画', 'year': 2024, 'author': '作者', 'status': 'ongoing'},
        ]},
    })
    monkeypatch.setattr(ba, 'manga_api_call', api)
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)

    assert ui.handle_message(_msg(1001, '/manga')) is True
    menu = sent[-1]
    assert '漫画助手' in menu['text']
    assert '未绑定' in menu['text']
    callbacks = [btn['callback_data'] for row in menu['keyboard'] for btn in row]
    assert callbacks == ['mg:signup', 'mg:bind', 'mg:sub']

    # 菜单回调路由
    assert ui.handle_callback(_callback(1001, 'mg:menu')) is True
    assert sent[-1]['keyboard'][0][0]['callback_data'] == 'mg:signup'

    # 原有管理子命令仅管理员可用
    assert ui.handle_message(_msg(1001, '/manga status')) is True
    assert '仅管理员' in sent[-1]['text']
    assert ui.handle_message(_msg(9999, '/manga status')) is True
    assert 'sManga 漫画库状态' in sent[-1]['text']
    assert '总计' in sent[-1]['text']

    assert ui.handle_message(_msg(9999, '/manga search 测试')) is True
    assert sent[-1]['keyboard'][0][0]['callback_data'] == 'mg:add:mid-1'

    # 群聊仅提示私聊
    assert ui.handle_message(_msg(1001, '/manga', chat_type='group')) is True
    assert '请私聊' in sent[-1]['text']


def test_normal_user_single_manga_account_limit(tmp_path, monkeypatch):
    user_calls = []
    bind_calls = []

    def register(payload):
        user_calls.append(payload)
        return {'ok': True, 'message': '已创建'}

    def bind(payload):
        bind_calls.append(payload)
        return {'ok': True, 'username': payload['username'], 'role': 'user'}

    api = _FakeMangaApi({'/manga/user': register, '/manga/bind': bind})
    monkeypatch.setattr(ba, 'manga_api_call', api)
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)
    uid = 1001

    # 菜单注册：用户名 -> 密码 -> 自动视为已绑定
    ui.handle_callback(_callback(uid, 'mg:signup'))
    assert ui.handle_message(_msg(uid, 'alice01')) is True
    assert '密码' in sent[-1]['text']
    assert ui.handle_message(_msg(uid, 'secret11')) is True
    assert len(user_calls) == 1
    assert user_calls[0] == {'username': 'alice01', 'password': 'secret11'}
    assert '已注册并绑定' in sent[-1]['text']
    assert ui.state.get('manga-bindings:' + str(uid))[0]['username'] == 'alice01'

    # 已绑定后菜单注册、绑定按钮均被拦截，不再调用后端
    ui.handle_callback(_callback(uid, 'mg:signup'))
    assert '仅可绑定 1 个' in sent[-1]['text']
    assert ui.state.get('flow:' + str(uid)) is None
    ui.handle_callback(_callback(uid, 'mg:bind'))
    assert 'alice01' in sent[-1]['text']
    assert '仅可绑定 1 个' in sent[-1]['text']
    assert ui.state.get('flow:' + str(uid)) is None

    # 直接命令同样拦截
    ui.handle_message(_msg(uid, '/manga bob02 secret22'))
    assert '仅可绑定 1 个' in sent[-1]['text']
    ui.handle_message(_msg(uid, '/manga bind bob02 secret22'))
    assert '仅可绑定 1 个' in sent[-1]['text']
    assert len(user_calls) == 1
    assert len(bind_calls) == 0


def test_admin_exempt_from_single_manga_account_limit(tmp_path, monkeypatch):
    user_calls = []
    bind_calls = []

    def register(payload):
        user_calls.append(payload)
        return {'ok': True, 'message': '已创建'}

    def bind(payload):
        bind_calls.append(payload)
        return {'ok': True, 'username': payload['username'], 'role': 'admin'}

    api = _FakeMangaApi({'/manga/user': register, '/manga/bind': bind})
    monkeypatch.setattr(ba, 'manga_api_call', api)
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)
    uid = 9999

    assert ui.handle_message(_msg(uid, '/manga admin01 secret11')) is True
    assert len(user_calls) == 1

    ui.handle_callback(_callback(uid, 'mg:signup'))
    assert ui.state.get('flow:' + str(uid))['step'] == 'manga_signup_user'
    ui.handle_message(_msg(uid, 'admin02'))
    ui.handle_message(_msg(uid, 'secret22'))
    assert len(user_calls) == 2
    assert len(ui.state.get('manga-bindings:' + str(uid))) == 2

    # 管理员已绑定时点击绑定：展示状态并允许继续绑定
    ui.handle_callback(_callback(uid, 'mg:bind'))
    assert '当前已绑定' in sent[-1]['text']
    btn = [b for row in sent[-1]['keyboard'] for b in row
           if b.get('callback_data') == 'mg:bind_new']
    assert btn
    ui.handle_callback(_callback(uid, 'mg:bind_new'))
    ui.handle_message(_msg(uid, 'existing01'))
    ui.handle_message(_msg(uid, 'secret33'))
    assert len(bind_calls) == 1

    ui.handle_message(_msg(uid, '/manga bind existing02 secret44'))
    assert len(bind_calls) == 2
    bindings = ui.state.get('manga-bindings:' + str(uid))
    assert [b['username'] for b in bindings] == ['admin01', 'admin02', 'existing01', 'existing02']


def test_manga_subscription_search_list_and_cancel(tmp_path, monkeypatch):
    api = _FakeMangaApi({
        '/manga/library/search': lambda p: {'ok': True, 'items': [
            {
                'mangaId': 45583, 'mangaName': '为美好的世界献上祝福！', 'author': '作者A',
                'chapterCount': 21, 'latestChapterId': 424834,
                'latestChapterName': '第125话', 'latestChapterNumber': '21',
            },
            {
                'mangaId': 45568, 'mangaName': '灭鬼之刃', 'author': '作者B',
                'chapterCount': 207, 'latestChapterId': 424999,
                'latestChapterName': '第207话', 'latestChapterNumber': '207',
            },
        ]},
    })
    monkeypatch.setattr(ba, 'manga_api_call', api)
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)
    uid = 1001

    ui.handle_callback(_callback(uid, 'mg:sub'))
    cbs = [b['callback_data'] for row in sent[-1]['keyboard'] for b in row]
    assert {'mg:sub_search', 'mg:sub_list', 'mg:sub_cancel'} <= set(cbs)

    ui.handle_callback(_callback(uid, 'mg:sub_search'))
    assert ui.handle_message(_msg(uid, '美好')) is True
    pick_cbs = [b['callback_data'] for row in sent[-1]['keyboard'] for b in row]
    assert 'mg:sub_pick:45583' in pick_cbs

    # 一键订阅并用最新章节 ID 作为基线
    ui.handle_callback(_callback(uid, 'mg:sub_pick:45583'))
    assert '已订阅' in sent[-1]['text']
    subs = ui.state.get('manga-subs:' + str(uid))
    assert len(subs) == 1
    assert subs[0]['manga_id'] == 45583
    assert subs[0]['last_chapter_id'] == 424834
    assert subs[0]['last_count'] == 21

    # 重复点击幂等
    ui.handle_callback(_callback(uid, 'mg:sub_pick:45583'))
    assert len(ui.state.get('manga-subs:' + str(uid))) == 1

    ui.handle_callback(_callback(uid, 'mg:sub_list'))
    assert '为美好的世界献上祝福！' in sent[-1]['text']

    ui.handle_callback(_callback(uid, 'mg:sub_cancel'))
    del_cbs = [b['callback_data'] for row in sent[-1]['keyboard'] for b in row]
    assert 'mg:sub_del:45583' in del_cbs
    ui.handle_callback(_callback(uid, 'mg:sub_del:45583'))
    assert '已取消订阅' in sent[-1]['text']
    assert ui.state.get('manga-subs:' + str(uid)) == []


def test_manga_new_chapter_push_idempotent_and_retry(tmp_path, monkeypatch):
    uid_ok = 1001
    uid_fail = 1002
    api = _FakeMangaApi({
        '/manga/library/check': lambda p: {'ok': True, 'items': [
            {
                'mangaId': 45583, 'chapterCount': 23, 'latestChapterId': 424836,
                'latestChapterName': '第127话', 'latestChapterNumber': '23',
            },
        ]},
    })
    monkeypatch.setattr(ba, 'manga_api_call', api)
    ui, sent, _ = _make_ui(tmp_path, monkeypatch)

    def seed(uid):
        ui.state.put('manga-subs:' + str(uid), [{
            'manga_id': 45583, 'name': '为美好的世界献上祝福！',
            'last_chapter_id': 424834, 'last_count': 21,
        }])

    seed(uid_ok)
    seed(uid_fail)

    # 第一次推送：1002 发送失败，基线保留待重试
    original_send = ui.send

    def flaky_send(chat_id, text, keyboard=None):
        if chat_id == uid_fail:
            return {'ok': False}
        return original_send(chat_id, text, keyboard=keyboard)

    ui.send = flaky_send
    ui.poll_manga_updates(force=True)
    push_msgs = [m for m in sent if '更新了' in m['text']]
    assert [m['chat_id'] for m in push_msgs] == [uid_ok]
    assert '更新了 2 话' in push_msgs[0]['text']
    assert '第127话' in push_msgs[0]['text']
    mark = len(sent)
    assert api.calls[-1][0] == '/manga/library/check'
    assert api.calls[-1][1]['mangaIds'] == [45583]
    assert ui.state.get('manga-subs:' + str(uid_ok))[0]['last_chapter_id'] == 424836
    assert ui.state.get('manga-subs:' + str(uid_fail))[0]['last_chapter_id'] == 424834

    # 第二次轮询：1001 幂等不重复，1002 补发成功
    ui.send = original_send
    ui.poll_manga_updates(force=True)
    new_msgs = sent[mark:]
    assert [m['chat_id'] for m in new_msgs] == [uid_fail]
    assert '更新了 2 话' in new_msgs[0]['text']
    assert ui.state.get('manga-subs:' + str(uid_fail))[0]['last_chapter_id'] == 424836

    # 第三次轮询：全部已同步，不再重复推送
    mark2 = len(sent)
    ui.poll_manga_updates(force=True)
    assert sent[mark2:] == []
