"""tgbot /download 命令：从 Qobuz 搜索并直接发送音频到当前对话。"""
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None)


def _ui(calls_out, search_items=None, ok=True):
    import bot_accounts as ba

    tmp = tempfile.TemporaryDirectory()
    sent, tg_calls = [], []

    class DummyClient:
        def call(self, uid, action, **data):
            calls_out.append((uid, action, data))
            if action == 'musicops_sub' and data.get('op') == 'qobuz_search':
                return {'ok': ok, 'items': list(search_items or [])}
            if action == 'musicops_sub' and data.get('op') == 'qobuz_dl':
                return {'ok': True, 'queued': True}
            return {'ok': True}

    ui = ba.AccountUI(
        lambda *a, **k: sent.append((a, k)),
        lambda *a, **k: tg_calls.append((a, k)),
        'bot', '', state=ba.State(filename=str(Path(tmp.name) / 'bot.sqlite')), client=DummyClient(),
    )
    return ui, sent, tg_calls, tmp


def _msg(uid, text, chat_type='private'):
    return {'text': text, 'from': {'id': uid}, 'chat': {'id': uid, 'type': chat_type}}


def _sent_texts(sent):
    return [str(args[1]) for args, _kwargs in sent]


ITEMS = [
    {'id': '329362612', 'title': 'Wake Me Up', 'artist': 'Avicii', 'album': 'True', 'bit_depth': 24, 'sample_rate': 96.0},
    {'id': '329362613', 'title': 'Wake Me Up (Radio Edit)', 'artist': 'Avicii', 'album': 'True', 'bit_depth': 16, 'sample_rate': 44.1},
]


def test_download_command_registered_and_prompts_without_args():
    calls = []
    ui, sent, _tg, tmp = _ui(calls, ITEMS)
    with tmp:
        handled = ui.handle_message(_msg(9001, '/download'))
        assert handled is True
        flow = ui.state.get('flow:9001')
        assert flow and flow['step'] == 'direct_dl'
        assert any('Qobuz' in text for text in _sent_texts(sent))


def test_download_command_single_result_downloads_directly():
    calls = []
    ui, sent, _tg, tmp = _ui(calls, ITEMS[:1])
    with tmp:
        handled = ui.handle_message(_msg(9002, '/download Avicii Wake Me Up'))
        assert handled is True
        dl = [c for c in calls if c[1] == 'musicops_sub' and c[2].get('op') == 'qobuz_dl']
        assert len(dl) == 1
        assert dl[0][2]['track_id'] == '329362612'
        assert dl[0][2]['title'] == 'Wake Me Up'
        assert dl[0][2]['artist'] == 'Avicii'
        assert ui.state.get('flow:9002') is None


def test_download_command_multiple_results_shows_buttons_and_callback_downloads():
    calls = []
    ui, sent, tg_calls, tmp = _ui(calls, ITEMS)
    with tmp:
        assert ui.handle_message(_msg(9003, '/download Avicii Wake Me Up')) is True
        assert not [c for c in calls if c[2].get('op') == 'qobuz_dl']
        kb = None
        for args, kwargs in sent:
            if kwargs.get('keyboard'):
                kb = kwargs['keyboard']
        assert kb and len(kb) == 2
        cb_data = kb[1][0]['callback_data']
        assert cb_data.startswith('acct:sub:qdl_pick:1:')
        handled = ui.handle_callback({
            'id': 'cb-1', 'data': cb_data,
            'from': {'id': 9003}, 'message': {'chat': {'id': 9003, 'type': 'private'}},
        })
        assert handled is True
        dl = [c for c in calls if c[1] == 'musicops_sub' and c[2].get('op') == 'qobuz_dl']
        assert len(dl) == 1 and dl[0][2]['track_id'] == '329362613'
        assert any('answerCallbackQuery' in str(call) for call in tg_calls)


def test_download_command_group_requires_private_chat():
    calls = []
    ui, sent, _tg, tmp = _ui(calls, ITEMS)
    with tmp:
        assert ui.handle_message(_msg(9004, '/download Avicii Wake Me Up', chat_type='group')) is True
        assert not any(c[1] == 'musicops_sub' for c in calls)
        assert any('私聊' in text for text in _sent_texts(sent))


def test_download_command_empty_search_result_and_error_paths():
    calls = []
    ui, sent, _tg, tmp = _ui(calls, [])
    with tmp:
        assert ui.handle_message(_msg(9005, '/download Nothing Here')) is True
        assert any('未找到' in text for text in _sent_texts(sent))
    calls2 = []
    ui2, sent2, _tg2, tmp2 = _ui(calls2, [], ok=False)
    with tmp2:
        assert ui2.handle_message(_msg(9006, '/download Broken')) is True
        assert any('未完成' in text for text in _sent_texts(sent2))


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
            print('ok', name)
