"""共享资源 v1 的两进程合成互测，无下载器和外部服务。"""
import hashlib
import multiprocessing
import os
from pathlib import Path

import pytest

from app.plugins.brushflow.binding import Blocked
from app.plugins.brushflow.resources import Ledger, aliases, intersects, resources

from .test_binding import publish, sample

pytestmark = pytest.mark.skipif(os.name != "posix", reason="跨进程互斥需要 POSIX")

def authorize(registry, rev):
    root = registry.path.parent
    data, *_ = sample(str(root))
    data["revision"] = rev
    publish(root, data)
    registry.observe(data, hashlib.sha256((root / "binding.json").read_bytes()).hexdigest())
HASH = "a" * 40


@pytest.fixture
def registry(tmp_path):
    path = tmp_path.resolve() / "shared.sqlite"
    Ledger.initialize(path)
    ledger = Ledger(path)
    (path.parent / "binding.lock").touch()
    authorize(ledger, 8)
    return ledger


def _race(db, barrier, name, key):
    ledger = Ledger(db)
    barrier.wait(timeout=10)
    try:
        token = ledger.reserve(name, name, 8, {key} | aliases(HASH), "write")
        ledger.transition(name, token, "reserved", "sending", owner=name, revision=8)
    except Blocked:
        os._exit(12)
    os._exit(13)  # 模拟下载器提交时进程退出


def _publisher(lock):
    import fcntl
    with open(lock, "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os._exit(14)


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="需要 POSIX 进程锁")
def test_two_process_crash_and_restart(registry, tmp_path):
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    jobs = [ctx.Process(target=_race, args=(registry.path, barrier, actor, ("path", "pool", "/data/"+actor)))
            for actor in ("first", "second")]
    for process in jobs:
        process.start()
    for process in jobs:
        process.join(15)
    assert sorted(p.exitcode for p in jobs) == [12, 13]
    restarted = Ledger(registry.path)
    held, = restarted.inspect(aliases(HASH))
    assert held["state"] == "sending" and len(held["keys"]) == 2
    with pytest.raises(Blocked):
        restarted.reserve("again", "second", 8, aliases(HASH), "delete")


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="需要 POSIX 进程锁")
def test_publisher_excluded(tmp_path):
    import fcntl
    lock = tmp_path / "binding.lock"
    lock.touch()
    ctx = multiprocessing.get_context("fork")
    for expected in (14, 0):
        with lock.open("rb") as handle:
            if expected:
                fcntl.flock(handle, fcntl.LOCK_SH)
            process = ctx.Process(target=_publisher, args=(lock,))
            process.start()
            process.join(10)
            assert process.exitcode == expected


def test_files_partial_intersection_and_cleanup(registry, tmp_path):
    root = tmp_path.resolve()
    season = root / "series" / "season"
    season.mkdir(parents=True)
    disc = root / "disc" / "BDMV"
    disc.mkdir(parents=True)
    a, b = season / "a", season / "b"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    link = disc / "subtitle"
    os.link(a, link)
    held = resources("pool", root, [a, b], [HASH])
    registry.reserve("task", "actor", 8, held, "write")
    for paths in ([a, season / "new"], [season], [season.parent], [disc.parent], [link]):
        keys = resources("pool", root, paths, ["b"*40], recursive=True, missing=True)
        assert registry.inspect(keys)[0]["op"] == "task"
        with pytest.raises(Blocked):
            registry.reserve("other", "other", 8, keys, "delete")
    sibling = resources("pool", root, [season / "c"], missing=True)
    assert not registry.inspect(sibling)
    # 新文件即使还没出现，也与可能清理它的祖先冲突。
    assert intersects(sibling, resources("pool", root, [season], recursive=True))
    assert intersects(aliases(HASH), aliases(HASH + "b"*24))
    assert not intersects(aliases(HASH), aliases("b"*40))


@pytest.mark.parametrize("kind", ["symlink", "broken", "escape", "parent", "relative", "root"])
def test_no_unsafe_path(tmp_path, kind):
    root = tmp_path.resolve()
    link = root / "shortcut"
    if kind in {"symlink", "broken"}:
        link.symlink_to(root if kind == "symlink" else root / "missing")
    path = {"escape": root.parent / "other", "parent": root / ".." / "f",
            "relative": Path("f"), "root": root}.get(kind, link)
    with pytest.raises(Blocked):
        resources("pool", root, [path], missing=True, recursive=True)


