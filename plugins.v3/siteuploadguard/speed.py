"""
qB 单种上传限制。单种规则与站点总限分开，不接受作用域间换算。
"""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from .site_rules import _UNITS, read_site_rules


def upload_bps(value, unit):
    """
    以站规原单位换算为 qB 整数 B/s，向下取整。仅接受可表示的正值。
    """
    if type(value) not in (int, float, Decimal) or unit not in _UNITS:
        raise ValueError
    number = Decimal(str(value))
    if not number.is_finite() or not -12 <= number.adjusted() <= 12:
        raise ValueError
    result = Fraction(number) * _UNITS[unit] // 8
    if not 1 <= result <= 2147483647:
        raise ValueError
    return result


@dataclass(frozen=True)
class Decision:
    """
    本轮单种上限及只供本地详情显示的理由。证据仅供写前比较。
    """
    cap: int | None
    reason: str
    evidence: tuple = ()


def decide(rule, config_path=None, sites=None):
    """
    手动模式不接触站规。智能模式独立核实当前站点及未过期的无条件单种硬限。
    """
    manual = rule.get("limit_kib")
    cap = upload_bps(manual, "KiB/s") if manual else None
    if config_path is None:
        return Decision(cap, "手动模式")
    try:
        rows = sites()
        site, = [s for s in rows if s.id == rule["site"]]
        if site.is_active is not True or site.public not in (False, 0) or site.name != rule["site_name"]:
            raise ValueError
        domain = site.domain.lower().removesuffix(".")
        if domain.endswith(".") or sum(
            (s.domain or "").lower().removesuffix(".") == domain for s in rows
        ) != 1:
            raise ValueError
        facts = read_site_rules(config_path, site.id, source="moviepilot", domain=domain)
    except (ValueError, AttributeError, LookupError, TypeError, OSError, RuntimeError):
        return Decision(cap, "站点身份或站规不可核实，仅保留手填")
    limits = []
    notes = []
    evidence = []
    for row in facts.hard:
        if row["kind"] != "upload":
            continue
        evidence.append(row)
        if row["scope"] != "torrent":
            notes.append("账号或站点合计不折算为单种")
        elif row.get("when"):
            notes.append("适用条件待核")
        else:
            try:
                limit = upload_bps(row["value"], row["unit"])
            except ValueError:
                return Decision(None, "单种硬限超出整数 B/s 范围，跳过本次设置")
            limits.append(limit)
            notes.append(f"单种硬限 {row['value']} {row['unit']}")
    if any(row["kind"] == "upload" for row in facts.expired):
        notes.append("有效期外的限制不参与")
    if any(row["kind"] == "upload" for row in facts.advisory):
        notes.append("提示不参与")
    if limits:
        cap = min(limits + ([cap] if cap else []))
        notes.append("与正手填上限取低")
    else:
        notes.append("无适用单种硬限，仅保留手填")
    return Decision(cap, "，".join(notes), (facts.identity, *evidence))


def describe(rule, decision, target):
    """
    按配置顺序展示，不暴露站点身份、任务或规则来源正文。
    """
    value = rule.get("limit_kib")
    manual = "未设" if value is None else f"{value} KiB/s" if value else "无限"
    limit = f"{decision.cap} B/s" if decision.cap else "不下发"
    budget = rule.get("budget_kib")
    total = f"{budget} KiB/s（按匹配数量另行收紧）" if budget else "未设"
    effective = f"{target} B/s" if target else "无匹配或不下发"
    return f"手填 {manual} · 单种 {limit} · 手填合计 {total} · 本轮候选 {effective} · {decision.reason}"
