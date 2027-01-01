"""验证真实 SDK 返回结构、原子消费和未适配宿主的默认行为。"""
import multiprocessing
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from qbittorrentapi import TorrentInfoList

from app.plugins.brushflow.binding import Blocked, authority, load_binding
from app.plugins.brushflow.resources import Ledger, aliases, resources
from app.plugins.brushflow.routing import inventory
from .test_binding import publish, sample
from .test_routing import dual, send

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要进程共享文件锁")
HASH = "a" * 40


@pytest.mark.parametrize("populated", [False, True])
def test_native_snapshot(tmp_path, populated):
    qb = Mock()
    row = dict(hash=HASH, tags="", infohash_v1=HASH, infohash_v2="", save_path=str(tmp_path),
               content_path=str(tmp_path / "file"), progress=1, total_size=8, state="stalledUP")
    qb.torrents_info.side_effect = [TorrentInfoList([]), TorrentInfoList([row] if populated else [])]
    live = inventory({k: NS(instance=NS(qbc=qb)) for k in ("a", "b")})
    assert not live["a"] and (HASH in live["b"]) == populated


@pytest.mark.parametrize("invalid", [None, "", b"", {}, [None], [1], [{"hash": HASH}], [False]])
def test_no_coercion_of_bad_snapshots(dual, invalid):
    dual.b.qbc.torrents_info.return_value = invalid
    assert send(dual) is None
    dual.b.add_torrent.assert_not_called()


@pytest.mark.parametrize("change", ["old", "disabled", "unsupported", "implicit"])
def test_no_fallback(dual, change):
    d = dual
    if change == "old":
        del d.b.supports_guard_claim
    if change == "disabled":
        d.b.supports_guard_claim = lambda: False
    if change == "unsupported":
        d.b.add_torrent = Mock()
    if change == "implicit":
        d.task.instance_key = ""
    assert not send(d)
    d.chain.download_torrent.assert_not_called()
    d.b.add_torrent.assert_not_called()
    d.a.add_torrent.assert_not_called()


def pending(tmp_path, *, action="add", mode="write"):
    root = tmp_path.resolve()
    binding, *_ = sample(str(root))
    binding["roles"]["dedicated"]["siteIds"] = [2]
    if mode == "read":
        binding["scopes"][1]["ops"] = ["read"]
        binding["backends"]["proof-1"]["mountEvidence"][0]["readOnly"] = True
    (root / "binding.lock").touch()
    publish(root, binding)
    db = root / "ledger"
    Ledger.initialize(db)
    ledger = Ledger(db)
    with authority(root):
        ledger.observe(*load_binding(root))
    path = root / "file"
    paths = [path, root / "file.!qB"]
    if mode == "read":
        path.write_bytes(b"data")
        paths = [path]
    detail = dict(instance="node-1", hash=HASH, site=2, size=4, selection=[[str(path), 4]], action=action)
    keys = resources("pool", root, paths, [HASH], missing=True)
    token = ledger.reserve("op", "owner", 7, keys, mode, detail=detail, read_only=mode == "read",
                           target_piece_count=2 if action == "recheck" else None)
    ledger.transition("op", token, "reserved", "sending", owner="owner", revision=7)
    return ledger, dict(op_id="op", token=token, owner="owner", revision=7, mode=mode, keys=keys, detail=detail)


@pytest.mark.parametrize("change", ["site", "instance", "hash", "action", "selection", "size", "extra",
                                    "revision", "mode", "owner", "receipt", "suffix", "outside", "old-format"])
def test_claim_exact_effect_and_no_plaintext(tmp_path, change):
    ledger, valid = pending(tmp_path)
    token = valid["token"]
    assert token.encode() not in ledger.path.read_bytes()
    invalid = dict(valid, detail=dict(valid["detail"]), keys=set(valid["keys"]))
    if change in invalid["detail"]:
        invalid["detail"][change] = {"size": 3, "site": 1, "hash": "b"*40, "instance": "node-0",
                                     "selection": [], "action": "start"}[change]
    elif change == "extra":
        invalid["detail"]["other"] = True
    elif change == "receipt":
        invalid["token"] = ledger.receipt(token)
    elif change == "suffix":
        invalid["keys"] = {k for k in valid["keys"] if not k[2].endswith(".!qb")}
    elif change == "outside":
        invalid["keys"] |= aliases("b"*40)
    elif change == "old-format":
        with sqlite3.connect(ledger.path) as db:
            db.execute("UPDATE operations SET token=?", (token,))
    else:
        invalid[change] = {"owner": "other", "revision": 6, "mode": "read"}[change]
    with authority(tmp_path):
        with pytest.raises(Blocked):
            ledger.consume_submission(**invalid)
        if change != "old-format":
            ledger.consume_submission(**valid)
            with pytest.raises(Blocked):
                Ledger(ledger.path).consume_submission(**valid)
    assert ledger.inspect()[0]["state"] == "sending"


