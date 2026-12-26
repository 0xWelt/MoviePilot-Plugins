"""真实预占和消费事务，外部客户端只使用可确定重现的合成响应。"""
import time
from types import SimpleNamespace as NS

import pytest

from app.plugins.iyuuautoseed import binding as b, verified
from app.plugins.iyuuautoseed.claims import audit, inventory
from app.plugins.iyuuautoseed.shared_files import package
from app.plugins.iyuuautoseed.verified import Submission
from .test_dual import pair, publish, shared, torrent_bytes


def scenario(shared, monkeypatch, origin=0, destination=1, private=False, fault=None):
    dual, record, services, base, view = shared
    payload = torrent_bytes()
    digest, *_ = package(payload)
    source = "c"*40
    original = dict(hash=source, infohash_v1=source, infohash_v2="", state="stalledUP", private=private,
                    progress=1, completed=4, total_size=4, amount_left=0, save_path=str(base),
                    content_path=str(base / "file"), added_on=10, tags="", auto_tmm=False)
    target = dict(original, hash=digest, infohash_v1=digest, save_path=str(view),
                  content_path=str(view / "file"), added_on=int(time.time()), state="stoppedDL")
    nodes = [[], []]
    nodes[origin].append(original)
    sent = []
    monkeypatch.setattr(verified, "time", NS(time=time.time, time_ns=time.time_ns, monotonic=time.monotonic,
                                            sleep=lambda _: None))
    observations = iter(["checkingDL", "stoppedUP", "stoppedUP"])

    def snapshot(node, torrent_hashes=None):
        if torrent_hashes:
            assert node == destination and torrent_hashes == [digest]
            target["state"] = next(observations)
            if fault == "fast":
                target["state"] = "stoppedUP"
            if fault == "pause":
                target["state"] = "stoppedDL"
            if fault == "moved":
                original["save_path"] = "/missing"
            if fault == "replaced":
                target["added_on"] = 1
            if fault == "manual":
                target["tags"] = "other"
            if fault == "revoked":
                publish(dual.root, dict(record, revoked=True))
            return [target]
        return nodes[node]

    def items(torrent_hash):
        return [dict(index=0, name="file", size=4, progress=1,
                     priority=0 if fault == "skip" and torrent_hash == digest else 1)]

    def mutation(action, *, guard_claim, **kwargs):
        assert set(guard_claim) == {"owner", "op_id", "revision", "token"}
        row, = [r for r in dual.ledger.inspect() if r["op"] == guard_claim["op_id"]]
        assert row["state"] == "sending" and row["detail"]["action"] == action
        assert row["detail"]["instance"] == f"node-{destination}"
        assert row["detail"]["selection"] == [[str(view / "file"), 4]]
        with b.authority(dual.root, held=True):
            dual.ledger.consume_submission(**guard_claim, mode="read", keys=row["keys"] - {
                key for key in row["keys"] if key[0] == "site"}, detail=row["detail"], paused=action == "add")
        sent.append(action)
        if action == "add":
            assert kwargs["is_paused"] is True and kwargs["is_skip_checking"] is False
            assert kwargs["content"] == payload and kwargs["download_dir"] == str(view)
            target.update(tags=kwargs["tag"][0], added_on=int(time.time()))
            nodes[destination].append(target)
            if fault == "timeout":
                raise TimeoutError
            return True, [digest]
        assert kwargs == {"ids": [digest]}
        if action == "start":
            if fault == "unknown":
                return False
            target["state"] = "stalledUP"
        return True

    for index, service in enumerate(services):
        qb = service.instance
        qb.supports_guard_claim = lambda: fault != "legacy"
        qb.qbc.torrents_info.side_effect = lambda i=index, **kw: snapshot(i, **kw)
        qb.qbc.torrents_files.side_effect = items
        qb.qbc.torrents_properties.return_value = dict(pieces_num=1, pieces_have=1, piece_size=4)
        qb.qbc.torrents_piece_states.side_effect = lambda torrent_hash: [
            0 if torrent_hash == digest and fault == "bad" else 2]
        if index == destination:
            qb.add_torrent = lambda **kw: mutation("add", **kw)
            qb.recheck_torrents = lambda **kw: mutation("recheck", **kw)
            qb.start_torrents = lambda **kw: mutation("start", **kw)
    if fault == "writer":
        nodes[origin].append(dict(original, hash="b"*40, infohash_v1="b"*40, state="downloading"))
    if fault == "duplicate":
        nodes[destination].append(dict(target, state="error"))
    seed = dict(sid=destination + 1, info_hash="d"*40)
    return Submission(dual, f"node-{origin}", source, seed, lambda: True), payload, sent


