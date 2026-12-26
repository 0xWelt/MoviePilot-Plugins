"""
宿主隔离合同与 qB 状态变化回放，所有写入均落在内存桩。
"""

import copy
import importlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bencode import bencode

plugin = importlib.import_module("app.plugins.siteuploadguard")
guard = importlib.import_module("app.plugins.siteuploadguard.guard")
policy = importlib.import_module("app.plugins.siteuploadguard.policy")

RULE = {
    "site": 7,
    "site_name": "demo",
    "trackers": ["tracker.example"],
    "sources": ["source-A"],
    "limit_kib": 100,
}
A, B = "a" * 40, "b" * 40
URL = "https://tracker.example/secret"


def task(key=A, **changes):
    """
    构造完整的私有任务，允许按场景覆盖字段。
    """
    return dict(
        {
            "hash": key,
            "private": True,
            "has_metadata": True,
            "up_limit": 0,
            "tracker": URL,
            "trackers": [{"url": URL, "tier": 0}],
            "trackers_count": 1,
            "added_on": 101,
            "total_size": 456,
            "dl_limit": 1024,
        },
        **changes,
    )


@pytest.fixture(name="client")
def make_client(monkeypatch):
    """
    qB 只公开所需的读接口和单项上传写接口，读操作不共享引用。
    """
    monkeypatch.setattr(guard.time, "time", lambda: 100)
    rows = {}

    def write(*, torrent_hashes, limit):
        """
        以零表示无限的读取值。
        """
        rows[torrent_hashes]["up_limit"] = max(limit, 0)

    return SimpleNamespace(
        rows=rows,
        torrents_info=Mock(
            side_effect=lambda torrent_hashes=None, **_: copy.deepcopy(
                [row for key, row in rows.items() if torrent_hashes in (None, key)]
            )
        ),
        torrents_export=Mock(
            return_value=bencode({b"info": {b"source": b"source-A", b"private": 1}})
        ),
        torrents_trackers=Mock(
            side_effect=lambda torrent_hash: [
                {"url": "** [DHT] **", "tier": -1},
                *rows[torrent_hash]["trackers"],
            ]
        ),
        torrents_upload_limit=Mock(
            side_effect=lambda torrent_hashes: {torrent_hashes: rows[torrent_hashes]["up_limit"]}
        ),
        torrents_set_upload_limit=Mock(side_effect=write),
    )


def allowed(*_):
    """
    模拟外部直加且无冲突历史。
    """
    return True


@pytest.fixture(name="run")
def make_run(client, tmp_path):
    """
    每轮从独立文件恢复进度。
    """

    def scan(rule=RULE, history=allowed, **options):
        """
        同一下载器使用固定配置。
        """
        return guard.reconcile(client, {7: rule}, tmp_path, "instance", history, **options)

    return scan


def recovery(tmp_path, key=A):
    """
    读取回执并验证持久化内容脱敏。
    """
    path = tmp_path / "journal.json"
    for value in (key, "demo", "tracker.example", "source-A", "secret"):
        assert value not in path.read_text()
    data = guard.load(path)
    token = policy.digest(key)
    return guard.receipt(data, token, data["records"][token])


@pytest.mark.parametrize("bad", [0, -1, 0.5, True, "10", None, 2097152])
@pytest.mark.parametrize("field", ["limit_kib", "budget_kib"])
def test_invalid_limits(field, bad):
    """
    禁止单位不明、非正、溢出或布尔上限。
    """
    with pytest.raises(ValueError):
        policy.parse_rules(json.dumps([{**RULE, field: bad}]))


@pytest.mark.parametrize("shared", ["trackers", "sources", "site", "site_name"])
def test_no_ambiguous_configuration(shared):
    """
    多规则间不得重复使用来源、主机及站点标识。
    """
    other = dict(RULE, trackers=["other.example"], sources=["B"], site=8, site_name="other")
    other[shared] = RULE[shared]
    with pytest.raises(ValueError):
        policy.parse_rules(json.dumps([RULE, other]))


