"""
宿主隔离合同与 qB 状态变化回放，所有写入均落在内存桩。
"""

import copy
import importlib
import json
from pathlib import Path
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


@pytest.mark.parametrize("bad", [-1, 0.0001, True, "10", None, 2097152])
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
            event_data={"downloader": "demo", "hash": A, "task_action": "created", "context": context}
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


def vector():
    """
    与共用 v1 测试一致，在合成规则上投影两个本地站点。
    """
    data = json.loads(Path(__file__).with_name("site_rules_v1.json").read_bytes())
    first = {"source": "moviepilot", "domain": "fixture.invalid"}
    data["identities"] = {"81001": first, "81002": dict(first, domain="second.invalid")}
    return data


@pytest.fixture(name="smart")
def make_smart(client, tmp_path, monkeypatch):
    """
    只使用临时规则、内存站点和已连接的下载器桩，拒绝其他操作。
    """
    monkeypatch.setattr(guard.time, "time", lambda: 1900000100)
    path = tmp_path / "site-rules.json"
    path.write_text(json.dumps(vector()))
    site = SimpleNamespace(id=81001, name="demo", domain="fixture.invalid", public=False, is_active=True)
    sites = [site]
    monkeypatch.setattr(plugin, "SiteOper", lambda: SimpleNamespace(list_order_by_pri=lambda: sites))
    monkeypatch.setattr(plugin, "settings", SimpleNamespace(CONFIG_PATH=tmp_path))
    obj = object.__new__(plugin.SiteUploadGuard)
    obj.get_data_path = lambda: tmp_path
    obj._history = allowed
    client.transfer_upload_limit = Mock(return_value=400)
    service = SimpleNamespace(instance=SimpleNamespace(qbc=client), config=SimpleNamespace(config={"host": "test"}))
    helper = Mock()
    helper.get_service.return_value = service
    monkeypatch.setattr(plugin, "DownloaderHelper", lambda: helper)
    rule = dict(RULE, site=site.id, limit_kib=2000)

    def start(mode="new", enabled=True):
        """
        不回写表单或输入规则。
        """
        config = {"enabled": True, "mode": mode, "smart_mode": enabled, "downloader": "fixture", "rules": json.dumps([rule])}
        before = config.copy()
        obj.init_plugin(config)
        assert config == before and obj.get_state()
        helper.get_service.assert_called_with(name="fixture", type_filter="qbittorrent")

    return SimpleNamespace(obj=obj, start=start, path=path, rule=rule, sites=sites, site=site)


@pytest.mark.parametrize("manual,expected", [(0.5, 512), (1.5, 1536), (1024, 1048576), (2000, 1500000)])
@pytest.mark.parametrize("enabled", [False, True])
def test_same_preview_and_apply(smart, client, enabled, manual, expected, monkeypatch):
    """
    核对单种限速精度、总限独立、仅新增与重复事件。手动模式不读站规。
    """
    if not enabled:
        monkeypatch.setattr(plugin, "SiteOper", lambda: pytest.fail("手动不读站点"))
        smart.path.unlink()
        expected = int(manual * 1024)
    smart.rule["limit_kib"] = manual
    client.rows[A] = task()
    smart.start("preview", enabled)
    page = str(smart.obj.get_page())
    assert f"单种 {expected} B/s" in page and "400 B/s" in page and "would_tighten" in page
    assert "fixture.invalid" not in page and "source-A" not in page
    assert ("12 Mbps" in page) == enabled
    assert not client.torrents_set_upload_limit.called
    smart.start("new", enabled)
    client.rows[B] = task(B, added_on=1900000101)
    smart.obj._run((B, 81001))
    smart.obj._run()
    assert client.rows[A]["up_limit"] == 0 and client.rows[B]["dl_limit"] == 1024
    client.torrents_set_upload_limit.assert_called_once_with(torrent_hashes=B, limit=expected)


@pytest.mark.parametrize("current", [1500000, 1464 * 1024, 511, 1])
def test_no_second_writer(smart, client, current):
    """
    刷流或人工已写同值或更低值时，补查不接管。
    """
    smart.start()
    client.rows[A] = task(added_on=1900000101, up_limit=current)
    smart.obj._run()
    smart.obj._run()
    assert client.rows[A]["up_limit"] == current
    client.torrents_set_upload_limit.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "ambiguous", "expired", "account", "conditional", "disabled", "changed"])
def test_safe_fallback(smart, client, case):
    """
    合计、提示、无效身份和过期记录都不能生成单种上限，独立手填仍生效。
    """
    data = vector()
    entry = data["sites"]["81001"][0]
    if case == "ambiguous":
        smart.sites.append(copy.copy(smart.site))
    if case == "expired":
        entry["validUntil"] = 1900000100
    if case == "account":
        smart.site.id = smart.rule["site"] = 81002
        smart.site.domain = "second.invalid"
    if case == "conditional":
        entry["when"] = {"profile": "unknown"}
    if case == "disabled":
        smart.site.is_active = False
    if case == "changed":
        smart.site.domain = "changed.invalid"
    if case == "missing":
        smart.path.unlink()
    else:
        smart.path.write_text(json.dumps(data))
    smart.start()
    if case == "account":
        assert "合计不折算" in str(smart.obj.get_page())
    client.rows[A] = task(added_on=1900000101)
    smart.obj._run()
    client.torrents_set_upload_limit.assert_called_once_with(torrent_hashes=A, limit=2048000)


