"""
按电影身份生成 Emby 系列变更计划。扫描只读，不把路径或原始响应放进结果。
"""
from __future__ import annotations

import hashlib
import json
import re
import struct
import time
import unicodedata
from collections import defaultdict

from .disc import feature
from .emby import EmbyAPIError, EmbyClient


class UnsafeSeries(Exception):
    """
    仅携带可向管理员展示的固定诊断。
    """


def require(condition, message="媒体库响应不完整或身份冲突，已停止"):
    """
    无法证明前置条件时停止。
    """
    if not condition:
        raise UnsafeSeries(message)


def identifier(value):
    """
    限定为单个正整数编号，禁止组合查询参数。
    """
    require(isinstance(value, (str, int)) and re.fullmatch(r"[1-9][0-9]{0,18}", str(value)))
    return str(value)


def fingerprint(value):
    """
    为预览和绑定生成稳定摘要，避免持久化文件路径。
    """
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def options(payload):
    """
    校验管理员选择。接管授权只供单次应用使用。

    :param payload: 预览参数
    :return: 规范化的扫描范围
    """
    server = payload.get("server_id")
    libraries = payload.get("library_ids")
    limit = payload.get("series_ids", [])
    adopt = payload.get("adopt", {})
    auto = payload.get("automatic", False)
    trial = payload.get("trial", False)
    require(isinstance(server, str) and server.strip() and isinstance(libraries, list) and libraries
            and isinstance(limit, list) and isinstance(adopt, dict) and isinstance(auto, bool) and isinstance(trial, bool),
            "请选择服务器和电影库，并检查系列与接管编号")
    result = dict(server_id=server, library_ids=sorted({identifier(i) for i in libraries}),
                  series_ids=sorted({identifier(i) for i in limit}), automatic=auto,
                  adopt={identifier(k): identifier(v) for k, v in adopt.items()})
    require(len(set(result["adopt"].values())) == len(adopt)
            and (not limit or set(adopt).issubset(result["series_ids"])), "接管目标重复或超出范围")
    if trial:
        require(len(result["series_ids"]) == 1 and not auto, "试迁需指定一个系列并关闭入库维护")
        result["trial"] = True
    return result


def provider(row):
    """
    拒绝矛盾或损坏的外部编号，空映射只表示尚无绑定。
    """
    ids = row.get("ProviderIds")
    require(isinstance(ids, dict))
    values = {identifier(v) for k, v in ids.items() if k.casefold() in {"tmdb", "tmdbid"}}
    require(len(values) <= 1)
    return next(iter(values), "")


def title(value):
    """
    忽略片名中的标点、大小写及全半角差异。
    """
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def unlocked(row):
    """
    锁定状态必须明确，字段锁也受保护。
    """
    return row.get("LockData") is False and row.get("LockedFields") == []


def series_alias(candidate, reference):
    """
    只接受明确的系列序号变体，不把任意数字或相似前缀当作同一部电影。
    """
    def split(value):
        """
        保留主标题、序号与副标题边界。只识别末尾序号。
        """
        head, _, tail = unicodedata.normalize("NFKC", value).partition(":")
        match = re.fullmatch(r"(.+?)(?:\s*)([1-9]\d?|VIII|VII|VI|IV|IX|III|II|V|X|I)", head.strip())
        if not match:
            return title(head), None, title(tail)
        number = match[2]
        romans = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
        return title(match[1]), int(number) if number.isdigit() else romans.index(number) + 1, title(tail)

    base, number, subtitle = split(candidate)
    root, order, suffix = split(reference)
    if len(root) < 2 or base != root:
        return False
    if subtitle and subtitle == suffix:
        return len(suffix) >= 2 and (number is not None or order is not None)
    return number is not None and number == order and not subtitle


