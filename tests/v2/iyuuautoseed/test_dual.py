"""绑定消费者仅打开合成发布目录。"""
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.plugins.iyuuautoseed import IYUUAutoSeed, binding as b
from app.plugins.iyuuautoseed.claims import Claim, absent, audit, inventory
from app.plugins.iyuuautoseed.dual import Dual
from app.plugins.iyuuautoseed.resources import Ledger, aliases
from app.plugins.iyuuautoseed.shared_files import checked_files, layout, package, reuse
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper


def sample(root):
    now = int(time.time())
    data = dict(schemaVersion=1, revision=7, validFrom=now-2, expiresAt=now+300, revoked=False,
                verified=True, routingEnabled=True, roles={}, backends={}, scopes=[])
    rows, services = [], []
    for i, name in enumerate(("primary", "dedicated")):
        host, cap = f"http://client-{i}.invalid", i * 4096
        row = dict(name=name, enabled=True, type="qbittorrent", path_mapping=[[root, root]],
                   config=dict(host=host, port=8888))
        role = dict(instanceKey=f"node-{i}", lookupName=name, endpointRef=f"endpoint-{i}",
                    configVolumeId=f"volume-{i}", dataVolumeId="pool", containerRoot=root,
                    hostProjectionRef=f"projection-{i}", backendProofRef=f"proof-{i}",
                    pathMap=[dict(hostRoot=root, clientRoot=root)], siteIds=[i+1],
                    uploadLimitBps=cap, includeUtp=True, verified=True, limitRevision=1)
        role["endpointRef"] = b.endpoint_ref(b.endpoint(host, 8888))
        role["hostProjectionRef"] = b.projection(name, role["endpointRef"], [(root, root)])
        data["roles"][name] = role
        proof = {key: role[key] for key in ("instanceKey", "endpointRef", "configVolumeId",
                                           "dataVolumeId", "containerRoot")}
        data["backends"][role["backendProofRef"]] = dict(proof, role=name, deploymentRef=f"unit-{i}",
            mountEvidence=[dict(root=root, readOnly=False)])
        data["scopes"].append(dict(backendProofRef=role["backendProofRef"], root=root,
                                   mode="coordinated", ops=["read", "write"]))
        client = Mock(host=host, port=8888)
        client.torrents_info.return_value = []
        client.transfer_upload_limit.return_value = cap
        client.app_preferences.return_value = dict(auto_tmm_enabled=False, temp_path_enabled=False,
                                                   torrent_content_layout="Original", limit_utp_rate=True)
        qb = NS(_host=host, _port=8888, _category=False, qbc=client, is_inactive=lambda: False)
        services.append(NS(name=name, type="qbittorrent", instance=qb))
        rows.append(row)
    return data, rows, services


def publish(root, data, suffix=""):
    raw = (json.dumps(data)[:-1] + suffix + "}").encode()
    (root / "binding.json").write_bytes(raw)
    (root / "watermark.json").write_text(json.dumps(dict(revision=data["revision"],
                                                       bindingSha256=hashlib.sha256(raw).hexdigest())))



def test_protocol_bytes():
    base = Path(b.__file__).parent
    sibling = Path("plugins.v3/brushflow")
    for name, digest in {
        "resources.py": "68ac0c27e313ae14de4050f931691b58afbaeb05ced2b5276efe1e8654a57e1b",
        "binding.py": "2368d6f3db66b180a1e5e662d3bc0b40ab66cd9300e7e7119cffe438880dbd46",
    }.items():
        content = (base / name).read_bytes()
        assert hashlib.sha256(content).hexdigest() == digest
        if (sibling / name).exists():
            assert content == (sibling / name).read_bytes()


