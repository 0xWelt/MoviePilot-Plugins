"""双端严格准入。由任务显式选择，原单端路径不读取本模块的运行文件。"""
import os
import inspect
import re
import shutil
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from torrentool.api import Bencode, Torrent

from .binding import (Blocked, authority, canonical, clients, host_path, load_binding, normalized, ownership,
                      positive, require, route, scope, text)
from .preview import sample_upload
from .smart import manual_bps, submission_limit
from .resources import Ledger, aliases, intersects, resources

SLOT = ("slot", "brushflow", "admission")


def site_key(site, url):
    """只接受可唯一核对的详情页编号，不持久化查询参数。"""
    ids = parse_qs(urlsplit(text(url)).query, keep_blank_values=True).get("id", [])
    require(len(ids) == 1 and re.fullmatch("[1-9][0-9]*", ids[0]), "种子编号不明")
    return "site", str(positive(site)), ids[0]


def file_paths(base, names):
    paths = []
    for name in names:
        parts = text(name).split("/")
        require(not {"", ".", ".."}.intersection(parts) and "\\" not in name)
        paths.append(canonical(str(base / name)))
    require(paths and len(paths) == len({str(p).casefold() for p in paths}))
    return paths


def effect(content, paths):
    """计入多文件目录和未完成后缀，避免只预占最终文件名。"""
    result = {content, *paths}
    for path in paths:
        require(path.is_relative_to(content))
        result.add(path.with_name(path.name + ".!qB"))
        if path != content:
            result.update(p for p in path.parents if p.is_relative_to(content))
    return sorted(result)


def candidate(role, task, torrent, content):
    """实际元数据决定体积、文件布局和哈希。拒绝链接、替代路径及无法证明的格式。"""
    require(isinstance(content, bytes))
    meta = Torrent.from_string(content)
    info = meta._struct["info"]
    require(Bencode.encode(meta._struct) == content and "name.utf-8" not in info and not info.get("attr"))
    require("pieces" in info and "file tree" not in info and "meta version" not in info)
    if "files" in info:
        require("length" not in info and info["files"])
        for row in info["files"]:
            require(not row.get("attr") and "path.utf-8" not in row and row["path"]
                    and all("/" not in text(x) and x not in (".", "..") for x in row["path"]))
    require("/" not in text(info["name"]) and info["name"] not in (".", ".."))
    size = sum(positive(f.length) for f in meta.files)
    require(size == meta.total_size)
    save = canonical(task.save_path)
    paths = file_paths(save, [f.name for f in meta.files])
    top = save / info["name"]
    scope_for_files = effect(top, paths)
    require(not any(os.path.lexists(p) for p in scope_for_files), "目标内容已存在")
    keys = resources(role["dataVolumeId"], role["containerRoot"], scope_for_files, [meta.info_hash], missing=True)
    keys.add(site_key(task.site_id, torrent.page_url))
    return meta.info_hash, size, scope_for_files, keys, sorted([str(p), f.length] for p, f in zip(paths, meta.files))


def live_keys(item):
    return aliases(item["hash"], *(item[k] for k in ("infohash_v1", "infohash_v2")
                                   if item[k] and item[k] not in ("0"*40, "0"*64)))


def inventory(services):
    """保留实例维度，拒绝空响应、重复项、失联及状态不明。"""
    snapshots = {}
    for key, service in services.items():
        rows = service.instance.qbc.torrents_info()
        require(isinstance(rows, Sequence) and not isinstance(rows, (str, bytes, bytearray, memoryview)))
        snapshot = {}
        for item in rows:
            require(isinstance(item, Mapping))
            live_keys(item)
            require(item["hash"] not in snapshot and isinstance(item["tags"], str))
            require(text(item["state"]) not in {"error", "unknown", "missingFiles", "metaDL", "forcedMetaDL"})
            require(type(item["progress"]) in (int, float) and 0 <= item["progress"] <= 1)
            positive(item["total_size"])
            path = canonical(item["content_path"])
            require(path.is_relative_to(canonical(item["save_path"])) and path.resolve() == path)
            snapshot[item["hash"]] = item
        snapshots[key] = snapshot
    require(len(snapshots) == 2)
    return snapshots


def collision(snapshots, keys, skip=None, *, binding=None):
    """未参与共享库的在种也必须核对其整棵内容目录及所有哈希别名。"""
    for instance, rows in snapshots.items():
        for digest, item in rows.items():
            if (instance, digest) == skip:
                continue
            path = item["content_path"]
            if binding and binding.get("readViews"):
                name, = [k for k, r in binding["roles"].items() if r["instanceKey"] == instance]
                path = host_path(binding, name, path)
            if keys & live_keys(item) or any(
                kind == "path" and intersects({(kind, volume, name)}, {(kind, volume, normalized(path))})
                for kind, volume, name in keys
            ):
                return True
    return False


