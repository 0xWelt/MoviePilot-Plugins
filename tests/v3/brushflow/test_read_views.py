"""双端只读视图只出现在 qB 命名空间。MP 测试目录不创建对应别名。"""
import os
from pathlib import Path

import pytest

from app.plugins.brushflow import binding as b
from app.plugins.brushflow.resources import Ledger, access_keys, aliases, intersects, resources
from app.plugins.brushflow.routing import collision
from .test_binding import publish, sample

pytestmark = pytest.mark.skipif(os.name != "posix", reason="发布锁需要 POSIX")


@pytest.fixture
def view(tmp_path):
    base = tmp_path / "data"
    tree = base / "shared"
    tree.mkdir(parents=True)
    file = tree / "ok.bin"
    file.write_bytes(b"test")
    root = tmp_path / "data-ro"
    record, *_ = sample(str(base))
    record.update(revision=44, readViews=[dict(root=str(root), sourceRoot=str(base))])
    for ref, proof in record["backends"].items():
        proof["mountEvidence"].append(dict(root=str(root), readOnly=True))
        record["scopes"].append(dict(root=str(root / "shared"), backendProofRef=ref,
                                     mode="coordinated", ops=["read"]))
    (tmp_path / "binding.lock").touch()
    publish(tmp_path, record)
    Ledger.initialize(tmp_path / "ledger")
    ledger = Ledger(tmp_path / "ledger")
    ledger.observe(*b.load_binding(tmp_path))
    return record, file, root / "shared/ok.bin", ledger


@pytest.mark.parametrize("source", ["primary", "dedicated"])
@pytest.mark.parametrize("target", ["primary", "dedicated"])
def test_both_roles(view, source, target):
    data, file, access, ledger = view
    assert not access.exists()
    role = data["roles"][target]
    b.static_read(data, role, [access])
    assert b.host_path(data, target, str(access)) == str(file)
    with pytest.raises(b.Blocked):
        b.static_read(data, role, [file])
    original = access_keys(data, source, [file], ["a"*40])
    keys = access_keys(data, target, [access], ["b"*64])
    assert original - aliases("a"*40) <= keys
    assert len(keys) == 5 and ("path", "pool", b.normalized(str(access))) in keys
    detail = dict(action="add", instance=role["instanceKey"], site=role["siteIds"][0],
                  hash="b"*40, selection=[[str(access), 4]], size=4)
    auth = dict(owner="reader", revision=44)
    token = ledger.reserve("job", "reader", 44, keys, "read", detail=detail, read_only=True)
    ledger.transition("job", token, "reserved", "sending", **auth)
    with b.authority(ledger.path.parent):
        ledger.consume_submission("job", token, **auth, keys=keys, mode="read", detail=detail, paused=True)
    ledger.transition("job", token, "sending", "checking", **auth)
    ledger.reconcile("job", dict(**auth, keys=keys, verified=True, complete=True, token=token,
                                 remaining=0, moving=False, rechecking=False, pending_write=False, **detail))
    ledger.upgrade("job", token, "reader", 44, keys, "read", detail=dict(detail, action="start"))


@pytest.mark.parametrize("fault", ["other", "nested", "prefix", "loop", "overlap", "unknown", "extra",
                                   "writable", "exclusive", "missing", "swapped", "suffix", "symlink"])
