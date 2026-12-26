"""绑定消费者仅打开合成发布目录。"""
import hashlib
import json
import os
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.plugins.brushflow import binding as b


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


@pytest.mark.skipif(os.name != "posix", reason="需要同挂载 flock")
@pytest.mark.parametrize("change", ["valid", "expired", "revoked", "off", "old", "rollback", "rewrite",
                                     "duplicate", "future", "lock", "missing", "symlink", "during"])
def test_authority(tmp_path, change):
    data, *_ = sample(str(tmp_path))
    lock = tmp_path / "binding.lock"
    lock.touch()
    if change == "expired":
        data["expiresAt"] = int(time.time())
    if change == "revoked":
        data["revoked"] = True
    if change == "off":
        data["routingEnabled"] = False
    if change == "future":
        data["validFrom"] += 100
    publish(tmp_path, data, ',"revision":7' if change == "duplicate" else "")
    if change == "rollback":
        (tmp_path / "watermark.json").write_text('{"revision":8,"bindingSha256":"other"}')
    if change == "rewrite":
        (tmp_path / "binding.json").write_text(json.dumps(data, indent=2))
    if change in {"missing", "symlink"}:
        lock.unlink()
        if change == "symlink":
            lock.symlink_to(tmp_path / "binding.json")
    if change == "valid":
        with b.authority(tmp_path, 7) as (record, check):
            check()
            assert record == data
        return
    with pytest.raises(b.Blocked):
        with b.authority(tmp_path, 6 if change == "old" else 7):
            if change == "lock":
                lock.unlink()
                lock.touch()
            if change == "during":
                publish(tmp_path, dict(data, revision=8))


@pytest.mark.parametrize("field,value", [
    ("revision", True), ("schemaVersion", 2), ("verified", 1), ("revoked", 0),
    ("configVolumeId", "volume-0"), ("dataVolumeId", "other"), ("siteIds", [1]),
    ("includeUtp", False), ("uploadLimitBps", 0), ("limitRevision", False),
    ("instanceKey", "node-0"), ("lookupName", "PRIMARY"), ("endpointRef", "endpoint-0"),
    ("pathMap", []), ("pathMap", [dict(hostRoot="/pool", clientRoot="/else")]),
    ("pathMap", [dict(hostRoot=p, clientRoot=p) for p in ("/pool", "/pool/dir")]),
])
def test_denied(field, value):
    data, *_ = sample("/pool")
    target = data if field in data else data["roles"]["dedicated"]
    target[field] = value
    with pytest.raises(b.Blocked):
        b.validate(data, time.time())


@pytest.mark.parametrize("change", ["ok", "alias", "disabled", "duplicate", "mapping", "instance", "port",
                                     "offline", "utp", "speed", "layout", "category", "temp", "attest"])
def test_clients(change):
    data, rows, services = sample("/pool")
    qb = services[1].instance
    if change == "attest":
        data["roles"]["primary"]["hostProjectionRef"] = "invalid"
    if change == "alias":
        rows[0]["config"] = rows[1]["config"]
    if change == "duplicate":
        rows.append(dict(rows[1], enabled=False, type="transmission"))
    if change == "disabled":
        rows[1]["enabled"] = False
    if change == "mapping":
        rows[0]["path_mapping"] = [["/unverified", "/unverified"]]
    if change == "instance":
        qb._host = "http://other.invalid"
    if change == "port":
        qb.qbc.port += 1
    if change == "offline":
        qb.qbc = None
    if change == "utp":
        qb.qbc.app_preferences.return_value["limit_utp_rate"] = False
    if change == "speed":
        qb.qbc.transfer_upload_limit.return_value = 0
    if change == "layout":
        qb.qbc.app_preferences.return_value["torrent_content_layout"] = "Subfolder"
    if change == "category":
        qb._category = True
    if change == "temp":
        qb.qbc.app_preferences.return_value["temp_path_enabled"] = True
    if change == "ok":
        assert b.clients(data, rows, services)["node-1"] == services[1]
    else:
        with pytest.raises((b.Blocked, KeyError)):
            b.clients(data, rows, services)


def test_old_is_never_reassigned():
    original = dict(instance_key="first", torrent_hash="key")
    both = {"first": {"key": {}}, "second": {}}
    assert b.ownership(original, both, "key") == ("bound", "first")
    assert b.ownership({}, both, "key") == ("candidate", "first")
    both["second"]["key"] = {}
    assert b.ownership(original, both, "key")[0] == "frozen"
    both["first"].clear()
    assert b.ownership(original, both, "key")[0] == "frozen"


