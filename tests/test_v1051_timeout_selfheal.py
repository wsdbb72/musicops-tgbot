"""v1.0.51 超时防半截断 + 自动自愈回归测试。

背景（2027-01-01 00:05~00:08 事故）：订阅歌单重写进行到一半被 systemd 30 分钟超时
SIGTERM，首块 createPlaylist 已清空 299 首旧内容、分批追加只写到 200 首，歌单残缺且
无任何恢复线索（天生是凡人喜欢的音乐 Navidrome 端 200/299，Plex 端仍是 299）。

本文件锁定五条防线：
1. 重写前持久化恢复意图（write_intent journal），写后强校验通过才清除；
2. 分批写入遇瞬时超时先回读实际内容确认是否已生效，未生效才指数退避重试（防盲目重试重复追加）；
3. 即时回滚也失败时意图保留在磁盘，下一轮 sync 启动 heal_pending_write_intents 自动补齐并清意图；
4. library_sync 检测到未完成意图时跳过该歌单的 Plex 镜像写入（to_plex 与新建镜像），防残缺态污染 Plex；
5. 月度榜单归档错过 00:20 窗口后，任何一轮刷新都能幂等检测到跨月并补做归档。
"""
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for path in (ROOT, ROOT / 'integrations'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import library_sync as ls  # noqa: E402
import playlist_import as pi  # noqa: E402
import refresh_apple_charts as rac  # noqa: E402
import write_intent as wi  # noqa: E402
from test_library_sync_protection import FakeSync  # noqa: E402

SIG = '- Presented by MusicOps'
MISSING_PL_ERR = "Subsonic operation failed: getPlaylist (code=70 Playlist not found.)"


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch):
    # 测试中把退避基数与批大小调小：小批次便于构造分块场景，且不让测试真的睡 2/4/8s。
    monkeypatch.setattr(pi, 'WRITE_RETRY_BASE_DELAY', 0.01)
    monkeypatch.setattr(pi, 'WRITE_BATCH_SIZE', 3)


class FakeNavClient:
    """最小 Subsonic 客户端替身：支持 createPlaylist(playlistId=...) 覆盖、追加、回读。

    fail_writes: 剩余写失败次数（客户端抛 TimeoutError）；ghost_writes=True 时服务端
    实际已生效（模拟「客户端超时但服务端写成功」）；fail_reads 同理作用于回读。
    """

    def __init__(self, playlists=None, fail_writes=0, ghost_writes=False):
        self.playlists = {pid: list(ids) for pid, ids in (playlists or {}).items()}
        self.names = {}
        self.calls = []
        self.fail_writes = int(fail_writes)
        self.ghost_writes = bool(ghost_writes)

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == 'getPlaylist':
            pid = params.get('id')
            if pid not in self.playlists:
                raise RuntimeError(MISSING_PL_ERR)
            return {'playlist': {'id': pid, 'name': self.names.get(pid, ''),
                                 'public': False, 'entry': [{'id': sid} for sid in self.playlists[pid]]}}
        if method == 'createPlaylist':
            pid = params.get('playlistId')
            song_ids = list(params.get('songId') or [])
            if pid:
                def apply():
                    self.playlists[pid] = song_ids
            else:
                new_pid = 'newpl-%d' % (len(self.playlists) + 1)
                pid = new_pid

                def apply():
                    self.playlists[new_pid] = song_ids
            if self.fail_writes > 0:
                self.fail_writes -= 1
                if self.ghost_writes:
                    apply()
                raise TimeoutError('createPlaylist timed out')
            apply()
            self.names[pid] = params.get('name') or ''
            return {'playlist': {'id': pid}}
        if method == 'updatePlaylist':
            pid = params['playlistId']
            added = list(params.get('songIdToAdd') or [])

            def apply():
                if pid in self.playlists:
                    self.playlists[pid] = self.playlists[pid] + added
            if self.fail_writes > 0:
                self.fail_writes -= 1
                if self.ghost_writes:
                    apply()
                raise TimeoutError('updatePlaylist timed out')
            apply()
            return {'status': 'ok'}
        return {'status': 'ok'}


def _make_service(tmp_path):
    return type('Svc', (), {'config': {'state_dir': str(tmp_path / 'state')}})()


def _track(idx):
    return {'id': 't%d' % idx, 'title': 'Song %d' % idx, 'artist': 'Artist %d' % idx}


