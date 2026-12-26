"""只派生当前站点的取种请求约束，站规与用户偏好独立。"""
from dataclasses import dataclass

from .site_identity import resolve
from .site_rules import read_site_rules


@dataclass(frozen=True)
class FetchPlan:
    limits: tuple | None
    reason: str
    windows: tuple = ()
    blocked: bool = False
    identity: tuple = ()

    def describe(self):
        if self.blocked:
            return "暂缓取种，" + self.reason
        if self.limits is None:
            return "沿用原策略，" + self.reason
        interval, batch, daily = self.limits
        values = [f"间隔 {interval} 秒", f"每轮 {batch} 次" if batch else "每轮沿用原策略",
                  f"滚动 24 小时 {daily} 次" if daily else "未设日上限"]
        values.extend(f"滚动 {seconds} 秒 {count} 次" for seconds, count in self.windows)
        return "、".join(values) + "，" + self.reason


def plan(directory, site, manual, hosts, custom, *, now=None):
    """只以本机原始站点记录核对来源。预览和每次发送均调用本函数。"""
    try:
        identity = resolve(site, hosts, custom)
        facts = read_site_rules(directory, identity.site_id, source="moviepilot", domain=identity.domain, now=now)
    except (ValueError, AttributeError, TypeError, KeyError):
        return FetchPlan(manual, "站点身份或规则文件无法核实", blocked=True)

    interval, batch, daily = manual or (0, None, None)
    windows = {}
    origins = set()
    for row in facts.hard:
        if row["kind"] != "fetch" or row["countObject"] != "request":
            continue
        if row["scope"] not in ("site", "account") or row.get("when"):
            return FetchPlan(manual, "请求限制的适用条件不明", blocked=True)
        value = row["value"]
        origins.add("账号" if row["scope"] == "account" else "站点")
        if row["unit"] == "s":
            if value > 86400:
                return FetchPlan(manual, "间隔超出本地计数保留期", blocked=True)
            interval = max(interval, value)
        elif row["windowType"] == "rolling" and row["windowSeconds"] <= 86400:
            seconds = row["windowSeconds"]
            if seconds == 86400:
                daily = min(daily or value, value)
            else:
                windows[seconds] = min(windows.get(seconds, value), value)
        else:
            return FetchPlan(manual, "该请求窗口无法从本地计数核实", blocked=True)

    notes = []
    if origins:
        notes.append("按已核" + "及".join(sorted(origins)) + "请求上限与手填值取严")
    else:
        notes.append("没有可派生的有效请求限制")
    if any(row["kind"] == "fetch" and row["countObject"] == "torrent" for row in facts.hard):
        notes.append("种子数不折算请求数")
    if any(row["kind"] == "fetch" for row in facts.advisory):
        notes.append("提示不作额度")
    if any(row["kind"] == "fetch" for row in facts.expired):
        notes.append("已排除失效规则")
    if "账号" in origins:
        notes.append("仅统计本插件，账号余量未知")
    limits = (interval, batch, daily) if origins else manual
    return FetchPlan(limits, "，".join(notes), tuple(sorted(windows.items())),
                     blocked=not origins and manual is None, identity=(*facts.identity, identity.endpoint))
