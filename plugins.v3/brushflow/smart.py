"""纯计算任务的本次生效值。只供新增和预览使用，不改持久配置或任务状态。"""
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from .site_rules import SiteRules, _UNITS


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


def manual_bps(value):
    """旧表单的空值和 0 均表示未指定，不交给正上限换算器。"""
    return upload_bps(value, "KiB/s") if value else None


def submission_limit(bps: int | None, *, qb: bool, role=None) -> int | None:
    """双端仅在提交边界按当前已验证角色进一步收紧，不参与单种规则推导。"""
    if bps is not None and (type(bps) is not int or bps <= 0):
        raise ValueError("单种上限无效")
    if role is not None:
        cap = role["uploadLimitBps"]
        if not qb or type(cap) is not int or cap < 0:
            raise ValueError("角色总限待核")
        if cap:
            bps = min(bps or cap, upload_bps(cap, "B/s"))
    if bps is None or qb:
        return bps
    if bps < 1024:
        raise ValueError("Transmission 上限不足 1 个整单位，无法安全提交")
    return bps // 1024


@dataclass
class Decision:
    bps: int | None = None
    rule_bps: int | None = None
    label: str | None = None
    notes: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    facts: SiteRules | None = None

    def preview(self):
        # 保留旧界面整 KiB/s 参考字段。实际提交只用字节值。
        return dict(upload=self.bps // 1024 if self.bps and self.bps >= 1024 else None, rule_bps=self.rule_bps,
                    torrent_bps=self.bps, label=self.label, notes=self.notes, blocked=self.blocked)


def evaluate(task, facts: SiteRules) -> Decision:
    """无法确认账号余量时不拆分额度，阈值只解释触发条件，不作为解除证据。"""
    result = Decision(facts=facts)
    if not task.strict_admission or not task.except_subscribe or not task.freeleech:
        result.blocked.append("请启用严格准入、免费筛选和排除订阅")
    if not task.min_free_minutes:
        result.blocked.append("缺少最少剩余免费分钟")
    if not facts.hard:
        result.blocked.append("暂无有效硬约束")
    if facts.expired or facts.advisory:
        result.notes.append(f"{len(facts.expired)} 项不在有效期，{len(facts.advisory)} 项仅提示")
    try:
        result.rule_bps = min(
            (upload_bps(row["value"], row["unit"]) for row in facts.hard
             if row["kind"] == "upload" and row["scope"] == "torrent" and not row.get("when")),
            default=None,
        )
        manual = manual_bps(task.up_speed)
        result.bps = min((v for v in (manual, result.rule_bps) if v is not None), default=None)
        if manual and result.rule_bps:
            result.notes.append("采用较低的手填值" if manual < result.rule_bps else "按站规限制单种上传")
    except ValueError:
        result.blocked.append("单种上限无法安全换算为正整数 B/s")
    # 已失效的单种限制不能变成无限。不同作用域或仅提示的记录不参与取低。
    if any(r["kind"] == "upload" and r["scope"] == "torrent" and r["constraint"] == "hard"
           for r in facts.expired) and not any(
        r["kind"] == "upload" and r["scope"] == "torrent" for r in facts.hard
    ):
        result.blocked.append("单种上限已失效，待核实")
    labels = set()
    for row in facts.hard:
        kind, scope, value = row["kind"], row["scope"], row["value"]
        if kind == "upload":
            if scope != "torrent":
                result.blocked.append("合计上传上限待核，不能折为单种")
            elif row.get("when"):
                result.blocked.append("单种上传限制的适用条件待核实")
            else:
                result.notes.append(f"站规单种上限 {value} {row['unit']}")
        elif kind == "fetch":
            scope = {"account": "账号", "site": "站点", "torrent": "单种"}[scope]
            obj = "请求" if row["countObject"] == "request" else "种子"
            if row["unit"] == "count":
                window = "滚动" if row["windowType"] == "rolling" else "固定"
                result.blocked.append(f"{scope} {window} {row['windowSeconds']} 秒 {value} 个{obj}，余量未知")
            else:
                result.blocked.append(f"{scope} {obj}间隔 {value} 秒，上次时间未知")
        elif kind == "free":
            if row.get("when"):
                result.blocked.append("优惠适用条件待核实")
            else:
                result.notes.append("优惠到期即失效，不推算固定时长")
        elif value == "all":
            if not task.site_hr_active:
                result.blocked.append("已核全站考核，需使用全站保护")
        elif value == "exempt":
            labels.add(row["when"]["label"])
        else:
            result.notes.append(f"标记种下载达 {value}% 触发考核，不以进度判定解除")
    if not any(r["kind"] == "upload" and r["scope"] == "torrent" for r in facts.hard):
        result.notes.append("缺少有效单种上限，保留手填设置")
    if task.min_free_minutes:
        result.notes.append(f"按实际免费截止时间保留至少 {task.min_free_minutes} 分钟，并核对下载限速")
    if task.site_hr_active:
        result.notes.append("全站保护，免费种同样保留")
        if task.hr == "yes":
            result.blocked.append("全站考核与排除 H&R 冲突")
    else:
        if len(labels) == 1:
            result.label = next(iter(labels))
        if task.hr != "yes" or not result.label or task.non_hr_label not in (None, result.label):
            result.blocked.append("须排除 H&R 且有唯一已核免考核标签，不能只凭默认否定值")
    return result
