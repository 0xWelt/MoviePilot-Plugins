"""双端绑定 v1。消费者不创建文件、不缓存授权、不构造或重连客户端。"""
import hashlib
import ipaddress
import re
import json
import os
import stat
import time
import threading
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


def _views(record, role):
    """原根只走原映射。只读视图独立、无歧义且不能串联。"""
    items = record.get("readViews", [])
    require(isinstance(items, list))
    base = canonical(role["containerRoot"])
    mappings = _maps(role)
    boundaries = {Path(root) for pair in mappings for root in pair}
    views = {}
    for item in items:
        require(isinstance(item, dict) and set(item) == {"root", "sourceRoot"})
        root, source = canonical(item["root"]), canonical(item["sourceRoot"])
        require(source.is_relative_to(base))
        require(sum(source.is_relative_to(Path(c)) for _, c in mappings) == 1)
        # 额外映射也可能截获视图。按分量双向排除宿主和下载器两侧的所有边界。
        for path, existing in ((root, [*boundaries, *views]), (source, views.values())):
            key = Path(normalized(str(path)))
            for other in existing:
                other = Path(normalized(str(other)))
                require(not key.is_relative_to(other) and not other.is_relative_to(key))
        views[root] = source
    return views


def host_path(record, role, path):
    """输入已验绑定、角色键和原 qB 路径。仅用于宿主查盘，不能以还原路径授权。"""
    try:
        client = record["roles"][role]
        base, value = canonical(client["containerRoot"]), canonical(path)
        views = _views(record, client)
        if not value.is_relative_to(base):
            root, = [p for p in views if value.is_relative_to(p)]
            static_read(record, client, [value])
            value = views[root] / value.relative_to(root)
        require(value.is_relative_to(base))
        pair, = [(Path(h), Path(c)) for h, c in _maps(client) if value.is_relative_to(Path(c))]
        return str(pair[0] / value.relative_to(pair[1]))
    except Exception:
        raise Blocked("路径不能唯一还原") from None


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
        views = _views(data, role)
        for entry in data["scopes"]:
            if entry["backendProofRef"] == role["backendProofRef"]:
                path = canonical(entry["root"])
                if not path.is_relative_to(canonical(role["containerRoot"])):
                    require(any(path.is_relative_to(root) for root in views))
                    require(entry["mode"] == "coordinated" and entry["ops"] == ["read"])
    a, b = roles.values()
    for field in ("instanceKey", "lookupName", "endpointRef", "configVolumeId", "backendProofRef"):
        require(normalized(a[field]) != normalized(b[field]))
    require(a["dataVolumeId"] == b["dataVolumeId"] and a["containerRoot"] == b["containerRoot"])


DEPLOYMENTS = Path("/run/mp-dual-qb/deployments.json")


def _mounts(binding, role):
    proof = binding["backends"][role["backendProofRef"]]
    base = canonical(role["containerRoot"])
    views = _views(binding, role)
    mounts = {}
    require(isinstance(proof["mountEvidence"], list))
    for item in proof["mountEvidence"]:
        root = canonical(item["root"])
        require(root.is_relative_to(base) or any(root.is_relative_to(view) for view in views))
        require(root not in mounts and type(item["readOnly"]) is bool)
        mounts[root] = item["readOnly"]
    require(base in mounts and all(mounts.get(root) is True for root in views))
    return mounts


def static_read(binding, role, paths):
    """仅允许经部署方独立核实的目标进程只读挂载，目录授权按最深范围判断。"""
    # 角色仅决定站点路由与额度。权限取决于实际目标客户端的部署，不能借用另一端的证明。
    matches = [(name, r) for name, r in binding["roles"].items() if r["instanceKey"] == role["instanceKey"]]
    require(len(matches) == 1 and matches[0][1] == role)
    proof = binding["backends"][role["backendProofRef"]]
    require(proof["role"] == matches[0][0] and proof["instanceKey"] == role["instanceKey"])
    deployments(binding)
    scope(binding, role, paths, "read")
    mounts = _mounts(binding, role)
    ranges = {canonical(item["root"]): item["ops"] for item in binding["scopes"]
              if item["backendProofRef"] == role["backendProofRef"]}
    for path in paths:
        path = canonical(str(path))
        for table, required in ((mounts, True), (ranges, ["read"])):
            nearest = next((p for p in (path, *path.parents) if p in table), None)
            require(nearest and table[nearest] == required)
            require(all(v == required for p, v in table.items() if p.is_relative_to(path)))


