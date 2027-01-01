"""显式双端的端到端桩测试。使用合成的元数据、双进程共享库和临时目录。"""
import copy
import inspect
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from torrentool.api import Bencode, Torrent

from app.plugins import brushflow as mod
from app.plugins.brushflow import BrushFlow, BrushTaskConfig, TorrentInfo
from app.plugins.brushflow.binding import Blocked, route, scope
from app.plugins.brushflow.models import ReclaimEvidence, ReclaimPreview
from app.plugins.brushflow.resources import Ledger, aliases
from app.plugins.brushflow.routing import Router

from .test_binding import publish, sample

pytestmark = pytest.mark.skipif(os.name != "posix", reason="双端需要同挂载 POSIX 互斥")


def metadata(name="test", length=16):
    return Bencode.encode(dict(info={"name": name, "length": length, "pieces": b"a"*20, "piece length": 16384}))


def offer(key=9):
    return TorrentInfo(site=2, site_name="unit", title=f"item-{key}", size=16, enclosure="opaque",
                       page_url=f"https://test.invalid/details?id={key}", labels=["exempt"],
                       hit_and_run=False, downloadvolumefactor=0,
                       freedate=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())


@pytest.fixture
def dual(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "dual-qb"
    home.mkdir()
    media = tmp_path.resolve() / "media"
    folder = media / "new"
    folder.mkdir(parents=True)
    binding, rows, services = sample(str(media))
    for entry in binding["scopes"]:
        entry["ops"] = ["read"]
    binding["scopes"].append(dict(backendProofRef="proof-1", root=str(folder),
                                  mode="exclusive", ops=["read", "write", "delete"]))
    (home / "binding.lock").touch()
    publish(home, binding)
    Ledger.initialize(home / "resources.sqlite3")
    helper = Mock()
    helper.iterate_module_instances.return_value = services
    for service in services:
        service.instance.qbc.torrents_info.return_value = []
        service.instance.supports_guard_claim = lambda: True
        service.instance.add_torrent = Mock(return_value=(True, []))
        service.instance.add_torrent.__signature__ = inspect.signature(lambda *, guard_claim, **kwargs: None)
        service.instance.delete_torrents = Mock()
    monkeypatch.setattr(mod, "DownloaderHelper", lambda: helper)
    monkeypatch.setattr(mod, "settings", NS(CONFIG_PATH=tmp_path.resolve(), PROXY=None))
    task = BrushTaskConfig(dict(id="sample", tag="task", downloader="dedicated", instance_key="node-1",
                                site_id=2, strict_admission=True, min_free_minutes=8, non_hr_label="exempt",
                                save_path=str(folder), site_ratio_control=True, site_ratio_target=4, up_speed=1,
                                disksize=1, maxdlcount=1))
    app = BrushFlow()
    app._task_configs = {task.id: task}
    app._task_context = threading.local()
    app.systemconfig = Mock()
    app.systemconfig.get.return_value = rows
    app._global_disksize = 4
    app._global_maxdlcount = 2
    app._global_proxy_delete = False
    app._subscribe_infos = {}
    app._evaluate_site_ratio_control = Mock(return_value=(True, None, {}))
    app._recalculate_statistics = Mock()
    data = {}
    app._get_task_data = lambda key, field: copy.deepcopy(data.get((key, field)))
    app._save_task_data = lambda key, field, val: data.update({(key, field): copy.deepcopy(val)})
    chain = Mock()
    chain.download_torrent.return_value = (metadata(), None, None)
    monkeypatch.setattr(mod, "DownloadChain", lambda: chain)
    monkeypatch.setattr(mod, "SubscribeOper", lambda: NS(list=lambda: []))
    monkeypatch.setattr(app, "_get_site_name", lambda _: "unit")
    def accept(content, guard_claim, **kwargs):
        ledger = app._router().ledger
        ref, = [r for r in ledger.inspect() if r["op"] == guard_claim["op_id"]]
        actual = {k for k in ref["keys"] if k[0] in {"path", "hash", "inode"}}
        ledger.consume_submission(**guard_claim, mode="write", keys=actual, detail=ref["detail"])
        client = services[1].instance.qbc
        meta = Torrent.from_string(content)
        client.torrents_info.return_value = [dict(hash=meta.info_hash, infohash_v1=meta.info_hash, infohash_v2="",
            tags=kwargs["tag"][0], state="downloading", save_path=str(folder), content_path=str(folder / meta.name),
            added_on=int(time.time()), category="", auto_tmm=False, progress=0, amount_left=16, total_size=16)]
        client.torrents_files.return_value = [dict(index=n, name=f.name, size=f.length, progress=0, priority=1)
                                             for n, f in enumerate(meta.files)]
        return True, [meta.info_hash]
    services[1].instance.add_torrent.side_effect = accept
    with app._task_scope(task.id):
        yield NS(app=app, task=task, home=home, folder=folder, data=data, binding=binding, helper=helper,
                 a=services[0].instance, b=services[1].instance, rows=rows, chain=chain,
                 key=Torrent.from_string(metadata()).info_hash)


def send(d, torrent=None):
    return d.app._BrushFlow__download(torrent or offer(), d.app._current_task_data("torrents", {}))


def visible(d, *, complete=True):
    row = d.app._current_task_data("torrents")[d.key]
    path = d.folder / "test"
    path.write_bytes(b"x"*16)
    item = dict(hash=d.key, tags=row["owner_tag"], state="stalledUP" if complete else "downloading",
                added_on=(d.b.qbc.torrents_info.return_value or [{}])[0].get("added_on", int(time.time())), infohash_v1=d.key, infohash_v2="",
                save_path=str(d.folder), content_path=str(path), auto_tmm=False, category="", total_size=16,
                progress=1 if complete else .5, amount_left=0 if complete else 8, uploaded=30, upspeed=0, seeding_time=7,
                completion_on=1, last_activity=1)
    d.b.qbc.torrents_info.return_value = [item]
    d.b.qbc.torrents_files.return_value = [dict(index=0, name="test", size=16, progress=1, priority=1)]
    return item


def check(d):
    report = d.app._new_run_report("check")
    d.app._run_check(d.task, report)
    return report


def test_old_task_never_touches_binding(dual, monkeypatch):
    d = dual
    config = d.task.to_dict()
    config.pop("instance_key")
    d.app._task_configs[d.task.id] = BrushTaskConfig(config)
    d.helper.get_service.return_value = NS(instance=d.a, name="dedicated")
    monkeypatch.setattr(d.app, "_router", lambda: pytest.fail("不应访问绑定文件或资源库"))
    assert d.app.downloader is d.a
    for f in d.home.iterdir():
        f.unlink()
    assert d.app.downloader is d.a
    assert "instance_key" not in d.app._get_task_config().to_dict()


@pytest.mark.parametrize("change", ["missing", "lock", "db", "off", "key", "name", "site", "disabled",
                                     "offline", "incomplete", "old", "rate", "strict", "category", "primary",
                                     "unsafe", "alias", "unknown", "raw", "conflict", "empty", "malformed"])
def test_no_fallback_or_fetch(dual, change):
    d = dual
    if change == "missing":
        (d.home / "binding.json").unlink()
    if change == "lock":
        (d.home / "binding.lock").unlink()
    if change == "db":
        (d.home / "resources.sqlite3").unlink()
    if change == "off":
        publish(d.home, dict(d.binding, routingEnabled=False))
    if change == "key":
        d.task.instance_key = "other"
    if change == "name":
        d.task.downloader = "primary"
    if change == "site":
        d.task.site_id = 1
    if change == "disabled":
        d.rows[1]["enabled"] = False
    if change == "offline":
        d.b.is_inactive = lambda: True
    if change == "incomplete":
        d.b.qbc.torrents_info.return_value = None
    if change == "old":
        d.app._task_context.version = (6, "old")
    if change == "rate":
        d.b.qbc.transfer_upload_limit.return_value = 0
    if change == "strict":
        d.task.strict_admission = False
    if change == "category":
        d.task.qb_category = "moved"
    if change == "primary":
        d.a.qbc.torrents_info.side_effect = TimeoutError("hidden")
    if change == "unsafe":
        d.task.save_path = str(d.folder.parent)
    if change == "alias":
        d.rows.append(dict(d.rows[1], type="transmission", enabled=False))
    if change == "unknown":
        d.a.qbc.torrents_info.return_value = [{}]
    if change == "raw":
        d.rows.append(None)
    if change == "conflict":
        d.b._host = d.a._host
    if change == "empty":
        d.task.instance_key = ""
    if change == "malformed":
        d.app._task_configs[d.task.id] = BrushTaskConfig(dict(d.task.to_dict(), instance_key=False))
    assert send(d) is None
    d.helper.get_service.assert_not_called()
    d.chain.download_torrent.assert_not_called()
    for qb in (d.a, d.b):
        qb.add_torrent.assert_not_called()


def test_explicit_add_and_restart(dual):
    d = dual
    assert send(d) == d.key
    d.a.add_torrent.assert_not_called()
    assert d.b.add_torrent.call_args.kwargs["upload_limit"] == 1024
    assert d.b.add_torrent.call_args.kwargs["download_dir"] == str(d.folder)
    assert d.app._strict_inventory(d.task)
    assert all(c.args == (mod.SystemConfigKey.Downloaders,) for c in d.app.systemconfig.get.call_args_list)
    d.app._task_configs[d.task.id] = d.task = BrushTaskConfig(d.task.to_dict())
    visible(d)
    assert check(d)["result"] == "completed"
    assert d.app._strict_inventory(d.task) is None
    assert d.app._router().ledger.inspect()[0]["state"] == "seeding"
    assert d.app._current_task_data("torrents")[d.key]["seeding_time"] == 7
    assert send(d) is None
    d.b.add_torrent.assert_called_once()


@pytest.mark.parametrize("cause", ["hr", "ratio", "free", "quota", "space", "path", "link", "revision",
                                    "hash", "site-id", "alias", "shared", "subscription", "malformed"])
def test_final_gate(dual, cause, monkeypatch):
    d = dual
    candidate = offer()
    def fetch(_):
        if cause == "hr":
            candidate.hit_and_run = True
        if cause == "ratio":
            d.app._evaluate_site_ratio_control.return_value = (False, "expired", {})
        if cause == "free":
            candidate.freedate = "expired"
        if cause == "quota":
            d.app._global_disksize = 1e-9
        if cause == "space":
            monkeypatch.setattr("app.plugins.brushflow.routing.shutil.disk_usage", lambda _: NS(free=1))
        if cause == "path":
            (d.folder / "test").touch()
        if cause == "link":
            (d.folder / "test").symlink_to(d.home / "binding.json")
        if cause == "revision":
            publish(d.home, dict(d.binding, revision=8))
        if cause in {"hash", "shared", "alias"}:
            same = cause == "shared"
            d.a.qbc.torrents_info.return_value = [
                dict(hash=d.key if cause == "hash" else "c"*40, infohash_v1=d.key if cause == "alias" else "",
                     infohash_v2="", tags="", total_size=16, state="stalledUP", progress=1,
                     save_path=str(d.folder), content_path=str(d.folder / ("test" if same else "other")))]
        if cause == "site-id":
            candidate.page_url += "&id=10"
        if cause == "subscription":
            d.app._BrushFlow__get_subscribe_titles = lambda: {"item"}
        return (metadata("../test") if cause == "malformed" else metadata(), None, None)
    d.chain.download_torrent.side_effect = fetch
    assert not send(d, candidate)
    d.chain.download_torrent.assert_called_once()
    d.b.add_torrent.assert_not_called()
    assert d.app._router().ledger.inspect() == []


@pytest.mark.parametrize("failure", ["timeout", "changed", "false", "wrong"])
def test_uncertain_request_held(dual, failure):
    d = dual
    def add(**_):
        if failure == "timeout":
            raise TimeoutError
        if failure == "changed":
            publish(d.home, dict(d.binding, revision=8))
        return (failure != "false", ["wrong"] if failure == "wrong" else [])
    d.b.add_torrent.side_effect = add
    assert not send(d)
    state = "sending" if failure == "changed" else "unknown"
    assert d.app._router().ledger.inspect()[0]["state"] == state
    assert d.key in d.app._current_task_data("torrents")
    assert not send(d)
    d.b.add_torrent.assert_called_once()
    visible(d)
    assert check(d)["result"] == "reconciliation_blocked"
    assert d.app._router().ledger.inspect()[0]["state"] == state


@pytest.mark.parametrize("mode", ["ordinary", "task", "global"])
def test_no_takeover_or_delete(dual, mode):
    d = dual
    d.task.seed_time = .01
    d.task.proxy_delete = mode == "task"
    d.task.delete_size_range = "1"
    d.app._global_proxy_delete = mode == "global"
    d.app._global_delete_size_range = "1"
    assert send(d)
    item = visible(d)
    item["tags"] = d.task.brush_tag
    assert check(d)["result"] == "reconciliation_blocked"
    assert d.app._run_global_dynamic_delete() == 0
    d.app._BrushFlow__update_seeding_tasks_based_on_tags({}, {}, {d.key: item}, {d.key: {d.task.brush_tag}})
    assert not d.app._current_task_data("torrents")[d.key]["deleted"]
    for qb in (d.a, d.b):
        qb.delete_torrents.assert_not_called()
        qb.qbc.torrents_delete_tags.assert_not_called()


def test_readonly_parent_and_explicit_child(dual, monkeypatch):
    d = dual
    role = d.binding["roles"]["dedicated"]
    root = d.folder.parent
    sibling = root / "newer"
    sibling.mkdir()
    d.task.save_path = str(root)
    monkeypatch.setattr(os, "access", lambda path, mode: not (path == root and mode & os.W_OK))
    assert route(d.binding, d.task, "read") == role
    scope(d.binding, role, [d.folder / "child"], "write")
    for path in (sibling, root, root.parent, root / ".." / "away"):
        with pytest.raises(Blocked):
            scope(d.binding, role, [path], "write")
    d.binding["scopes"].append(dict(backendProofRef="proof-1", root=str(d.folder / "keep"),
                                    mode="exclusive", ops=["read"]))
    with pytest.raises(Blocked):
        scope(d.binding, role, [d.folder], "delete")
    scope(d.binding, role, [d.folder / "other"], "write")


@pytest.mark.parametrize("scenario", ["ready", "history", "linked", "other", "duty", "new-owner", "old-hash", "extra",
                                      "sparse", "reference-change", "unknown", "missing-proof", "read-only"])
def test_preview_never_mutates(dual, scenario):
    d = dual
    assert send(d)
    item = visible(d)
    assert check(d)["result"] == "completed"
    record = d.data[d.task.id, "torrents"][d.key]
    record["upload_samples"] = [[int(time.time()) - 1200, 3]]
    if scenario == "history":
        older = BrushTaskConfig(dict(id="older", tag="older", downloader=d.task.downloader))
        d.app._task_configs[older.id] = older
        d.data[older.id, "torrents"] = {d.key: dict(deleted=True, hit_and_run=True)}
    d.app._global_disksize = 20 / 2**30
    proof = ReclaimEvidence(duty="exempt", exclusive=True, checked_at=int(time.time()))
    payload = ReclaimPreview(title="another", size=14, freedate=offer().freedate,
                             labels=["exempt"], downloadvolumefactor=0, hit_and_run=False,
                             subscription_excluded=True, evidence={d.key: proof})
    if scenario == "linked":
        os.link(d.folder / "test", d.folder / "link")
    if scenario in {"other", "old-hash", "reference-change"}:
        peer = dict(item, hash="c"*40, infohash_v1="c"*40, tags="other")
        if scenario == "old-hash":
            peer.update(content_path=str(d.folder / "unrelated"), infohash_v1=d.key)
        if scenario == "reference-change":
            d.a.qbc.torrents_info.side_effect = [[], [], [peer]]
        else:
            d.a.qbc.torrents_info.return_value = [peer]
    if scenario == "duty":
        record["site_hr_active"] = True
    if scenario == "new-owner":
        record["instance_key"] = "node-0"
    if scenario == "extra":
        item["tags"] += ",extra"
    if scenario == "sparse":
        (d.folder / "test").write_bytes(b"")
    if scenario == "unknown":
        record["hit_and_run"] = None
    if scenario == "missing-proof":
        payload.evidence.clear()
    if scenario == "read-only":
        d.binding["scopes"][-1]["ops"].remove("delete")
        publish(d.home, dict(d.binding, revision=8))
    before = copy.deepcopy(d.data)
    db = d.home / "resources.sqlite3"
    raw = db.read_bytes()
    response = d.app.preview_reclaim(d.task.id, payload)
    if scenario == "ready":
        assert response.success and response.data["freed"] == 16
    else:
        assert not response.success or response.data["freed"] == 0
    assert d.data == before and db.read_bytes() == raw
    d.b.add_torrent.assert_called_once()
    d.b.delete_torrents.assert_not_called()


@pytest.mark.parametrize("stop", ["site", "total", "assessment", "id", "size", "disk"])
def test_existing_cross_task_budget(dual, stop):
    d = dual
    assert send(d)
    visible(d, complete=False)
    assert check(d)["result"] == "completed"
    new = dict(d.task.to_dict(), id="next", tag="new", maxdlcount=3)
    if stop == "site":
        new.update(maxdlcount=1)
    if stop == "total":
        d.app._global_maxdlcount = 1
    if stop == "assessment":
        new.update(hr="no", site_hr_active=True)
    if stop == "size":
        d.app._global_disksize = 24/2**30
    if stop == "disk":
        new["disksize"] = 8/2**30
    d.task = BrushTaskConfig(new)
    d.app._task_configs[d.task.id] = d.task
    d.chain.download_torrent.return_value = metadata("another"), None, None
    with d.app._task_scope(d.task.id):
        item = offer(10)
        if stop == "id":
            item.page_url = "https://test.invalid/d?view=1&id=9"
        assert send(d, item) is None
        d.b.add_torrent.assert_called_once()


def test_switch_only_affects_new_requests(dual):
    d = dual
    assert send(d)
    visible(d)
    assert check(d)["result"] == "completed"
    d.task.downloader, d.task.instance_key, d.task.site_id = "primary", "node-0", 1
    assert check(d)["result"] == "completed"
    assert d.app._current_task_data("torrents")[d.key]["instance_key"] == "node-1"
    d.a.qbc.torrents_info.return_value = d.b.qbc.torrents_info.return_value
    assert check(d)["reason_counts"]["归属冻结"] == 1
    d.a.add_torrent.assert_not_called()
    d.b.delete_torrents.assert_not_called()


@pytest.mark.parametrize("change", ["endpoint", "file", "suffix", "ratio", "revoke", "quota", "alias"])
def test_last_check_releases_only_unsent(dual, change):
    d = dual
    save = d.app._save_task_data
    def save_and_change(key, field, value):
        save(key, field, value)
        if field != "torrents" or d.key not in value:
            return
        if change == "endpoint":
            d.b.qbc.port += 1
        if change in {"file", "suffix"}:
            (d.folder / ("test" if change == "file" else "test.!qB")).touch()
        if change == "ratio":
            d.app._evaluate_site_ratio_control.return_value = (False, "stale", {})
        if change == "revoke":
            publish(d.home, dict(d.binding, revoked=True, revision=9))
        if change == "quota":
            d.b.qbc.transfer_upload_limit.return_value = 0
        if change == "alias":
            d.rows.append(dict(d.rows[0], enabled=False))
    d.app._save_task_data = save_and_change
    assert not send(d)
    if change == "revoke":
        assert d.key in d.app._current_task_data("torrents")
        assert d.app._router().ledger.inspect()[0]["state"] == "reserved"
    else:
        assert not d.app._current_task_data("torrents")
        assert not d.app._router().ledger.inspect()
    d.b.add_torrent.assert_not_called()


def test_multifile_relative_set(dual):
    d = dual
    raw = Bencode.encode(dict(info={"name": "folder", "files": [{"path": ["season", f], "length": 8}
                                                                  for f in ("a", "b")],
                                    "pieces": b"p"*20, "piece length": 1024}))
    d.chain.download_torrent.return_value = raw, None, None
    d.key = Torrent.from_string(raw).info_hash
    assert send(d) == d.key
    item = visible(d)
    root = d.folder / "folder"
    (root / "season").mkdir(parents=True)
    for f in ("a", "b"):
        (root / "season" / f).write_bytes(b"x"*8)
    item["content_path"] = str(root)
    d.b.qbc.torrents_files.return_value = [{"index": n, "name": f"folder/season/{f}", "size": 8, "progress": 1, "priority": 1} for n, f in enumerate(("a", "b"))]
    assert check(d)["result"] == "completed"
    (root / "extra").touch()
    assert check(d)["result"] == "reconciliation_blocked"


def test_other_preallocation_and_same_id_before_fetch(dual):
    d = dual
    d.data[d.task.id, "archived"] = {"b"*40: dict(site=2, page_url="https://test.invalid/old?id=9")}
    assert not send(d)
    d.chain.download_torrent.assert_not_called()
    d.data.clear()
    assert d.app._strict_inventory(d.task) is None
    ledger = d.app._router().ledger
    ledger.reserve("outside", "reader", 7, aliases(d.key), "read", read_only=True)
    assert not send(d)
    d.b.add_torrent.assert_not_called()
    assert ledger.inspect()[0]["op"] == "outside"


@pytest.mark.parametrize("change", ["checkingUP", "moving", "missing", "partial", "skipped", "pending", "ready"])
def test_shared_read_requires_stable_live_selection(dual, change):
    d = dual
    assert send(d)
    item = visible(d)
    original = d.app._router().ledger.inspect()[0]
    receipt = "receipt." + original["op"]
    token = d.app._current_task_data(receipt)
    if change in {"checkingUP", "moving"}:
        item["state"] = change
    if change == "missing":
        (d.folder / "test").unlink()
    if change == "partial":
        d.b.qbc.torrents_files.return_value[0]["progress"] = .9
    if change == "skipped":
        d.b.qbc.torrents_files.return_value[0]["priority"] = 0
    if change == "pending":
        item["amount_left"] = 1
    report = check(d)
    ledger = d.app._router().ledger
    ref = ledger.inspect()[0]
    if change != "ready":
        assert report["result"] == "reconciliation_blocked"
        assert ref == original
        with pytest.raises(Blocked):
            ledger.reserve("reader", "peer", 7, aliases(d.key), "read", read_only=True)
        return
    assert ref["mode"] == "read" and ref["state"] == "seeding"
    assert d.app._current_task_data(receipt) != token
    ledger.reserve("reader", "peer", 7, aliases(d.key), "read", read_only=True)
    assert check(d)["result"] == "completed"
    with pytest.raises(Blocked):
        ledger.upgrade(ref["op"], d.app._current_task_data(receipt), ref["owner"], 7, aliases(d.key), "delete")


@pytest.mark.parametrize("case", ["leaf", "ordinary", "missing", "changed", "partial", "ancestor"])
@pytest.mark.parametrize("via_view", [True, False])
def test_preview_peer_file_snapshots(dual, case, via_view):
    d = dual
    if via_view:
        view = d.folder.parent.with_name("data-ro")
        d.binding["readViews"] = [dict(root=str(view), sourceRoot=str(d.folder.parent))]
        for ref, backend in d.binding["backends"].items():
            backend["mountEvidence"].append(dict(root=str(view), readOnly=True))
            d.binding["scopes"].append(dict(root=str(view / "new"), backendProofRef=ref,
                                            mode="coordinated", ops=["read"]))
        publish(d.home, d.binding)
    assert send(d)
    item = visible(d)
    assert check(d)["result"] == "completed"
    d.data[d.task.id, "torrents"][d.key]["upload_samples"] = [[int(time.time()) - 1200, 3]]
    d.app._global_disksize = 20 / 2**30
    proof = ReclaimEvidence(duty="exempt", exclusive=True, checked_at=int(time.time()))
    request = ReclaimPreview(title="unit", size=14, freedate=offer().freedate, labels=["exempt"],
                             downloadvolumefactor=0, hit_and_run=False, subscription_excluded=True,
                             evidence={d.key: proof})
    peer = d.folder / "peer"
    peer.mkdir()
    (peer / "other").write_bytes(b"o"*16)
    (peer / "alias").symlink_to("../test")
    assert (d.folder / "test").stat().st_nlink == 1
    root = d.folder if case == "ancestor" else peer
    base = root.parent
    rows = [dict(index=0, name=str((peer / "other").relative_to(base)), size=16, priority=1, progress=1)]
    alias = dict(rows[0], name=str((peer / "alias").relative_to(base)))
    if case == "leaf":
        rows = [alias]
    if case == "partial":
        rows.append(dict(alias, index=1))
    digest = "b"*40
    remote = dict(item, hash=digest, infohash_v1=digest, tags="", total_size=16*len(rows),
                  content_path=str(root), save_path=str(base))
    if via_view:
        remote.update(content_path=str(view / root.relative_to(d.folder.parent)),
                      save_path=str(view / base.relative_to(d.folder.parent)))
    d.a.qbc.torrents_info.return_value = [remote]
    d.a.qbc.torrents_files.return_value = None if case == "missing" else rows
    if case == "changed":
        d.a.qbc.torrents_files.side_effect = [rows, [alias]]
    d.b.qbc.torrents_files.reset_mock()
    result = d.app.preview_reclaim(d.task.id, request)
    if case == "ordinary":
        assert result.success and result.data["freed"] == 16
    else:
        assert not result.success or result.data["freed"] == 0
    if case != "missing":
        for qb, key in ((d.a, digest), (d.b, d.key)):
            calls = qb.qbc.torrents_files.call_args_list
            assert len(calls) == 2 and all(c.kwargs == {"torrent_hash": key} for c in calls)
    d.b.delete_torrents.assert_not_called()
