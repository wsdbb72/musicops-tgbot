"""v1.0.43 歌单署名（Presented by MusicOps）范围与幂等维护测试。"""
import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
INTEGRATIONS = ROOT / 'integrations'
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))

SIG = '- Presented by MusicOps'


def _write_bot_state(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / 'playlist-imports.json').write_text(json.dumps({
        'uid1': {'netease:123': {'nav_id': 'imp1', 'name': '导入歌单'}},
        '_pending': {'uid1:netease:9': {'name': '待定', 'matched': []}},
    }, ensure_ascii=False), encoding='utf-8')
    (state_dir / 'sub-playlist-sync.json').write_text(json.dumps({
        'items': {'uid1:netease-1': {'nav_pl_id': 'sub1', 'name': '订阅歌单'}},
    }, ensure_ascii=False), encoding='utf-8')
    (state_dir / 'daily-playlists.json').write_text(json.dumps({
        'uid1': {'nav_id': 'day1', 'plex_id': '901', 'name': '每日推荐 · u'},
    }, ensure_ascii=False), encoding='utf-8')
    (state_dir / 'library-sync-uid1.json').write_text(json.dumps({
        'pairs': [
            {'nav': 'imp1', 'plex': '801'},
            {'nav': 'sub1', 'plex': '802'},
            {'nav': 'user-created', 'plex': '803'},
            {'nav': 'imp-deleted', 'plex': '804', 'deleted': True},
        ],
    }), encoding='utf-8')


def test_signature_empty_comment():
    import pin_chart_playlists as pin

    assert pin.apply_presented_signature('') == SIG
    assert pin.apply_presented_signature(None) == SIG
    assert pin.apply_presented_signature('   \n\t ') == SIG


def test_signature_appends_to_existing_comment():
    import pin_chart_playlists as pin

    assert pin.apply_presented_signature('每日推荐说明') == '每日推荐说明\n' + SIG
    assert pin.apply_presented_signature('第一行\n第二行') == '第一行\n第二行\n' + SIG


def test_signature_is_idempotent_and_dedupes():
    import pin_chart_playlists as pin

    once = pin.apply_presented_signature('已有注释')
    assert once == '已有注释\n' + SIG
    assert pin.apply_presented_signature(once) == once
    assert pin.apply_presented_signature(SIG) == SIG
    assert pin.apply_presented_signature('  ' + SIG + '  ') == SIG
    assert pin.apply_presented_signature('已有注释\n' + SIG) == '已有注释\n' + SIG
    assert pin.apply_presented_signature('已有注释\n' + SIG + '\n' + SIG) == '已有注释\n' + SIG
    assert pin.apply_presented_signature(SIG + '\n' + SIG) == SIG


def test_strip_signature_restores_original_comment():
    import pin_chart_playlists as pin

    assert pin.strip_presented_signature(SIG) == ''
    assert pin.strip_presented_signature('旧说明\n' + SIG) == '旧说明'
    assert pin.strip_presented_signature('第一行\n第二行\n' + SIG) == '第一行\n第二行'
    assert pin.strip_presented_signature('旧说明\n' + SIG + '\n' + SIG) == '旧说明'
    assert pin.strip_presented_signature('保留原文') == '保留原文'


def test_managed_ids_from_bot_state_only(tmp_path):
    import pin_chart_playlists as pin

    _write_bot_state(tmp_path)
    nav_ids, plex_ids = pin.load_managed_playlist_ids({'state_dir': str(tmp_path)})
    assert {'imp1', 'sub1', 'day1'} <= nav_ids
    assert {'801', '802', '901'} <= plex_ids
    assert 'user-created' not in nav_ids
    assert '803' not in plex_ids
    assert '804' not in plex_ids