def deployments(binding):
    require(DEPLOYMENTS.parent.resolve(strict=True) == DEPLOYMENTS.parent)
    actual, _ = read_document(DEPLOYMENTS)
    expected = {ref: text(proof["deploymentRef"]) for ref, proof in binding["backends"].items()}
    require(len(expected) == len(set(expected.values())) == 2 and actual == expected)
    for role in binding["roles"].values():
        _mounts(binding, role)


def load_binding(root, expected=None):
    data, digest = read_document(root / "binding.json")
    watermark, _ = read_document(root / "watermark.json")
    require(set(watermark) == {"revision", "bindingSha256"})
    require(positive(watermark["revision"]) == data["revision"] and watermark["bindingSha256"] == digest)
    validate(data, time.time())
    deployments(data)
    require(expected is None or data["revision"] == positive(expected), "绑定版本已变化")
    return data, digest


# 两份独立打包的消费者共享当前同步线程上的同一文件锁，不跨进程或异步入队传递。
_AUTHORITY = "_mp_download_authority_v1"


@contextmanager
def authority(root, expected=None, seen=None, *, held=False):
    """提交消费要求调用方仍持有同根锁，嵌套校验不重复 flock。"""
    try:
        import fcntl
        require(root.resolve(strict=True) == root)
        thread = threading.current_thread()
        active = getattr(thread, _AUTHORITY, None)
        path = root / "binding.lock"
        if active is not None:
            pid, base, current = active
            require(pid == os.getpid() and base == root)
            data, digest_value = current()
            require(expected is None or data["revision"] == positive(expected))
            require(seen is None or seen == (data["revision"], digest_value))
            yield data, current
            current()
            return
        require(not held, "提交缺少调用方持有的锁")
        with _open(path) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            data, digest_value = load_binding(root, expected)
            require(seen is None or seen == (data["revision"], digest_value))

            def current():
                require(threading.current_thread() is thread and os.getpid() == pid and not lock.closed)
                require(os.path.samestat(os.fstat(lock.fileno()), path.lstat()))
                latest, checksum = load_binding(root, expected)
                require(checksum == digest_value, "绑定版本已变化")
                return latest, checksum

            pid = os.getpid()
            current()
            setattr(thread, _AUTHORITY, (pid, root, current))
            try:
                yield data, current
                current()
            finally:
                delattr(thread, _AUTHORITY)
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
            if not path.is_relative_to(canonical(role["containerRoot"])):
                require(operation == "read")
                path = Path(host_path(binding, binding["backends"][role["backendProofRef"]]["role"], str(path)))
            require(path.resolve(strict=True) == path and path.is_dir())
            require(os.access(path, os.R_OK | os.X_OK | (0 if operation == "read" else os.W_OK)))
            scope(binding, role, [canonical(task.save_path)], operation, recursive=False)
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
        if not path.is_relative_to(canonical(role["containerRoot"])):
            require(operation == "read" and any(path.is_relative_to(r) for r in _views(binding, role)))
        match = next((p for p in (path, *path.parents) if p in ranges), None)
        require(match and operation in ranges[match], "缺少操作范围证明")
        if operation != "read":
            mounts = _mounts(binding, role)
            nearest = next((p for p in (path, *path.parents) if p in mounts), None)
            require(nearest and mounts[nearest] is False)
            if recursive:
                require(not any(v and p.is_relative_to(path) for p, v in mounts.items()))
        if recursive:
            require(all(operation in ops for root, ops in ranges.items() if root.is_relative_to(path)),
                    "操作包含受保护子目录")