@pytest.mark.parametrize(
    "changes",
    [
        {"private": False},
        {"private": 1},
        {"has_metadata": False},
        {"trackers": []},
        {"trackers_count": 2},
        {"tracker": "https://unknown.example"},
        {
            "trackers": [{"url": URL, "tier": 0}, {"url": "https://unknown.example", "tier": 1}],
            "trackers_count": 2,
        },
        *[
            {"trackers": [{"url": url, "tier": 0}]}
            for url in (
                "https://tracker.example.evil",
                "https://x.tracker.example",
                "https://@tracker.example",
                "ftp://tracker.example",
                "https://tracker.example:bad",
                "https://tracker.example./a",
                "https://tracker.example\n/path",
                "https://tracker.example\\@other.example",
            )
        ],
        {"trackers": [{"tier": -1, "url": URL}]},
    ],
)
def test_skip_unsafe(run, client, changes):
    """
    公开、缺失、未知、多站和不规范地址一律跳过。
    """
    run()
    client.rows[A] = task(**changes)
    run()
    client.torrents_set_upload_limit.assert_not_called()


@pytest.mark.parametrize(
    "contents",
    [
        b"broken",
        bencode({b"info": {b"private": 1}}),
        bencode({b"info": {b"private": 0, b"source": b"source-A"}}),
        bencode({b"info": {b"private": 1, b"source": b"wrong"}}),
    ],
)
def test_export_rejected(client, run, contents):
    """
    来源不明或元数据冲突不得写入。
    """
    client.torrents_export.return_value = contents
    run()
    client.rows[A] = task()
    run()
    client.torrents_set_upload_limit.assert_not_called()


def test_boundaries_and_preview(client, run, tmp_path):
    """
    覆盖初始任务、时间边界、重启、恢复和幂等。
    """
    client.rows[A] = task()
    assert guard.preview(client, {7: RULE}, allowed)["would_tighten"] == {7: 1}
    assert not list(tmp_path.iterdir())
    assert run() == {"baseline": 1}
    client.rows[B] = task(B, added_on=100)
    run(hint=(A, 7))
    client.torrents_set_upload_limit.assert_not_called()
    client.rows[B] = task(B, has_metadata=False)
    run()
    client.rows[B]["has_metadata"] = True
    run()
    run()
    client.torrents_set_upload_limit.assert_called_once_with(torrent_hashes=B, limit=102400)
    assert client.rows[B]["dl_limit"] == 1024
    token = recovery(tmp_path, B)
    run(restore=token)
    run(restore=token)
    run()
    assert client.rows[B]["up_limit"] == 0
    assert client.torrents_set_upload_limit.call_count == 2


def test_manual_and_lower(client, run, tmp_path):
    """
    保留更低值，人工更改后即使回到相同数值也不再恢复。
    """
    run()
    client.rows.update({A: task(up_limit=250000), B: task(B, up_limit=200)})
    run()
    token = recovery(tmp_path)
    client.rows[A]["up_limit"] = 99
    run()
    client.rows[A]["up_limit"] = 102400
    client.rows[B]["up_limit"] = 0
    run(restore=token)
    run()
    assert client.torrents_set_upload_limit.call_count == 1


def test_budget_conservation(client, run):
    """
    同站并发新增重分配预算，删除及重新出现不放宽或误接管。
    """
    rule = dict(RULE, budget_kib=101)
    run(rule)
    client.rows[A] = task()
    run(rule)
    client.rows[B] = task(B)
    run(rule)
    assert sum(r["up_limit"] for r in client.rows.values()) == 101 * 1024
    del client.rows[B]
    run(rule)
    assert client.rows[A]["up_limit"] == 101 * 512
    client.rows[B] = task(B)
    assert run(rule)["uncovered"] == 1
    assert client.rows[B]["up_limit"] == 0


