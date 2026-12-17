"""2026-12-18 最终复核 3 条 P3 残留回归测试。"""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))

try:
    import requests  # noqa: F401
except ImportError:
    sys.modules['requests'] = types.SimpleNamespace(post=lambda *a, **k: None)


def test_round5_1_sub_add_failure_does_not_show_static_notice(tmp_path):
    import bot_accounts as ba

    sent = []

    class DummyClient:
        def call(self, uid, action, **data):
            if action == 'musicops_sub' and data.get('op') == 'add_playlist':
                return {'ok': True, 'added': {
                    'playlist_id': 'pl-fail', 'name': '汽水', 'platform': 'qishui', 'media_kind': 'playlist',
                    'track_count': 1, 'queued': 1, 'subscribed': False,
                    'subscribe_error': 'sub create failed',
                    'static_subscription': False,
                    'remote_subscribe_skipped': '远端歌单 ID 不合法（需 4–80 位字母/数字/_/-）：\'ab\'',
                }}
            return {'ok': True}

    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))
    ui = ba.AccountUI(lambda uid, text, **kw: sent.append((uid, text)), lambda *a, **k: None,
                      'bot', '', state=state, client=DummyClient())
    ui.do_sub_add(7502, 'playlist', 'https://qishui.douyin.com/s/xxx', subscribe=True)
    combined = '\n'.join(text for _, text in sent)
    assert '周期订阅创建失败' in combined
    assert 'sub create failed' in combined
    assert '静态订阅（不追新）' not in combined


def test_round5_2_static_subscription_platform_case_insensitive(monkeypatch):
    import account_extras as ae
    import musicops_bridge as mb

    rows = [
        {'playlist_id': 'album-upper', 'name': 'A - B', 'platform': 'Album',
         'interval_hours': 24, 'paused': False},
        {'playlist_id': 'mb-upper', 'name': 'Artist', 'platform': 'MusicBrainz',
         'interval_hours': 24, 'paused': False},
    ]
    monkeypatch.setattr(mb, 'list_subscriptions_for_user', lambda *a, **kw: rows)
    svc = types.SimpleNamespace(
        config={},
        status=lambda tg, validate=False: {'navi': {'bound': True}},
    )
    out = ae.dispatch(svc, 999999, 'musicops_sub', {'op': 'list'})
    by_id = {it['playlist_id']: it for it in out['subscriptions']}
    assert by_id['album-upper']['static_subscription'] is False
    assert by_id['mb-upper']['static_subscription'] is False


def test_round5_3_daily_run_missing_nav_db_degrades_gracefully(tmp_path, capsys):
    import daily as daily_mod

    config = {'state_dir': str(tmp_path), 'nav_db': str(tmp_path / 'missing.db')}
    report = daily_mod.run(config)
    assert report['date'] == daily_mod.recommendation_day()
    assert report['results'] == []
    assert '"results": []' in capsys.readouterr().out