@pytest.mark.parametrize("origin", [0, 1])
@pytest.mark.parametrize("destination", [0, 1])
@pytest.mark.parametrize("private", [False, True])
def test_verified_matrix(shared, monkeypatch, origin, destination, private):
    job, content, sent = scenario(shared, monkeypatch, origin, destination, private)
    job.preflight()
    job.run(content)
    assert sent == ["add", "recheck", "start"]
    assert [r["state"] for r in job.dual.ledger.inspect()] == ["seeding", "seeding"]
    with pytest.raises(b.Blocked):
        job.preflight()


@pytest.mark.parametrize("fault", ["writer", "legacy", "duplicate", "skip", "bad", "timeout", "fast", "pause",
                                   "manual", "moved", "replaced", "revoked", "unknown"])
def test_never_resubmit(shared, monkeypatch, fault):
    job, content, sent = scenario(shared, monkeypatch, fault=fault)
    with pytest.raises(b.Blocked):
        job.preflight()
        job.run(content)
    if fault in {"legacy", "writer", "duplicate"}:
        assert not sent
    elif fault == "unknown":
        assert sent == ["add", "recheck", "start"]
    else:
        assert sent == (["add"] if fault in {"timeout", "skip"} else ["add", "recheck"])
    if sent:
        assert audit(job.dual.ledger, inventory({n: s for n, s in enumerate(shared[2])}))
    if fault in {"timeout", "unknown"}:
        assert "unknown" in {r["state"] for r in job.dual.ledger.inspect()}


def test_manual_and_no_legacy_history(shared, monkeypatch):
    job, content, sent = scenario(shared, monkeypatch)
    job.manual = True
    job.preflight()
    job.run(content)
    assert sent == ["add", "recheck"]
    assert len(job.dual.ledger.inspect()) == 2


def test_batch_uses_guard_and_never_adopts(shared, monkeypatch):
    from unittest.mock import Mock
    from app.plugins import iyuuautoseed as plugin
    app = object.__new__(plugin.IYUUAutoSeed)
    job, content, sent = scenario(shared, monkeypatch)
    dual = job.dual
    job.site.update(url="https://s2.invalid/", name="site")
    app._sites = [1, 2]
    history = {"old": ["untouched"]}
    app.save_data = lambda key, value: history.update({key: value})
    app.get_data = lambda key: history.get(key)
    app._dual_mode = True
    app._skipverify = False
    app._error_caches = {}
    app._permanent_error_caches = {}
    app._success_caches = {}
    app._request_rules = {}
    app._site_cooldown = {}
    app._site_round_counts = {}
    app._site_ok = set()
    app.total = app.realtotal = app.success = app.skipped = 0
    app.iyuu_helper = Mock(fallback_attempted=False)
    app.iyuu_helper.get_torrent_url.return_value = ("https://s2.invalid/", "download")
    app.iyuu_helper.current_catalog.return_value = {"2": {"base_url": "https://s2.invalid/"}}
    app.get_config = lambda *_: None
    row = Mock(id=2, domain="s2.invalid", url="https://s2.invalid/", is_active=True)
    monkeypatch.setattr(plugin, "SiteOper", lambda: Mock(list_order_by_pri=lambda: [row]))
    source = job.source[1]
    seed = dict(sid=2, info_hash=job.expected, torrent_id=3)
    app.iyuu_helper.get_seed_info.return_value = ({source: {"torrent": [seed, dict(seed, sid=99)]}}, "", 0)
    app._IYUUAutoSeed__get_download_url = Mock(return_value=("https://s2.invalid/download", False))
    app._IYUUAutoSeed__save_history = Mock()
    app._IYUUAutoSeed__adopt_recheck_torrents = Mock()
    helper = Mock()
    helper.check.return_value = (False, "")
    helper.get_indexers.return_value = [job.site]
    monkeypatch.setattr(plugin, "SitesHelper", lambda: helper)
    fetch = Mock()
    fetch.download_torrent.return_value = (None, content, None, None, "")
    monkeypatch.setattr(plugin, "LimitedTorrentHelper", lambda *args: fetch)
    for _ in range(2):
        app._IYUUAutoSeed__seed_torrents([{"hash": source}], shared[2][0], set(),
                                         managed=(dual, "node-0", app._generation))
    assert sent == ["add", "recheck", "start"]
    assert app.success == 1
    assert history.pop("old") == ["untouched"]
    key, = history
    assert key.startswith("dual.v1.iyuu-") and history[key]["phase"] == "seeding"
    assert history[key]["source_instance"] == "node-0" and history[key]["target_instance"] == "node-1"
    assert history[key]["actual"] != history[key]["expected"] and "token" not in history[key]
    fetch.download_torrent.assert_called_once()
    app._IYUUAutoSeed__save_history.assert_not_called()
    app._IYUUAutoSeed__adopt_recheck_torrents.assert_not_called()