def test_budget_gap(client, run):
    """
    历史无限任务会使预算无法闭合，不能以合计名义改写。
    """
    rule = dict(RULE, budget_kib=90)
    client.rows[A] = task()
    run(rule)
    client.rows[B] = task(B)
    assert run(rule)["uncovered"] == 1
    assert client.rows[A]["up_limit"] == 0
    assert client.rows[B]["up_limit"] == 45 * 1024


def test_conflicting_evidence(client, run):
    """
    事件与历史任一冲突均不能被补漏绕过。
    """
    run()
    client.rows.update({A: task(), B: task(B)})
    run(hint=(A, 8), history=lambda key, _: key != B)
    run()
    client.torrents_set_upload_limit.assert_not_called()


@pytest.mark.parametrize("stage", ["verify", "write", "readback", "trackers"])
def test_failure_stops_batch(client, run, stage):
    """
    校验、传输或读回失败停止当批，不重复推送不确定的写入。
    """
    run()
    client.rows.update({A: task(), B: task(B)})
    if stage == "verify":
        client.torrents_upload_limit.side_effect = [{A: 17}]
    if stage == "trackers":
        client.torrents_trackers.side_effect = [[]]
    if stage == "write":
        client.torrents_set_upload_limit.side_effect = TimeoutError
    if stage == "readback":
        client.torrents_set_upload_limit.side_effect = lambda **_: None
    with pytest.raises((TimeoutError, ValueError)):
        run()
    assert client.rows[B]["up_limit"] == 0
    del client.rows[B]
    before = client.torrents_set_upload_limit.call_count
    run()
    assert (
        client.torrents_set_upload_limit.call_count == before == int(stage in {"write", "readback"})
    )


def test_lock_and_corruption(client, run, tmp_path):
    """
    锁冲突、日志损坏时不接管。
    """
    run()
    client.rows[A] = task()
    with guard.exclusive(tmp_path), pytest.raises(OSError):
        run()
    (tmp_path / "journal.json").write_text("{}")
    with pytest.raises(ValueError):
        run()
    client.torrents_set_upload_limit.assert_not_called()


def test_host_lifecycle(monkeypatch, client, tmp_path):
    """
    宿主复用、事件、手工直加、停用和错误脱敏。
    """
    obj = object.__new__(plugin.SiteUploadGuard)
    obj.get_data_path = lambda: tmp_path
    service = SimpleNamespace(
        instance=SimpleNamespace(qbc=client), config=SimpleNamespace(config={"host": "qb"})
    )
    helper = Mock()
    helper.get_service.return_value = service
    monkeypatch.setattr(plugin, "DownloaderHelper", lambda: helper)
    monkeypatch.setattr(
        plugin,
        "list_download_history",
        lambda _: SimpleNamespace(total=0, items=[], has_next=False),
    )
    config = dict(obj.get_form()[1], downloader="demo", rules=json.dumps([RULE]))
    obj.init_plugin(config)
    assert not obj.get_state()
    config["enabled"] = True
    obj.init_plugin(config)
    assert not obj.get_service()
    obj.init_plugin(dict(config, mode="new"))
    (job,) = obj.get_service()
    assert job["kwargs"]["seconds"] == 60
    client.rows[A] = task()
    context = SimpleNamespace(torrent_info=SimpleNamespace(site=7))
    obj.download_added(
        SimpleNamespace(
            event_data=dict(downloader="demo", hash=A, task_action="created", context=context)
        )
    )
    assert client.rows[A]["up_limit"] == 102400
    client.rows[B] = task(B)
    job["func"]()
    assert client.rows[B]["up_limit"] == 102400
    helper.get_service.side_effect = RuntimeError(URL)
    logger = Mock()
    monkeypatch.setattr(plugin, "logger", logger)
    job["func"]()
    assert URL not in str(logger.mock_calls) and "secret" not in str(obj.get_page())
    obj.stop_service()
    assert not obj.get_service()
    helper.get_service.assert_called_with(name="demo", type_filter="qbittorrent")


