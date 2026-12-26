"""v1.0.33 普通用户交互全流程与文案精简回归测试。"""

import bot_accounts as ba


class _DummyClient:
    def call(self, uid, action, **data):
        if action == 'status':
            return {
                'ok': True,
                'ready': True,
                'navi': {'bound': True, 'username': 'alice'},
                'plex': {'bound': True, 'username': 'alice_plex'},
            }
        if action == 'musicops_sub' and data.get('op') == 'list':
            return {
                'ok': True,
                'is_admin': False,
                'subscriptions': [
                    {'playlist_id': 'internal-secret-id-123', 'name': '华语精选', 'platform': 'netease', 'interval_hours': 6, 'paused': False},
                ],
            }
        return {'ok': True}


def test_start_menu_is_concise_and_supports_merge_button(tmp_path):
    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append((text, keyboard)),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=_DummyClient(),
    )
    ui.handle_message({'text': '/start', 'from': {'id': 100}, 'chat': {'id': 100, 'type': 'private'}})
    text, kb = sent[-1]
    assert len(text) < 220, f'/start 文案应简明扼要，当前 {len(text)} 字'
    assert '/help' in text
    callbacks = [btn.get('callback_data') for row in kb for btn in row]
    assert 'merge:menu' in callbacks
    assert 'acct:sub:list' in callbacks
    assert 'acct:sub:direct_dl' in callbacks

    # 点击主菜单的合并歌单按钮可直接弹出合并菜单
    sent.clear()
    handled = ui.handle_callback({
        'id': 'cb1',
        'data': 'merge:menu',
        'from': {'id': 100},
        'message': {'chat': {'id': 100, 'type': 'private'}},
    })
    assert handled is True
    assert sent and '合并歌单' in sent[-1][0]


def test_sub_center_and_manage_hide_internal_id_for_regular_user(tmp_path):
    sent = []
    ui = ba.AccountUI(
        lambda chat, text, keyboard=None: sent.append((text, keyboard)),
        lambda *a, **kw: {'ok': True},
        'testbot',
        '',
        state=ba.State(str(tmp_path / 'state.sqlite')),
        client=_DummyClient(),
    )
    ui.render_subscriptions(100)
    sub_text, _ = sent[-1]
    assert len(sub_text) < 120, f'/sub 顶部文案应精简，当前 {len(sub_text)} 字'

    ui.render_sub_manage(100)
    manage_text, _ = sent[-1]
    assert '华语精选' in manage_text
    assert 'internal-secret-id-123' not in manage_text, '普通用户管理列表不应刷内部 ID'