def _entry(idx):
    out = dict(_track(idx))
    out['duration'] = 200.0
    return out


def _patch_lookup(monkeypatch, existing_ids):
    entries = [{'id': sid, 'title': 'Song %s' % sid[1:], 'artist': 'Artist %s' % sid[1:],
                'album': '', 'duration': 200.0} for sid in existing_ids]
    monkeypatch.setattr(pi, '_load_nav_playlist_via_db',
                        lambda service, uid, nav_pl_id=None, name=None: {
                            'found': True, 'playlist': {'id': 'navpl1', 'name': '测试歌单',
                                                        'comment': '', 'public': False,
                                                        'entry': entries}})
    monkeypatch.setattr(pi, '_nav_username', lambda service, uid: 'user')
    # 曲库缺歌匹配替身：按标题直接命中 nav id，避免测试拉起真实 search3
    monkeypatch.setattr(pi, '_match_tracks_with_index',
                        lambda client, index, tracks, service=None, uid=None:
                        [{'id': t['id']} for t in tracks])


def _record():
    return {'tg_id': 1, 'playlist_id': 'netease-1', 'url': 'https://example.com/pl',
            'name': '测试歌单', 'nav_uid': 'u1', 'nav_pl_id': 'navpl1'}


# ── 1+2: 意图持久化 / 写入超时回读重试 / 写后强校验 ──

def test_rewrite_success_saves_verifies_and_clears_intent(tmp_path, monkeypatch):
    existing = ['t5', 't6', 't1', 't2', 't3', 't4']
    desired = ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8']
    client = FakeNavClient({'navpl1': list(existing)})
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    _patch_lookup(monkeypatch, existing)
    monkeypatch.setattr(pi, '_fetch_remote_playlist',
                        lambda url: (None, None, {'name': '测试歌单', 'tracks': [_track(i) for i in range(1, 9)]}))
    service = _make_service(tmp_path)

    res = pi._sync_single_subscription(service, _record())

    assert res['status'] == 'ok'
    assert client.playlists['navpl1'] == desired  # 分批写入后回读校验一致
    # 意图在重写前落盘、校验通过后清除
    assert wi.load_intent(service.config, 'netease-1') is None
    assert not (Path(service.config['state_dir']) / 'playlist-write-intents').exists() or \
        not list((Path(service.config['state_dir']) / 'playlist-write-intents').glob('*.json'))


def test_intent_exists_before_first_write_and_survives_hard_kill(tmp_path, monkeypatch):
    """重写开始前意图必须已落盘（模拟进程在首块写入前就被 kill -9）。"""
    existing = ['t5', 't6', 't1', 't2', 't3', 't4']
    desired = ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8']
    client = FakeNavClient({'navpl1': list(existing)})
    seen_intents = []
    orig_save = wi.save_intent

    def spy_save(config, key, payload):
        seen_intents.append(dict(payload))
        return orig_save(config, key, payload)

    monkeypatch.setattr(pi.write_intent, 'save_intent', spy_save)
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    _patch_lookup(monkeypatch, existing)
    monkeypatch.setattr(pi, '_fetch_remote_playlist',
                        lambda url: (None, None, {'name': '测试歌单', 'tracks': [_track(i) for i in range(1, 9)]}))
    service = _make_service(tmp_path)
    pi._sync_single_subscription(service, _record())

    assert len(seen_intents) == 1
    intent = seen_intents[0]
    assert intent['nav_pl_id'] == 'navpl1'
    assert intent['expected_ids'] == desired
    assert intent['previous_ids'] == existing
    assert intent['owner_uid'] == 'u1'
    assert intent['name'] == '测试歌单'


def test_append_timeout_applied_server_side_is_not_duplicated(tmp_path, monkeypatch):
    """追加块客户端超时但服务端已生效 → 回读确认后直接继续，绝不重复追加。"""
    desired = ['t1', 't2', 't3', 't4', 't5', 't6']
    client = FakeNavClient({'navpl1': ['t1', 't2', 't3']}, fail_writes=1, ghost_writes=True)
    assert pi._rewrite_playlist_inplace(client, 'navpl1', '测试歌单', desired) is True
    # 服务端最终状态无重复：['t1','t2','t3'] + ['t4','t5','t6']（超时那次的 ghost 写入只算一次）
    assert client.playlists['navpl1'] == desired
    update_calls = [p for m, p in client.calls if m == 'updatePlaylist' and p.get('songIdToAdd')]
    assert len(update_calls) == 1  # 超时的那次没有盲目重试第二次