@pytest.fixture
def pair(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    data, rows, services = sample(str(root))
    (root / "binding.lock").touch()
    publish(root, data)
    monkeypatch.setattr(b, "DEPLOYMENTS", root / "deployments.json")
    b.DEPLOYMENTS.write_text('{"proof-0":"unit-0","proof-1":"unit-1"}')
    Ledger.initialize(root / "resources.sqlite3")
    return Dual(root, lambda: rows, lambda: services), data, rows, services


def plan(dual):
    sites = [dict(id=i, domain=f"s{i}.invalid", url=f"https://s{i}.invalid/") for i in (1, 2)]
    return dual.plan([1, 2], sites, {str(i): dict(base_url=f"https://s{i}.invalid/") for i in (1, 2)},
                     [NS(**s, is_active=True) for s in sites], [])


@pytest.mark.parametrize("fault", ["ok", "disabled", "rename", "alias", "duplicate", "offline",
                                   "stale", "revoked", "limit", "mapping", "temp", "scope"])
def test_pair(pair, fault):
    dual, data, rows, services = pair
    if fault == "disabled":
        rows[1]["enabled"] = False
    if fault == "rename":
        rows[1]["name"] = "new"
    if fault == "alias":
        rows[1]["config"] = rows[0]["config"]
    if fault == "duplicate":
        rows.append(dict(rows[1], enabled=False))
    if fault == "offline":
        services.pop()
    if fault == "stale":
        b.DEPLOYMENTS.write_text("{}")
    if fault == "revoked":
        publish(dual.root, dict(data, revoked=True))
    if fault == "limit":
        services[1].instance.qbc.transfer_upload_limit.return_value = 0
    if fault == "mapping":
        rows[1]["path_mapping"] = [["/a", "/b"]]
    if fault == "temp":
        services[0].instance.qbc.app_preferences.return_value["temp_path_enabled"] = True
    if fault == "scope":
        data["roles"]["primary"]["siteIds"] = []
        publish(dual.root, data)
    if fault == "ok":
        clients = plan(dual)
        assert clients[dual.routes["2"][0]] is services[1]
        assert clients[dual.routes["1"][0]] is services[0]
        publish(dual.root, dict(data, revision=8))
    with pytest.raises(b.Blocked):
        plan(dual)


@pytest.mark.parametrize("value", [True, None, "false", 0])
def test_explicit_never_uses_default(value):
    app = object.__new__(IYUUAutoSeed)
    app._dual_mode = value
    app._sites = []
    app.iyuu_helper = Mock()
    app._request_rules = {}
    app._recheck_torrents = {"old": True}
    app._IYUUAutoSeed__run_auto_seed()
    app.check_recheck()
    app.iyuu_helper.get_seed_info.assert_not_called()
    assert app._recheck_torrents == {"old": True}


def test_strict_catalog_rejects_stale_duplicate_and_full_fallback():
    helper = IyuuHelper("synthetic")
    helper._sites = {1: {"id": 1}}
    helper._IyuuHelper__request_iyuu = Mock(side_effect=[
        (None, "offline", 503), ({"sites": [{"id": 1}, {"id": "1"}]}, "", 200)])
    for _ in range(2):
        with pytest.raises(ValueError):
            helper.strict_catalog()
    helper.set_report_sids([1])
    helper._sid_sha1 = "subset"
    helper._IyuuHelper__reseed_index = Mock(return_value=(None, "empty", 404))
    helper.get_seed_info(["a"*40])
    assert not helper.fallback_attempted


@pytest.fixture
def shared(pair):
    dual, data, rows, services = pair
    root = dual.root
    base = root / "files"
    base.mkdir()
    (base / "file").write_bytes(b"data")
    view = root.with_name(root.name + "-ro")
    data["readViews"] = [dict(root=str(view), sourceRoot=str(root))]
    for ref, backend in data["backends"].items():
        backend["mountEvidence"].append(dict(root=str(view), readOnly=True))
        data["scopes"].append(dict(root=str(view / "files"), backendProofRef=ref,
                                   mode="coordinated", ops=["read"]))
    publish(root, data)
    plan(dual)
    dual.ledger.observe(*b.load_binding(root))
    return dual, data, services, base, view / "files"


def torrent_bytes():
    from torrentool.api import Bencode
    return Bencode.encode({"info": {"name": "file", "length": 4, "pieces": b"x"*20, "piece length": 4}})


def _fight(path, keys, mode):
    try:
        Ledger(path).reserve("writer", "other", 7, keys, mode)
    except b.Blocked:
        return
    raise AssertionError("未保护共享文件")


@pytest.mark.parametrize("mode", ["delete", "write"])
def test_process_protection(shared, mode):
    import multiprocessing
    dual, data, _, base, view = shared
    _, files, count, size = package(torrent_bytes())
    assert (files, count, size) == ((("file", 4),), 1, 4)
    original = layout(data, "node-0", base, files, target=False)
    target = reuse(data, "node-0", "node-1", original, files)
    assert target.base == view and target.identity == original.identity
    dual.ledger.reserve("reader", "iyuu", 7, target.keys | aliases("b"*40), "read", read_only=True)
    worker = multiprocessing.get_context("fork").Process(target=_fight, args=(
        dual.ledger.path, original.keys | aliases("c"*40), mode))
    worker.start()
    worker.join(10)
    assert worker.exitcode == 0
    assert [row["op"] for row in Ledger(dual.ledger.path).inspect()] == ["reader"]


@pytest.mark.parametrize("fault", ["suffix", "moved", "wrong_size", "replaced", "alias", "link",
                                   "nested", "skip", "incomplete", "index", "escape", "different"])
def test_physical_scope(shared, fault):
    dual, record, _, base, view = shared
    path = base / "file"
    row = dict(name="file", size=4, priority=1, index=0, progress=1)
    source = layout(record, "node-0", base, checked_files([row], complete=True), target=False)
    if fault == "suffix":
        (base / "file.!qB").touch()
    if fault in {"moved", "replaced", "link"}:
        path.rename(base / "old")
        if fault == "replaced":
            path.write_bytes(b"data")
        if fault == "link":
            path.symlink_to(base / "old")
    if fault == "wrong_size":
        path.write_bytes(b"bad")
    if fault == "alias":
        (base / "other").hardlink_to(path)
    if fault == "nested":
        record["backends"]["proof-1"]["mountEvidence"].append(dict(root=str(view), readOnly=False))
    if fault == "skip":
        row["priority"] = 0
    if fault == "index":
        row["index"] = 1
    if fault == "incomplete":
        row["progress"] = 0.9
    if fault in {"escape", "different"}:
        row["name"] = "../file" if fault == "escape" else "renamed"
    with pytest.raises((b.Blocked, FileNotFoundError)):
        reuse(record, "node-0", "node-1", source, checked_files([row], complete=True))


def test_no_automatic_migration(pair):
    import sqlite3
    dual, *_ = pair
    with sqlite3.connect(dual.ledger.path) as db:
        db.execute("DROP TABLE submissions")
    before = dual.ledger.path.read_bytes()
    with pytest.raises(b.Blocked):
        plan(dual)
    assert dual.ledger.path.read_bytes() == before


@pytest.mark.parametrize("state", ["stoppedDL", "stoppedUP", "pausedDL", "checkingResumeData", "error",
                                   "downloading", "moving", "missingFiles", "metaDL", "forcedUP", "unknown"])
@pytest.mark.parametrize("node", [0, 1])
def test_all_states_and_aliases(pair, node, state):
    dual, _, _, services = pair
    services[node].instance.qbc.torrents_info.return_value = [
        dict(hash="f"*40, infohash_v1="f"*40, infohash_v2="b"*64, state=state)]
    live = inventory(plan(dual))
    for key in ("f"*40, "b"*40, "b"*64):
        with pytest.raises(b.Blocked):
            absent(dual.ledger, live, key)


def test_no_partial_inventory(pair):
    dual, _, _, services = pair
    services[1].instance.qbc.torrents_info.return_value = None
    with pytest.raises(b.Blocked):
        plan(dual)


def test_ambiguous_receipt_survives_restart(shared):
    dual, data, services, base, view = shared
    desired, actual = "a"*40, "b"*40
    target = layout(data, "node-1", view, (("file", 4),), target=True)
    claim = Claim.reserve(dual, "node-1", 2, desired, actual, target)
    assert claim.token not in repr(claim) and claim.token.encode() not in dual.ledger.path.read_bytes()
    claim.transition("reserved", "sending")
    claim.transition("sending", "unknown")
    reopened = Ledger(dual.ledger.path)
    for digest in (desired, actual):
        with pytest.raises(b.Blocked):
            absent(reopened, {}, digest)
    assert audit(reopened, {("node-0", actual): dict(tags=claim.marker, state="stoppedUP")}) == {
        claim.op: ("unknown", None)}
    assert audit(reopened, {("node-1", actual): dict(tags=claim.marker, state="stoppedUP")}) == {
        claim.op: ("unknown", "stoppedUP")}
    assert reopened.inspect()[0]["state"] == "unknown"


def test_same_alias_race_and_unsent_release(shared):
    dual, data, _, _, view = shared
    target = layout(data, "node-1", view, (("file", 4),), target=True)
    first, second = [Claim.reserve(dual, "node-1", 2, "f"*40, digest, target) for digest in ("a"*40, "b"*40)]
    with pytest.raises(b.Blocked):
        absent(dual.ledger, {}, "f"*40, skip=[first.op])
    second.cancel_unsent()
    absent(dual.ledger, {}, "f"*40, skip=[first.op])
    assert len(dual.ledger.inspect()) == 1


def test_source_independent_site_budget(tmp_path):
    app = object.__new__(IYUUAutoSeed)
    app._request_rules = {"2": (0, 1, 1)}
    app.get_data_path = lambda: tmp_path
    status = app._IYUUAutoSeed__site_budget_status
    key, limits, reason = status({"id": 2}, "a.invalid")
    assert not reason
    app._site_budget.check(key, limits, reserve=True)
    assert status({"id": 2}, "b.invalid")[2]
    app._site_budget = None
    assert "24 小时" in status({"id": 2}, "a.invalid")[2]


@pytest.mark.parametrize("fault, stage", [
    ("binding", "绑定与客户端"), ("index", "宿主索引"), ("catalog", "IYUU 目录"),
    ("inventory", "双端任务清单"), ("site", "目标站点及路由"),
    ("protocol", "目录与登记入口匹配"), ("report", "上报范围"),
])
def test_dual_preflight_logs_only_fixed_stage(pair, monkeypatch, fault, stage):
    from app.plugins import iyuuautoseed as mod

    dual, _, _, services = pair
    app = object.__new__(IYUUAutoSeed)
    app._dual_mode, app._sites, app._request_rules = True, [1, 2], {}
    app.iyuu_helper = Mock()
    app._IYUUAutoSeed__dual_client = lambda: dual
    sites = [dict(id=i, domain=f"s{i}.invalid", url=f"https://s{i}.invalid/") for i in app._sites]
    hosts = [NS(**site, is_active=True) for site in sites]
    app.get_config = lambda *_: None
    indexers = Mock(return_value=sites)
    monkeypatch.setattr(mod, "SitesHelper", lambda: NS(get_indexers=indexers))
    monkeypatch.setattr(mod, "SiteOper", lambda: NS(list_order_by_pri=lambda: hosts))
    log = Mock()
    monkeypatch.setattr(mod, "logger", log)
    catalog = {i: dict(base_url=site["domain"], is_https=2) for i, site in enumerate(sites, 1)}
    app.iyuu_helper.strict_catalog.return_value = catalog
    failure = RuntimeError("secret.invalid")
    if fault == "binding":
        services.pop()
    if fault == "index":
        indexers.side_effect = failure
    if fault == "catalog":
        app.iyuu_helper.strict_catalog.side_effect = failure
    if fault == "inventory":
        services[0].instance.qbc.torrents_info.side_effect = failure
    if fault == "site":
        hosts[0].is_active = False
    if fault == "protocol":
        catalog[2]["is_https"] = 0
    if fault == "report":
        app.iyuu_helper.set_report_sids.side_effect = failure
    app._IYUUAutoSeed__run_auto_seed()
    log.warning.assert_called_once_with(f"双端预检失败（{stage}），已暂停本轮")
    app.iyuu_helper.get_seed_info.assert_not_called()
    if fault != "report":
        app.iyuu_helper.set_report_sids.assert_not_called()
