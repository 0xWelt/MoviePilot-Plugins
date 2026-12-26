"""停态提交只存本轮执行权。重启只对账，绝不从旧标签恢复发送。"""
import time
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

from . import binding as b
from .claims import PREFIX, Claim, absent, expected_keys, hashes, inventory
from .resources import aliases
from .shared_files import Layout, checked_files, layout, package, reuse, role_name, validate_name

STOPPED = {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"}
FINISHED = {"stoppedUP", "pausedUP", "uploading", "stalledUP", "forcedUP", "queuedUP"}


def _stable(row):
    b.require(row["auto_tmm"] is False and not row.get("moving"))
    b.require(not row.get("download_path") or row["download_path"] == row["save_path"])


def _proof(client, row, files):
    """文件全选、传输剩余和分块向量均需独立成立。"""
    digest = row["hash"]
    b.require(row["state"] in FINISHED and type(row["amount_left"]) is int and row["amount_left"] == 0)
    total = b.positive(row["total_size"])
    b.require(row["completed"] == total == sum(n for _, n in files) and row["progress"] == 1)
    info = client.torrents_properties(torrent_hash=digest)
    states = client.torrents_piece_states(torrent_hash=digest)
    count, size = b.positive(info["pieces_num"]), b.positive(info["piece_size"])
    b.require(isinstance(states, Sequence) and not isinstance(states, (bytes, bytearray, memoryview, str)))
    b.require(count == len(states) == b.positive(info["pieces_have"]) == (total + size - 1) // size)
    b.require(all(type(v) is int and v == 2 for v in states))
    return dict(piece_count=count, pieces_have=count, piece_size=size, piece_states=list(states),
                moving=False, rechecking=False, pending_write=False, remaining=0, state=row["state"])


def _protect(record, clients, live, target, own):
    """旧任务可能没进账本。内容根相交时，只有确定不会写入的完整任务可共享。"""
    for pair, row in live.items():
        if pair == own:
            continue
        role = role_name(record, pair[0])
        root = Path(b.host_path(record, role, row["content_path"]))
        complete = (row["state"] in FINISHED and row["progress"] == 1 and row["completed"] == row["total_size"]
                    and type(row["amount_left"]) is int and row["amount_left"] == 0)
        if complete and row["auto_tmm"] is False and not row.get("moving"):
            continue
        # 仅检查可能写入者的清单。目录不同也可能有相对软链指向本次文件。
        paths = [root]
        rows = clients[pair[0]].instance.qbc.torrents_files(torrent_hash=pair[1])
        b.require(rows and sum(b.positive(f["size"]) for f in rows) == b.positive(row["total_size"]))
        for entry in rows:
            path = b.canonical(row["save_path"]) / validate_name(entry["name"])
            actual = Path(b.host_path(record, role, str(path)))
            b.require(actual.is_relative_to(root))
            paths.extend([actual, actual.with_name(actual.name + ".!qB")])
        for path in paths:
            value = path.resolve()
            b.require(not any(Path(f).is_relative_to(value) or value.is_relative_to(Path(f))
                              for f, *_ in target.identity))


def _readable(record, origin, destination, source, item, identity):
    try:
        leaf = Layout(source.base, (item,), source.keys, (identity,))
        reuse(record, origin, destination, leaf, (item,))
        return True
    except b.Blocked:
        return False


class Submission:
    def __init__(self, dual, origin, source_hash, seed, active, *, manual=False, history=None, lookup=None):
        self.lookup = lookup
        self.history = history
        self.manual = manual
        self.dual, self.active = dual, active
        self.source = origin, source_hash
        self.instance, self.site = dual.routes[str(seed["sid"])]
        self.expected = seed["info_hash"].lower()
        self.original = self.target = self.added = None
        self.actual = None

    @contextmanager
    def _snapshot(self, claim=None, *, adding=False):
        with self.dual.snapshot() as (record, clients, verify):
            qb = clients[self.instance].instance
            b.require(self.active() and qb.supports_guard_claim() is True)
            b.require(not hasattr(self, "_client") or self._client is qb.qbc)
            self._client = qb.qbc
            self._clients = clients
            live = inventory(clients)
            origin, digest = self.source
            row = live[self.source]
            _stable(row)
            b.require(row["state"] in FINISHED)
            src = clients[origin].instance.qbc
            files = checked_files(src.torrents_files(torrent_hash=digest), complete=True)
            _proof(src, row, files)
            source = layout(record, origin, row["save_path"], files, target=False)
            identity = (source, b.positive(row["added_on"]), hashes(row))
            b.require(self.original is None or self.original == identity)
            self.original = identity
            if not self.actual:
                # 取种前先确认至少存在一条已验只读复用路径。
                b.require(any(_readable(record, origin, self.instance, source, item, identity)
                              for item, identity in zip(source.files, source.identity)))
            if not self.actual and self.lookup and self._resume(record, clients, live, source, verify):
                verify()
                yield qb, live, verify
                return
            if not self.actual or adding:
                absent(self.dual.ledger, live, self.expected, self.actual or self.expected,
                       skip=[claim.op] if claim else [])
            if self.actual:
                target = reuse(record, origin, self.instance, source, self.files)
                b.require(self.target is None or self.target == target)
                self.target = target
                _protect(record, clients, live, target, (self.instance, self.actual))
            verify()
            yield qb, live, verify

    def _evidence(self, row, files):
        return dict(instance=self.instance, hash=self.actual, site=self.site["id"],
                    aliases=sorted(k[2] for k in hashes(row)), added_on=row["added_on"],
                    save_path=row["save_path"], state=row["state"], remaining=row["amount_left"],
                    files=list(files), keys=set(self.target.keys) | hashes(row), moving=False,
                    rechecking=row["state"] in {"checkingDL", "checkingUP", "checkingResumeData"},
                    pending_write=False)

    def _resume(self, record, clients, live, source, verify):
        """仅核对候选命中的原组。复用两个独立引用，不重新加种、校验或启动。"""
        ledger = self.dual.ledger
        matched = ledger.inspect(expected_keys(self.expected) | aliases(self.expected))
        if not matched:
            return False
        refs = [r for r in matched if r["owner"].startswith(PREFIX) and
                r["detail"]["instance"] == self.instance and r["detail"]["site"] == self.site["id"]]
        b.require(len(refs) == 2 and len({r["owner"] for r in refs}) == 1 and self.lookup)
        add, = [r for r in refs if r["detail"]["action"] == "add"]
        b.require(all(r["group"] == add["op"] and r["confirmed"] and r["state"] == "seeding" for r in refs))
        marker = "iyuu-" + add["owner"][len(PREFIX):]
        history = self.lookup(marker)
        b.require(history and history["group"] == add["op"] and history["phase"] == "seeding")
        b.require((history["source_instance"], history["source_hash"]) == self.source and
                  history["source_added"] == self.original[1] and history["site"] == self.site["id"])
        self.actual = add["detail"]["hash"]
        b.require(history["target_instance"] == self.instance and history["expected"] == self.expected
                  and history["actual"] == self.actual)
        pair = self.instance, self.actual
        row = live[pair]
        b.require(row["state"] in {"uploading", "stalledUP", "queuedUP"} and not row.get("force_start"))
        b.require(row["tags"].strip() == marker and not row.get("category")
                  and row["added_on"] == history["target_added"])
        b.require(not any(k != pair and hashes(v) & aliases(self.actual, self.expected) for k, v in live.items()))
        _stable(row)
        client = clients[self.instance].instance.qbc
        raw = client.torrents_files(torrent_hash=self.actual)
        files = checked_files(raw, complete=True)
        self.target = reuse(record, self.source[0], self.instance, source, files)
        top = b.canonical(row["content_path"])
        b.require(top.parent == self.target.base and all((self.target.base / name).is_relative_to(top)
                                                       for name, _ in files))
        b.require(str(self.target.base) == row["save_path"] and self.target.selection == add["detail"]["selection"])
        _protect(record, clients, live, self.target, pair)
        _proof(client, row, files)
        verify()
        ledger.observe(*b.load_binding(self.dual.root))
        ledger.resume(add["op"], owner=add["owner"], revision=record["revision"], expected=refs,
                      evidence=self._evidence(row, raw))
        return True

    def preflight(self):
        b.require(self.actual is None)
        with self._snapshot():
            return self.actual is None

    def _owned(self, qb, live, *, complete=False):
        key = self.instance, self.actual
        row = live[key]
        b.require(all(pair == key or not hashes(item) & aliases(self.expected, self.actual)
                      for pair, item in live.items()))
        b.require(row["tags"].strip() == self.add.marker and not row.get("category") and not row.get("force_start"))
        b.require(row["save_path"] == str(self.target.base) and row["total_size"] == self.add.detail["size"])
        top = b.canonical(row["content_path"])
        b.require(top.parent == self.target.base and all((self.target.base / n).is_relative_to(top)
                                                       for n, _ in self.files))
        _stable(row)
        when = b.positive(row["added_on"])
        b.require(self.since <= when <= int(time.time()) and self.added in (None, when))
        self.added = when
        rows = qb.qbc.torrents_files(torrent_hash=self.actual)
        b.require(checked_files(rows, complete=complete) == self.files)
        return row, rows

    def _record(self, phase):
        """按本次独立标记留存来源与实包。不是以原哈希索引的联动删除清单。"""
        if self.history:
            self.history(self.add.marker, dict(phase=phase, revision=self.add.revision, group=self.add.op,
                                              source_instance=self.source[0], source_hash=self.source[1],
                                              source_added=self.original[1], target_instance=self.instance,
                                              expected=self.expected, actual=self.actual, target_added=self.added,
                                              site=self.site["id"]))

    def _send(self, claim, method, **kwargs):
        action = claim.detail["action"]
        initial = "upgraded" if action == "start" else "reserved"
        sending = False
        try:
            with self._snapshot(claim, adding=action == "add") as (qb, live, verify):
                if action == "add":
                    self.since = int(time.time())
                else:
                    row, _ = self._owned(qb, live, complete=action == "start")
                    b.require(row["state"] in STOPPED)
                    if action == "start":
                        self._whole(qb, row)
                self._record(action + "_intent")
                claim.transition(initial, "sending")
                sending = True
                verify()
                b.require(self.active())
                result = getattr(qb, method)(guard_claim=dict(claim.identity, op_id=claim.op, token=claim.token),
                                            **kwargs)
                if action == "add":
                    ok, ids = result
                    b.require(ok is True and (ids == [] or ids == [self.actual]))
                else:
                    b.require(result is True)
                # 实际 SDK 响应后、退出本次发布锁前重新核对。校验受理不等于通过。
                observed, files = self._owned(qb, inventory(self._clients), complete=action == "start")
                if action == "start":
                    b.require(observed["state"] in {"uploading", "stalledUP", "queuedUP"})
                    self._whole(qb, observed)
                else:
                    b.require(observed["state"] in STOPPED | {"checkingDL", "checkingUP", "checkingResumeData"})
                verify()
                claim.transition("sending", "checking", self._evidence(observed, files))
        except Exception:
            if sending:
                # 请求可能已经到达。即使记录更新失败，sending 仍然阻止重发。
                claim.transition("sending", "unknown")
            elif initial == "reserved":
                claim.cancel_unsent()
            raise b.Blocked("提交未确认") from None

    def _whole(self, qb, row):
        evidence = _proof(qb.qbc, row, self.files)
        b.require((evidence["piece_count"], evidence["piece_size"]) == (self.count, self.piece_size))
        return evidence

    def run(self, content):
        b.require(self.actual is None and self.original is not None)
        self.actual, self.files, self.count, self.piece_size = package(content)
        with self._snapshot(adding=True) as (_, _, verify):
            self.dual.ledger.observe(*b.load_binding(self.dual.root))
            verify()
            self.add = Claim.reserve(self.dual, self.instance, self.site["id"], self.expected,
                                     self.actual, self.target)
        self._send(self.add, "add_torrent", content=content, download_dir=str(self.target.base),
                   is_paused=True, is_skip_checking=False, content_layout="Original", tag=[self.add.marker])
        # 初次加入可能先短暂读取恢复数据。只观察本次任务，不把这段检查当作主动校验。
        deadline = time.monotonic() + 30
        while True:
            with self._snapshot() as (qb, live, _):
                row, _ = self._owned(qb, live)
                if row["state"] in STOPPED:
                    break
                b.require(row["state"] in {"checkingResumeData", "checkingDL", "checkingUP"}
                          and time.monotonic() < deadline)
            time.sleep(0.5)
        with self._snapshot() as (qb, live, _):
            row, _ = self._owned(qb, live)
            b.require(row["state"] in STOPPED)
            check = Claim.reserve(self.dual, self.instance, self.site["id"], self.expected, self.actual,
                                  self.target, parent=self.add, pieces=self.count)
        self._send(check, "recheck_torrents", ids=[self.actual])
        evidence = self._wait(check)
        with self._snapshot() as (qb, live, _):
            row, _ = self._owned(qb, live, complete=True)
            b.require(row["state"] == evidence["state"])
            self._whole(qb, row)
            check.reconcile(True, **evidence)
            self.add.reconcile(True, **evidence)
            if self.manual:
                self._record("verified_stopped")
                return
            check.detail = dict(check.detail, action="start")
            check.token = check.ledger.upgrade(check.op, check.token, check.owner, check.revision,
                                               check.keys, "read", detail=check.detail)
        self._send(check, "start_torrents", ids=[self.actual])
        with self._snapshot() as (qb, live, _):
            row, _ = self._owned(qb, live, complete=True)
            b.require(row["state"] in {"uploading", "stalledUP", "queuedUP"})
            check.reconcile(True, **check.detail, **self._whole(qb, row))
            self._record("seeding")

    def _wait(self, check):
        # 不在等待时持有发布锁。错过本轮 checking 即保留停止，不从历史进度推断。
        deadline = time.monotonic() + 300
        checking = stopped = None
        while time.monotonic() < deadline and self.active():
            with self.dual.snapshot() as (_, clients, _):
                qb = clients[self.instance].instance
                rows = qb.qbc.torrents_info(torrent_hashes=[self.actual])
                row, = rows
                b.require(row["hash"] == self.actual and row["tags"].strip() == self.add.marker
                          and row["added_on"] == self.added and row["save_path"] == str(self.target.base))
                _stable(row)
                if row["state"] in {"checkingDL", "checkingUP"}:
                    b.require(stopped is None)
                    checking = time.time_ns()
                else:
                    b.require(checking and row["state"] in {"stoppedUP", "pausedUP"})
                    row, files = self._owned(qb, {(self.instance, self.actual): row}, complete=True)
                    proof = self._whole(qb, row)
                    if stopped:
                        return dict(check.detail, **proof, checking_ns=checking, stopped_ns=stopped,
                                    confirmed_ns=time.time_ns(), save_path=row["save_path"], files=files)
                    stopped = time.time_ns()
            time.sleep(0.5)
        raise b.Blocked("校验超时，保留停止状态和引用")