def _attempt(db, args, barrier):
    with authority(db.parent):
        barrier.wait(timeout=10)
        try:
            Ledger(db).consume_submission(**args)
        except Blocked:
            os._exit(12)


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="需要 POSIX 进程")
def test_one_consumer_across_processes(tmp_path):
    ledger, args = pending(tmp_path)
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    jobs = [ctx.Process(target=_attempt, args=(ledger.path, args, barrier)) for _ in range(2)]
    for proc in jobs:
        proc.start()
    for proc in jobs:
        proc.join(15)
    assert sorted(proc.exitcode for proc in jobs) == [0, 12]


def test_requires_synchronous_authority(tmp_path, monkeypatch):
    import fcntl
    ledger, args = pending(tmp_path)
    wrong = tmp_path / "wrong"
    wrong.mkdir()
    other, _ = pending(wrong)
    def denied():
        with pytest.raises(Blocked):
            ledger.consume_submission(**args)
        failed.append(1)
    failed = []
    with authority(other.path.parent):
        denied()
    with authority(tmp_path):
        thread = threading.Thread(target=denied)
        thread.start()
        thread.join()
        with monkeypatch.context() as patch:
            patch.setattr(fcntl, "flock", lambda *_: pytest.fail("重复获取绑定锁"))
            with authority(tmp_path, 7):
                pass
    denied()
    assert len(failed) == 3
    with authority(tmp_path):
        ledger.consume_submission(**args)


@pytest.mark.parametrize("change", ["ok", "missing", "writable", "sibling", "nested", "old", "role",
                                    "scope", "boolean", "duplicate", "revoked", "expired"])
def test_deployment_and_effect(tmp_path, change):
    from app.plugins.brushflow import binding as b
    ledger, args = pending(tmp_path, action="recheck", mode="read")
    data, _ = load_binding(tmp_path)
    backend = data["backends"]["proof-1"]
    target = tmp_path / "tree"
    role = data["roles"]["dedicated"]
    if change == "missing":
        del backend["mountEvidence"]
    if change == "writable":
        backend["mountEvidence"].append(dict(root=str(target), readOnly=False))
    if change in ("sibling", "nested"):
        child = target / "child" if change == "nested" else tmp_path / "tree-other"
        backend["mountEvidence"].append(dict(root=str(child), readOnly=False))
    if change == "old":
        b.DEPLOYMENTS.write_text('{"proof-0":"unit-0","proof-1":"stale"}')
    if change == "role":
        b.DEPLOYMENTS.write_text('{"proof-0":"unit-1","proof-1":"unit-0"}')
    if change == "scope":
        data["scopes"][1]["ops"].append("write")
    if change == "boolean":
        backend["mountEvidence"][0]["readOnly"] = 1
    if change == "duplicate":
        b.DEPLOYMENTS.write_text('{"proof-0":"unit-0","proof-1":"unit-1","proof-1":"unit-1"}')
    if change == "revoked":
        data["revoked"] = True
    if change == "expired":
        data["expiresAt"] = 1
    publish(tmp_path, data)
    if change in {"ok", "sibling"}:
        with authority(tmp_path) as (current, _):
            b.static_read(current, role, [target])
    else:
        with pytest.raises(Blocked):
            with authority(tmp_path) as (current, _):
                b.static_read(current, role, [target])


@pytest.mark.parametrize("change", ["ok", "missing", "bad", "short", "suffix", "partial", "skipped",
                                    "repacked", "progress", "priority", "index", "left", "duplicate", "stale",
                                    "absent", "state", "clock", "restart", "text", "unobserved"])
def test_recheck_is_bound_to_target_and_new_observation(tmp_path, change, monkeypatch):
    import time
    from qbittorrentapi import TorrentPieceInfoList, TorrentFilesList
    from app.plugins.brushflow import resources as protocol
    ledger, args = pending(tmp_path, action="recheck", mode="read")
    with authority(tmp_path):
        ledger.consume_submission(**args)
        ledger.transition("op", args["token"], "sending", "checking", owner="owner", revision=7)
    now = time.time_ns()
    files = [dict(name="file", index=0, priority=1, size=4, progress=1.0)]
    proof = dict(args["detail"], owner="owner", revision=7, token=ledger.receipt(args["token"]),
                 complete=True, keys=args["keys"], verified=True, moving=False, rechecking=False,
                 pending_write=False, remaining=0, piece_count=2, piece_size=2, pieces_have=2,
                 save_path=str(tmp_path), state="stoppedUP", piece_states=TorrentPieceInfoList([2, 2]),
                 checking_ns=now, stopped_ns=now+1, confirmed_ns=now+2)
    if change in {"progress", "priority", "index"}:
        files[0][change] = True
    if change == "duplicate":
        files *= 2
    if change == "missing":
        proof["piece_states"] = []
    if change == "bad":
        proof["piece_states"] = [2, 0]
    if change == "partial":
        files[0]["progress"] = .5
    if change == "skipped":
        files[0]["priority"] = 0
    if change == "repacked":
        proof.update(piece_count=1, pieces_have=1, piece_size=4, piece_states=[2])
    if change == "left":
        proof["remaining"] = False
    if change == "suffix":
        (tmp_path / "file").rename(tmp_path / "file.!qB")
    if change == "short":
        (tmp_path / "file").write_bytes(b"x")
    if change == "stale":
        proof["checking_ns"] = 1
    if change == "clock":
        proof["confirmed_ns"] = now
    if change == "unobserved":
        del proof["checking_ns"]
    if change == "state":
        proof["state"] = "checkingUP"
    if change == "restart":
        monkeypatch.setattr(protocol, "_process_generation", lambda: "other")
    proof["files"] = TorrentFilesList(files)
    if change == "text":
        proof["files"] = "files"
    if change == "absent":
        proof["files"] = []
    if change == "ok":
        assert ledger.reconcile("op", proof).startswith("receipt:")
        assert ledger.inspect()[0]["state"] == "seeding"
    else:
        with pytest.raises(Blocked):
            ledger.reconcile("op", proof)
        assert ledger.inspect()[0]["state"] == "checking"