def test_append_timeout_not_applied_retries_and_converges(tmp_path):
    desired = ['t1', 't2', 't3', 't4', 't5', 't6']
    client = FakeNavClient({'navpl1': ['t1', 't2', 't3']}, fail_writes=1, ghost_writes=False)
    assert pi._rewrite_playlist_inplace(client, 'navpl1', '测试歌单', desired) is True
    assert client.playlists['navpl1'] == desired


def test_rewrite_exhausted_retries_returns_false(tmp_path):
    desired = ['t1', 't2', 't3', 't4', 't5', 't6']
    client = FakeNavClient({'navpl1': ['t9']}, fail_writes=999, ghost_writes=False)
    assert pi._rewrite_playlist_inplace(client, 'navpl1', '测试歌单', desired) is False


def test_write_timeout_then_restore_timeout_keeps_intent(tmp_path, monkeypatch):
    """完整事故链：写入失败 → 即时恢复也失败 → 意图保留，等待下轮自愈。"""
    existing = ['t5', 't6', 't1', 't2', 't3', 't4']
    client = FakeNavClient({'navpl1': list(existing)}, fail_writes=999)
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    _patch_lookup(monkeypatch, existing)
    monkeypatch.setattr(pi, '_fetch_remote_playlist',
                        lambda url: (None, None, {'name': '测试歌单', 'tracks': [_track(i) for i in range(1, 9)]}))
    service = _make_service(tmp_path)
    with pytest.raises(pi.AccountError):
        pi._sync_single_subscription(service, _record())
    intent = wi.load_intent(service.config, 'netease-1')
    assert intent is not None  # 意图未删除
    assert intent['previous_ids'] == existing


# ── 3: 下轮启动自动自愈 ──

def test_heal_rewrites_partial_playlist_to_expected_and_clears_intent(tmp_path, monkeypatch):
    config = {'state_dir': str(tmp_path / 'state')}
    desired = ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8']
    partial = ['t1', 't2', 't3']  # 中途被杀后的残缺态
    client = FakeNavClient({'navpl1': partial})
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    wi.save_intent(config, 'netease-1', {
        'nav_pl_id': 'navpl1', 'name': '测试歌单', 'expected_ids': desired,
        'previous_ids': ['t5', 't6', 't1', 't2', 't3', 't4'], 'owner_uid': 'u1',
        'source': 'subscription-sync',
    })
    service = _make_service(tmp_path)

    heal = pi.heal_pending_write_intents(service)

    assert heal['checked'] == 1 and heal['healed'] == 1 and heal['failed'] == 0
    assert client.playlists['navpl1'] == desired
    assert wi.load_intent(config, 'netease-1') is None


def test_heal_clears_intent_when_playlist_already_correct(tmp_path, monkeypatch):
    config = {'state_dir': str(tmp_path / 'state')}
    desired = ['t1', 't2', 't3']
    client = FakeNavClient({'navpl1': list(desired)})
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    wi.save_intent(config, 'netease-1', {'nav_pl_id': 'navpl1', 'name': '测试歌单',
                                         'expected_ids': desired, 'previous_ids': ['t9'],
                                         'owner_uid': 'u1'})
    heal = pi.heal_pending_write_intents(_make_service(tmp_path))
    assert heal['healed'] == 1
    assert wi.load_intent(config, 'netease-1') is None
    assert not [m for m, _ in client.calls if m == 'createPlaylist']  # 无需重写


def test_heal_keeps_intent_when_heal_keeps_failing(tmp_path, monkeypatch):
    config = {'state_dir': str(tmp_path / 'state')}
    client = FakeNavClient({'navpl1': ['t1']}, fail_writes=999)
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    wi.save_intent(config, 'netease-1', {'nav_pl_id': 'navpl1', 'name': '测试歌单',
                                         'expected_ids': ['t1', 't2', 't3'],
                                         'previous_ids': [], 'owner_uid': 'u1'})
    heal = pi.heal_pending_write_intents(_make_service(tmp_path))
    assert heal['failed'] == 1 and heal['healed'] == 0
    assert wi.load_intent(config, 'netease-1') is not None  # 绝不静默删除意图


