"""跨进程文件引用协议 v1。仅使用本地 SQLite，发布锁和数据库写事务不嵌套。"""
import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

from .binding import authority, canonical, normalized, positive, require, text

VERSION = 1
PENDING = {"upgraded", "reserved", "sending", "unknown", "checking"}
ACTIVE = PENDING | {"seeding"}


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
                CREATE TABLE instances (key TEXT PRIMARY KEY, role TEXT, volume TEXT);
                CREATE TABLE operations (
                    op TEXT PRIMARY KEY, owner TEXT NOT NULL, token TEXT NOT NULL,
                    revision INTEGER NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE TABLE resources (
                    kind TEXT NOT NULL, volume TEXT NOT NULL, value TEXT NOT NULL, op TEXT NOT NULL,
                    PRIMARY KEY (kind, volume, value, op), FOREIGN KEY(op) REFERENCES operations(op)
                );
                CREATE INDEX by_op ON resources(op);
                PRAGMA user_version=1;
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
            require(db.execute("PRAGMA user_version").fetchone()[0] == VERSION)
            yield db
            require(os.path.samestat(self.identity, self.path.lstat()))
            db.commit()
        finally:
            db.close()

    @contextmanager
    def _write(self, revision):
        """所有变更在当前发布版本下提交。旧进程不能靠缓存的 seen 或令牌继续写。"""
        with self._transaction() as db:
            last = db.execute("SELECT revision,digest FROM seen WHERE singleton=1").fetchone()
            require(last and last[0] == positive(revision))
        with authority(self.path.parent, revision, tuple(last)) as (binding, recheck):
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
                known = db.execute("SELECT role,volume FROM instances WHERE key=?", (key,)).fetchone()
                require(not known or tuple(known) == (name, volume))
                if not readonly and not known:
                    db.execute("INSERT INTO instances VALUES(?,?,?)", (key, name, volume))
            if not readonly and (not last or rev > last[0]):
                db.execute("INSERT OR REPLACE INTO seen VALUES(1,?,?)", (rev, digest))
            recheck()
        return rev, digest

    @staticmethod
    def _active(db, keys):
        rows = []
        for row in db.execute("SELECT op, owner, revision, mode, state, detail FROM operations WHERE state!='released'"):
            entry = dict(row)
            require(entry["state"] in ACTIVE)
            entry["detail"] = json.loads(entry["detail"])
            held = _keys(tuple(r) for r in db.execute(
                "SELECT kind,volume,value FROM resources WHERE op=?", (entry["op"],)))
            if keys is None or intersects(keys, held):
                rows.append(dict(entry, keys=held))
        return rows

    def inspect(self, keys=None):
        """不返回操作令牌。未提供键时用于核对全局在途及额度。"""
        with self._transaction() as db:
            return self._active(db, None if keys is None else _keys(keys))

    def reserve(self, op_id, owner, revision, keys, mode, *, detail=None, read_only=False):
        """一次提交所有引用。只有显式证明不能补下、写入的只读操作可以共享。"""
        require(mode in {"read", "write", "delete"} and (mode != "read" or read_only is True))
        keys = _keys(keys)
        token = secrets.token_hex(24)
        with self._write(revision) as (db, _):
            for entry in self._active(db, keys):
                require(mode == entry["mode"] == "read" and entry["state"] not in {"unknown", "sending"},
                        "资源正在使用")
            db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?)",
                       (text(op_id), text(owner), token, positive(revision), mode, "reserved",
                        json.dumps(detail or {}, allow_nan=False)))
            db.executemany("INSERT INTO resources VALUES(?,?,?,?)",
                           [(*item, op_id) for item in sorted(keys)])
        return token

    def transition(self, op_id, token, expected, target, *, owner, revision):
        """发送前先持久化 sending。网络调用在事务结束后进行。"""
        require((expected, target) in {("reserved", "sending"), ("upgraded", "sending"), ("sending", "unknown"),
                                       ("sending", "checking"), ("checking", "unknown")})
        with self._write(revision) as (db, _):
            require(db.execute("UPDATE operations SET state=? WHERE op=? AND token=? AND state=? "
                               "AND owner=? AND revision=?",
                               (target, op_id, token, expected, owner, revision)).rowcount == 1)

    @staticmethod
    def _complete(row, evidence, binding, keys):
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
        expected = resources(role["dataVolumeId"], role["containerRoot"], paths)
        require(expected <= keys)
        for path, (_, size) in zip(paths, files):
            info = path.stat()
            require(info.st_size == size and info.st_nlink == 1)

    def upgrade(self, op_id, token, owner, revision, keys, mode, *, detail=None):
        """在原引用上原子扩展范围、复用或升级。冲突不变更任何键或令牌。"""
        require(mode in {"read", "write", "delete"})
        keys = _keys(keys)
        with self._write(revision) as (db, binding):
            row = db.execute("SELECT * FROM operations WHERE op=?", (op_id,)).fetchone()
            require(row and row["owner"] == owner and row["token"] == token and row["revision"] == revision
                    and row["state"] == "seeding" and row["mode"] == "read")
            previous = json.loads(row["detail"])
            if detail is not None:
                require(detail["instance"] == previous["instance"] and detail["hash"] == previous["hash"])
                role = next(r for r in binding["roles"].values() if r["instanceKey"] == detail["instance"])
                paths = [canonical(path) for path, _ in detail["selection"]]
                require(mode == "write" and resources(role["dataVolumeId"], role["containerRoot"],
                        paths, missing=True) <= keys)
            held = {tuple(r) for r in db.execute("SELECT kind,volume,value FROM resources WHERE op=?", (op_id,))}
            for other in self._active(db, keys | held):
                require(other["op"] == op_id or (mode == other["mode"] == "read"
                        and other["state"] not in {"unknown", "sending"}))
            new = secrets.token_hex(24)
            db.executemany("INSERT OR IGNORE INTO resources VALUES(?,?,?,?)",
                           [(*key, op_id) for key in sorted(keys)])
            db.execute("UPDATE operations SET state='upgraded',mode=?,token=?,detail=? WHERE op=?",
                       (mode, new, json.dumps(detail or previous, allow_nan=False), op_id))
        return new

    def reconcile(self, op_id, evidence):
        """按原操作、实例、哈希及当前文件集核对。只增加保护，保留所有原别名。"""
        with self._write(evidence["revision"]) as (db, binding):
            row = db.execute("SELECT * FROM operations WHERE op=?", (op_id,)).fetchone()
            require(row and row["state"] in {"sending", "unknown", "checking", "seeding"})
            require(evidence["token"] == row["token"] and evidence["owner"] == row["owner"]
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
            db.execute("DELETE FROM resources WHERE op=? AND kind='slot'", (op_id,))
            if evidence["complete"] is True:
                self._complete(row, evidence, binding, keys)
                token = secrets.token_hex(24) if row["mode"] == "write" else row["token"]
                db.execute("UPDATE operations SET state='seeding', mode='read', token=? WHERE op=?", (token, op_id))
                return token
            else:
                require(evidence["complete"] is False and row["state"] != "seeding")
                db.execute("UPDATE operations SET state='checking' WHERE op=?", (op_id,))
                return row["token"]

    def release(self, op_id, token, evidence):
        """未发请求或双端已对账且无义务时，仅释放自身引用，保留操作号墓碑。"""
        with self._write(evidence["revision"]) as (db, _):
            row = db.execute("SELECT * FROM operations WHERE op=? AND token=?", (op_id, token)).fetchone()
            require(row and row["state"] in ACTIVE and evidence["owner"] == row["owner"]
                    and positive(evidence["revision"]) == row["revision"])
            require((row["state"] == "reserved" and evidence.get("unsent") is True)
                    or (evidence.get("absent") is True and evidence.get("resolved") is True
                        and evidence.get("bothVerified") is True and evidence.get("settled") is True))
            db.execute("DELETE FROM resources WHERE op=?", (op_id,))
            db.execute("UPDATE operations SET state='released' WHERE op=?", (op_id,))