@pytest.mark.parametrize("mode", ["write", "read", "delete"])
def test_unknown_and_token_ownership(registry, mode):
    key = aliases(HASH)
    token = registry.reserve("one", "owner", 8, key, mode, read_only=True)
    registry.transition("one", token, "reserved", "sending", owner="owner", revision=8)
    registry.transition("one", token, "sending", "unknown", owner="owner", revision=8)
    info = dict(owner="owner", revision=8, token=token, keys=key, verified=True, complete=True)
    with pytest.raises(Blocked):
        registry.release("one", token, dict(info, unsent=True))
    with pytest.raises(Blocked):
        registry.reconcile("one", dict(info, keys=aliases("b"*40)))
    with pytest.raises(Blocked):
        registry.reserve("two", "actor", 8, key, "read", read_only=True)
    with pytest.raises(Blocked):
        registry.reconcile("one", dict(info, complete=False))
    assert registry.inspect()[0]["state"] == "unknown"
    with pytest.raises((Blocked, KeyError)):
        registry.reconcile("one", info)
    assert registry.inspect()[0]["state"] == "unknown"
    with pytest.raises(Blocked):
        registry.reserve("other", "other", 8, key, "delete")
    release = dict(info, absent=True, bothVerified=True, resolved=True, settled=True)
    with pytest.raises(Blocked):
        registry.release("one", "wrong", release)
    registry.release("one", token, release)
    assert registry.inspect() == []


def test_shared_reads_and_no_partial_reservation(registry):
    a, b = aliases(HASH), aliases("b"*40)
    with pytest.raises(Blocked):
        registry.reserve("a", "x", 8, a, "read")
    for op in ("a", "b"):
        registry.reserve(op, op, 8, a, "read", read_only=True)
    assert len(registry.inspect(a)) == 2
    with pytest.raises(Blocked):
        registry.reserve("c", "y", 8, a | b, "write")
    assert not registry.inspect(b)


def test_persistent_high_water_and_rebind(registry):
    new = Ledger(registry.path)
    data, *_ = sample(str(registry.path.parent))
    for rev in (6, 8):
        with pytest.raises(Blocked):
            new.observe(dict(data, revision=rev), "a"*64)
    with pytest.raises(Blocked):
        new.observe(dict(revision=9, roles={"primary": dict(instanceKey="node", configVolumeId="two")}), "b"*64)
    authorize(new, 9)
    with pytest.raises(Blocked):
        registry.reserve("old", "owner", 8, aliases(HASH), "write")


def test_missing_db_never_recreated(registry):
    registry.path.unlink()
    with pytest.raises(OSError):
        registry.inspect()
    assert not registry.path.exists()


def complete_case(registry, tmp_path):
    root = tmp_path.resolve()
    path = root / "sample"
    path.write_bytes(b"data")
    keys = resources("pool", root, [path], [HASH])
    detail = dict(instance="node-1", hash=HASH, size=4, selection=[[str(path), 4]])
    token = registry.reserve("main", "owner", 8, keys, "write", detail=detail)
    registry.transition("main", token, "reserved", "sending", owner="owner", revision=8)
    registry.transition("main", token, "sending", "checking", owner="owner", revision=8)
    evidence = dict(owner="owner", token=token, revision=8, keys=keys, complete=True,
                    verified=True, instance="node-1", hash=HASH, selection=detail["selection"],
                    remaining=0, moving=False, rechecking=False, pending_write=False)
    return keys, token, evidence


def test_complete_shares_only_proved_reads(registry, tmp_path):
    keys, old, proof = complete_case(registry, tmp_path)
    token = registry.reconcile("main", proof)
    assert registry.inspect()[0]["mode"] == "read"
    assert token and token != old
    registry.reserve("peer", "peer", 8, keys, "read", read_only=True)
    with pytest.raises(Blocked):
        registry.reserve("delete", "third", 8, keys, "delete")


def test_stale_transition_after_new_revision(registry, tmp_path):
    token = registry.reserve("old", "owner", 8, aliases(HASH), "write")
    authorize(registry, 9)
    with pytest.raises(Blocked):
        registry.transition("old", token, "reserved", "sending", owner="owner", revision=8)