def test_heal_keeps_intent_when_nav_playlist_missing(tmp_path, monkeypatch):
    config = {'state_dir': str(tmp_path / 'state')}
    client = FakeNavClient({})  # 歌单不存在 → code=70
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    wi.save_intent(config, 'netease-1', {'nav_pl_id': 'navpl1', 'name': '测试歌单',
                                         'expected_ids': ['t1', 't2'], 'previous_ids': [],
                                         'owner_uid': 'u1'})
    heal = pi.heal_pending_write_intents(_make_service(tmp_path))
    assert heal['failed'] == 1
    assert heal['details'][0]['status'] == 'nav_missing'
    assert wi.load_intent(config, 'netease-1') is not None


def test_sync_startup_runs_heal_before_targets(tmp_path, monkeypatch):
    """sync_subscribed_playlists 启动即自愈：残缺歌单先补齐，再进入正常增量同步。"""
    existing = ['t5', 't6', 't1', 't2', 't3', 't4']
    desired = ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8']
    client = FakeNavClient({'navpl1': ['t1', 't2', 't3']})  # 上一轮中断残缺
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    wi.save_intent({'state_dir': str(tmp_path / 'state')}, 'netease-1', {
        'nav_pl_id': 'navpl1', 'name': '测试歌单', 'expected_ids': desired,
        'previous_ids': existing, 'owner_uid': 'u1'})
    # 正常增量同步部分：远端与自愈后的内容一致 → 无新增
    monkeypatch.setattr(pi, '_fetch_remote_playlist',
                        lambda url: (None, None, {'name': '测试歌单', 'tracks': [_track(i) for i in range(1, 9)]}))
    _patch_lookup(monkeypatch, desired)
    store_path = tmp_path / 'state' / 'sub-playlist-sync.json'
    store_path.write_text(json.dumps({'items': {'1:netease-1': _record()}}, ensure_ascii=False), encoding='utf-8')

    summary = pi.sync_subscribed_playlists(_make_service(tmp_path), lock_wait_seconds=0.0)

    assert client.playlists['navpl1'] == desired
    assert summary.get('write_intent_heal', {}).get('healed') == 1
    assert wi.load_intent({'state_dir': str(tmp_path / 'state')}, 'netease-1') is None


# ── 4: library_sync 防残缺态污染 Plex ──

def _write_intent_for(tmp_path, nav_id, name):
    wi.save_intent({'state_dir': str(tmp_path)}, 'netease-1', {
        'nav_pl_id': nav_id, 'name': name, 'expected_ids': ['t1'],
        'previous_ids': [], 'owner_uid': 'u1'})


