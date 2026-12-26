"""
新增边界、人工变更保护及逐项写入日志。
"""

import json
import os
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    import msvcrt

    def lock_file(stream):
        """
        Windows 使用首字节互斥。
        """
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
else:

    def lock_file(stream):
        """
        POSIX 对整个锁文件加非阻塞独占锁。
        """
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


from .policy import digest, identity, inventory, targets, verify


@contextmanager
def exclusive(folder):
    """
    进程间互斥，操作系统在进程退出后释放。锁忙时由下一轮补查。
    """
    with (folder / "guard.lock").open("a+b") as lock:
        lock_file(lock)
        yield


def save(path, data):
    """
    先刷盘再原子替换，写入意图存储失败时禁止调用 qB。
    """
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(json.dumps([data, digest(data)]).encode())
            stream.flush()
            os.fsync(stream.fileno())
        except Exception:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def load(path):
    """
    拒绝损坏的日志，避免错误接管。
    """
    if not path.exists():
        return {}
    data, checksum = json.loads(path.read_bytes())
    if digest(data) != checksum:
        raise ValueError
    return data


def preview(client, rules, history, *, decisions=None, proposed=None):
    """
    全量实时只读预览，不修改新增边界或接管记录。
    """
    rows = inventory(client)
    matched = {}
    for key, row in rows.items():
        pair = identity(client, row, rules, history)
        if pair:
            matched[key] = pair
    caps = targets(rules, matched, decisions)
    if proposed is not None:
        proposed.update(caps)
    changes = Counter(
        site
        for key, (site, _) in matched.items()
        if caps[site] is not None and (rows[key]["up_limit"] <= 0 or rows[key]["up_limit"] > caps[site])
    )
    return {
        "total": len(rows),
        "matched": dict(Counter(p[0] for p in matched.values())),
        "would_tighten": dict(changes),
    }


def suspend(folder):
    """
    显式停用或切换模式后，再开启时排除期间新增的任务。
    """
    path = folder / "journal.json"
    if path.exists():
        with exclusive(folder):
            data = load(path)
            if data and not data.get("suspended"):
                save(path, {**data, "suspended": True})


def reconcile(
    client, rules, folder, binding, history, *, hint=None, restore="", running=lambda: True,
    decisions=None, recheck=None, proposed=None,
):
    """
    序列化事件和定时补查。同一配置及下载器重启后沿用首次快照。
    """
    with exclusive(folder):
        path = folder / "journal.json"
        data = load(path)
        rows = inventory(client)
        scope = digest(binding, rules)
        if data.get("scope") != scope:
            if restore:
                raise ValueError
            if data:
                save(folder / (digest(data) + ".json"), data)
            data = {
                "scope": scope,
                "since": int(time.time()),
                "records": {},
                "existing": [digest(key) for key in rows],
            }
            save(path, data)
            return {"baseline": len(rows)}
        if not restore and data.pop("suspended", False):
            old = set(data["existing"])
            old.update(digest(k) for k in rows if digest(k) not in data["records"])
            for record in data["records"].values():
                if record["status"] == "seen":
                    record["status"] = "excluded"
            data["existing"] = sorted(old)
            data["since"] = max(data["since"], int(time.time()))
            save(path, data)
            return {"baseline": len(rows)}
        batch = Batch(client, rules, history, running, path, data)
        return batch.process(rows, hint, restore, decisions, recheck, proposed)