def test_suspend_and_rearm(run, client, tmp_path):
    """
    停用期间的新任务按存量处理，保留之前的回执。
    """
    run()
    client.rows[A] = task()
    run()
    token = recovery(tmp_path)
    guard.suspend(tmp_path)
    client.rows[B] = task(B)
    run()
    run()
    assert client.rows[B]["up_limit"] == 0
    assert token == recovery(tmp_path)


def test_config_changes_and_faults(run, client, tmp_path, monkeypatch):
    """
    配置变化重建边界，不跨配置接管；日志落盘失败不写入。
    """
    run()
    client.rows[A] = task()
    assert run(dict(RULE, limit_kib=5)) == {"baseline": 1}
    run()
    client.rows[B] = task(B)
    monkeypatch.setattr(guard, "save", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        run()
    client.torrents_set_upload_limit.assert_not_called()


def test_history_and_receipt(run, client, tmp_path):
    """
    下载历史缺失可用，冲突或多页均拒绝。恢复前来源变化也必须拒绝。
    """
    run()
    client.rows[A] = task(up_limit=304000)
    run()
    token = recovery(tmp_path)
    run(restore=token, history=lambda *_: False)
    run(restore=token)
    assert client.rows[A]["up_limit"] == 102400


def test_lower_original_restored_only_explicitly(client, run, tmp_path):
    """
    明确恢复不影响其他任务。
    """
    run()
    client.rows[A] = task(up_limit=150000)
    run()
    token = recovery(tmp_path)
    client.rows[B] = task(B)
    assert run(restore=token) == {"restored": 1}
    assert client.rows[A]["up_limit"] == 150000
    assert client.rows[B]["up_limit"] == 0


def test_sdk_history(monkeypatch):
    """
    历史必须完整、同名同下载器，外部直加允许历史为空。
    """
    obj = object.__new__(plugin.SiteUploadGuard)
    obj._name = "client"
    item = SimpleNamespace(downloader="client", torrent_site="demo")
    page = SimpleNamespace(has_next=False, total=1, items=[item])
    query = Mock(return_value=page)
    monkeypatch.setattr(plugin, "list_download_history", query)
    assert obj._history(A, "demo")
    query.assert_called_once_with({"download_hash": A})
    assert not obj._history(A, "other")
    page.has_next = True
    assert not obj._history(A, "demo")
    page.has_next = False
    item.downloader = "different"
    assert not obj._history(A, "demo")


def test_no_reexport_and_no_missed_followup(client, run):
    """
    写入中断后下一轮可处理未触及项，已保护的单种不重复导出。
    """
    run()
    client.rows.update({A: task(), B: task(B)})
    real_write = client.torrents_set_upload_limit.side_effect
    client.torrents_set_upload_limit.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        run()
    client.torrents_set_upload_limit.side_effect = real_write
    run()
    assert client.rows[B]["up_limit"] == 102400
    client.torrents_export.reset_mock()
    run()
    client.torrents_export.assert_not_called()


def test_stop_at_last_read(client, run):
    """
    最后一次读取期间停用会阻止写入。
    """
    run()
    client.rows[A] = task()
    with pytest.raises(InterruptedError):
        run(running=lambda: not client.torrents_upload_limit.called)
    client.torrents_set_upload_limit.assert_not_called()


def test_per_site_budget_and_small_allocations():
    """
    跨站预算独立，禁止产生无限或过小值。
    """
    matched = {A: (7, "x"), B: (8, "y")}
    rules = {7: dict(RULE, budget_kib=1), 8: dict(RULE, budget_kib=150)}
    assert policy.targets(rules, matched) == {7: 1024, 8: 102400}
    with pytest.raises(ValueError):
        policy.targets(rules, dict(matched, more=(7, "z")))
    with pytest.raises(ValueError):
        policy.parse_rules('[{"site":1,"site":2}]')
