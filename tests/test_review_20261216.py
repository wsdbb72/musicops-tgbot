"""2026-12-16 全量审阅回归：parse_via_musicops、流程 tombstone 与歌单重写回滚。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTEGRATIONS = ROOT / 'integrations'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(INTEGRATIONS) not in sys.path:
    sys.path.insert(0, str(INTEGRATIONS))


def test_parse_via_musicops_completeness_without_name_error(monkeypatch):
    import musicops_bridge as mb
    import playlist_import as pi

    monkeypatch.setattr(mb, 'resolve_playlist', lambda url, platform='auto': {
        'name': 'PL', 'playlist_id': 'p1', 'track_count': 3,
        'targets': [{'title': 'A', 'artist': 'B'}],
        'complete': False, 'reason': '上游截断',
    })
    res = pi.parse_via_musicops('https://example.com/playlist/1', 'deezer')
    assert res is not None
    assert res['complete'] is False and res['incomplete'] is True and res['truncated'] is True
    assert '截断' in res['reason']

    monkeypatch.setattr(mb, 'resolve_playlist', lambda url, platform='auto': {
        'name': 'PL2', 'playlist_id': 'p2', 'track_count': 2,
        'targets': [{'title': 'A', 'artist': 'B'}],
        'complete': True,
    })
    res2 = pi.parse_via_musicops('https://example.com/playlist/2', 'deezer')
    assert res2 is not None and res2['complete'] is False and '声明' in res2['reason']


def test_resolve_playlist_propagates_truncation(monkeypatch):
    import musicops_bridge as mb

    monkeypatch.setattr(mb, '_v1', lambda path, payload=None, method=None, timeout=60: {
        'ok': True, 'name': 'PL', 'track_count': 3,
        'tracks': [{'title': 'A', 'artist': 'B'}, {'title': 'C', 'artist': 'D'}],
    })
    res = mb.resolve_playlist('https://example.com/playlist/123', platform='deezer')
    assert res['complete'] is False and res['truncated'] is True and '声明' in res['reason']


def _account_ui(tmp_path):
    import bot_accounts as ba

    sent, tg_calls = [], []
    state = ba.State(filename=str(tmp_path / 'bot.sqlite'))

    class DummyClient:
        def call(self, uid, action, **data):
            return {'ok': True}

    ui = ba.AccountUI(
        lambda *a, **k: sent.append(a),
        lambda *a, **k: tg_calls.append((a, k)),
        'bot', '', state=state, client=DummyClient(),
    )
    return ui, state, sent, tg_calls


def test_tombstone_does_not_swallow_slash_commands(tmp_path):
    ui, state, sent, tg_calls = _account_ui(tmp_path)
    uid = 778
    ui.flow(uid, 'login_password', username='alice')
    assert ui.handle_message({'text': '/cancel', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}) is True
    flow = state.get('flow:' + str(uid))
    assert flow and flow['step'] == 'closed'
    assert ui.handle_message({'text': '/song alice,bob', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}) is False


def test_login_success_does_not_swallow_followup_song_text(tmp_path):
    ui, state, sent, tg_calls = _account_ui(tmp_path)
    uid = 779
    ui.flow(uid, 'login_password', username='alice')
    msg_pw = {'text': 'password123', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}, 'message_id': 5}
    assert ui.handle_message(msg_pw) is True
    assert state.get('flow:' + str(uid)) is None
    followup = {'text': '歌手,歌名', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}
    assert ui.handle_message(followup) is False


def test_cancel_non_password_flow_clears_without_tombstone(tmp_path):
    ui, state, sent, tg_calls = _account_ui(tmp_path)
    uid = 780
    ui.flow(uid, 'sub_playlist', raw='x')
    assert ui.handle_message({'text': '/cancel', 'from': {'id': uid}, 'chat': {'id': uid, 'type': 'private'}}) is True
    assert state.get('flow:' + str(uid)) is None


def test_apply_stage_overwrite_restores_original_playlist_on_chunk_failure(tmp_path, monkeypatch):
    import playlist_import as pi

    class DummySvc:
        def __init__(self, state_dir):
            self.config = {'state_dir': str(state_dir)}

    svc = DummySvc(tmp_path)
    key = 'test'
    songs = [f'song-{i}' for i in range(205)]
    path = pi.store_path(svc, uid='u1')
    path.parent.mkdir(parents=True, exist_ok=True)
    skey = pi.session_key('u1', key)
    path.write_text(json.dumps({
        'u1': {key: {'nav_id': 'old-pl', 'name': 'Old'}},
        '_pending': {skey: {'name': 'New', 'matched': songs, 'at': 1}},
    }), encoding='utf-8')

    calls = []

    class FakeClient:
        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'getPlaylist':
                return {'playlist': {'id': 'old-pl', 'name': 'Old', 'songCount': 2, 'entry': [{'id': 'orig-1'}, {'id': 'orig-2'}]}}
            if ep == 'createPlaylist':
                return {'playlist': {'id': kw.get('playlistId') or 'new-pl', 'name': kw.get('name')}}
            if ep == 'updatePlaylist' and kw.get('playlistId') == 'old-pl' and kw.get('songIdToAdd') == songs[200:]:
                raise RuntimeError('boom')
            return {'ok': True}

    monkeypatch.setattr(pi, 'client_for', lambda s, uid: FakeClient())
    monkeypatch.setattr(pi, '_sync_nav_id_to_sync_store', lambda *a, **k: None)
    failed = False
    try:
        pi.apply_stage(svc, 'u1', 'test', mode='overwrite', skip_auto_fill=True)
    except RuntimeError:
        failed = True
    assert failed
    create_calls = [kw for ep, kw in calls if ep == 'createPlaylist']
    assert create_calls[0].get('playlistId') == 'old-pl' and create_calls[0].get('songId') == songs[:200]
    restore_calls = [kw for kw in create_calls[1:] if kw.get('playlistId') == 'old-pl']
    assert restore_calls and restore_calls[0].get('songId') == ['orig-1', 'orig-2']


def test_restore_playlist_after_failure_replays_original_ids(monkeypatch):
    import playlist_import as pi

    calls = []

    class FakeClient:
        """有状态替身：恢复后的回读校验需要 getPlaylist 反映 create/append 的实际效果。"""

        def __init__(self):
            self.state = []

        def call(self, ep, **kw):
            calls.append((ep, kw))
            if ep == 'createPlaylist':
                self.state = list(kw.get('songId') or [])
                return {'playlist': {'id': kw.get('playlistId') or 'new-pl'}}
            if ep == 'updatePlaylist' and kw.get('songIdToAdd'):
                self.state = self.state + list(kw['songIdToAdd'])
                return {'status': 'ok'}
            if ep == 'getPlaylist':
                return {'playlist': {'id': kw.get('id'), 'entry': [{'id': sid} for sid in self.state]}}
            return {}

    ids = [f'id-{i}' for i in range(205)]
    client = FakeClient()
    assert pi._restore_playlist_after_failure(client, 'pl-1', 'Old', ids) is True
    assert calls[0][0] == 'createPlaylist' and calls[0][1].get('playlistId') == 'pl-1'
    assert calls[0][1].get('songId') == ids[:200]
    assert calls[1][0] == 'updatePlaylist' and calls[1][1].get('songIdToAdd') == ids[200:]


def test_itunes_strict_match_rejects_similar_two_char_artists():
    import musicops_bridge as mb

    assert mb._itunes_artist_name_matches('周杰伦', '周杰倫') is True
    assert mb._itunes_artist_name_matches('张杰', '张宇') is False
    assert mb._itunes_artist_name_matches('林俊杰', '林俊峰') is False


def test_sync_nav_id_isolated_by_platform(tmp_path, monkeypatch):
    import playlist_import as pi

    class DummySvc:
        def __init__(self, state_dir):
            self.config = {'state_dir': str(state_dir)}

    svc = DummySvc(tmp_path)
    sync_path = pi.sub_sync_store_path(svc)
    sync_path.write_text(json.dumps({'items': {
        'a': {'tg_id': 1, 'nav_uid': 'u1', 'url': 'https://music.163.com/playlist?id=123', 'nav_pl_id': 'netease-old', 'name': 'N'},
        'b': {'tg_id': 1, 'nav_uid': 'u1', 'url': 'https://y.qq.com/n/ryqq/playlist/123', 'nav_pl_id': 'qq-old', 'name': 'Q'},
    }}), encoding='utf-8')
    pi._sync_nav_id_to_sync_store(svc, 'u1', new_nav_id='qq-new', new_name='Q2', url='https://y.qq.com/n/ryqq/playlist/123')
    items = json.loads(sync_path.read_text(encoding='utf-8'))['items']
    assert items['b']['nav_pl_id'] == 'qq-new'
    assert items['a']['nav_pl_id'] == 'netease-old'


def test_delete_subscription_concurrent_owners_deletes_remote_once(tmp_path, monkeypatch):
    import musicops_bridge as mb

    owners_file = tmp_path / 'sub-owners.json'
    owners_file.write_text(json.dumps({'pl-1': [11, 22]}), encoding='utf-8')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    remote_calls = []
    monkeypatch.setattr(mb, '_v1', lambda path, payload=None, **kw: remote_calls.append((path, payload)) or {'ok': True})

    first = mb.delete_subscription('pl-1', tg_id=11, is_admin=False)
    assert first.get('detached') is True
    assert remote_calls == []
    second = mb.delete_subscription('pl-1', tg_id=22, is_admin=False)
    assert second.get('ok') is True
    assert len(remote_calls) == 1
    assert mb._load_sub_owners().get('pl-1') is None


def test_reconcile_claims_per_user_pending_playlist_ids(tmp_path, monkeypatch):
    import musicops_bridge as mb

    owners_file = tmp_path / 'sub-owners.json'
    key = mb._pending_claim_key('https://music.163.com/playlist?id=4567')
    owners_file.write_text(json.dumps({mb.PENDING_CLAIM_KEY: {key: {
        'url': 'https://music.163.com/playlist?id=4567', 'tg_ids': [1, 2], 'at': __import__('time').time(),
        'playlist_id': 'pid-b', 'playlist_ids': {'1': 'pid-a', '2': 'pid-b'},
    }}}), encoding='utf-8')
    monkeypatch.setattr(mb, 'SUB_OWNERS_FILE', owners_file)
    monkeypatch.setattr(mb, 'list_subscriptions', lambda: [{'playlist_id': 'pid-a'}, {'playlist_id': 'pid-b'}])

    mb.reconcile_sub_owners(force=True)
    owners = mb._load_sub_owners()
    assert owners.get('pid-a') == [1]
    assert owners.get('pid-b') == [2]
    assert mb.PENDING_CLAIM_KEY not in owners
