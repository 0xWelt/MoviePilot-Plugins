"""双端原操作恢复。仅操作 pytest 合成目录，发送次数由桩独立记录。"""
import sqlite3

import pytest

from app.plugins.brushflow import binding as b
from app.plugins.brushflow.resources import Ledger
from app.plugins.brushflow.routing import SLOT
from .test_binding import publish
from .test_routing import check, dual, send, visible


@pytest.mark.parametrize("fault", ["active", "stable", "finish", "pause", "skip", "changed-time",
                                  "missing", "old", "unknown", "foreign", "revoked", "scope", "volume"])
def test_refresh(dual, fault):
    d = dual
    assert send(d)
    item = visible(d, complete=fault == "stable")
    ledger = Ledger(d.home / "resources.sqlite3")
    first, = ledger.inspect()
    assert first["confirmed"] and first["group"] == first["op"] and SLOT in first["keys"]
    assert check(d)["result"] == "completed"
    previous, = ledger.inspect()
    assert SLOT not in previous["keys"]
    if fault == "finish":
        item = visible(d)
    if fault == "pause":
        item["state"] = "stoppedDL"
    if fault == "skip":
        d.b.qbc.torrents_files.return_value[0]["priority"] = 0
    if fault == "changed-time":
        item["added_on"] += 1
    if fault == "foreign":
        item["tags"] += ",other"
    if fault == "missing":
        del d.data[d.task.id, "receipt." + first["op"]]
    if fault == "unknown":
        item["state"] = "unknown"
    if fault == "scope":
        d.binding["scopes"][-1]["ops"] = ["read"]
    if fault == "volume":
        for r in d.binding["roles"].values():
            r["dataVolumeId"] = d.binding["backends"][r["backendProofRef"]]["dataVolumeId"] = "changed"
    publish(d.home, dict(d.binding, revision=9, revoked=fault == "revoked"))
    if fault == "old":
        with sqlite3.connect(ledger.path) as db:
            db.execute("PRAGMA user_version=1")
        before = ledger.path.read_bytes()
        with pytest.raises(b.Blocked):
            ledger.inspect()
        assert check(d)["result"] == "reconciliation_blocked"
        assert before == ledger.path.read_bytes()
        return
    if fault in {"active", "stable", "finish"}:
        assert check(d)["result"] == "completed"
        current, = ledger.inspect()
        assert current["generation"] > previous["generation"] and current["revision"] == 9
        assert current["mode"] == ("write" if fault == "active" else "read")
        assert previous["keys"] <= current["keys"]
        assert check(d)["result"] == "completed"
    else:
        assert check(d)["result"] == "reconciliation_blocked"
        assert ledger.inspect() == [previous]
    d.b.add_torrent.assert_called_once()
    d.a.add_torrent.assert_not_called()
    d.b.delete_torrents.assert_not_called()


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize("fault", ["crash", "no_consume", "unknown", "old_consumer", "lock"])
def test_unconfirmed_is_not_a_receipt(dual, monkeypatch, fault):
    d = dual
    ledger = d.app._router().ledger
    submit = d.b.add_torrent.side_effect
    old = Ledger.transition

    def sdk(**kw):
        op = kw["guard_claim"]["op_id"]
        assert d.data[d.task.id, "receipt." + op] == ledger.receipt(kw["guard_claim"]["token"])
        with b.authority(d.home, held=True):
            if fault == "no_consume":
                visible(d, complete=False)
                return True, []
            result = submit(**kw)
            if fault == "old_consumer":
                from app.plugins.brushflow import resources
                monkeypatch.setattr(resources, "_process_generation", lambda: "different")
            if fault == "unknown":
                raise TimeoutError
            if fault == "lock":
                (d.home / "binding.lock").rename(d.home / "old-lock")
                (d.home / "binding.lock").touch()
            return result

    def interrupted(self, op, token, before, after, **kw):
        if after == "checking":
            raise Interrupted
        return old(self, op, token, before, after, **kw)

    d.b.add_torrent.side_effect = sdk
    if fault == "crash":
        monkeypatch.setattr(Ledger, "transition", interrupted)
        with pytest.raises(Interrupted):
            send(d)
    else:
        assert not send(d)
    original, = ledger.inspect()
    assert not original["confirmed"] and original["state"] in {"sending", "unknown"}
    visible(d)
    assert check(d)["result"] == "reconciliation_blocked"
    assert ledger.inspect() == [original] and SLOT in original["keys"]
    d.b.add_torrent.assert_called_once()
    d.a.add_torrent.assert_not_called()


@pytest.mark.parametrize("exit_mode", ["normal", "error", "current"])
def test_same_authority_required(tmp_path, exit_mode):
    from .test_claim import pending
    ledger, claim = pending(tmp_path)
    detail = claim["detail"]
    identity = dict(owner=claim["owner"], revision=claim["revision"])
    evidence = dict(detail, added_on=1, aliases=[detail["hash"]], state="downloading",
                    remaining=4, keys=claim["keys"], moving=False, rechecking=False,
                    pending_write=True, save_path=str(tmp_path),
                    files=[dict(index=0, name="file", size=4, priority=1, progress=0)])

    def confirm():
        ledger.transition("op", claim["token"], "sending", "checking", evidence=evidence, **identity)

    try:
        with b.authority(tmp_path):
            ledger.consume_submission(**claim)
            if exit_mode == "error":
                raise b.Blocked()
            if exit_mode == "current":
                confirm()
                assert ledger.inspect()[0]["confirmed"]
                return
    except b.Blocked:
        if exit_mode != "error":
            raise
    before = ledger.inspect()
    with b.authority(tmp_path):
        with pytest.raises(b.Blocked):
            confirm()
        with pytest.raises(b.Blocked):
            ledger.consume_submission(**claim)
        assert ledger.inspect() == before
        assert before[0]["state"] == "sending" and not before[0]["confirmed"]
