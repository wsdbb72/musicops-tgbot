"""回归测试：v1.0.29 订阅全链路优化（applechart 删除/owner、暂停/恢复、分页管理、删除二次确认、瞬态失败可重试）。"""
import json
import pytest


def test_delete_applechart_subscription_and_owner_recording(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    monkeypatch.setattr(mb, 'fetch_apple_chart_albums', lambda region, top: [
        {'artist': 'Artist 1', 'album': 'Album 1'},
        {'artist': 'Artist 2', 'album': 'Album 2'},
    ])
    monkeypatch.setattr(mb, '_save_and_enqueue_lines', lambda *a, **kw: 'applemusic-chart-1')
    v1_calls = []
    monkeypatch.setattr(mb, '_v1', lambda path, *a, **kw: (v1_calls.append(path) or {'ok': True}))

    res = mb.process_apple_chart('us', top=10, subscribe=True, tg_id=1001)
    assert res['playlist_id'] == 'applechart-us'
    assert mb.can_manage_sub(1001, 'applechart-us', is_admin=False) is True

    # 删除 applechart 订阅应走本地 CHART_SUBS_FILE，绝不调用远端 /v1/subscriptions/delete
    v1_calls.clear()
    del_res = mb.delete_subscription('applechart-us', tg_id=1001, is_admin=False)
    assert del_res['ok'] is True
    assert v1_calls == []
    assert json.loads((tmp_path / 'chart-subs.json').read_text(encoding='utf-8')) == []


def test_pause_resume_and_check_all_skips_paused(tmp_path, monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, 'CHART_SUBS_FILE', tmp_path / 'chart-subs.json')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', tmp_path / 'sub-owners.json')
    (tmp_path / 'chart-subs.json').write_text(json.dumps([
        {'id': 'applechart-us', 'region': 'us', 'top': 25, 'paused': False, 'last_result': ''},
    ]), encoding='utf-8')
    (tmp_path / 'sub-owners.json').write_text(json.dumps({'applechart-us': [2002]}), encoding='utf-8')

    # 本地订阅暂停与恢复
    p = mb.pause_subscription('applechart-us', paused=True, tg_id=2002, is_admin=False)
    assert p['paused'] is True
    rows = json.loads((tmp_path / 'chart-subs.json').read_text(encoding='utf-8'))
    assert rows[0]['paused'] is True
    assert rows[0]['last_result'] == '已暂停'

    # 远端订阅调用 /v1/subscriptions/pause
    v1_calls = []
    monkeypatch.setattr(mb, '_v1', lambda path, body=None, **kw: (v1_calls.append((path, body)) or {'ok': True, 'subscription': {'paused': True}}))
    mb.pause_subscription('netease-12345', paused=True, tg_id=999, is_admin=True)
    assert v1_calls == [('/v1/subscriptions/pause', {'playlist_id': 'netease-12345', 'paused': True})]

    # check_all 应自动跳过 paused=True 的订阅
    monkeypatch.setattr(mb, 'list_subscriptions_for_user', lambda *a, **kw: [
        {'playlist_id': 'p1', 'paused': True},
        {'playlist_id': 'p2', 'paused': False},
    ])
    checked = []
    monkeypatch.setattr(mb, 'check_subscription', lambda pid: checked.append(pid))
    out = mb.check_all_subscriptions_for_user(999, is_admin=True)
    assert out['count'] == 1


def test_render_sub_manage_pagination_pause_and_delete_confirm(tmp_path):
    import bot_accounts as ba

    sent = []
    subs = [
        {'playlist_id': f'sub-{i}', 'name': f'歌单{i}', 'platform': 'netease', 'interval_hours': 6, 'paused': (i == 1), 'last_result': 'ok'}
        for i in range(8)
    ]

    class FakeClient:
        def __init__(self):
            self.calls = []

        def call(self, uid, action, **data):
            self.calls.append((action, data))
            if action == 'musicops_sub' and data.get('op') == 'list':
                return {'ok': True, 'subscriptions': subs, 'is_admin': True}
            if action == 'musicops_sub' and data.get('op') == 'check':
                return {'ok': True, 'checked': {'queued': 2, 'message': '新增 2 首并排队完成'}}
            if action == 'musicops_sub' and data.get('op') == 'pause':
                return {'ok': True, 'paused': data.get('paused')}
            return {'ok': True}

    cli = FakeClient()
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append((text, keyboard)),
        lambda *a, **kw: {'ok': True},
        lambda text: str(text),
        lambda *a, **kw: '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=cli,
    )
    ui.render_sub_manage(42, page=0)
    text0, kb0 = sent[-1]
    assert '第 1/2 页' in text0
    flat_cbs0 = [btn['callback_data'] for row in kb0 for btn in row]
    assert 'acct:sub:manage:1' in flat_cbs0
    assert 'acct:sub:pause:sub-0' in flat_cbs0
    assert 'acct:sub:resume:sub-1' in flat_cbs0
    assert 'acct:sub:del_ask:sub-0' in flat_cbs0

    # 删除按钮先二次确认，不直接删
    ui.handle_callback({'id': 'cb1', 'from': {'id': 42}, 'message': {'chat': {'id': 42, 'type': 'private'}}, 'data': 'acct:sub:del_ask:sub-0'})
    ask_text, ask_kb = sent[-1]
    assert '确认取消订阅' in ask_text
    assert any(btn['callback_data'] == 'acct:sub:del:sub-0' for row in ask_kb for btn in row)

    # 手动检查异步执行并展示详细 message
    ui.handle_callback({'id': 'cb2', 'from': {'id': 42}, 'message': {'chat': {'id': 42, 'type': 'private'}}, 'data': 'acct:sub:check:sub-0'})
    import time
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not any('新增 2 首并排队完成' in t for t, _ in sent):
        time.sleep(0.01)
    assert any('新增 2 首并排队完成' in t for t, _ in sent)


def test_pl_sync_releases_claim_on_failed_sub_add(tmp_path):
    import bot_accounts as ba

    class FailingClient:
        def call(self, uid, action, **data):
            return {'ok': False, 'code': 'temporary', 'message': '上游超时'}

    st = ba.State(str(tmp_path / 'state.sqlite'))
    st.put('pl-scope:abc123', {'target': 'https://music.163.com/#/playlist?id=1', 'subscribe': True, 'scope': 'single'}, ttl=3600)
    ui = ba.AccountUI(
        lambda *a, **kw: None,
        lambda *a, **kw: {'ok': True},
        lambda text: str(text),
        lambda *a, **kw: '',
        state=st,
        client=FailingClient(),
    )
    ui.handle_callback({'id': 'cb3', 'from': {'id': 42}, 'message': {'chat': {'id': 42, 'type': 'private'}}, 'data': 'acct:sub:pl_sync:no:abc123'})
    # 失败后必须释放 pl-sync-used 占位，允许用户重试
    assert st.claim_once('pl-sync-used:abc123', ttl=60) is True
