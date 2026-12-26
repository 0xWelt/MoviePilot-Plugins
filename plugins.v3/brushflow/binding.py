"""双端绑定 v1。消费者不创建文件、不缓存授权、不构造或重连客户端。"""
import hashlib
import ipaddress
import re
import json
import os
import stat
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


class Blocked(Exception):
    """只有固定的脱敏原因可以离开校验边界。"""


def require(condition, reason="绑定或证据不完整"):
    if not condition:
        raise Blocked(reason)


def text(value):
    require(isinstance(value, str) and value and value == value.strip() and value.isprintable())
    return value


def positive(value):
    require(type(value) is int and value > 0)
    return value


def canonical(value):
    path = Path(text(value))
    require(path.is_absolute() and len(path.parts) > 1 and path.anchor == "/"
            and str(path) == value and ".." not in path.parts and "\\" not in value)
    return path


def normalized(value):
    return unicodedata.normalize("NFKC", text(value)).casefold()


def _unique(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result)
        result[name] = value
    return result


def _open(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_document(path):
    with _open(path) as stream:
        raw = stream.read(1024 * 1024 + 1)
        require(len(raw) <= 1024 * 1024)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=lambda _: require(False))
        require(isinstance(data, dict))
        return data, hashlib.sha256(raw).hexdigest()


def _maps(role):
    pairs = role["pathMap"]
    require(isinstance(pairs, list) and pairs)
    roots = []
    for item in pairs:
        root = canonical(item["hostRoot"])
        require(root == canonical(item["clientRoot"]))
        require(not any(root.is_relative_to(other) or other.is_relative_to(root) for other in roots))
        roots.append(root)
    require(canonical(role["containerRoot"]) in roots)
    return [(str(root), str(root)) for root in roots]


def validate(data, now):
    """严格拒绝布尔冒充数字、重叠站点、复用配置卷和不确定的映射。"""
    require(positive(data["schemaVersion"]) == 1)
    positive(data["revision"])
    require(type(data["validFrom"]) is int and 0 <= data["validFrom"] <= now < positive(data["expiresAt"]))
    require(data["revoked"] is False and data["routingEnabled"] is True and data["verified"] is True)
    roles = data["roles"]
    require(isinstance(roles, dict) and set(roles) == {"primary", "dedicated"})
    require(isinstance(data["backends"], dict) and isinstance(data["scopes"], list))
    require(set(data["backends"]) == {r["backendProofRef"] for r in roles.values()})
    for entry in data["scopes"]:
        require(entry["backendProofRef"] in data["backends"] and entry["mode"] in {"exclusive", "coordinated"})
        require(set(entry) == {"backendProofRef", "root", "mode", "ops"})
        ops = entry["ops"]
        require(isinstance(ops, list) and ops and len(set(ops)) == len(ops)
                and set(ops) <= {"read", "write", "delete"})
        canonical(entry["root"])
    sites = set()
    for name, role in roles.items():
        require(role["verified"] is True and type(role["includeUtp"]) is bool)
        for field in ("instanceKey", "configVolumeId", "dataVolumeId", "lookupName",
                      "endpointRef", "hostProjectionRef", "backendProofRef"):
            text(role[field])
        proof = data["backends"][role["backendProofRef"]]
        require(proof["role"] == name and all(proof[k] == role[k] for k in
                ("instanceKey", "endpointRef", "configVolumeId", "dataVolumeId", "containerRoot")))
        positive(role["limitRevision"])
        require(type(role["uploadLimitBps"]) is int and role["uploadLimitBps"] >= 0)
        if name == "dedicated":
            require(role["includeUtp"] and role["uploadLimitBps"] > 0)
        require(isinstance(role["siteIds"], list))
        for site in role["siteIds"]:
            require(positive(site) not in sites)
            sites.add(site)
        require(re.fullmatch("[a-f0-9]{64}", role["endpointRef"]))
        require(projection(role["lookupName"], role["endpointRef"], _maps(role)) == role["hostProjectionRef"])
        for entry in data["scopes"]:
            if entry["backendProofRef"] == role["backendProofRef"]:
                require(canonical(entry["root"]).is_relative_to(canonical(role["containerRoot"])))
    a, b = roles.values()
    for field in ("instanceKey", "lookupName", "endpointRef", "configVolumeId", "backendProofRef"):
        require(normalized(a[field]) != normalized(b[field]))
    require(a["dataVolumeId"] == b["dataVolumeId"] and a["containerRoot"] == b["containerRoot"])


def load_binding(root, expected=None):
    data, digest = read_document(root / "binding.json")
    watermark, _ = read_document(root / "watermark.json")
    require(set(watermark) == {"revision", "bindingSha256"})
    require(positive(watermark["revision"]) == data["revision"] and watermark["bindingSha256"] == digest)
    validate(data, time.time())
    require(expected is None or data["revision"] == positive(expected), "绑定版本已变化")
    return data, digest


@contextmanager
def authority(root, expected=None, seen=None):
    """短时共享锁贯穿最终复核与同步提交。锁竞争立即跳过，锁文件不能被替换。"""
    try:
        import fcntl
        require(root.resolve(strict=True) == root)
        path = root / "binding.lock"
        with _open(path) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            def current():
                require(os.path.samestat(os.fstat(lock.fileno()), path.lstat()))
                return load_binding(root, expected)
            data, digest = current()
            if seen is not None:
                require(seen == (data["revision"], digest), "绑定版本或摘要不一致")

            def recheck():
                require(current()[1] == digest, "绑定版本已变化")

            yield data, recheck
            recheck()
    except Blocked:
        raise
    except Exception:
        raise Blocked("双端核验失败") from None