def test_unrecorded_intent_aborts_before_send(shared, monkeypatch):
    job, content, sent = scenario(shared, monkeypatch)
    job.history = lambda *_: (_ for _ in ()).throw(OSError())
    job.preflight()
    with pytest.raises(b.Blocked):
        job.run(content)
    assert not sent and not job.dual.ledger.inspect()


def test_cross_path_writer_and_real_alias(shared, monkeypatch):
    job, content, sent = scenario(shared, monkeypatch)
    dual, data, services, base, _ = shared
    folder = base / "peer"
    folder.mkdir()
    (folder / "alias").symlink_to("../file")
    client = services[0].instance.qbc
    other = dict(client.torrents_info()[0], hash="f"*40, infohash_v1="f"*40,
                 state="downloading", content_path=str(folder))
    client.torrents_info().append(other)
    files = client.torrents_files.side_effect
    client.torrents_files.side_effect = lambda torrent_hash: (
        [dict(index=0, name="peer/alias", size=4, priority=1, progress=0)]
        if torrent_hash == other["hash"] else files(torrent_hash))
    job.preflight()
    with pytest.raises(b.Blocked):
        job.run(content)
    assert not sent and not dual.ledger.inspect()


@pytest.mark.parametrize("change", ["same", "renew", "manual", "added", "file", "missing", "partial",
                                    "stale", "foreign", "changed", "conflict", "revoke"])
def test_resume_original_pair(shared, monkeypatch, change):
    from app.plugins.iyuuautoseed.claims import Claim
    from app.plugins.iyuuautoseed.dual import Dual
    from .test_dual import plan
    history = {}
    job, content, sent = scenario(shared, monkeypatch)
    job.history = history.__setitem__
    assert job.preflight()
    if change == "partial":
        original = Claim.reconcile

        def crash(claim, *args, **kwargs):
            if claim.op == job.add.op:
                raise InterruptedError
            return original(claim, *args, **kwargs)

        monkeypatch.setattr(Claim, "reconcile", crash)
        with pytest.raises(b.Blocked):
            job.run(content)
    else:
        job.run(content)
    first = list(sent)
    d, record, services, base, _ = shared
    ledger = d.ledger
    refs = ledger.inspect()
    assert len(refs) == 2 and all(r["group"] == job.add.op for r in refs)
    target = services[1].instance.qbc.torrents_info()[0]
    if change == "manual":
        target["state"] = "stoppedUP"
    if change == "partial":
        assert {r["state"] for r in refs} == {"checking", "seeding"}
    if change == "added":
        target["added_on"] += 1
    if change == "file":
        (base / "file").rename(base / "old")
        (base / "file").write_bytes(b"data")
    if change == "missing":
        history.clear()
    if change == "foreign":
        target["tags"] = "other"
    if change == "changed":
        services[1].instance.qbc.torrents_files.side_effect = lambda **kw: [
            dict(index=0, name="file", size=4, progress=1, priority=7)]
    if change == "conflict":
        other = ledger.reserve("peer", "another", 7, job.target.keys, "read", read_only=True)
        ledger.transition("peer", other, "reserved", "sending", owner="another", revision=7)
    if change != "same":
        publish(d.root, dict(record, revision=9, revoked=change == "revoke"))
    new = Dual(d.root, d.rows, d.services)
    before = ledger.inspect()
    if change == "revoke":
        with pytest.raises(b.Blocked):
            plan(new)
    else:
        plan(new)
        follow = Submission(new, job.source[0], job.source[1], dict(sid=2, info_hash=job.expected),
                            lambda: True, lookup=history.get)
        if change in {"same", "renew", "stale"}:
            assert follow.preflight() is False
            assert all(r["revision"] == new.version[0] for r in ledger.inspect())
            assert all(r["generation"] > old["generation"] and r["keys"] == old["keys"]
                       for r, old in zip(ledger.inspect(), refs))
            with b.authority(d.root):
                with pytest.raises(b.Blocked):
                    ledger.resume(job.add.op, owner=job.add.owner, revision=new.version[0],
                                  expected=refs, evidence={})
                with pytest.raises(b.Blocked):
                    ledger.upgrade(job.add.op, job.add.token, job.add.owner, new.version[0],
                                   job.add.keys, "read")
        else:
            with pytest.raises(b.Blocked):
                follow.preflight()
    if change not in {"same", "renew", "stale"}:
        assert before == ledger.inspect()
    assert sent == first
