"""独立的辅种意图和查重。仅在当前提交线程持有可发送的凭证。"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import uuid4

from . import binding as b
from .resources import aliases

PREFIX = "iyuu:"


def hashes(row):
    return aliases(row["hash"], *(row[key] for key in ("infohash_v1", "infohash_v2")
                                  if row[key] and row[key].strip("0")))


def inventory(clients):
    """无状态、分类或标签过滤。错误、空响应和同端别名冲突均不能作为不存在的证据。"""
    result = {}
    b.require(len(clients) == 2)
    for key, service in clients.items():
        rows = service.instance.qbc.torrents_info()
        b.require(isinstance(rows, Sequence) and not isinstance(rows, (str, bytes, memoryview, bytearray)))
        seen = set()
        for row in rows:
            b.require(isinstance(row, Mapping) and b.text(row["state"]))
            keys = hashes(row)
            b.require(not seen.intersection(keys))
            seen.update(keys)
            result[key, row["hash"]] = row
    return result


def expected_keys(digest):
    # 预期哈希并不是实际提交给宿主的实包哈希，不能混入授权的 hash 集合。
    return {("site", "iyuu-expected", value) for _, _, value in aliases(digest)}


def absent(ledger, live, *digests, skip=()):
    keys = aliases(*digests)
    b.require(not any(keys & hashes(row) for row in live.values()), "下载器中已有任务")
    for digest in digests:
        keys |= expected_keys(digest)
    b.require(not any(row["op"] not in skip for row in ledger.inspect(keys)), "已有提交或待核验记录")


def audit(ledger, live):
    """重启只按实例及实包核对。保留未决、已移除和人工暂停记录，绝不根据标签重投或复启。"""
    result = {}
    for row in ledger.inspect():
        if not row["owner"].startswith(PREFIX):
            continue
        detail = row["detail"]
        task = live.get((detail["instance"], detail["hash"]))
        marker = "iyuu-" + row["owner"][len(PREFIX):]
        matched = task is not None and task.get("tags", "").strip() == marker
        result[row["op"]] = (row["state"], task["state"] if matched else None)
    return result


@dataclass
class Claim:
    ledger: object
    revision: int
    owner: str
    op: str
    keys: set
    detail: dict
    token: str = field(repr=False)

    @classmethod
    def reserve(cls, dual, instance, site, expected, digest, target, *, parent=None, pieces=None):
        op = uuid4().hex
        rev = dual.version[0]
        owner = parent.owner if parent else PREFIX + uuid4().hex
        keys = set(target.keys) | aliases(digest) | expected_keys(expected)
        detail = dict(instance=instance, site=site, hash=digest, action="recheck" if parent else "add",
                      selection=target.selection, size=sum(n for _, n in target.files))
        token = dual.ledger.reserve(op, owner, rev, keys, "read", read_only=True, detail=detail,
                                    target_piece_count=pieces, group=parent.op if parent else None)
        return cls(dual.ledger, rev, owner, op, keys, detail, token)

    @property
    def identity(self):
        return dict(owner=self.owner, revision=self.revision)

    @property
    def marker(self):
        return "iyuu-" + self.owner[len(PREFIX):]

    def transition(self, before, after, evidence=None):
        self.ledger.transition(self.op, self.token, before, after, evidence=evidence, **self.identity)

    def cancel_unsent(self):
        self.ledger.release(self.op, self.token, dict(self.identity, unsent=True))

    def reconcile(self, complete, **evidence):
        self.ledger.reconcile(self.op, dict(self.identity, token=self.token, keys=self.keys,
                                           verified=True, complete=complete, **evidence))