def test_target_metainfo():
    from app.plugins.brushflow.resources import target_pieces
    assert target_pieces(b"z"*40, 7, 4) == 2
    for pieces in (b"z"*20, b"z"*39, b"", "x"*40):
        with pytest.raises(Blocked):
            target_pieces(pieces, 7, 4)


def test_paused_below_seed_cannot_upgrade_implicitly(tmp_path):
    ledger, args = pending(tmp_path)
    with authority(tmp_path):
        ledger.consume_submission(**args)
    ledger.transition("op", args["token"], "sending", "checking", owner="owner", revision=7)
    with pytest.raises(Blocked):
        ledger.upgrade("op", args["token"], "owner", 7, args["keys"], "write")
    assert ledger.inspect()[0]["state"] == "checking"
    assert callable(getattr(ledger, "continue_paused", None))


@pytest.mark.parametrize("action", ["start", "force_start"])
@pytest.mark.parametrize("change", ["ok", "owner", "stale", "moving", "checking", "failed", "drift", "unpaused"])
def test_paused_continuation(tmp_path, action, change):
    import time
    ledger, args = pending(tmp_path)
    mutation = dict(owner=args["owner"], revision=7)
    old = args["token"]
    identity = dict(instance="node-1", hash=HASH, site=2)
    with authority(tmp_path):
        ledger.consume_submission(**args, paused=change != "unpaused")
        ledger.transition("op", old, "sending", "checking", **mutation)
    before = ledger.inspect()
    files = [dict(index=0, name="file", priority=0 if change == "drift" else 1, progress=0.0, size=4)]
    evidence = dict(identity, verified=True, success=change != "failed", pending_write=False,
                    rechecking=change == "checking", moving=change == "moving", state="stoppedDL",
                    save_path=str(tmp_path), files=files, stopped_ns=time.time_ns(), confirmed_ns=time.time_ns()+1)
    if change == "owner":
        mutation["owner"] = "other"
    if change == "stale":
        evidence["stopped_ns"] = 1
    detail = dict(args["detail"], action=action)
    request = dict(mutation, detail=detail, keys=args["keys"], evidence=evidence)
    with authority(tmp_path):
        if change != "ok":
            with pytest.raises(Blocked):
                ledger.continue_paused("op", old, **request)
            assert ledger.inspect() == before
            return
        token = ledger.continue_paused("op", old, **request)
        with pytest.raises(Blocked):
            ledger.continue_paused("op", old, **request)
        ledger.transition("op", token, "upgraded", "sending", **mutation)
        wrong = dict(detail, action="start" if action == "force_start" else "force_start")
        with pytest.raises(Blocked):
            ledger.consume_submission(**dict(args, token=token, detail=wrong))
        ledger.consume_submission(**dict(args, token=token, detail=detail))
        assert ledger.inspect()[0]["keys"] == before[0]["keys"]


@pytest.mark.parametrize("table,column", [
    ("seen", "digest"), ("instances", "volume"), ("operations", "token"),
    ("resources", "value"), ("submissions", "mutation"), ("continuity", "confirmed"),
])
@pytest.mark.parametrize("damage", ["table", "column"])
def test_incomplete_v2_stays_unchanged(tmp_path, table, column, damage):
    """同一已打开账本的结构失效后，读、原生预占和已有提交均须拒绝。"""
    ledger, claim = pending(tmp_path)
    with sqlite3.connect(ledger.path) as db:
        if damage == "table":
            db.execute(f"DROP TABLE {table}")
        else:
            db.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO missing")
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    before = ledger.path.read_bytes()
    with pytest.raises(Blocked):
        ledger.inspect()
    with pytest.raises(Blocked):
        ledger.observe(*load_binding(ledger.path.parent))
    with pytest.raises(Blocked):
        ledger.reserve("native", "owner", 7, aliases("b" * 40), "write")
    with authority(ledger.path.parent), pytest.raises(Blocked):
        ledger.consume_submission(**claim)
    assert ledger.path.read_bytes() == before