def digest(values):
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(unicodedata.normalize("NFC", payload).encode()).hexdigest()


def projection(name, ref, mappings):
    return digest(["host-v1", name, "qbittorrent", True, ref, sorted(mappings)])


def endpoint(host, port=None):
    """仅将规范化的无凭据端点参与摘要。"""
    require(not any(c in text(host) for c in ("?", "#", "\\", "%", "@", " ")))
    url = urlsplit(host)
    require(url.scheme in {"http", "https"} and url.hostname and not url.netloc.endswith(":")
            and "//" not in url.path and not {".", ".."}.intersection(url.path.split("/")))
    if port not in (None, ""):
        require(str(port).isascii() and str(port).isdigit() and (url.port is None or int(port) == url.port))
    require(url.port != 0 and port != 0)
    number = int(port or url.port or (443 if url.scheme == "https" else 80))
    require(0 < number <= 65535)
    name = url.hostname.removesuffix(".")
    require(name.isascii() and len(name) <= 253)
    try:
        name = ipaddress.ip_address(name).compressed
    except ValueError:
        require(not re.fullmatch("[0-9.]+", name) and all(
            re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in name.split(".")))
    return url.scheme, name, number, url.path.rstrip("/") or "/"


def endpoint_ref(address):
    return digest(["endpoint-v1", "qbittorrent", *address])


def clients(binding, rows, services):
    """折叠前检查全部名称和端点，再交叉核实运行连接及独立部署证明。"""
    require(isinstance(rows, list))
    names, addresses, projected = set(), set(), {}
    for row in rows:
        name = text(row["name"])
        require(normalized(name) not in names and type(row["enabled"]) is bool)
        names.add(normalized(name))
        kind = text(row["type"])
        cfg = row["config"]
        require(isinstance(cfg, dict))
        if kind != "qbittorrent" and "host" not in cfg:
            continue
        address = endpoint(cfg["host"], cfg.get("port"))
        require(address[1:] not in addresses)
        addresses.add(address[1:])
        if kind == "qbittorrent" and row["enabled"]:
            projected[name] = address, row.get("path_mapping", [])
    active = list(services)
    result = {}
    for role in binding["roles"].values():
        name = role["lookupName"]
        address, mapping = projected[name]
        require(isinstance(mapping, list) and all(isinstance(p, (tuple, list)) for p in mapping))
        # 空映射仅接受发布者已独立核验的显式恒等根。
        mapped = [tuple(p) for p in mapping] or _maps(role)
        require(sorted(mapped) == sorted(_maps(role)))
        require(endpoint_ref(address) == role["endpointRef"])
        require(projection(name, endpoint_ref(address), mapped) == role["hostProjectionRef"])
        matches = [s for s in active if s.name == name]
        require(len(matches) == 1 and matches[0].type == "qbittorrent")
        service = matches[0]
        qb = service.instance
        require(qb is not None and qb.qbc is not None and qb.is_inactive() is False)
        require(endpoint(qb._host, qb._port) == address == endpoint(qb.qbc.host, qb.qbc.port))
        require(qb._category is False)
        prefs = qb.qbc.app_preferences()
        require(prefs.get("temp_path_enabled") is False and prefs.get("auto_tmm_enabled") is False
                and prefs.get("torrent_content_layout") == "Original")
        if role["includeUtp"]:
            require(prefs.get("limit_utp_rate") is True)
        cap = qb.qbc.transfer_upload_limit()
        require(type(cap) is int and cap == role["uploadLimitBps"])
        result[role["instanceKey"]] = service
    return result


def route(binding, task, operation="write"):
    """只解析已由发布方授权且任务显式固定的目标。"""
    for role in binding["roles"].values():
        if role["instanceKey"] == task.instance_key:
            require(task.downloader == role["lookupName"] and task.site_id in role["siteIds"])
            path = canonical(task.save_path)
            require(path.is_relative_to(canonical(role["containerRoot"])))
            require(path.resolve(strict=True) == path and path.is_dir())
            require(os.access(path, os.R_OK | os.X_OK | (0 if operation == "read" else os.W_OK)))
            scope(binding, role, [path], operation, recursive=False)
            return role
    raise Blocked("任务未绑定已核验实例")


def ownership(record, snapshots, torrent_hash):
    """返回原归属或待人工补认的唯一候选。旧记录绝不按新路由重新分配。"""
    matches = [key for key, rows in snapshots.items() if torrent_hash in rows]
    if len(snapshots) != 2 or len(matches) != 1:
        return "frozen", None
    if "instance_key" not in record:
        return "candidate", matches[0]
    if record["instance_key"] != matches[0] or record.get("torrent_hash") != torrent_hash:
        return "frozen", None
    return "bound", matches[0]


def scope(binding, role, paths, operation, *, recursive=True):
    """同一端按最具体路径授权。递归操作还须覆盖所有更窄的子范围。"""
    require(operation in {"read", "write", "delete"} and paths)
    ranges = {}
    for entry in binding["scopes"]:
        if entry["backendProofRef"] == role["backendProofRef"]:
            root = canonical(entry["root"])
            require(root not in ranges)
            ranges[root] = entry["ops"]
    for value in paths:
        path = canonical(str(value))
        require(path.is_relative_to(canonical(role["containerRoot"])))
        match = next((p for p in (path, *path.parents) if p in ranges), None)
        require(match and operation in ranges[match], "缺少操作范围证明")
        if recursive:
            require(all(operation in ops for root, ops in ranges.items() if root.is_relative_to(path)),
                    "操作包含受保护子目录")