@pytest.mark.parametrize("manual,label", [(0, "无限"), (None, "未设")])
def test_distinguish_unset(smart, client, manual, label):
    """
    未设和显式无限仅代表无手填约束，都不能解除现值。
    """
    if manual is None:
        del smart.rule["limit_kib"]
    else:
        smart.rule["limit_kib"] = manual
    smart.start(enabled=False)
    assert f"手填 {label}" in str(smart.obj.get_page())
    client.rows[A] = task(added_on=1900000101)
    smart.obj._run()
    client.torrents_set_upload_limit.assert_not_called()
    smart.start()
    client.torrents_set_upload_limit.assert_called_once_with(torrent_hashes=A, limit=1500000)


def test_stale_during_write(smart, client, tmp_path):
    """
    写前证据变化时中止，下一轮使用新值，不重新冻结或覆盖人工修改。
    """
    smart.start()
    path = tmp_path / "journal.json"
    initial = guard.load(path)
    client.rows[A] = task(added_on=1900000101)
    read = client.torrents_upload_limit.side_effect

    def replace(**kw):
        """
        在最后一次读取时换成更严格的证据。
        """
        data = vector()
        data["sites"]["81001"][0].update(value=513, unit="B/s")
        smart.path.write_text(json.dumps(data))
        return read(**kw)

    client.torrents_upload_limit.side_effect = replace
    smart.obj._run()
    client.torrents_set_upload_limit.assert_not_called()
    smart.obj._run()
    assert client.rows[A]["up_limit"] == 513
    client.rows[A]["up_limit"] = 99
    smart.obj._run()
    assert guard.load(path)["scope"] == initial["scope"]
    assert client.torrents_set_upload_limit.call_count == 1


@pytest.mark.parametrize("unit,value,expected", [
    ("B/s", 0.5, None), ("B/s", 1, 1), ("B/s", 1023, 1023), ("KiB/s", 1.501, 1537),
    ("MB/s", 1, 1000000), ("MiB/s", 1, 1048576), ("Mbps", 12, 1500000),
])
def test_byte_precision(smart, client, unit, value, expected):
    """
    不从已截断的 KiB/s 反推，最小正值以下禁止写入。
    """
    data = vector()
    data["sites"]["81001"][0].update(value=value, unit=unit)
    smart.path.write_text(json.dumps(data))
    smart.start()
    client.rows[A] = task(added_on=1900000101)
    smart.obj._run()
    if expected is None:
        assert "跳过本次设置" in str(smart.obj.get_page())
        client.torrents_set_upload_limit.assert_not_called()
    else:
        client.torrents_set_upload_limit.assert_called_once_with(torrent_hashes=A, limit=expected)


@pytest.mark.parametrize("value", [0, 0.5])
def test_manual_budget_still_integer(value):
    """
    手填总预算仍是正整数 KiB/s。
    """
    with pytest.raises(ValueError):
        policy.parse_rules(json.dumps([dict(RULE, budget_kib=value)]))


@pytest.mark.parametrize("manual,enabled,expected", [
    (0.5, False, "512"), (1.5, True, "1536"), (2000, True, "1500000"),
])
def test_sdk_set_bytes(smart, client, monkeypatch, manual, enabled, expected):
    """
    使用宿主 SDK 的真实编码路径，拦截已构造的 HTTP 请求，绝不建立连接。
    """
    from urllib.parse import parse_qs

    from qbittorrentapi import Client
    from requests import Response, Session

    sent = []

    def capture(_session, request, **_):
        """
        仅允许一次单种上传 POST。
        """
        assert request.method == "POST" and request.url.endswith("/torrents/setUploadLimit")
        sent.append(parse_qs(request.body))
        response = Response()
        response.status_code = 200
        response._content = b""
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(Session, "send", capture)
    sdk = Client(host="http://fixture.invalid", FORCE_SCHEME_FROM_HOST=True)
    update = client.torrents_set_upload_limit.side_effect

    def write(**kw):
        """
        请求被拦截后，同步内存下载器的读回值。
        """
        sdk.torrents_set_upload_limit(**kw)
        update(**kw)

    client.torrents_set_upload_limit.side_effect = write
    smart.rule["limit_kib"] = manual
    smart.start(enabled=enabled)
    client.rows[A] = task(added_on=1900000101)
    smart.obj._run()
    assert sent == [{"hashes": [A], "limit": [expected]}]
    assert client.rows[A]["up_limit"] == int(expected)


def test_independent_total_and_budget(smart, client):
    """
    站点手填预算在单种之后收紧，qB 总限未知不推导单种值。
    """
    smart.rule["budget_kib"] = 10
    client.transfer_upload_limit.side_effect = TimeoutError
    client.rows[A] = task()
    client.rows[B] = task(B)
    smart.start("preview")
    detail = str(smart.obj.get_page())
    assert "只读） 待核" in detail and "本轮候选 5120 B/s" in detail
    assert "单种 1500000 B/s" in detail and "手填合计 10 KiB/s" in detail
    client.torrents_set_upload_limit.assert_not_called()