class Router:
    """持有一次操作所需的宿主窄接口，不构造新下载器，不按名称回落。"""

    def __init__(self, root, rows, services):
        self.root = root
        self.ledger = Ledger(root / "resources.sqlite3")
        self.rows = rows
        self.services = services

    @contextmanager
    def snapshot(self, task, *, expected=None, readonly=True, writing=False):
        with authority(self.root, seen=expected) as (binding, check):
            _, digest = load_binding(self.root)
            check()
            version = self.ledger.observe(binding, digest, readonly=readonly)
            current = clients(binding, self.rows(), self.services())
            role = route(binding, task, "write" if writing else "read")
            if writing:
                client = current[task.instance_key].instance
                require(callable(getattr(client, "supports_guard_claim", None))
                        and client.supports_guard_claim() is True
                        and inspect.signature(client.add_torrent).parameters["guard_claim"].kind
                        == inspect.Parameter.KEYWORD_ONLY, "宿主未接入共享提交保护")
            live = inventory(current)
            check()
            yield binding, version, role, current, live, check

    def preview_role(self, task):
        """只核本地发布的角色上限；提交时另验下载器实时总限。"""
        self.verify_task(task)
        with authority(self.root) as (record, check):
            self.ledger.observe(*check(), readonly=True)
            return route(record, task)

    @staticmethod
    def verify_task(task):
        require(task.strict_admission and task.instance_key and task.except_subscribe
                and task.site_ratio_control and task.site_ratio_target and task.maxdlcount
                and task.disksize and not task.qb_category, "双端配置不完整或存在分类移动")

    def audit(self, app, task, live, *, skip=None, candidate_keys=None, admission=True):
        """同时核对持久引用、原任务、实时标签、全站考核及跨实例额度。"""
        refs = {row["op"]: row for row in self.ledger.inspect() if row["owner"].startswith("brushflow:")}
        owned = set()
        count = local = 0
        outstanding = 0
        tags = {t.brush_tag for t in app._task_configs.values()}
        require(len(tags) == len(app._task_configs))
        for owner in app._task_configs.values():
            for bucket in ("torrents", "unmanaged", "archived"):
                rows = app._get_task_data(owner.id, bucket)
                if rows is None:
                    continue
                require(isinstance(rows, dict))
                for key, row in rows.items():
                    if admission and task.site_hr_active:
                        require(not app._blocks_site_assessment(row, task.site_id), "全站考核待核对")
                    if candidate_keys:
                        require(not (aliases(key) & candidate_keys))
                        require(site_key(int(row["site"]), row.get("page_url")) not in candidate_keys)
                    if bucket != "torrents" or row.get("deleted"):
                        continue
                    status, instance = ownership(row, live, key)
                    require(status == "bound" and row["task_id"] == owner.id and row["strict_owned"] is True,
                            "旧归属待核对")
                    pair = instance, key
                    require(pair not in owned)
                    owned.add(pair)
                    item = live[instance][key]
                    ref = refs.pop(row["op_id"])
                    require(ref["owner"] == f"brushflow:{owner.id}" and ref["revision"] == row["binding_revision"])
                    require(all(ref["detail"].get(k) == v for k, v in
                                dict(instance=instance, hash=key, size=row["size"], site=row["site"]).items()))
                    require(ref["confirmed"] and ref["state"] in {"seeding", "checking"} and SLOT not in ref["keys"])
                    require(item["total_size"] == row["size"] and item["tags"].strip() == row["owner_tag"])
                    require(item["auto_tmm"] is False and not item["category"])
                    require(live_keys(item) <= ref["keys"] and item["save_path"] == row["bound_path"])
                    if item["progress"] != 1:
                        count += 1
                        local += row["site"] == task.site_id
                        outstanding += item["total_size"]
        require(set(refs) == ({skip} if skip else set()), "在途或未决请求待核对")
        for instance, rows in live.items():
            for key, item in rows.items():
                values = {s.strip() for s in item["tags"].split(",")}
                if values & (tags | {app.GLOBAL_BRUSH_TAG}) or any(t.startswith("bf-op-") for t in values):
                    require((instance, key) in owned, "标签不可作为接管凭据")
        if admission:
            require(app._global_disksize and app._global_maxdlcount)
            require(count < app._global_maxdlcount and local < task.maxdlcount, "并发已满")
        return outstanding

    def add(self, app, task, torrent, records, content, validate, *, decision=None):
        """先预占，再锁内实查。提交边界之后的失败保留引用和记录，仅由检查对账。"""
        self.verify_task(task)
        with self.snapshot(task, expected=app._task_context.version, readonly=False, writing=True) as (binding, version, role, _, live, check):
            key, size, paths, keys, selection = candidate(role, task, torrent, content)
            scope(binding, role, paths, "write")
            require(key not in records and not collision(live, keys, binding=binding))
            self.audit(app, task, live, candidate_keys=keys)
        torrent.size = size
        op = uuid.uuid4().hex
        owner = f"brushflow:{task.id}"
        detail = dict(action="add", instance=task.instance_key, hash=key, size=size, site=task.site_id, selection=selection)
        token = self.ledger.reserve(op, owner, version[0], keys | {SLOT}, "write", detail=detail)
        sending = False
        reservation = None
        try:
            with self.snapshot(task, expected=version, writing=True) as (binding, _, role, current, live, check):
                qb = current[task.instance_key].instance
                require(candidate(role, task, torrent, content)[3] == keys)
                scope(binding, role, paths, "write")
                require(not collision(live, keys, binding=binding))
                outstanding = self.audit(app, task, live, skip=op, candidate_keys=keys)
                require(shutil.disk_usage(task.save_path).free >= size + outstanding)
                require(records == app._current_task_data("torrents", {}))
                validate()
                reservation = app._torrent_to_task_record(torrent, None, task)
                reservation.update(strict_owned=True, instance_key=task.instance_key, torrent_hash=key,
                                   binding_revision=version[0], op_id=op, owner_tag="bf-op-" + op,
                                   bound_path=task.save_path, site_torrent_id=site_key(task.site_id, torrent.page_url)[2])
                receipt = self.ledger.receipt(token)
                app._save_current_task_data("receipt." + op, receipt)
                require(app._current_task_data("receipt." + op) == receipt)
                records[key] = reservation
                app._save_current_task_data("torrents", records)
                require(app._current_task_data("torrents") == records)
                require([r["op"] for r in self.ledger.inspect(keys | {SLOT})] == [op])
                # 订阅解析和持久化可能耗时。提交前重核配置、两端实际连接及路径。
                latest = clients(binding, self.rows(), self.services())
                require(all(latest[k].instance is current[k].instance for k in current))
                require(route(binding, task) == role and app._get_task_config() is task)
                require(not collision(inventory(latest), keys, binding=binding))
                require(candidate(role, task, torrent, content)[3] == keys)
                require(shutil.disk_usage(task.save_path).free >= size + outstanding)
                require(app._evaluate_site_ratio_control(task)[0])
                latest_rules = app._site_decision(task)
                require(latest_rules == decision and not app._strict_candidate(task, torrent, latest_rules))
                limit = submission_limit(decision.bps if decision else manual_bps(task.up_speed),
                                         qb=True, role=role)
                check()
                require(qb.supports_guard_claim() is True)
                self.ledger.transition(op, token, "reserved", "sending", owner=owner, revision=version[0])
                sending = True
                check()
                since = int(time.time())
                result = qb.add_torrent(content=content, download_dir=task.save_path,
                                        tag=[reservation["owner_tag"]], upload_limit=limit,
                                        download_limit=int(task.dl_speed * 1024) if task.dl_speed else None,
                                        content_layout="Original",
                                        guard_claim=dict(op_id=op, owner=owner, revision=version[0], token=token))
                check()
                require(isinstance(result, tuple) and result[0] is True and
                        (not result[1] or result[1] == [key]))
                # 仍在原发布锁内。SDK 的受理与预写收据均不能代替唯一新增任务的回读。
                live = inventory(latest)
                require(ownership(reservation, live, key) == ("bound", task.instance_key))
                item = live[task.instance_key][key]
                require(item["tags"].strip() == reservation["owner_tag"]
                        and since <= positive(item["added_on"]) <= int(time.time()))
                require(not item["category"] and item["auto_tmm"] is False and item["save_path"] == task.save_path
                        and item["total_size"] == size and not collision(live, keys, (task.instance_key, key), binding=binding))
                files = qb.qbc.torrents_files(torrent_hash=key)
                actual = resources(role["dataVolumeId"], role["containerRoot"], paths, missing=True) | live_keys(item)
                evidence = self._evidence(item, files, detail, actual)
                check()
                self.ledger.transition(op, token, "sending", "checking", owner=owner, revision=version[0],
                                       evidence=evidence)
            return key
        except Exception:
            if sending:
                self.ledger.transition(op, token, "sending", "unknown", owner=owner, revision=version[0])
            else:
                # 发布方已经换版或撤销时，旧消费者不得再清除记录或释放资源。
                with authority(self.root, seen=version):
                    if reservation is not None:
                        saved = app._current_task_data("torrents", {})
                        if saved.get(key) == reservation:
                            del saved[key]
                            app._save_current_task_data("torrents", saved)
                        if saved is not records:
                            records.clear()
                            records.update(saved)
                    self.ledger.release(op, token, dict(owner=owner, revision=version[0], unsent=True))
            raise Blocked("双端新增未确认") from None

    @staticmethod
    def _evidence(item, files, detail, keys):
        require(all(positive(f["priority"]) for f in files))
        require(item["state"] not in {"moving", "checkingUP", "checkingDL", "checkingResumeData"})
        require(not item.get("download_path") or item["download_path"] == item["save_path"])
        require(item["content_path"] == str(canonical(item["save_path"]) / Path(files[0]["name"]).parts[0]))
        return dict(instance=detail["instance"], hash=detail["hash"], site=detail["site"],
                    aliases=sorted(k[2] for k in live_keys(item)), added_on=item["added_on"], files=list(files),
                    save_path=item["save_path"], state=item["state"], remaining=item["amount_left"],
                    moving=False, rechecking=False, pending_write=item["progress"] != 1, keys=keys)

    def proof(self, task, key, row, context, *, preview=False, listings=None):
        """核验已知操作的实际实例、逐文件集合及跨端引用，不按名称补认。"""
        binding, _, _, services, live, check = context
        state, instance = ownership(row, live, key)
        require(state == "bound" and row["task_id"] == task.id and row["strict_owned"] is True)
        role = next(r for r in binding["roles"].values() if r["instanceKey"] == instance)
        item = live[instance][key]
        require(item["tags"].strip() == row["owner_tag"] == "bf-op-" + row["op_id"])
        require(not item["category"] and item["auto_tmm"] is False and item["total_size"] == row["size"])
        base = canonical(row["bound_path"])
        require(item["save_path"] == str(base))
        content = canonical(item["content_path"])
        require(content.parent == base)
        files = (listings[instance, key] if listings is not None else
                 services[instance].instance.qbc.torrents_files(torrent_hash=key))
        require(files and sum(positive(f["size"]) for f in files) == row["size"])
        paths = file_paths(base, [f["name"] for f in files])
        require(all(p.is_relative_to(content) for p in paths))
        targets = effect(content, paths)
        scope(binding, role, targets, "delete" if preview else "read")
        keys = resources(role["dataVolumeId"], role["containerRoot"], targets,
                         missing=True, recursive=True) | live_keys(item)
        if item["progress"] == 1:
            require(item["state"] in {"stalledUP", "uploading", "forcedUP", "queuedUP", "pausedUP", "stoppedUP"})
            require(type(item.get("amount_left")) is int and item["amount_left"] == 0)
            require(all(f["progress"] == 1 and positive(f["priority"]) for f in files))
            require(not any(os.path.lexists(p.with_name(p.name + ".!qB")) for p in paths))
        require(not collision(live, keys, (instance, key), binding=binding))
        refs = self.ledger.inspect(keys)
        own = [r for r in refs if r["op"] == row["op_id"]]
        require(len(own) == 1 and (len(refs) == 1 or (not preview and all(r["mode"] == "read" for r in refs))))
        ref = own[0]
        require(ref["confirmed"] and ref["state"] in {"checking", "seeding"})
        require(ref["op"] == row["op_id"] and ref["owner"] == f"brushflow:{task.id}"
                and ref["revision"] == row["binding_revision"]
                and ref["detail"] == dict(action="add", instance=instance, hash=key, size=row["size"], site=row["site"],
                    selection=sorted([str(p), f["size"]] for p, f in zip(paths, files))))
        for kind in ("path", "hash"):
            require({k for k in keys if k[0] == kind} == {k for k in ref["keys"] if k[0] == kind})
        require({k for k in ref["keys"] if k[0] == "inode"} <= keys)
        for path, info in zip(paths, files):
            if path.exists():
                stat = path.stat()
                require(path.is_file() and stat.st_nlink == 1)
                if item["progress"] == 1:
                    require(stat.st_size == info["size"])
                if preview:
                    require(stat.st_blocks * 512 >= stat.st_size)
            elif preview or item["progress"] == 1:
                raise Blocked("缺少实际文件")
        if preview:
            require(ref["revision"] == binding["revision"] and ref["state"] == "seeding"
                    and keys <= ref["keys"] and instance == task.instance_key)
        check()
        return item, keys, ref

    def reconcile(self, app, task, report):
        """仅更新可验证的原任务，不改端、不接管、不删除、不重发。"""
        with self.snapshot(task, readonly=False) as context:
            records = app._current_task_data("torrents", {})
            report.update(deleted_count=0, result="completed", active_count=0)
            for key, row in records.items():
                if row.get("deleted"):
                    continue
                report["active_count"] += 1
                state, _ = ownership(row, context[4], key)
                if state != "bound":
                    report["reason_counts"]["旧记录待确认" if state == "candidate" else "归属冻结"] += 1
                    continue
                instance = row["instance_key"]
                files = context[3][instance].instance.qbc.torrents_files(torrent_hash=key)
                item, keys, ref = self.proof(task, key, row, context, listings={(instance, key): files})
                token = app._current_task_data("receipt." + ref["op"])
                require(item["state"] not in {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"})
                evidence = self._evidence(item, files, ref["detail"], keys)
                evidence["receipt"] = token
                receipt = self.ledger.resume(ref["op"], owner=ref["owner"], revision=context[1][0],
                                             expected=[ref], evidence=evidence)
                changed_revision = row["binding_revision"] != context[1][0]
                row["binding_revision"] = context[1][0]
                app._save_current_task_data("receipt." + ref["op"], receipt)
                require(app._current_task_data("receipt." + ref["op"]) == receipt)
                if changed_revision:
                    app._save_current_task_data("torrents", records)
                sample_upload(row, item.get("uploaded"), int(time.time()))
                row.update({f: item.get(f) for f in ("progress", "uploaded", "downloaded", "ratio", "seeding_time")})
            context[-1]()
            app._save_current_task_data("torrents", records)
            app._recalculate_statistics(task.id)

    @staticmethod
    def _preview_files(context):
        """每轮按真实实例逐任务取一次清单，连同未入账任务一起交给共享检查。"""
        binding, _, _, services, snapshots, _ = context
        files, entries = {}, {}
        for instance, rows in snapshots.items():
            name, = [k for k, r in binding["roles"].items() if r["instanceKey"] == instance]
            role = binding["roles"][name]
            for digest, item in rows.items():
                pair = (instance, digest)
                listing = services[instance].instance.qbc.torrents_files(torrent_hash=digest)
                require(isinstance(listing, Sequence) and listing and all(isinstance(f, Mapping) for f in listing))
                require(all(type(f.get("index")) is int and f["index"] == n for n, f in enumerate(listing)))
                files[pair] = [dict(f) for f in listing]
                require(sum(positive(f["size"]) for f in listing) == item["total_size"])
                base, root = canonical(item["save_path"]), canonical(item["content_path"])
                paths = file_paths(base, [f["name"] for f in listing])
                require(all(p.is_relative_to(root) for p in paths))
                scope(binding, role, [root, *paths], "read")
                # 权限在 qB 原路径判断。只有宿主查盘和引用交集使用原卷坐标。
                physical = Path(host_path(binding, name, str(root)))
                local = physical
                for _ in root.relative_to(base).parts:
                    local = local.parent
                for path in paths:
                    require(Path(host_path(binding, name, str(path))) == local / path.relative_to(base))
                require(not physical.is_file() or paths == [root])
                entries[pair] = dict(item, content_path=str(physical), save_path=str(local))
        return files, entries

    def preview(self, app, task, records, evidence, deficit, planner):
        """只读重查实际引用。两次快照任一不再符合时返回空计划。"""
        self.verify_task(task)
        version = None
        plan = None
        for _ in range(2):
            with self.snapshot(task, expected=version) as context:
                version = context[1]
                self.audit(app, task, context[4], admission=False)
                try:
                    listings, peers = self._preview_files(context)
                except Exception:
                    return dict(deficit=deficit, selected=[], freed=0, reason="文件清单或引用未知")
                live = {}
                for key, row in records.items():
                    if row.get("deleted"):
                        continue
                    try:
                        item, _, _ = self.proof(task, key, row, context, preview=True, listings=listings)
                        # 只有核对独占操作标签后才复用单端预演策略。
                        pair = (task.instance_key, key)
                        live[key] = dict(peers.pop(pair), tags=task.brush_tag)
                        listings[key] = listings[pair]
                    except Blocked:
                        continue
                current = planner(task, records, {**peers, **live}, evidence, deficit, int(time.time()),
                                  protected=app._preview_protected(task, live), get_files=listings.__getitem__)
                if plan is not None:
                    require([(e["hash"], e["size"]) for e in plan["selected"]] ==
                            [(e["hash"], e["size"]) for e in current["selected"]])
                plan = current
        return plan