class Batch:
    """
    持有一轮扫描的下载器和接管日志，调用方在整个周期持有独占锁。
    """

    def __init__(self, client, rules, history, running, path, data):
        """
        对未配置合计预算的下载器跳过存量导出。
        """
        self.client = client
        self.rules = rules
        self.history = history
        self.running = running
        self.path = path
        self.data = data
        self.last = digest(data)
        self.records = data["records"]
        self.existing = set(data["existing"])
        self.aggregate = any("budget_kib" in rule for rule in rules.values())

    def checkpoint(self):
        """
        仅在记录变化时持久化。
        """
        current = digest(self.data)
        if self.last != current:
            save(self.path, self.data)
            self.last = current

    def observe(self, key, row, hint):
        """
        仅允许确认为新增的任务建立记录。检测到替换、手改或事件冲突即永久退出。
        """
        token = digest(key)
        record = self.records.get(token)
        if record is None:
            if token in self.existing or row["added_on"] <= self.data["since"]:
                return None
            record = self.records[token] = {
                "added": row["added_on"],
                "prior": row["up_limit"],
                "current": row["up_limit"],
                "status": "seen",
            }
        if hint and key == hint[0]:
            if hint[1] is None or hint[1] != record.get("site_hint", hint[1]):
                record["status"] = "excluded"
            record["site_hint"] = hint[1]
        if row["added_on"] != record["added"] or row["up_limit"] != record["current"]:
            record["status"] = "excluded"
        return record

    def match(self, rows, hint, restore):
        """
        纳入所有已确认的预算成员，即使没有权限写入。
        """
        matched = {}
        for token in self.records.keys() - {digest(key) for key in rows}:
            self.records[token]["status"] = "excluded"
        for key, row in rows.items():
            if not self.running():
                raise InterruptedError
            if restore:
                token = digest(key)
                saved = self.records.get(token)
                if (
                    not saved
                    or saved["status"] != "owned"
                    or receipt(self.data, token, saved) != restore
                ):
                    continue
            record = self.observe(key, row, hint)
            if not self.aggregate and (not record or record["status"] not in {"seen", "owned"}):
                continue
            if record and record.get("identity"):
                # 只读补查无需每分钟反复导出已保护的种子。恢复和预算重算仍完整检查。
                if (
                    record["snapshot"] != snapshot(row)
                    or record.get("site_hint", record["site"]) != record["site"]
                ):
                    record["status"] = "excluded"
                if not restore and not self.aggregate and record["status"] != "seen":
                    continue
            pair = identity(self.client, row, self.rules, self.history)
            if not pair:
                if record and (record.get("identity") or row.get("has_metadata") is True):
                    record["status"] = "excluded"
                continue
            matched[key] = pair
            if record:
                site, fingerprint = pair
                record.setdefault("snapshot", snapshot(row))
                record.setdefault("site", site)
                if (
                    record.setdefault("identity", fingerprint) != fingerprint
                    or record.get("site_hint", site) != site
                ):
                    record["status"] = "excluded"
        return matched

    def process(self, rows, hint, restore, decisions=None, recheck=None, proposed=None):
        """
        先匹配全组再分配。恢复模式仅可命中单个完整回执。
        """
        try:
            matched = self.match(rows, hint, restore)
        finally:
            self.checkpoint()
        caps = {} if restore else targets(self.rules, matched, decisions)
        if proposed is not None:
            proposed.update(caps)
        stats = Counter(total=len(rows), matched=len(matched))
        for key, pair in matched.items():
            row = rows[key]
            token = digest(key)
            record = self.records.get(token)
            if restore:
                if (
                    record
                    and record["status"] == "owned"
                    and receipt(self.data, token, record) == restore
                ):
                    self.change(row, pair, record, record["prior"], restoring=True)
                    return {"restored": 1}
                continue
            cap = caps[pair[0]]
            if cap is None or 0 < row["up_limit"] <= cap:
                continue
            if not record or record["status"] not in {"seen", "owned"}:
                stats["uncovered"] += 1
                continue

            def unchanged(site=pair[0]):
                """
                收紧前核对本轮依据，不用过期的派生值写入。
                """
                return recheck is None or recheck(self.rules[site]) == decisions[site]

            self.change(row, pair, record, cap, unchanged=unchanged)
            stats["tightened"] += 1
        stats["pending"] = sum(r["status"] == "pending" for r in self.records.values())
        return {"restored": 0} if restore else dict(stats)

    def change(self, row, expected, record, value, *, restoring=False, unchanged=None):
        """
        写前保存意图，写后读回。中断时留下待核标记，不重新推送。
        """
        if not restoring and (value <= 0 or 0 < row["up_limit"] <= value):
            raise ValueError
        previous = record.copy()
        record.update(status="pending", target=value)
        self.checkpoint()
        verify(self.client, row, self.rules, expected, self.history)
        if unchanged and not unchanged():
            record.clear()
            record.update(previous)
            self.checkpoint()
            raise InterruptedError
        if not self.running():
            raise InterruptedError
        # qB 单项上传接口以 B/s 为单位，不支持原子比较并写入。
        self.client.torrents_set_upload_limit(torrent_hashes=row["hash"], limit=-1 if restoring and value == 0 else value)
        verify(self.client, dict(row, up_limit=value), self.rules, expected, self.history)
        record.update(status="restored" if restoring else "owned", current=value)
        self.checkpoint()


def snapshot(row):
    """
    记录元数据状态与实时 Tracker 列表摘要，避免泄露地址。
    """
    return digest(
        row["private"],
        row["has_metadata"],
        row["total_size"],
        row["trackers_count"],
        sorted((t["tier"], t["url"]) for t in row["trackers"]),
    )


def receipt(data, token, record):
    """
    将恢复回执绑定到具体配置、任务、原值及最近写值。
    """
    return digest(data["scope"], token, record)
