"""纯计算任务的本次生效值。只供新增和预览使用，不改持久配置或任务状态。"""
from dataclasses import dataclass, field

from .site_rules import SiteRules


@dataclass
class Decision:
    upload: int | None = None
    label: str | None = None
    notes: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    facts: SiteRules | None = None

    def preview(self):
        return dict(upload=self.upload, label=self.label, notes=self.notes, blocked=self.blocked)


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
        result.upload = facts.upload_kib(task.up_speed)
    except ValueError:
        result.blocked.append("单种上限无法安全换算为正整数 KiB/s")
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
                result.blocked.append("合计上传限制不能折为单种，需核实合计保障")
            elif row.get("when"):
                result.blocked.append("单种上传限制的适用条件待核实")
            else:
                result.notes.append(f"单种 {value} {row['unit']}，与手填上限取低值")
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