def match_movie(row, info):
    """
    交叉核对实际文件、片名、上映年、时长和外部编号。

    :param row: 当前电影库条目
    :param info: 对应编号的 TMDB 电影详情
    :return: 系列编号与名称，明确无系列时返回空值
    """
    path = row.get("Path")
    year = row.get("ProductionYear")
    ticks, minutes = row.get("RunTimeTicks"), info.get("runtime")
    require(unlocked(row), "电影已锁定或锁定状态不完整")
    require(isinstance(path, str) and path and row.get("Type") == "Movie" and not row.get("ExtraType")
            and row.get("LocationType") not in {"Virtual", "Remote"}, "缺少本地正片路径或属于附加内容")
    require(type(year) is int and year > 0, "缺少有效上映年份")
    require(str(info.get("release_date"))[:4] == str(year), "上映年份与 TMDB 不一致")
    require(type(ticks) is int and type(minutes) is int and minutes > 0, "电影或 TMDB 缺少有效片长")
    require(ticks >= 600_000_000 * 20 and abs(ticks / 600_000_000 - minutes) <= max(5, minutes * .15),
            "不足 20 分钟或片长与 TMDB 不符")
    filename = path.replace("\\", "/").rsplit("/", 1)[-1]
    require(not re.search(r"(?i)(?:^|[^a-z])(?:sample|trailer|extras?|preview|featurette)(?:[^a-z]|$)|样片|预告|花絮", path),
            "路径含样片、预告或附加内容标记")
    names = {title(s) for s in (info.get("title"), info.get("original_title")) if isinstance(s, str) and s}
    require(info.get("id") == int(provider(row)), "电影编号与 TMDB 不符")
    tags = re.findall(r"(?i)tmdb(?:id)?[\s:=-]+(\d+)", path)
    require(all(tag == provider(row) for tag in tags), "路径中的电影编号冲突")
    stem = re.split(rf"(?<!\d){year}(?!\d)", filename, maxsplit=1)
    named = title(row["Name"]) in names
    file_match = (len(stem) == 2 and title(stem[0]) in names) or (
        tags and any(title(filename).startswith(name) for name in names))
    if not (named and file_match):
        # 近似片名需要额外的独立编号，随后仍由 Scan.film 校验系列成员表。
        imdb = info.get("imdb_id")
        require(info.get("belongs_to_collection") and re.fullmatch(r"tt[0-9]+", imdb or "")
                and any(k.casefold() == "imdb" and v == imdb for k, v in row["ProviderIds"].items())
                and len(stem) == 2, "别名缺少年份、系列或独立编号证据")
        reference = info.get("title") or ""
        require(named or series_alias(row["Name"], reference), "片名与 TMDB 不符")
        require(file_match or series_alias(stem[0].rstrip(" ([.-_"), reference), "文件名不能确认正片身份")
    for key, value in row["ProviderIds"].items():
        if key.casefold() == "imdb":
            require(value and value == info.get("imdb_id"), "IMDb 编号冲突")
    require("belongs_to_collection" in info, "TMDB 缺少系列归属信息")
    series = info["belongs_to_collection"]
    if series is None:
        return "", ""
    require(isinstance(series, dict) and isinstance(series.get("name"), str) and series["name"].strip())
    return identifier(series.get("id")), series["name"].strip()