@pytest.mark.parametrize("field,value", [
    ("moving", True), ("pending_write", True), ("rechecking", True), ("remaining", 1),
    ("selection", []), ("instance", "node-0"), ("hash", "b"*40), ("revision", 7),
    ("owner", "peer"), ("token", "old"), ("verified", False),
])
def test_no_downgrade_on_uncertainty(registry, tmp_path, field, value):
    keys, token, proof = complete_case(registry, tmp_path)
    proof[field] = value
    with pytest.raises(Blocked):
        registry.reconcile("main", proof)
    assert registry.inspect()[0]["mode"] == "write"
    with pytest.raises(Blocked):
        registry.reserve("peer", "peer", 8, keys, "read", read_only=True)


def test_changed_file_and_boolean_alone(registry, tmp_path):
    keys, token, proof = complete_case(registry, tmp_path)
    with pytest.raises(Blocked):
        registry.reconcile("main", dict(owner="owner", token=token, revision=8,
                                       complete=True, keys=keys, verified=True))
    (tmp_path / "sample").rename(tmp_path / "original")
    (tmp_path / "sample").write_bytes(b"data")
    with pytest.raises(Blocked):
        registry.reconcile("main", proof)
    assert registry.inspect()[0]["mode"] == "write"


def test_link_and_upgrade_are_conditional(registry, tmp_path):
    keys, token, proof = complete_case(registry, tmp_path)
    current = registry.reconcile("main", proof)
    db = Ledger(registry.path)
    source = db.reserve("peer", "linker", 8, keys, "read", read_only=True)
    link = tmp_path / "link"
    dest = resources("pool", tmp_path, [link], missing=True)
    db.reserve("dest", "linker", 8, dest, "write")
    link.symlink_to(tmp_path / "sample")
    assert link.read_bytes() == b"data"
    before = db.inspect()
    for mode in ("delete", "write"):
        with pytest.raises(Blocked):
            db.upgrade("main", current, "owner", 8, keys | aliases("f"*40), mode)
        assert db.inspect() == before
    with pytest.raises(Blocked):
        db.upgrade("main", current, "other", 8, keys, "write")
    link.unlink()
    db.release("peer", source, dict(owner="linker", revision=8, unsent=True))
    new = db.upgrade("main", current, "owner", 8, keys | aliases("f"*40), "write")
    assert new not in {current, token}
    for old in (token, current):
        with pytest.raises(Blocked):
            db.transition("main", old, "upgraded", "sending", owner="owner", revision=8)
    with pytest.raises(Blocked):
        db.release("main", new, dict(owner="owner", revision=8, unsent=True))
    db.transition("main", new, "upgraded", "sending", owner="owner", revision=8)
    assert db.inspect(aliases("f"*40))[0]["state"] == "sending"


def _race_upgrade(db, token, barrier, keys):
    ledger = Ledger(db)
    barrier.wait(timeout=10)
    try:
        ledger.upgrade("main", token, "owner", 8, keys, "write")
    except Blocked:
        os._exit(12)


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="需要 POSIX 进程锁")
def test_atomic_upgrade_single_winner(registry, tmp_path):
    keys, _, proof = complete_case(registry, tmp_path)
    token = registry.reconcile("main", proof)
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    jobs = [ctx.Process(target=_race_upgrade, args=(registry.path, token, barrier, keys)) for _ in range(2)]
    for process in jobs:
        process.start()
    for process in jobs:
        process.join(15)
    assert sorted(p.exitcode for p in jobs) == [0, 12]
    assert registry.inspect()[0]["keys"] == keys


@pytest.mark.parametrize("change", ["revoked", "stale", "watermark", "missing", "expired"])
def test_every_mutation_requires_active_authority(registry, tmp_path, change):
    keys, token, proof = complete_case(registry, tmp_path)
    if change == "missing":
        (tmp_path / "binding.lock").unlink()
    elif change == "stale":
        authorize(registry, 9)
    elif change == "watermark":
        (tmp_path / "watermark.json").write_text("{}")
    else:
        data, *_ = sample(str(tmp_path.resolve()))
        data.update(revision=9, revoked=change == "revoked", expiresAt=1 if change == "expired" else data["expiresAt"])
        publish(tmp_path, data)
    before = registry.inspect()
    with pytest.raises(Blocked):
        registry.transition("main", token, "sending", "checking", owner="owner", revision=8)
    with pytest.raises(Blocked):
        registry.reconcile("main", proof)
    with pytest.raises(Blocked):
        registry.release("main", token, dict(proof, absent=True, resolved=True, bothVerified=True, settled=True))
    with pytest.raises(Blocked):
        registry.reserve("other", "peer", 8, aliases("b"*40), "write")
    assert registry.inspect() == before