def test_library_sync_defers_to_plex_when_write_intent_pending(tmp_path):
    pair = {'nav': 'nav1', 'plex': 'p1',
            'snapshot': {'name': '测试歌单', 'songs': ['s1'], 'comment': SIG}}
    nav = {'nav1': {'name': '测试歌单', 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': '测试歌单', 'songs': ['s1'], 'comment': SIG}}
    _write_intent_for(tmp_path, 'nav1', '测试歌单')
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)

    sync.playlists()

    assert sync.report['write_intent_deferred'] == 1
    assert sync.created_ops == []  # 缩水的 nav 结果绝不同步覆盖 Plex
    assert 'pending' not in sync.state['pairs'][0]


def test_library_sync_resumes_to_plex_after_intent_cleared(tmp_path):
    pair = {'nav': 'nav1', 'plex': 'p1',
            'snapshot': {'name': '测试歌单', 'songs': ['s1'], 'comment': SIG}}
    nav = {'nav1': {'name': '测试歌单', 'songs': ['s1', 's2'], 'comment': SIG}}
    plex = {'p1': {'name': '测试歌单', 'songs': ['s1'], 'comment': SIG}}
    sync = FakeSync(tmp_path, {'pairs': [pair], 'operations': {}}, nav, plex)

    sync.playlists()

    assert sync.report['write_intent_deferred'] == 0
    # to_plex 编辑已执行（把 nav 的 s2 镜像过去）；额外 op 是 FakeSync 替身生成的新 key，忽略
    to_plex = [op for op in sync.created_ops if op[1] == 'plex' and op[2] == 'p1']
    assert len(to_plex) == 1 and to_plex[0][3]['songs'] == ['s1', 's2']


def test_library_sync_defers_new_mirror_when_write_intent_pending(tmp_path):
    nav = {'nav1': {'name': '测试歌单', 'songs': ['s1'], 'comment': SIG}}
    _write_intent_for(tmp_path, 'nav1', '测试歌单')
    sync = FakeSync(tmp_path, {'pairs': [], 'operations': {}}, nav, {})

    sync.playlists()

    assert sync.report['write_intent_deferred'] == 1
    assert sync.created_ops == []
    assert sync.state['pairs'] == []


# ── 5: 月度榜单归档错过窗口幂等自愈 ──

def _month_state(active_month):
    state = {'charts': {}}
    for chart in rac.CHARTS:
        key = rac._chart_state_key(chart)
        state['charts'][key] = {'active_month': active_month, 'month': active_month, 'archives': {}}
    return state


def test_month_switch_detected_on_any_later_run():
    state = _month_state('2026-12')
    switch = rac.detect_month_switch_charts(state, '2027-01', rac.CHARTS)
    assert len(switch) == len(rac.CHARTS)
    assert set(switch.values()) == {'2026-12'}


def test_month_switch_not_retriggered_after_advance():
    state = _month_state('2027-01')
    assert rac.detect_month_switch_charts(state, '2027-01', rac.CHARTS) == {}


def test_month_switch_detection_idempotent_after_partial_failure():
    """模拟上次归档运行中途被杀：archives 里已记录 2026-12，但 active_month 未推进。
    下一轮检测仍判定需要补做（归档幂等），推进后不再触发。"""
    state = _month_state('2026-12')
    for chart in rac.CHARTS:
        key = rac._chart_state_key(chart)
        state['charts'][key]['archives']['2026-12'] = {'name': 'x（2026年12月）', 'at': 1}
    switch = rac.detect_month_switch_charts(state, '2027-01', rac.CHARTS)
    assert len(switch) == len(rac.CHARTS)  # 未推进 active_month → 仍要补档（幂等重做）
    for chart in rac.CHARTS:  # 补档成功后推进
        state['charts'][rac._chart_state_key(chart)]['active_month'] = '2027-01'
    assert rac.detect_month_switch_charts(state, '2027-01', rac.CHARTS) == {}


def test_month_switch_detection_initializes_missing_entries():
    state = {'charts': {}}
    switch = rac.detect_month_switch_charts(state, '2027-01', rac.CHARTS)
    assert switch == {}
    for chart in rac.CHARTS:
        entry = state['charts'][rac._chart_state_key(chart)]
        assert entry['active_month'] == '2027-01'


# ── 6: 归档路径自身被瞬时超时打崩的防线（03:31 事故：getPlaylists 超时炸掉整轮归档）──

class FlakyListClient:
    """getPlaylists 永远超时；其余调用记录。"""

    def __init__(self):
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == 'getPlaylists':
            raise TimeoutError('timed out')
        return {}


def test_nav_active_playlist_list_failure_returns_sentinel(monkeypatch):
    monkeypatch.setattr(rac.time, 'sleep', lambda s: None)
    client = FlakyListClient()
    chart = rac.CHARTS[0]
    row = rac.nav_active_playlist(client, chart)
    assert isinstance(row, dict) and row.get('_list_error')
    assert rac.archive_navidrome_chart({}, client, chart, '2026-12')['action'] == 'error'


def test_nav_active_playlist_graceful_paths(monkeypatch):
    chart = rac.CHARTS[0]
    hit = {'owner': 'madun', 'name': chart['name'], 'id': 'pl-1', 'comment': ''}
    ok_client = type('C', (), {'call': lambda self, m, **p: {
        'playlists': {'playlist': [{'owner': 'someone-else', 'name': 'x'}, hit]}}})()
    assert rac.nav_active_playlist(ok_client, chart) is hit
    none_client = type('C', (), {'call': lambda self, m, **p: {
        'playlists': {'playlist': [{'owner': 'madun', 'name': '无关歌单'}]}}})()
    assert rac.nav_active_playlist(none_client, chart) is None


def test_archive_navidrome_chart_read_failure_is_error_not_crash(monkeypatch):
    monkeypatch.setattr(rac.time, 'sleep', lambda s: None)
    chart = rac.CHARTS[0]
    hit = {'owner': 'madun', 'name': chart['name'], 'id': 'pl-1', 'comment': ''}

    class ReadFailClient:
        def call(self, method, **params):
            if method == 'getPlaylists':
                return {'playlists': {'playlist': [hit]}}
            if method == 'getPlaylist':
                raise TimeoutError('timed out')
            return {}

    # nav_existing_ids 返回 None 时回退 getPlaylist，超时应转为 action=error
    monkeypatch.setattr(rac, 'nav_existing_ids', lambda cfg, pid: None)
    res = rac.archive_navidrome_chart({}, ReadFailClient(), chart, '2026-12')
    assert res['action'] == 'error'


def test_hot_playlist_find_active_row_graceful(monkeypatch):
    import refresh_hot_playlist as rh
    monkeypatch.setattr(rh.time, 'sleep', lambda s: None)

    class DeadClient:
        def call(self, method, **params):
            raise TimeoutError('timed out')

    with pytest.raises(rh.PlaylistLookupError):
        rh._find_active_row(DeadClient())
    hit = {'name': rh.PLAYLIST_NAME, 'owner': rh.OWNER, 'id': 'pl-2'}
    ok_client = type('C', (), {'call': lambda self, m, **p: {
        'playlists': {'playlist': [hit]}}})()
    assert rh._find_active_row(ok_client) is hit


# ── v1.0.52: --heal-only 快速自愈入口 ──

def test_heal_only_cli_restores_truncated_playlist_without_full_sync(tmp_path, monkeypatch, capsys):
    """--heal-only 只跑写入意图自愈：把超时截断的歌单按 expected_ids 顺序补齐并清意图，
    绝不触发远端拉取或整轮增量同步（供 5 分钟级 timer 压缩残缺暴露窗口）。"""
    desired = ['t1', 't2', 't3', 't4']
    client = FakeNavClient({'navpl1': ['t1', 't2']})  # 残缺：首块覆盖后分块追加中断
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    service = _make_service(tmp_path)
    wi.save_intent(service.config, 'netease-1', {
        'nav_pl_id': 'navpl1', 'name': '测试歌单',
        'expected_ids': list(desired), 'previous_ids': ['t5', 't6', 't1', 't2'],
        'owner_uid': 'u1', 'source': 'subscription-sync',
    })
    cfg_path = tmp_path / 'account-config.json'
    cfg_path.write_text(json.dumps({'state_dir': str(tmp_path / 'state')}), encoding='utf-8')

    def _forbidden_full_sync(*args, **kwargs):
        raise AssertionError('--heal-only 不允许触发整轮增量同步')

    monkeypatch.setattr(pi, 'sync_subscribed_playlists', _forbidden_full_sync)

    rc = pi._cli_main(['--heal-only', '--sync-subscribed', str(cfg_path), '--lock-wait-seconds', '1'])

    out = json.loads(capsys.readouterr().out.strip())
    assert rc == 0
    assert out.get('checked') == 1 and out.get('healed') == 1 and not out.get('failed')
    assert client.playlists['navpl1'] == desired  # 严格按 expected_ids 顺序恢复
    assert wi.load_intent(service.config, 'netease-1') is None


def test_heal_only_cli_keeps_intent_and_fails_when_playlist_missing(tmp_path, monkeypatch, capsys):
    """Navidrome 歌单不存在时不做破坏性重建：保留意图、healed=0、failed=1、退出码 1。"""
    client = FakeNavClient({})  # navpl1 不存在
    monkeypatch.setattr(pi, 'client_for', lambda service, uid: client)
    service = _make_service(tmp_path)
    wi.save_intent(service.config, 'netease-2', {
        'nav_pl_id': 'navpl1', 'name': '测试歌单',
        'expected_ids': ['t1', 't2'], 'previous_ids': ['t1', 't2'],
        'owner_uid': 'u1', 'source': 'subscription-sync',
    })
    cfg_path = tmp_path / 'account-config.json'
    cfg_path.write_text(json.dumps({'state_dir': str(tmp_path / 'state')}), encoding='utf-8')

    rc = pi._cli_main(['--heal-only', '--sync-subscribed', str(cfg_path), '--lock-wait-seconds', '1'])

    out = json.loads(capsys.readouterr().out.strip())
    assert rc == 1
    assert out.get('healed') == 0 and out.get('failed') == 1
    assert out['details'][0]['status'] == 'nav_missing'
    assert wi.load_intent(service.config, 'netease-2') is not None  # 意图绝不静默清除