def test_refuse_ambiguous_view(view, fault):
    data, file, access, ledger = view
    root = access.parents[1]
    item = data["readViews"][0]
    if fault == "other":
        item["sourceRoot"] = str(root.parent / "other")
    if fault in {"nested", "writable"}:
        child = access.parent / "tmp" if fault == "nested" else access
        data["backends"]["proof-0"]["mountEvidence"].append(dict(root=str(child), readOnly=False))
        if fault == "nested":
            access = access.parent
    if fault == "prefix":
        access = root.with_name("data-robot") / "shared/ok.bin"
    if fault == "loop":
        item["root"] = item["sourceRoot"]
    if fault == "overlap":
        data["readViews"].append(dict(item, root=str(root / "child")))
    if fault == "unknown":
        access = root / "missing/file"
    if fault == "extra":
        item["unexpected"] = 1
    if fault == "exclusive":
        data["scopes"][2]["mode"] = "exclusive"
    if fault == "missing":
        data["backends"]["proof-1"]["mountEvidence"].pop()
    if fault == "swapped":
        data["backends"]["proof-0"]["role"] = "dedicated"
    if fault == "suffix":
        Path(str(file) + ".!qB").touch()
    if fault == "symlink":
        other = file.with_name("other")
        file.rename(other)
        file.symlink_to(other)
    publish(ledger.path.parent, data)
    with pytest.raises(b.Blocked):
        with b.authority(ledger.path.parent) as (record, _):
            access_keys(record, "primary", [access], recursive=True)


@pytest.mark.parametrize("mode", ["delete", "write"])
@pytest.mark.parametrize("reverse", [False, True])
def test_shared_legacy_ownership(view, mode, reverse):
    data, file, access, ledger = view
    root = file.parents[1]
    other = file.with_name("other")
    other.write_bytes(b"test")
    link = file.with_name("link")
    os.link(file, link)
    read = access_keys(data, "dedicated", [access], ["b"*40])
    old = resources("pool", root, [other, file], ["a"*40])
    assert intersects(read, resources("pool", root, [link]))
    assert not intersects(read, resources("pool", root, [other]))
    assert intersects(read, {("path", "pool", b.normalized(str(file.parent)))})
    row = dict(hash="c"*40, infohash_v1="", infohash_v2="", content_path=str(access))
    assert collision({"node-0": {row["hash"]: row}}, old, binding=data)
    first, second = ((read, "read"), (old, mode))
    if reverse:
        first, second = second, first
    token = ledger.reserve("one", "a", 44, *first, read_only=True)
    if not reverse:
        ledger.reserve("also", "b", 44, read, "read", read_only=True)
    ledger.transition("one", token, "reserved", "sending", owner="a", revision=44)
    ledger.transition("one", token, "sending", "unknown", owner="a", revision=44)
    with pytest.raises(b.Blocked):
        Ledger(ledger.path).reserve("two", "c", 44, *second, read_only=True)
    for role in data["roles"].values():
        with pytest.raises(b.Blocked):
            b.scope(data, role, [access], mode)


@pytest.mark.parametrize("endpoint", [0, 1])
@pytest.mark.parametrize("relation", ["equal", "ancestor", "child", "sibling"])
def test_view_excludes_every_mapping(tmp_path, endpoint, relation):
    base = tmp_path / "data"
    base.mkdir()
    file = base / "ok"
    file.write_bytes(b"test")
    data, rows, services = sample(str(base))
    view = tmp_path / "namespace" / "data-ro"
    data["readViews"] = [dict(root=str(view), sourceRoot=str(base))]
    for ref, proof in data["backends"].items():
        proof["mountEvidence"].append(dict(root=str(view), readOnly=True))
        data["scopes"].append(dict(root=str(view), backendProofRef=ref, mode="coordinated", ops=["read"]))
    name = ("primary", "dedicated")[endpoint]
    role = data["roles"][name]
    extra = str({"equal": view, "ancestor": view.parent, "child": view / "child",
                 "sibling": view.with_name("data-robot")}[relation])
    rows[endpoint]["path_mapping"].append([extra, extra])
    role["pathMap"].append(dict(hostRoot=extra, clientRoot=extra))
    role["hostProjectionRef"] = b.projection(name, role["endpointRef"], [(str(base), str(base)), (extra, extra)])
    (tmp_path / "binding.lock").touch()
    publish(tmp_path, data)

    def check():
        with b.authority(tmp_path) as (record, _):
            b.clients(record, rows, services)
            assert b.host_path(record, name, str(view / "ok")) == str(file)
            assert access_keys(record, name, [view / "ok"]) >= resources("pool", base, [file])

    if relation == "sibling":
        check()
    else:
        with pytest.raises(b.Blocked):
            check()