def test_navidrome_signs_only_chart_and_bot_playlists_and_cleans_rest(monkeypatch, tmp_path):
    import pin_chart_playlists as pin

    _write_bot_state(tmp_path)
    rows = [
        {'id': 'chart1', 'name': '# Apple Music 美区热门歌曲', 'comment': ''},
        {'id': 'chart2', 'name': '02 · Apple Music 美区热歌榜', 'comment': '旧注释'},
        {'id': 'imp1', 'name': '导入歌单', 'comment': ''},
        {'id': 'sub1', 'name': '订阅歌单', 'comment': '订阅说明'},
        {'id': 'day1', 'name': '每日推荐 · u',
         'comment': '[MusicOps Daily] 2026-12-26；说明\n' + SIG},
        {'id': 'dup', 'name': '# 网易云热歌榜', 'comment': SIG + '\n' + SIG},
        {'id': 'u1', 'name': '我喜欢', 'comment': ''},
        {'id': 'u2', 'name': '房东的猫', 'comment': '旧说明\n' + SIG},
        {'id': 'u3', 'name': '华语精选', 'comment': SIG},
        {'id': 'u4', 'name': '已删除 · 04 · Apple Music 美区热门专辑', 'comment': SIG},
    ]
    updated = {}
    monkeypatch.setattr(pin, 'nav_login', lambda cfg: 'token')
    monkeypatch.setattr(pin, 'nav_list_playlists', lambda token: rows)

    def fake_update(token, pid, comment):
        updated[pid] = comment
        return 200, b'{}'

    monkeypatch.setattr(pin, 'nav_update_comment', fake_update)
    covers = {t['key']: tmp_path / (t['key'] + '.png') for t in pin.TARGETS}
    for path in covers.values():
        path.write_bytes(b'x')
    monkeypatch.setattr(pin, 'file_sha256', lambda path: 'hash')
    monkeypatch.setattr(pin, 'nav_upload_cover', lambda token, pid, path: (200, 'ok'))
    monkeypatch.setattr(pin, 'nav_uploaded_image', lambda cfg, pid: '')
    monkeypatch.setattr(pin, 'nav_rename', lambda *a, **k: None)

    cfg = {'state_dir': str(tmp_path), 'nav_db': str(tmp_path / 'missing.db')}
    result = pin.pin_navidrome(cfg, covers, {})
    assert updated == {
        'chart1': SIG,
        'chart2': '旧注释\n' + SIG,
        'imp1': SIG,
        'sub1': '订阅说明\n' + SIG,
        'dup': SIG,
        'u2': '旧说明',
        'u3': '',
        'u4': '',
    }
    assert len(result['comments']) == 5
    assert len(result['comments_cleaned']) == 3
    assert result['errors'] == []
    # 第二次运行：已带署名/已清理的保持不变，不再调用更新。
    for row in rows:
        row['comment'] = updated.get(row['id'], row['comment'])
    updated.clear()
    result2 = pin.pin_navidrome(cfg, covers, {})
    assert updated == {}
    assert result2['comments'] == []
    assert result2['comments_cleaned'] == []


def test_plex_comment_scope_locks_managed_and_cleans_user_playlists(monkeypatch):
    import pin_chart_playlists as pin

    calls = []

    def fake_request(token, method, path, data=None, headers=None, timeout=20):
        calls.append((token, method, path))
        return 200, b''

    monkeypatch.setattr(pin, 'plex_request', fake_request)
    outcome, payload = pin._update_plex_comment(
        {'ratingKey': '101', 'title': 'Apple Music 美区热门歌曲', 'summary': '旧说明', 'token': 'tk'})
    assert outcome == 'updated'
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[-1][2]).query)
    assert query['summary'] == ['旧说明\n' + SIG]
    assert query['summary.locked'] == ['1']

    calls.clear()
    outcome, payload = pin._update_plex_comment(
        {'ratingKey': '102', 'title': 'Apple Music 美区热门歌曲', 'summary': '旧说明\n' + SIG, 'token': 'tk'})
    assert outcome == 'skipped'
    assert calls == []

    calls.clear()
    outcome, payload = pin._update_plex_comment(
        {'ratingKey': '103', 'title': '房东的猫', 'summary': '旧说明\n' + SIG, 'token': 'tk'})
    assert outcome == 'cleaned'
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[-1][2]).query)
    assert query['summary'] == ['旧说明']
    assert query['summary.locked'] == ['0']

    calls.clear()
    outcome, payload = pin._update_plex_comment(
        {'ratingKey': '104', 'title': 'All Music', 'summary': '原生摘要', 'token': 'tk'})
    assert outcome == 'skipped'
    assert calls == []


def test_import_helper_applies_signature_idempotently():
    import playlist_import as pi

    class FakeClient:
        def __init__(self):
            self.calls = []

        def call(self, method, **params):
            self.calls.append((method, params))
            return {}

    client = FakeClient()
    pi._ensure_nav_playlist_signature(client, 'p1', '旧说明')
    pi._ensure_nav_playlist_signature(client, 'p1', '旧说明\n' + SIG)
    assert client.calls == [('updatePlaylist', {'playlistId': 'p1', 'comment': '旧说明\n' + SIG})]