class Scan:
    """
    一次扫描独享 TMDB 读取结果。每次应用重新构造，绝不跨预览复用归属。
    """

    def __init__(self, plugin, selection):
        """
        固定服务器、用户、配置和电影库范围。
        """
        self.plugin, self.selection = plugin, selection
        self.server = selection["server_id"]
        self.deadline = time.monotonic() + 1800
        conf = plugin._server_configs().get(self.server)
        require(conf and conf.get("enabled", True) and conf.get("kind") == "emby", "请选择已启用的 Emby 服务器")
        self.client = plugin._client(self.server)
        require(type(self.client) is EmbyClient and self.client.user_id, "仅支持明确的 Emby 用户")
        self.connection = fingerprint(conf)
        self.machine = self.server_identity()
        self.scope = fingerprint([self.machine, self.server, self.client.user_id, selection["library_ids"]])
        self.details, self.parts, self.movies = {}, {}, {}
        self.detail_reads = set()
        self.other_remotes = set()
        self.calibration = None
        self.skipped = []

    def check(self):
        """
        在外部调用之间检查停止信号和扫描时限。
        """
        require(not self.plugin._stop.is_set() and time.monotonic() < self.deadline, "扫描超时或插件已停止")

    def server_identity(self):
        """
        核实服务器真实身份与库类型，防止失效的库编号退回全库。
        """
        self.check()
        raw = self.client._request("GET", "System/Info")
        require(isinstance(raw, dict) and isinstance(raw.get("Id"), str) and raw["Id"])
        libraries = {item["id"] for item in self.client.list_libraries() if item["collection_type"] == "movies"}
        require(libraries.issuperset(self.selection["library_ids"]), "库已失效或不是电影库")
        return raw["Id"]

    def guard(self):
        """
        写入前再次确认选择和服务器未改变。
        """
        require(self.plugin.get_state() and self.server_identity() == self.machine
                and fingerprint(self.plugin._server_configs().get(self.server)) == self.connection,
                "服务器或插件状态已变化，请重新预览")

    def rows(self, **params):
        """
        不按用户或媒体类型隐藏合集中的未知成员，分页重复即拒绝。
        """
        self.check()
        items = self.client._paged_raw("Items", {
            "GroupItemsIntoCollections": "false", "Recursive": "true",
            "Fields": "ProviderIds,DateCreated,Path,Settings,ProductionYear",
            **params}, deadline=self.deadline)
        result = {}
        for item in items:
            key = identifier(item.get("Id"))
            require(key not in result and item.get("ServerId", self.machine) == self.machine
                    and isinstance(item.get("Name"), str) and item["Name"].strip())
            result[key] = item
        return result

    def detail(self, key, kind):
        """
        读取类型和编号均匹配的对象详情。
        """
        self.check()
        item = self.client._request("GET", f"Users/{self.client._id(self.client.user_id)}/Items/{identifier(key)}")
        require(isinstance(item, dict) and item.get("Type") == kind and identifier(item.get("Id")) == key
                and item.get("ServerId", self.machine) == self.machine)
        return item

    def catalog(self):
        """
        全目录检查系列编号和名称冲突。
        """
        result = {}
        for key, row in self.rows(IncludeItemTypes="BoxSet").items():
            require(row.get("Type") == "BoxSet")
            result[key] = [row["Name"], provider(row)]
        return result

    def snapshot(self, key):
        """
        记录实际合集身份和完整成员映射，不对混合内容做过滤。
        """
        box = self.detail(key, "BoxSet")
        require(unlocked(box) and box.get("DateCreated") and box.get("Name"), "合集锁定或缺少创建标识")
        rows = self.rows(ParentId=key, Recursive="false")
        require(box.get("ChildCount", len(rows)) == len(rows), "合集成员数不一致")
        members = {}
        for mid, row in rows.items():
            require(row.get("Type") == "Movie" and provider(row)
                    and row.get("LockData", False) is False and not row.get("LockedFields"), "含锁定、非电影或未知成员")
            members[mid] = provider(row)
        return dict(remote_id=key, created=box["DateCreated"], name=box["Name"],
                    provider=provider(box), members=members)

    def metadata(self, method, key):
        """
        在有界线程槽中只读查询，超时不解释为无系列。
        """
        self.check()
        result = self.plugin._calls.call(lambda: method(int(key)), provider="series", timeout=15)
        require(result.get("success"), "TMDB 读取未完成，请重试")
        return result["value"]

    def collection(self, cid):
        """
        反查系列全部成员，拒绝重复或非电影结果。
        """
        if cid not in self.parts:
            items = self.metadata(self.plugin._host.collection, cid)
            require(isinstance(items, list) and items)
            ids = {identifier(item["tmdb_id"]) for item in items if item.get("media_type") == "movie"}
            require(len(ids) == len(items))
            self.parts[cid] = ids
        return self.parts[cid]

    def movie_row(self, key, row):
        """
        仅在列表缺少必要字段时回查同一条目，不用详情覆盖已有冲突。

        Settings 提供锁定标记。片长是 Emby 的基础属性，附加内容和虚拟位置标记按需返回。
        """
        require(not row.get("ExtraType") and row.get("LocationType") not in {"Virtual", "Remote"},
                "附加内容或非本地电影")
        require(row.get("LockData") in (None, False) and not row.get("LockedFields"), "电影已锁定")
        fields = ("ProductionYear", "RunTimeTicks", "Path", "LockData", "LockedFields")
        if all(row.get(field) is not None for field in fields) and row.get("Path"):
            return row
        self.detail_reads.add(key)
        item = self.detail(key, "Movie")
        require(item.get("Name") == row["Name"] and item.get("ProviderIds") == row["ProviderIds"],
                "电影列表和详情的片名或外部编号冲突")
        for field in fields:
            if row.get(field) is not None and row[field] != "":
                require(type(item.get(field)) is type(row[field]) and item[field] == row[field],
                        "电影列表和详情的路径、年份、时长或锁定状态不一致")
        return item

    def film(self, key, row):
        """
        读取当前电影及其双向系列证据。
        """
        number = provider(row)
        require(number)
        row = self.movie_row(key, row)
        require(type(row.get("ProductionYear")) is int, "缺少有效上映年份")
        if number not in self.details:
            self.details[number] = self.metadata(self.plugin._host.movie_detail, number)
        info = self.details[number]
        clips = None
        minutes = info.get("runtime")
        ticks = row.get("RunTimeTicks")
        path = row.get("Path")
        if (isinstance(path, str) and type(minutes) is int and minutes >= 20
                and (type(ticks) is not int or abs(ticks / 600_000_000 - minutes) > max(5, minutes * .15))
                and (path.casefold().endswith(".iso") or row.get("Container") == "bluray" or "." not in path.rsplit("/", 1)[-1])):
            require(unlocked(row) and info.get("belongs_to_collection") and info.get("imdb_id")
                    and row["ProviderIds"].get("Imdb") == info["imdb_id"], "光盘身份无法确认")
            folders = self.client._paged_raw("Library/VirtualFolders/Query", {})
            roots = [root for folder in folders if str(folder.get("ItemId")) in self.selection["library_ids"]
                     and folder.get("CollectionType") == "movies" for root in folder.get("Locations", [])
                     if isinstance(root, str)]
            try:
                from app.schemas.types import SystemConfigKey
                directories = self.plugin.systemconfig.get(SystemConfigKey.Directories) or []
                clips = feature(path, roots, minutes, directories)
            except (ValueError, OSError, AttributeError, RuntimeError, struct.error) as exc:
                raise UnsafeSeries("无法确认唯一的本地光盘正片") from exc
            row = dict(row, RunTimeTicks=round(sum(end - start for _, start, end in clips) * 10_000_000 / 45000))
        cid, name = match_movie(row, info)
        if cid:
            require(number in self.collection(cid), "电影详情与系列成员表不一致")
        return dict(tmdb_id=number, series=cid, name=name, proof=fingerprint(
            [row["Path"], row["Name"], row["ProductionYear"], row["RunTimeTicks"], row["ProviderIds"], clips]))

    def inventory(self):
        """
        仅枚举选定电影库。拒绝重复条目和类型错误。
        """
        result = {}
        for library in self.selection["library_ids"]:
            rows = self.rows(ParentId=library, IncludeItemTypes="Movie")
            require(not result.keys() & rows.keys() and all(r.get("Type") == "Movie" for r in rows.values()))
            result.update(rows)
        return result

    def plan(self, bindings, events=None):
        """
        全量发现或只核验入库事件涉及的系列。

        :param bindings: 当前范围的已授权合集
        :param events: 入库的电影编号集合
        :return: 差异、保护原因与证据摘要
        """
        rows = self.inventory()
        catalog = self.catalog()
        requested = set(self.selection["series_ids"])
        numbers = {}
        for key, row in rows.items():
            try:
                numbers[key] = provider(row)
                require(numbers[key])
            except UnsafeSeries:
                self.skipped.append(dict(item=key, reason="缺少明确的电影编号"))
        candidates = set()
        if events:
            for number in events & set(numbers.values()):
                info = self.details[number] = self.metadata(self.plugin._host.movie_detail, number)
                series = info["belongs_to_collection"]
                if series:
                    for key, value in numbers.items():
                        if value == number:
                            try:
                                candidates.add(self.film(key, rows[key])["series"])
                            except (KeyError, TypeError, UnsafeSeries):
                                self.skipped.append(dict(item=key, reason="未确认的入库电影"))
            candidates.update(cid for cid, b in bindings.items()
                              if events.intersection(b["members"].values()))
            requested = candidates & requested if requested else candidates
            if not requested:
                return dict(changes=[], skipped=self.skipped, pending=sorted(events - set(numbers.values())))
        allowed = None
        if requested:
            allowed = set().union(*(self.collection(cid) for cid in requested))
            for cid in requested:
                if cid in bindings:
                    allowed.update(numbers.get(i) for i in bindings[cid]["members"])
        groups = defaultdict(dict)
        for key, number in sorted(numbers.items()):
            if not number or (allowed is not None and number not in allowed):
                continue
            try:
                movie = self.film(key, rows[key])
            except UnsafeSeries as exc:
                self.skipped.append(dict(item=key, reason=str(exc)))
                continue
            except (EmbyAPIError, KeyError, TypeError, ValueError):
                self.skipped.append(dict(item=key, reason="无法读取完整的电影详情或系列信息"))
                continue
            self.movies[key] = movie
            if movie["series"] and (not requested or movie["series"] in requested):
                groups[movie["series"]][key] = movie
        changes = []
        names = [title(next(iter(group.values()))["name"]) for group in groups.values()]
        for cid in sorted(set(groups) | (requested or set(bindings)) | set(self.selection["adopt"])):
            group = groups.get(cid, {})
            try:
                require(len({r["tmdb_id"] for r in group.values()}) >= 2, "不足两部不同的已确认正片")
                name = next(iter(group.values()))["name"]
                require(names.count(title(name)) == 1 and all(m["name"] == name for m in group.values()),
                        "系列名称冲突")
                changes.append(self.change(cid, name, group, bindings.get(cid), catalog))
            except UnsafeSeries as exc:
                self.skipped.append(dict(series=cid, reason=str(exc)))
        outside = sum(bool(n) and allowed is not None and n not in allowed for n in numbers.values())
        coverage = dict(total=len(rows), outside=outside, confirmed=len(self.movies),
                        distinct=len({m["tmdb_id"] for m in self.movies.values()}),
                        unconfirmed=len(rows) - outside - len(self.movies), detail_reads=len(self.detail_reads))
        return dict(changes=changes, coverage=coverage, skipped=self.skipped,
                    pending=sorted((events or set()) - set(numbers.values())),
                    evidence=fingerprint([self.connection, self.scope, catalog, self.movies, bindings]))

    def change(self, cid, name, group, binding, catalog):
        """
        已绑定对象必须与上次写后快照一致。接管只允许纯净的同系列对象。

        :return: 包含添加、移除和完整前后成员的单系列计划
        """
        adopt = self.selection["adopt"].get(cid)
        remote = binding["remote_id"] if binding else adopt
        require(not adopt or not binding or remote == adopt, "已绑定其他合集")
        require(remote not in self.other_remotes, "远端合集已由另一范围管理")
        require(remote or len({m["tmdb_id"] for m in group.values()}) <= 100, "新系列超过单次创建上限")
        conflicts = [k for k, (n, p) in catalog.items()
                     if k != remote and (p == cid or title(n) == title(name))]
        require(not conflicts, "同名或同系列未接管，远端编号 " + ", ".join(conflicts))
        before = None
        if remote:
            require(remote in catalog, "绑定目标已失效")
            require(not any(target.server_id == self.server and target.collection.remote_id == remote
                            for item in self.plugin._lists for target in item.targets), "已由片单管理")
            before = self.snapshot(remote)
            require([before["name"], before["provider"]] == catalog[remote], "目录与详情冲突")
            current = before["members"]
            require(current and all(key in self.movies and self.movies[key]["tmdb_id"] == number
                                    for key, number in current.items()), "存在未知、锁定或库外成员")
            if binding:
                require(not any(key not in group and number in self.parts[cid] for key, number in current.items()),
                        "系列归属与成员表冲突，不能移除")
                if self.calibration == (cid, remote) and not binding["provider"] and before["provider"] == cid:
                    require(before["name"] == binding["name"] == name
                            and current == binding["members"] and current.keys() <= group.keys()
                            and set(current.values()) == {movie["tmdb_id"] for movie in group.values()},
                            "校准要求原合集名称、成员及电影编号完全相同")
                    return dict(series=cid, name=name, action="adopt", calibration=True,
                                before=before, after=current, add=[], remove=[])
                require(all(before[k] == binding[k] for k in ("remote_id", "name", "created", "provider"))
                        and set(current) == set(binding["members"]), "合集身份或成员曾被手工修改")
            else:
                require(before["provider"] == cid and current.keys() <= group.keys(),
                        "接管需匹配系列编号且所有成员均已确认属于该系列")
        current = before["members"] if before else {}
        chosen = {}
        for key in sorted(group, key=lambda k: (k not in current, int(k))):
            chosen.setdefault(group[key]["tmdb_id"], key)
        after = {key: number for number, key in chosen.items()}
        add, remove = sorted(after.keys() - current.keys()), sorted(current.keys() - after.keys())
        action = "create" if not remote else "adopt" if not binding else "update"
        if binding and not add and not remove and current == binding["members"]:
            action = "unchanged"
        return dict(series=cid, name=name, action=action, before=before, after=after, add=add, remove=remove)

    def verify_movies(self, change):
        """
        写前按当前库范围复核全部涉及电影，避免跨库移动、编号复用或加锁。
        """
        inventory = self.inventory()
        keys = set(change["after"]) | set(change["remove"])
        for key in keys:
            require(key in inventory and self.movies[key] == self.film(key, inventory[key]),
                    "电影已变化，请重新预览")
