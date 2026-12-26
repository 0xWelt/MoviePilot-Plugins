"""绑定消费者仅打开合成发布目录。"""
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.plugins.iyuuautoseed import IYUUAutoSeed, binding as b
from app.plugins.iyuuautoseed.dual import Dual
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
    return Dual(root, lambda: rows, lambda: services), data, rows, services


def plan(dual):
    return dual.plan([1, 2], [dict(id=i, domain=f"s{i}.invalid") for i in (1, 2)],
                     {str(i): dict(base_url=f"https://s{i}.invalid/") for i in (1, 2)})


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