def test_scope_and_route(tmp_path):
    root = tmp_path.resolve()
    data, *_ = sample(str(root))
    b.validate(data, time.time())
    task = NS(instance_key="node-1", downloader="dedicated", site_id=2, save_path=str(root))
    role = b.route(data, task)
    b.scope(data, role, [root / "dir"], "write")
    for path, op in [(root.parent, "write"), (root / "dir", "delete")]:
        with pytest.raises(b.Blocked):
            b.scope(data, role, [path], op)
    task.downloader = "primary"
    with pytest.raises(b.Blocked):
        b.route(data, task)


@pytest.mark.skipif(os.name != "posix", reason="需要同挂载 flock")
def test_v1_wire_bytes(tmp_path, monkeypatch):
    """发布者与消费者共用的合成向量，摘要覆盖原始字节。"""
    raw = b'{"schemaVersion":1,"revision":42,"validFrom":1900000000,"expiresAt":1900003600,"revoked":false,"verified":true,"routingEnabled":true,"roles":{"primary":{"instanceKey":"test-a","lookupName":"Test-A","endpointRef":"d1ff02cd6c2a8574a9e55a49e54aaa7a88e1bf078f88ac9cc7797793e6678dea","configVolumeId":"cfg-a","dataVolumeId":"test-nas","containerRoot":"/data","hostProjectionRef":"0f18be1706db1872958bd8a7719893f40309be3163ea8653481ad50dffe2f688","backendProofRef":"proof-a","pathMap":[{"hostRoot":"/data","clientRoot":"/data"}],"siteIds":[101],"uploadLimitBps":0,"includeUtp":true,"verified":true,"limitRevision":42},"dedicated":{"instanceKey":"test-b","lookupName":"Test-B","endpointRef":"ee014a19f715b963fd2acad46a0f767ab5912eadb6235d39a5ca66cf50e52933","configVolumeId":"cfg-b","dataVolumeId":"test-nas","containerRoot":"/data","hostProjectionRef":"9db2d982013c925c1e5ba537be3a11355118f928ae8740f1aa41c67be977afc2","backendProofRef":"proof-b","pathMap":[{"hostRoot":"/data","clientRoot":"/data"}],"siteIds":[202],"uploadLimitBps":20971520,"includeUtp":true,"verified":true,"limitRevision":42}},"backends":{"proof-a":{"role":"primary","instanceKey":"test-a","endpointRef":"d1ff02cd6c2a8574a9e55a49e54aaa7a88e1bf078f88ac9cc7797793e6678dea","configVolumeId":"cfg-a","dataVolumeId":"test-nas","containerRoot":"/data"},"proof-b":{"role":"dedicated","instanceKey":"test-b","endpointRef":"ee014a19f715b963fd2acad46a0f767ab5912eadb6235d39a5ca66cf50e52933","configVolumeId":"cfg-b","dataVolumeId":"test-nas","containerRoot":"/data"}},"scopes":[{"backendProofRef":"proof-a","root":"/data/shared","mode":"coordinated","ops":["read"]},{"backendProofRef":"proof-a","root":"/data/a","mode":"exclusive","ops":["read","write"]},{"backendProofRef":"proof-b","root":"/data/shared","mode":"coordinated","ops":["read"]},{"backendProofRef":"proof-b","root":"/data/b","mode":"exclusive","ops":["read","write"]}]}'
    mark = b'{"revision":42,"bindingSha256":"0938f2c5cde01d5654ecc5704dbf3ddfc8720d147b54c789efc8823078cf75fb"}'
    monkeypatch.setattr(b.time, "time", lambda: 1900000100)
    assert len(raw) == 1888
    (tmp_path / "binding.lock").touch()
    (tmp_path / "binding.json").write_bytes(raw)
    watermark = tmp_path / "watermark.json"
    watermark.write_bytes(mark)
    # 旧向量没有独立部署见证，不能授权实际操作。
    with pytest.raises(b.Blocked):
        with b.authority(tmp_path, 42):
            pytest.fail("旧向量不能放行")
    raw = b'{"schemaVersion":1,"revision":43,"validFrom":1900000000,"expiresAt":1900003600,"revoked":false,"verified":true,"routingEnabled":true,"roles":{"primary":{"instanceKey":"test-a","lookupName":"Test-A","endpointRef":"d1ff02cd6c2a8574a9e55a49e54aaa7a88e1bf078f88ac9cc7797793e6678dea","configVolumeId":"cfg-a","dataVolumeId":"test-nas","containerRoot":"/data","hostProjectionRef":"0f18be1706db1872958bd8a7719893f40309be3163ea8653481ad50dffe2f688","backendProofRef":"proof-a","pathMap":[{"hostRoot":"/data","clientRoot":"/data"}],"siteIds":[101],"uploadLimitBps":0,"includeUtp":true,"verified":true,"limitRevision":42},"dedicated":{"instanceKey":"test-b","lookupName":"Test-B","endpointRef":"ee014a19f715b963fd2acad46a0f767ab5912eadb6235d39a5ca66cf50e52933","configVolumeId":"cfg-b","dataVolumeId":"test-nas","containerRoot":"/data","hostProjectionRef":"9db2d982013c925c1e5ba537be3a11355118f928ae8740f1aa41c67be977afc2","backendProofRef":"proof-b","pathMap":[{"hostRoot":"/data","clientRoot":"/data"}],"siteIds":[202],"uploadLimitBps":20971520,"includeUtp":true,"verified":true,"limitRevision":42}},"backends":{"proof-a":{"role":"primary","instanceKey":"test-a","endpointRef":"d1ff02cd6c2a8574a9e55a49e54aaa7a88e1bf078f88ac9cc7797793e6678dea","configVolumeId":"cfg-a","dataVolumeId":"test-nas","containerRoot":"/data","deploymentRef":"0be929ecdf557350ace38996a36de9bf5f22d1542827ab2038f0ea39bff46410","mountEvidence":[{"root":"/data","readOnly":false}]},"proof-b":{"role":"dedicated","instanceKey":"test-b","endpointRef":"ee014a19f715b963fd2acad46a0f767ab5912eadb6235d39a5ca66cf50e52933","configVolumeId":"cfg-b","dataVolumeId":"test-nas","containerRoot":"/data","deploymentRef":"7c8295a84fad4a757fd15d846e86837a7d4b4ffa4c0a7f5f1fa5e81d28196615","mountEvidence":[{"root":"/data","readOnly":true},{"root":"/data/b","readOnly":false}]}},"scopes":[{"backendProofRef":"proof-a","root":"/data/shared","mode":"coordinated","ops":["read"]},{"backendProofRef":"proof-a","root":"/data/a","mode":"exclusive","ops":["read","write"]},{"backendProofRef":"proof-b","root":"/data/shared","mode":"coordinated","ops":["read"]},{"backendProofRef":"proof-b","root":"/data/b","mode":"exclusive","ops":["read","write"]}]}'
    mark = b'{"revision":43,"bindingSha256":"8f297d929aacd6202489150aa55bbdd47ac8251551b49a4aa9dea632903c5318"}'
    assert len(raw) == 2193
    (tmp_path / "binding.json").write_bytes(raw)
    watermark.write_bytes(mark)
    b.DEPLOYMENTS.write_bytes(b'{"proof-a":"0be929ecdf557350ace38996a36de9bf5f22d1542827ab2038f0ea39bff46410","proof-b":"7c8295a84fad4a757fd15d846e86837a7d4b4ffa4c0a7f5f1fa5e81d28196615"}')
    with b.authority(tmp_path, 43) as (record, recheck):
        for name, suffix in zip(("primary", "dedicated"), "ab"):
            role = record["roles"][name]
            assert role["endpointRef"] == b.endpoint_ref(b.endpoint(f"https://qb-{suffix}.example.invalid"))
            b.scope(record, role, [f"/data/{suffix}/file"], "write")
            b.scope(record, role, ["/data/shared/file"], "read")
            if name == "primary":
                with pytest.raises(b.Blocked):
                    b.static_read(record, role, ["/data/shared/file"])
            else:
                b.static_read(record, role, ["/data/shared/file"])
            with pytest.raises(b.Blocked):
                b.scope(record, role, ["/data/shared/file"], "write")
        recheck()
    for invalid in (mark.replace(b"bindingSha256", b"sha256"),
                    mark[:-1] + b',"sha256":' + mark.split(b'"bindingSha256":')[1],
                    mark.replace(b"43", b"44", 1)):
        watermark.write_bytes(invalid)
        with pytest.raises(b.Blocked):
            with b.authority(tmp_path):
                pytest.fail("不得进入写操作")


@pytest.mark.parametrize("value", ["https://a.invalid:0", "a.invalid", "https://a.invalid//p",
                                   "https://a.invalid/#", "http://a.invalid/..", "https://a.invalid/%20",
                                   "https://a.invalid?x", "https://a.invalid:/", "https://a@b.invalid"])
def test_ambiguous_endpoint(value):
    with pytest.raises((b.Blocked, ValueError)):
        b.endpoint(value)
