"""跨进程文件引用协议 v1。仅使用本地 SQLite，发布锁和数据库写事务不嵌套。"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
import threading
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from .binding import authority, canonical, host_path, normalized, positive, require, scope, static_read, text

VERSION = 2
PENDING = {"upgraded", "reserved", "sending", "unknown", "checking"}
ACTIVE = PENDING | {"seeding"}


def _process_generation():
    """只在当前进程内关联验块观察，两份同源模块共享，重启不继承。"""
    root = threading.main_thread()
    generation = vars(root).setdefault("_mp_check_generation_v1", secrets.token_hex(16))
    return f"{os.getpid()}:{generation}"


def target_pieces(pieces, total_size, piece_size):
    """目标 v1 实包 info 字段，不从来源文件或已下载字节数推断片数。"""
    require(isinstance(pieces, bytes) and pieces and len(pieces) % 20 == 0)
    count = len(pieces) // 20
    require((positive(total_size) + positive(piece_size) - 1) // piece_size == count)
    return count


def aliases(*values):
    result = set()
    for value in values:
        digest = text(value).lower()
        require(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", digest) and int(digest, 16))
        result.add(("hash", "", digest))
        if len(digest) == 64:
            result.add(("hash", "", digest[:40]))
    require(result)
    return result


def resources(volume, root, paths, hashes=(), *, missing=False, recursive=False):
    """按真实作用集生成键。目录删除需传入所有可能清理的最高祖先并展开附件和硬链。"""
    base = canonical(str(root))
    require(base.resolve(strict=True) == base and base.is_dir() and paths)
    dev = base.stat().st_dev
    result = aliases(*hashes) if hashes else set()
    pending = [canonical(str(p)) for p in paths]
    while pending:
        path = pending.pop()
        require(path != base and path.is_relative_to(base))
        # 不允许中间软链，含失效软链及穿越其他挂载点。
        parent = path
        while parent != base:
            require(not parent.is_symlink())
            if parent.exists():
                require(parent.stat().st_dev == dev)
            parent = parent.parent
        result.add(("path", text(volume), normalized(str(path))))
        try:
            info = path.lstat()
        except FileNotFoundError:
            require(missing)
            continue
        require(info.st_ino and info.st_dev == dev and os.access(path, os.R_OK))
        if stat.S_ISDIR(info.st_mode):
            require(recursive)
            pending.extend(path.iterdir())
        else:
            require(stat.S_ISREG(info.st_mode))
        result.add(("inode", volume, str(info.st_ino)))
    return result


def access_keys(record, role, paths, hashes=(), *, missing=False, recursive=False):
    """保留下载器访问路径，实体与祖先冲突沿用原卷及原路径键，宿主不挂视图。"""
    client = record["roles"][role]
    volume, root = client["dataVolumeId"], client["containerRoot"]
    access = [canonical(str(p)) for p in paths]
    actual = [Path(host_path(record, role, str(p))) for p in access]
    keys = resources(volume, root, actual, hashes, missing=missing, recursive=recursive)
    for request, original in zip(access, actual):
        if request != original:
            require(original.exists() and not original.is_symlink())
            require(not os.path.lexists(original.with_name(original.name + ".!qB")))
            keys.add(("path", volume, normalized(str(request))))
    return keys


def _name(binding, role):
    return binding["backends"][role["backendProofRef"]]["role"]


def intersects(left, right):
    """叶文件只与自身和祖先作用域冲突，不锁住同级目录下的无关文件。"""
    if left & right:
        return True
    for a, b in ((left, right), (right, left)):
        for kind, volume, value in a:
            if kind == "path" and any(("path", volume, str(parent)) in b for parent in Path(value).parents):
                return True
    return False


def _keys(keys):
    result = set(keys)
    require(result)
    for kind, volume, value in result:
        require(kind in {"path", "inode", "hash", "site", "slot"} and isinstance(volume, str))
        text(value)
        if kind == "path":
            require(text(volume) and str(canonical(value)) == normalized(value))
        if kind == "hash":
            require(volume == "" and aliases(value) <= result)
        if kind == "inode":
            require(text(volume) and value.isdigit() and int(value) > 0)
    return result


# 早期同版本库没有提交记录，不能只凭 user_version 放行。按位置写入的列序也必须匹配。
_COLUMNS = {
    "continuity": "op origin generation confirmed",
    "seen": "singleton revision digest",
    "instances": "key role volume data_volume root",
    "operations": "op owner token revision mode state detail",
    "submissions": "op proof target consumed_ns generation monotonic_ns paused projection mutation",
    "resources": "kind volume value op",
}


def _require_schema(db):
    """在每次读写的同一事务中核验，不修复、不迁移、不缓存。"""
    require(db.execute("PRAGMA user_version").fetchone()[0] == VERSION)
    tables = {row[0] for row in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    require(_COLUMNS.keys() <= tables)
    for table, columns in _COLUMNS.items():
        actual = [row[1] for row in db.execute(f"PRAGMA main.table_info({table})")]
        require(actual == columns.split())


class Ledger:
    """操作号不复用；未知、崩溃及在种引用永不因超时自动解锁。"""

    def __init__(self, path):
        self.path = canonical(str(path))
        require(self.path.resolve(strict=True) == self.path)
        self.identity = self.path.stat()
        require(stat.S_ISREG(self.identity.st_mode) and self.identity.st_nlink == 1)

    @staticmethod
    def initialize(path):
        """仅供显式的离线初始化。运行端不得隐式新建或迁移库。"""
        path = canonical(str(path))
        require(path.parent.resolve(strict=True) == path.parent)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE seen (singleton INTEGER PRIMARY KEY, revision INTEGER, digest TEXT);
                CREATE TABLE instances (key TEXT PRIMARY KEY, role TEXT, volume TEXT, data_volume TEXT, root TEXT);
                CREATE TABLE operations (
                    op TEXT PRIMARY KEY, owner TEXT NOT NULL, token TEXT NOT NULL,
                    revision INTEGER NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE TABLE submissions (
                    op TEXT NOT NULL, proof TEXT NOT NULL, target INTEGER, consumed_ns INTEGER,
                    generation TEXT, monotonic_ns INTEGER, paused INTEGER,
                    projection TEXT, mutation TEXT, PRIMARY KEY (op, proof),
                    FOREIGN KEY(op) REFERENCES operations(op)
                );
                CREATE TABLE resources (
                    kind TEXT NOT NULL, volume TEXT NOT NULL, value TEXT NOT NULL, op TEXT NOT NULL,
                    PRIMARY KEY (kind, volume, value, op), FOREIGN KEY(op) REFERENCES operations(op)
                );
                CREATE INDEX by_op ON resources(op);
                CREATE TABLE continuity (
                    op TEXT PRIMARY KEY REFERENCES operations(op), origin TEXT NOT NULL,
                    generation INTEGER NOT NULL, confirmed TEXT
                );
                CREATE INDEX by_origin ON continuity(origin);
                PRAGMA user_version=2;
                COMMIT;
            """)
        finally:
            db.close()

    @contextmanager
    def _transaction(self, write=False):
        require(os.path.samestat(self.identity, self.path.lstat()))
        db = sqlite3.connect(self.path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                             uri=True, timeout=1, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            _require_schema(db)
            yield db
            require(os.path.samestat(self.identity, self.path.lstat()))
            db.commit()
        finally:
            db.close()

    @contextmanager
    def _write(self, revision, *, held=False):
        """所有变更在当前发布版本下提交。旧进程不能靠缓存的 seen 或令牌继续写。"""
        with self._transaction() as db:
            last = db.execute("SELECT revision,digest FROM seen WHERE singleton=1").fetchone()
            require(last and last[0] == positive(revision))
        with authority(self.path.parent, revision, tuple(last), held=held) as (binding, recheck):
            with self._transaction(True) as db:
                current = db.execute("SELECT revision,digest FROM seen WHERE singleton=1").fetchone()
                require(current and tuple(current) == tuple(last))
                yield db, binding
                recheck()

    def observe(self, binding, digest, *, readonly=False):
        rev = positive(binding["revision"])
        with authority(self.path.parent, rev, (rev, digest)) as (current, recheck):
            require(current == binding)
            return self._observe(current, digest, readonly, recheck)

    def _observe(self, binding, digest, readonly, recheck):
        """消费端持久记录已核实的修订及不可换卷的实例键，不替代发布者的高水位。"""
        rev = positive(binding["revision"])
        require(re.fullmatch("[a-f0-9]{64}", digest))
        with self._transaction(not readonly) as db:
            last = db.execute("SELECT revision,digest FROM seen WHERE singleton=1").fetchone()
            require(not last or rev > last[0] or (rev == last[0] and digest == last[1]))
            for name, role in binding["roles"].items():
                key = text(role["instanceKey"])
                volume = text(role["configVolumeId"])
                data = (text(role["dataVolumeId"]), str(canonical(role["containerRoot"])))
                pinned = db.execute("SELECT data_volume,root FROM instances LIMIT 1").fetchone()
                require(not pinned or tuple(pinned) == data)
                known = db.execute("SELECT role,volume,data_volume,root FROM instances WHERE key=?", (key,)).fetchone()
                require(not known or tuple(known) == (name, volume, *data))
                if not readonly and not known:
                    db.execute("INSERT INTO instances VALUES(?,?,?,?,?)", (key, name, volume, *data))
            if not readonly and (not last or rev > last[0]):
                db.execute("INSERT OR REPLACE INTO seen VALUES(1,?,?)", (rev, digest))
            recheck()
        return rev, digest

    @staticmethod
    def _active(db, keys):
        """限定查询只沿资源索引找同键、路径祖先和分量子树，不逐项打开无关操作。"""
        if keys is None:
            ids = [r[0] for r in db.execute("SELECT op FROM operations WHERE state!='released'")]
        else:
            ids = set()
            exact = set(keys)
            for kind, volume, value in keys:
                if kind == "path":
                    exact.update((kind, volume, str(p)) for p in Path(value).parents)
                    ids.update(r[0] for r in db.execute(
                        "SELECT op FROM resources WHERE kind='path' AND volume=? AND value>=? AND value<?",
                        (volume, value + "/", value + "0")))
            for key in exact:
                ids.update(r[0] for r in db.execute(
                    "SELECT op FROM resources WHERE kind=? AND volume=? AND value=?", key))
            ids = sorted(ids)
        result = []
        for op in ids:
            row = db.execute("SELECT o.op,owner,revision,mode,state,detail,c.origin,c.generation,c.confirmed "
                             "FROM operations o LEFT JOIN continuity c ON c.op=o.op WHERE o.op=?", (op,)).fetchone()
            require(row and row["state"] in ACTIVE and text(row["origin"]) and positive(row["generation"]))
            entry = dict(row)
            entry["detail"] = json.loads(entry["detail"])
            entry["group"] = entry.pop("origin")
            entry["confirmed"] = bool(entry["confirmed"])
            held = _keys(tuple(r) for r in db.execute(
                "SELECT kind,volume,value FROM resources WHERE op=?", (op,)))
            if keys is None or intersects(keys, held):
                result.append(dict(entry, keys=held))
        return result

    def inspect(self, keys=None):
        """不返回操作令牌。未提供键时用于核对全局在途及额度。"""
        with self._transaction() as db:
            return self._active(db, None if keys is None else _keys(keys))

    @staticmethod
    def receipt(token):
        """只可对账的单向收据，不能作为新的提交或升级凭据。"""
        require(type(token) is str and re.fullmatch("[0-9a-f]{48}", token))
        return "receipt:" + hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    def _proof(cls, token, *, reconcile=False):
        if not (reconcile and type(token) is str and re.fullmatch("receipt:[0-9a-f]{64}", token)):
            token = cls.receipt(token)
        return "proof:" + hashlib.sha256(token.encode()).hexdigest()

    def consume_submission(self, op_id, token, *, owner, revision, mode, keys, detail,
                           paused=False, file_ids=(), priority=None):
        """实际执行端在调用方的共享锁内消费一次。验证失败不改变状态，不占用第二份资源。"""
        proof = self._proof(token)
        with self._write(revision, held=True) as (db, binding):
            row = db.execute("SELECT * FROM operations WHERE op=?", (text(op_id),)).fetchone()
            require(row and row["state"] == "sending" and row["owner"] == text(owner)
                    and row["revision"] == revision and row["token"] == proof)
            require(row["mode"] == mode or (detail["action"] in {"stop", "detach"} and mode == "read"
                                             and row["mode"] == "write"))
            saved = json.loads(row["detail"])
            require(set(detail) == set(saved) == {"action", "instance", "hash", "site", "size", "selection"})
            action = detail["action"]
            allowed = {"add": {"read", "write"}, "start": {"read", "write"},
                       "force_start": {"read", "write"}, "selection": {"write"}, "recheck": {"write", "read"},
                       "stop": {"read"}, "detach": {"read"}, "delete": {"delete"}}
            require(mode in allowed.get(action, set()) and type(paused) is bool)
            require(not paused or action == "add")
            if action == "add" and mode == "read":
                require(paused)
            attempt = db.execute("SELECT mutation FROM submissions WHERE op=? AND proof=?", (op_id, proof)).fetchone()
            require(attempt)
            if action == "selection":
                require(type(priority) is int and priority in (0, 1, 6, 7))
                require(file_ids and all(type(i) is int and i >= 0 for i in file_ids)
                        and len(set(file_ids)) == len(file_ids))
                if attempt["mutation"]:
                    require(json.loads(attempt["mutation"]) == [sorted(file_ids), priority])
            else:
                require(not file_ids and priority is None)
            require(positive(saved["site"]) == positive(detail["site"]))
            require(all(detail[k] == saved[k] for k in ("action", "instance", "hash")))
            role = next(r for r in binding["roles"].values() if r["instanceKey"] == detail["instance"])
            require(positive(detail["site"]) in role["siteIds"])
            actual = _keys(keys)
            reserved = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (op_id,))}
            hashes = {key for key in reserved if key[0] == "hash"}
            require(aliases(detail["hash"]) <= hashes <= actual <= reserved)
            if action in {"stop", "detach"}:
                require(actual == hashes and type(detail["size"]) is int and detail["size"] == 0
                        and detail["selection"] == [])
            else:
                require(detail == saved and detail["selection"] and positive(saved["size"])
                        and all(positive(n) for _, n in saved["selection"]))
                paths = [canonical(path) for path, _ in detail["selection"]]
                require(len(set(paths)) == len(paths))
                require(sum(positive(n) for _, n in detail["selection"]) == positive(detail["size"]))
                if mode != "read":
                    paths += [p.with_name(p.name + ".!qB") for p in paths]
                scope(binding, role, paths, mode)
                if mode == "read":
                    static_read(binding, role, paths)
                    for path, (_, size) in zip(paths, detail["selection"]):
                        path = Path(host_path(binding, _name(binding, role), str(path)))
                        require(path.is_file() and path.stat().st_size == size)
                        require(not os.path.lexists(path.with_name(path.name + ".!qB")))
                volume = role["dataVolumeId"]
                physical = access_keys(binding, _name(binding, role), paths, missing=mode != "read")
                require(physical <= actual)
                for kind, vol, path in actual - hashes:
                    require(kind in {"inode", "path"} and vol == volume)
                    if kind == "path" and (kind, vol, path) not in physical:
                        require(any(normalized(str(p)) == path or normalized(str(p)).startswith(path + "/")
                                    for p in paths))
            require(db.execute("UPDATE submissions SET consumed_ns=?, generation=?, monotonic_ns=?, paused=? "
                               "WHERE op=? AND proof=? AND consumed_ns IS NULL",
                               (time.time_ns(), _process_generation(), time.monotonic_ns(), paused, op_id, proof)
                               ).rowcount == 1, "操作已提交，需对账")

        # 两份独立打包的调用者共享原锁的核验闭包。只记本次消费的验证值，出锁即失效。
        with authority(self.path.parent, revision, held=True) as (_, verify):
            vars(verify).setdefault("_consumed", set()).add(self._submission_key(op_id, proof))

    def _submission_key(self, op_id, proof):
        return self.identity.st_dev, self.identity.st_ino, op_id, proof

    def _prepare(self, db, op_id, token, detail, target):
        if detail and detail.get("action") and "site" in detail:
            require(set(detail) == {"action", "instance", "hash", "site", "size", "selection"})
            if detail["action"] == "recheck":
                positive(target)
            db.execute("INSERT INTO submissions(op,proof,target) VALUES(?,?,?)", (op_id, self._proof(token), target))

    def reserve(self, op_id, owner, revision, keys, mode, *, detail=None, read_only=False, target_piece_count=None, group=None):
        """一次提交所有引用。只有显式证明不能补下、写入的只读操作可以共享。"""
        require(mode in {"read", "write", "delete"} and (mode != "read" or read_only is True))
        keys = _keys(keys)
        token = secrets.token_hex(24)
        with self._write(revision) as (db, _):
            for entry in self._active(db, keys):
                require(mode == entry["mode"] == "read" and entry["state"] not in {"unknown", "sending"},
                        "资源正在使用")
            db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?)",
                       (text(op_id), text(owner), self._proof(token), positive(revision), mode, "reserved",
                        json.dumps(detail or {}, allow_nan=False)))
            if group is not None:
                first = db.execute("SELECT * FROM operations JOIN continuity USING(op) WHERE op=? AND origin=?",
                                   (group, group)).fetchone()
                require(first and first["confirmed"] and first["owner"] == owner and first["revision"] == revision
                        and first["state"] == "checking" and mode == first["mode"] == "read")
                require(db.execute("SELECT COUNT(*) FROM continuity WHERE origin=?", (group,)).fetchone()[0] == 1)
                require(detail["action"] == "recheck" and json.loads(first["detail"]) == dict(detail, action="add"))
                require(keys == {tuple(r) for r in db.execute(
                    "SELECT kind,volume,value FROM resources WHERE op=?", (group,))})
            db.execute("INSERT INTO continuity VALUES(?,?,1,NULL)", (op_id, group or op_id))
            self._prepare(db, op_id, token, detail, target_piece_count)
            db.executemany("INSERT INTO resources VALUES(?,?,?,?)",
                           [(*item, op_id) for item in sorted(keys)])
        return token

    def transition(self, op_id, token, expected, target, *, owner, revision, evidence=None):
        """发送前先持久化 sending。网络调用在事务结束后进行。"""
        require((expected, target) in {("reserved", "sending"), ("upgraded", "sending"), ("sending", "unknown"),
                                       ("sending", "checking"), ("checking", "unknown")})
        require(evidence is None or (expected, target) == ("sending", "checking"))
        if evidence is not None:
            with authority(self.path.parent, revision, held=True) as (_, verify):
                key = self._submission_key(op_id, self._proof(token))
                require(key in vars(verify).get("_consumed", ()))
                verify._consumed.remove(key)
        with self._write(revision, held=evidence is not None) as (db, binding):
            proof = self._proof(token)
            require(db.execute("UPDATE operations SET state=? WHERE op=? AND token=? AND state=? "
                               "AND owner=? AND revision=?",
                               (target, op_id, proof, expected, owner, revision)).rowcount == 1)
            if evidence is not None:
                attempt = db.execute("SELECT * FROM submissions WHERE op=? AND proof=?", (op_id, proof)).fetchone()
                require(attempt and attempt["consumed_ns"] and attempt["generation"] == _process_generation())
                row = db.execute("SELECT * FROM operations JOIN continuity USING(op) WHERE op=?", (op_id,)).fetchone()
                seal, keys = self._verify(binding, row, evidence, confirming=True)
                self._extend(db, row, keys)
                db.execute("UPDATE continuity SET confirmed=? WHERE op=?", (json.dumps(seal), op_id))
            elif target in {"checking", "unknown"}:
                db.execute("UPDATE continuity SET confirmed=NULL WHERE op=?", (op_id,))
            db.execute("UPDATE continuity SET generation=generation+1 WHERE op=?", (op_id,))

    @staticmethod
    def _verify(binding, row, evidence, *, confirming=False):
        """在原授权坐标验范围，再按宿主还原路径核实体。只保存当前身份，不保存凭证。"""
        detail = json.loads(row["detail"])
        old = json.loads(row["confirmed"]) if row["confirmed"] else None
        require(confirming or old)
        require(all(evidence[k] == detail[k] for k in ("instance", "site", "hash")))
        role, = [r for r in binding["roles"].values() if r["instanceKey"] == detail["instance"]]
        require(positive(evidence["site"]) in role["siteIds"])
        hashes = aliases(*evidence["aliases"])
        require(sorted(k[2] for k in hashes) == evidence["aliases"] and aliases(detail["hash"]) <= hashes)
        identity = dict(instance=detail["instance"], site=detail["site"], hash=detail["hash"],
                        aliases=evidence["aliases"], added_on=positive(evidence["added_on"]))
        if old:
            require(not old.get("absent") and identity == old["identity"])
        if detail["action"] == "detach" and confirming:
            require(old and evidence["absent"] is True and evidence["bothVerified"] is True)
            return dict(old, absent=True), hashes
        transient = (confirming and row["mode"] == "read" and detail["action"] in {"add", "recheck"}
                     and evidence["state"] in {"checkingDL", "checkingUP", "checkingResumeData"})
        require(evidence["moving"] is False and evidence["rechecking"] is transient)
        base = canonical(evidence["save_path"])
        files, paths, projection = evidence["files"], [], []
        require(isinstance(files, Sequence) and files)
        for index, item in enumerate(files):
            name = text(item["name"])
            require(type(item["index"]) is int and item["index"] == index and not Path(name).is_absolute()
                    and str(Path(name)) == name and not name.casefold().endswith(".!qb"))
            require(type(item["priority"]) is int and item["priority"] in (0, 1, 6, 7))
            require(type(item["progress"]) in (int, float) and 0 <= item["progress"] <= 1)
            path = canonical(str(base / name))
            paths.append(path)
            projection.append([index, str(path), positive(item["size"]), item["priority"]])
        selected = sorted(r[1:3] for r in projection if r[3])
        require(selected and selected == detail["selection"] and sum(n for _, n in selected) == detail["size"])
        require(len({normalized(str(p)) for p in paths}) == len(files))
        remaining = evidence["remaining"]
        require(type(remaining) is int and 0 <= remaining <= detail["size"])
        state = evidence["state"]
        complete = state in {"stoppedUP", "pausedUP", "stalledUP", "queuedUP", "uploading", "forcedUP"}
        require(complete or transient or state in {"downloading", "stalledDL", "queuedDL", "forcedDL", "pausedDL", "stoppedDL"})
        require(type(evidence["pending_write"]) is bool)
        if complete:
            require(not remaining and not evidence["pending_write"] and all(
                f["progress"] == 1 for f in files if f["priority"]))
        elif not (confirming and row["mode"] == "read" and detail["action"] in {"add", "recheck"}):
            require(remaining > 0)
        static = old["static"] if old else row["mode"] == "read"
        if static:
            require(len(selected) == len(paths) and not evidence["pending_write"])
            static_read(binding, role, paths)
        else:
            require(complete or evidence["pending_write"] or state in {"pausedDL", "stoppedDL"})
            scope(binding, role, paths + [p.with_name(p.name + ".!qB") for p in paths], "write")
        name = _name(binding, role)
        proof = binding["backends"][role["backendProofRef"]]
        # 部署、原映射、视图、卷、作用域与文件索引均绑定到已确认的这次操作。
        layout = dict(role=name, endpoint=role["endpointRef"], lookup=role["lookupName"],
                      config=role["configVolumeId"], volume=role["dataVolumeId"], root=role["containerRoot"],
                      deployment=proof["deploymentRef"], backend=role["backendProofRef"],
                      projection=role["hostProjectionRef"], save=str(base), files=projection)
        layout["ranges"] = []
        for path in paths:
            ranges = [entry for entry in binding["scopes"] if entry["backendProofRef"] == role["backendProofRef"]
                      and path.is_relative_to(canonical(entry["root"]))]
            mount = [entry for entry in proof["mountEvidence"] if path.is_relative_to(canonical(entry["root"]))]
            layout["ranges"].append([max(table, key=lambda entry: len(Path(entry["root"]).parts))
                                     for table in (ranges, mount)])
        entities = []
        for path, item in zip(paths, files):
            real = Path(host_path(binding, name, str(path)))
            temp = real.with_name(real.name + ".!qB")
            require(not (real.exists() and os.path.lexists(temp)))
            chosen = real if real.exists() else temp
            require(not chosen.is_symlink())
            if static or (complete and item["priority"]):
                require(real.is_file() and not os.path.lexists(temp) and real.stat().st_size == item["size"])
            if chosen.exists():
                info = chosen.stat()
                require(chosen.is_file() and info.st_nlink == 1 and info.st_size <= item["size"])
                entities.append([str(real), info.st_dev, info.st_ino])
            else:
                require(not item["progress"])
                entities.append([str(real), None, None])
        if old:
            require(layout == old["layout"])
            for previous, current in zip(old["entities"], entities):
                require(previous == current or (previous[1] is None and current[0] == previous[0]))
        actual = _keys(evidence["keys"])
        targets = paths if static else paths + [p.with_name(p.name + ".!qB") for p in paths]
        physical = access_keys(binding, name, targets, missing=not static)
        require(physical | hashes <= actual)
        require({key for key in actual if key[0] == "hash"} == hashes)
        return dict(identity=identity, static=static, layout=layout, entities=entities, complete=complete), physical | hashes

    def _extend(self, db, row, keys):
        held = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (row["op"],))}
        require({k for k in keys if k[0] != "inode"} <= held)
        require({k for k in held if k[0] == "hash"} == {k for k in keys if k[0] == "hash"})
        for other in self._active(db, held | keys):
            require(other["op"] == row["op"] or (row["mode"] == other["mode"] == "read"
                    and other["state"] not in {"unknown", "sending"}))
        db.executemany("INSERT OR IGNORE INTO resources VALUES(?,?,?,?)", [(*k, row["op"]) for k in keys])

    def resume(self, op_id, *, owner, revision, expected, evidence, detail=None, mode=None):
        """仅续用明确成功的原组。先重读当前证据，短事务比较完整组及交集，原子轮换。"""
        require((detail is None) == (mode is None) and isinstance(expected, list) and expected)
        previous = {item["op"]: item for item in expected}
        require(len(previous) == len(expected) and op_id in previous)
        group = previous[op_id]["group"]
        with self._write(revision, held=True) as (db, binding):
            members = {r[0] for r in db.execute("SELECT op FROM continuity WHERE origin=?", (group,))}
            require(members == set(previous) and group in members)
            if owner.startswith("iyuu:"):
                require(len(members) == 2 and detail is None and all(
                    x["mode"] == "read" and x["state"] == "seeding" for x in expected))
            require(len({r["revision"] for r in expected}) == 1)
            require(all(r["confirmed"] is True for r in expected))
            rows = []
            for op in sorted(members):
                row = db.execute("SELECT * FROM operations JOIN continuity USING(op) WHERE op=?", (op,)).fetchone()
                snap = previous[op]
                require(row and row["owner"] == owner and row["confirmed"] and row["state"] in {"checking", "seeding"})
                require(all(row[k] == snap[k] for k in ("op", "owner", "revision", "mode", "state", "generation")))
                require(row["origin"] == snap["group"] and json.loads(row["detail"]) == snap["detail"])
                held = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (op,))}
                require(held == snap["keys"])
                if owner.startswith("brushflow:"):
                    require(self._proof(evidence["receipt"], reconcile=True) == row["token"])
                else:
                    require(not any(k[0] == "slot" for k in held))
                require(row["mode"] == "write" or row["state"] == "seeding")
                seal, keys = self._verify(binding, row, evidence)
                require({k for k in held if k[0] == "inode"} <= keys)
                self._extend(db, row, keys)
                rows.append((row, seal, keys))
            state = evidence["state"]
            for row, seal, keys in rows:
                op = row["op"]
                active = detail is not None and op == op_id
                original = json.loads(row["detail"])
                complete = seal["complete"]
                require(complete or row["mode"] == "write")
                target, access = ("seeding", "read") if complete else ("checking", "write")
                if active:
                    action = detail["action"]
                    require(action in {"start", "force_start", "stop", "detach"})
                    if action in {"stop", "detach"}:
                        require(mode == "read" and detail == dict(original, action=action, selection=[], size=0))
                        access = row["mode"]
                    else:
                        require(state in {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"})
                        require(detail == dict(original, action=action))
                        require(mode == ("read" if seal["static"] else "write"))
                        access = mode
                        if access == "write":
                            require(all(o["op"] == op for o in self._active(db, previous[op]["keys"] | keys)))
                    original["action"] = action
                    target = "upgraded"
                fresh = secrets.token_hex(24)
                if active:
                    self._prepare(db, op, fresh, original, None)
                if owner.startswith("brushflow:"):
                    db.execute("DELETE FROM resources WHERE op=? AND kind='slot'", (op,))
                if op == op_id:
                    result = fresh if active else self.receipt(fresh)
                require(db.execute("UPDATE continuity SET generation=generation+1,confirmed=? "
                                   "WHERE op=? AND generation=?", (json.dumps(seal), op, row["generation"])).rowcount == 1)
                db.execute("UPDATE operations SET token=?,revision=?,state=?,mode=?,detail=? WHERE op=?",
                           (self._proof(fresh), revision, target, access, json.dumps(original), op))
            return result

    @staticmethod
    def _complete(db, row, evidence, binding, keys):
        """完成时逐文件验证选集、实体及状态，调用方必须提供本次实际下载器快照。"""
        detail = json.loads(row["detail"])
        require(row["mode"] != "delete" and evidence["instance"] == detail["instance"]
                and evidence["hash"] == detail["hash"] and aliases(detail["hash"]) <= keys)
        require(type(evidence["remaining"]) is int and evidence["remaining"] == 0
                and all(evidence[field] is False for field in ("moving", "rechecking", "pending_write")))
        role = next(r for r in binding["roles"].values() if r["instanceKey"] == detail["instance"])
        files = evidence["selection"]
        require(files and files == detail["selection"])
        require(sum(positive(size) for _, size in files) == positive(detail["size"]))
        paths = [canonical(path) for path, _ in files]
        require(len(set(paths)) == len(files))
        if detail.get("action") == "recheck":
            # 验块完成需要整包分片及完整选集。跳选、等长坏块和临时文件均不能证明可启动。
            attempt = db.execute("SELECT * FROM submissions WHERE op=? AND proof=?",
                                 (row["op"], row["token"])).fetchone()
            require(attempt and attempt["consumed_ns"] and attempt["target"] == positive(evidence["piece_count"]))
            now = time.time_ns()
            elapsed = time.monotonic_ns() - attempt["monotonic_ns"]
            require(attempt["generation"] == _process_generation() and elapsed >= 0
                    and abs(now - attempt["consumed_ns"] - elapsed) < 1_000_000_000)
            require(evidence["state"] in {"stoppedUP", "pausedUP"} and
                    attempt["consumed_ns"] < positive(evidence["checking_ns"]) < positive(evidence["stopped_ns"])
                    < positive(evidence["confirmed_ns"]) <= now and now - evidence["confirmed_ns"] <= 300_000_000_000)
            piece_size = positive(evidence["piece_size"])
            require((detail["size"] + piece_size - 1) // piece_size == attempt["target"]
                    and positive(evidence["pieces_have"]) == attempt["target"])
            states = evidence.get("piece_states")
            for sequence in (states, evidence["files"]):
                require(isinstance(sequence, Sequence) and not isinstance(sequence, (str, bytes, bytearray, memoryview)))
            require(states and len(states) == positive(evidence["piece_count"])
                    and all(type(state) is int and state == 2 for state in states))
            base = canonical(evidence["save_path"])
            checked, indices = [], set()
            for item in evidence["files"]:
                require(isinstance(item, Mapping) and type(item["index"]) is int and item["index"] >= 0
                        and item["index"] not in indices)
                indices.add(item["index"])
                name = text(item["name"])
                require(str(Path(name)) == name and not Path(name).is_absolute() and positive(item["priority"])
                        and type(item["progress"]) in (int, float) and item["progress"] == 1)
                path = canonical(str(base / name))
                real = Path(host_path(binding, _name(binding, role), str(path)))
                require(not os.path.lexists(real.with_name(real.name + ".!qB")))
                checked.append([str(path), positive(item["size"])])
            require(sorted(checked) == files and indices == set(range(len(files))))
        expected = access_keys(binding, _name(binding, role), paths)
        require(expected <= keys)
        for path, (_, size) in zip(paths, files):
            info = Path(host_path(binding, _name(binding, role), str(path))).stat()
            require(info.st_size == size and info.st_nlink == 1)

    def continue_paused(self, op_id, token, *, owner, revision, keys, detail, evidence,
                        file_ids=(), priority=None):
        """续用已明确成功的暂停新增或选集操作。每次变更须有新回读，不能从未知结果续用。"""
        keys = _keys(keys)
        with self._write(revision, held=True) as (db, binding):
            proof = self._proof(token)
            row = db.execute("SELECT * FROM operations WHERE op=? AND token=?", (op_id, proof)).fetchone()
            require(row and row["owner"] == owner and row["revision"] == revision and
                    row["mode"] == "write" and row["state"] == "checking")
            prev = json.loads(row["detail"])
            sent = db.execute("SELECT * FROM submissions WHERE op=? AND proof=?", (op_id, proof)).fetchone()
            require(sent and sent["consumed_ns"] and sent["generation"] == _process_generation())
            require((prev["action"] == "add" and sent["paused"] == 1) or
                    (prev["action"] == "selection" and sent["projection"]))
            require(evidence["verified"] is True and evidence["success"] is True and
                    evidence["state"] in {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"} and
                    all(evidence[k] is False for k in ("moving", "rechecking", "pending_write")))
            now = time.time_ns()
            require(sent["consumed_ns"] < positive(evidence["stopped_ns"]) < positive(evidence["confirmed_ns"])
                    <= now and now - evidence["confirmed_ns"] <= 300_000_000_000)
            require(abs(now - sent["consumed_ns"] - (time.monotonic_ns() - sent["monotonic_ns"])) < 1_000_000_000)
            require(all(prev[k] == detail[k] == evidence[k] for k in ("instance", "hash", "site")))
            role = next(r for r in binding["roles"].values() if r["instanceKey"] == prev["instance"])
            require(positive(prev["site"]) in role["siteIds"] and positive(evidence["site"]) == positive(detail["site"]))
            base = canonical(evidence["save_path"])
            projection = []
            for item in evidence["files"]:
                name = text(item["name"])
                require(not Path(name).is_absolute() and str(Path(name)) == name and
                        type(item["index"]) is int and type(item["priority"]) is int and
                        item["priority"] in (0, 1, 6, 7) and type(item["progress"]) in (float, int)
                        and 0 <= item["progress"] <= 1)
                projection.append([item["index"], str(canonical(str(base / name))), positive(item["size"]), item["priority"]])
            projection.sort()
            require(projection and [r[0] for r in projection] == list(range(len(projection))))
            require(len({r[1] for r in projection}) == len(projection))
            if prev["action"] == "add":
                require(sorted(r[1:3] for r in projection) == prev["selection"] and all(r[3] for r in projection))
            else:
                require(projection == json.loads(sent["projection"]))
            mutation = None
            if detail["action"] == "selection":
                require(type(priority) is int and priority in (0, 1, 6, 7) and file_ids)
                require(all(type(i) is int and 0 <= i < len(projection) for i in file_ids))
                require(len(set(file_ids)) == len(file_ids))
                selected = [projection[i] for i in file_ids]
                for r in selected:
                    r[3] = priority
                mutation = json.dumps([sorted(file_ids), priority])
            else:
                require(detail["action"] in {"start", "force_start"} and not file_ids and priority is None)
                selected = [r for r in projection if r[3]]
            require(selected and sorted(r[1:3] for r in selected) == detail["selection"]
                    and positive(detail["size"]) == sum(r[2] for r in selected))
            paths = [Path(r[1]) for r in selected]
            paths += [p.with_name(p.name + ".!qB") for p in paths]
            scope(binding, role, paths, "write")
            held = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (op_id,))}
            needed = access_keys(binding, _name(binding, role), paths, missing=True)
            require(needed | aliases(prev["hash"]) <= keys)
            require({k for k in keys if k[0] != "inode"} <= held)
            require(all(r["op"] == op_id for r in self._active(db, held | keys)))
            new = secrets.token_hex(24)
            self._prepare(db, op_id, new, detail, None)
            db.execute("UPDATE submissions SET projection=?,mutation=? WHERE op=? AND proof=?",
                       (json.dumps(projection), mutation, op_id, self._proof(new)))
            db.executemany("INSERT OR IGNORE INTO resources VALUES(?,?,?,?)",
                           [(*key, op_id) for key in sorted(keys)])
            db.execute("UPDATE continuity SET generation=generation+1 WHERE op=?", (op_id,))
            db.execute("UPDATE operations SET state='upgraded',token=?,detail=? WHERE op=?",
                       (self._proof(new), json.dumps(detail, allow_nan=False), op_id))
        return new

    def upgrade(self, op_id, token, owner, revision, keys, mode, *, detail=None, target_piece_count=None):
        """在原引用上原子扩展范围、复用或升级。冲突不变更任何键或令牌。"""
        require(mode in {"read", "write", "delete"})
        keys = _keys(keys)
        with self._write(revision) as (db, binding):
            row = db.execute("SELECT * FROM operations WHERE op=?", (op_id,)).fetchone()
            require(row and row["owner"] == owner and row["token"] == self._proof(token) and row["revision"] == revision
                    and row["state"] == "seeding" and row["mode"] == "read")
            previous = json.loads(row["detail"])
            if detail is not None:
                require(detail["instance"] == previous["instance"] and detail["hash"] == previous["hash"]
                        and detail.get("site") == previous.get("site"))
                if detail.get("action") in {"stop", "detach"}:
                    require(mode == "read" and detail["selection"] == [] and detail["size"] == 0)
                    detail = dict(previous, action=detail["action"])
                role = next(r for r in binding["roles"].values() if r["instanceKey"] == detail["instance"])
                paths = [canonical(path) for path, _ in detail["selection"]]
                if mode != "write":
                    require(detail["selection"] == previous["selection"] and detail["size"] == previous["size"])
                if detail.get("action") not in {"stop", "detach"}:
                    require(access_keys(binding, _name(binding, role), paths, missing=True) <= keys)
            held = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (op_id,))}
            for other in self._active(db, keys | held):
                require(other["op"] == op_id or (mode == other["mode"] == "read"
                        and other["state"] not in {"unknown", "sending"}))
            new = secrets.token_hex(24)
            self._prepare(db, op_id, new, detail or previous, target_piece_count)
            db.executemany("INSERT OR IGNORE INTO resources VALUES(?,?,?,?)",
                           [(*key, op_id) for key in sorted(keys)])
            db.execute("UPDATE continuity SET generation=generation+1 WHERE op=?", (op_id,))
            db.execute("UPDATE operations SET state='upgraded',mode=?,token=?,detail=? WHERE op=?",
                       (mode, self._proof(new), json.dumps(detail or previous, allow_nan=False), op_id))
        return new

    def reconcile(self, op_id, evidence):
        """按原操作、实例、哈希及当前文件集核对。只增加保护，保留所有原别名。"""
        with self._write(evidence["revision"]) as (db, binding):
            row = db.execute("SELECT * FROM operations WHERE op=?", (op_id,)).fetchone()
            require(row and row["state"] in {"checking", "seeding"})
            if row["owner"].startswith("brushflow:"):
                require(db.execute("SELECT confirmed FROM continuity WHERE op=?", (op_id,)).fetchone()[0])
            require(self._proof(evidence["token"], reconcile=True) == row["token"] and evidence["owner"] == row["owner"]
                    and positive(evidence["revision"]) == row["revision"] and evidence["verified"] is True)
            keys = _keys(evidence["keys"])
            held = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (op_id,))}
            require({k for k in held if k[0] in {"path", "hash", "inode"}} <= keys)
            require(not any(k[0] == "slot" for k in keys))
            require(any(k[0] != "slot" for k in held))
            for other in self._active(db, keys):
                require(other["op"] == op_id or (row["mode"] == other["mode"] == "read"
                        and other["state"] not in {"unknown", "sending"}))
            db.executemany("INSERT OR IGNORE INTO resources VALUES(?,?,?,?)",
                           [(*key, op_id) for key in sorted(keys)])
            db.execute("UPDATE continuity SET generation=generation+1 WHERE op=?", (op_id,))
            db.execute("DELETE FROM resources WHERE op=? AND kind='slot'", (op_id,))
            if evidence["complete"] is True:
                self._complete(db, row, evidence, binding, keys)
                token = evidence["token"]
                if row["mode"] == "write":
                    fresh = secrets.token_hex(24)
                    token = self.receipt(fresh) if token.startswith("receipt:") else fresh
                db.execute("UPDATE operations SET state='seeding', mode='read', token=? WHERE op=?", (self._proof(token, reconcile=True), op_id))
                return token
            else:
                require(evidence["complete"] is False and row["state"] != "seeding")
                db.execute("UPDATE operations SET state='checking' WHERE op=?", (op_id,))
                return evidence["token"]

    def release(self, op_id, token, evidence):
        """未发请求或双端已对账且无义务时，仅释放自身引用，保留操作号墓碑。"""
        with self._write(evidence["revision"]) as (db, _):
            row = db.execute("SELECT * FROM operations WHERE op=? AND token=?", (op_id, self._proof(token))).fetchone()
            require(row and row["state"] in ACTIVE and evidence["owner"] == row["owner"]
                    and positive(evidence["revision"]) == row["revision"])
            require((row["state"] == "reserved" and evidence.get("unsent") is True)
                    or (evidence.get("absent") is True and evidence.get("resolved") is True
                        and evidence.get("bothVerified") is True and evidence.get("settled") is True))
            db.execute("DELETE FROM resources WHERE op=?", (op_id,))
            db.execute("UPDATE operations SET state='released' WHERE op=?", (op_id,))
