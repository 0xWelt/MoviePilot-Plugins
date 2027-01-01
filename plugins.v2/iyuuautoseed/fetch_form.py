"""分站取种设置。表单逐字段编辑，持久配置仍使用原站点 ID 和四列文本。"""

import re

from app.plugins.iyuuautoseed.routing import site_key

FIELDS = ("interval", "round", "daily")
LABELS = ("最小间隔（秒）", "每轮上限", "滚动 24 小时上限")
EMPTY = (None, None, None)


def parse_limits(text: str) -> dict:
    """兼容旧版四列整数，用短横线表示单个未填写的字段。"""
    if not isinstance(text, str):
        raise ValueError("应填写文本")
    rules = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        match = re.fullmatch(r"\s*(\*|[0-9]+)\s+([0-9]+|-)\s+([0-9]+|-)\s+([0-9]+|-)\s*", line)
        if not match:
            raise ValueError(f"第 {number} 行格式错误")
        key = site_key(match[1])
        limits = tuple(None if value == "-" else int(value) for value in match.groups()[1:])
        if key in rules or (limits[0] or 0) > 86400 or 0 in limits[1:]:
            raise ValueError(f"第 {number} 行站点重复或数值越界")
        rules[key] = limits
    return rules


def edited_limits(text, config, prefix="fetch"):
    """只覆盖实际提交的字段，未展示的站点保留原值。"""
    rules = parse_limits(text)
    changes = {}
    for name, value in config.items():
        match = re.fullmatch(rf"{prefix}_(default|[0-9]+)_(interval|round|daily)", name)
        if not match:
            continue
        key = "*" if match[1] == "default" else site_key(match[1])
        row = changes.setdefault(key, list(rules.get(key, EMPTY)))
        raw = "" if value is None else str(value).strip()
        if raw and not re.fullmatch("[0-9]+", raw):
            raw = "?"  # 交给解析器拒绝，保留行号供原文修复。
        row[FIELDS.index(match[2])] = raw or None
    if not changes:
        return text
    rules.update(changes)
    return "\n".join(
        " ".join([key, *("-" if v is None else str(v) for v in row)])
        for key, row in rules.items() if any(v is not None for v in row)
    )


def decisions(rules, key, suggestions=None):
    """设置摘要和实际取种共用同一决策。显式零也是手填值。"""
    layers = (
        ("单站手填", rules.get(key, EMPTY)),
        ("通用手填", rules.get("*", EMPTY)),
        ("站规建议", (suggestions or {}).get(key, EMPTY)),
    )
    return tuple(next(((row[i], source) for source, row in layers if row[i] is not None),
                      (None, "未设置")) for i in range(len(FIELDS)))


def resolve(rules, key, suggestions=None):
    values = tuple(value for value, _ in decisions(rules, key, suggestions))
    return values if values != EMPTY else None


def summary(rules, key, suggestions):
    """仅展示已保存值。缺省候选数和实际出站请求数分开说明。"""
    parts = []
    for (value, source), label, unit in zip(
        decisions(rules, key, suggestions), ("间隔", "每轮", "24 小时"), ("秒", "次", "次")
    ):
        parts.append(f"{label} {value} {unit}（{source}）" if value is not None else f"{label} 未设置")
    if not resolve(rules, key, suggestions):
        return "原策略 · 每轮最多检查 100 个候选，未设置请求限制"
    return " · ".join(parts)


def fields(model, key, values, prefix="fetch"):
    cols = []
    for field, label, value in zip(FIELDS, LABELS, values):
        name = f"{prefix}_{'default' if key == '*' else key}_{field}"
        model[name] = "" if value is None else str(value)
        props = {"model": name, "label": label, "type": "number", "step": 1,
                 "min": 0 if field == "interval" else 1, "clearable": True,
                 "density": "compact", "variant": "outlined"}
        if field == "interval":
            props["max"] = 86400
        cols.append({"component": "VCol", "props": {"cols": 12, "md": 4},
                     "content": [{"component": "VTextField", "props": props}]})
    return {"component": "VRow", "props": {"dense": True}, "content": cols}


def caption(text):
    return {"component": "div", "props": {"class": "text-body-2 mb-3"}, "text": text}


def build_form(options, rules, text, smart=False, suggestions=None, suggestion_text=""):
    """分开存储手填值与本站建议，界面重开时绝不把推导值回填为手填。"""
    model = {"site_request_limits": text, "site_request_suggestions": suggestion_text,
             "smart_fetch": smart}
    switch = {"component": "VSwitch", "props": {
        "model": "smart_fetch", "label": "智能匹配取种规则", "color": "primary", "hide-details": True}}
    if rules is None or (suggestions is None and suggestion_text):
        errors = [switch]
        for name, label, invalid in (
            ("site_request_limits", "手填限制", rules is None),
            ("site_request_suggestions", "站规建议", suggestions is None and suggestion_text)
        ):
            if invalid:
                errors.append({"component": "VTextarea", "props": {
                    "model": name, "label": f"{label}格式错误，请修正",
                    "hint": "逐行填写站点 ID、间隔秒数、每轮上限、滚动 24 小时上限。空项写 -。通用手填用 *。",
                    "persistent-hint": True}})
        return errors, model
    panels = []
    sites = {site_key(o["value"]): o["title"] for o in options}
    for key, title in sites.items():
        if not key.isascii() or not key.isdecimal():
            continue
        panels.append({"component": "VExpansionPanel", "content": [
            {"component": "VExpansionPanelTitle", "content": [
                {"component": "div", "content": [
                    {"component": "div", "props": {"class": "font-weight-medium"}, "text": title},
                    {"component": "div", "props": {"class": "text-caption mt-1"},
                     "text": summary(rules, key, suggestions if smart else None)}
                ]}
            ]},
            {"component": "VExpansionPanelText", "content": [
                caption("单站手填 · 留空继承通用值"),
                fields(model, key, rules.get(key, EMPTY)),
                caption("本站取种规则 · 仅智能模式使用，按站点 ID 保存到本插件"),
                fields(model, key, (suggestions or {}).get(key, EMPTY), "suggest")
            ]}
        ]})
    return [
        {"component": "div", "props": {"class": "text-subtitle-1"}, "text": "取种限制"},
        switch,
        caption("单站手填优先，其次为通用手填。开启智能匹配后，余下空项使用本站建议。"
                "间隔填 0 表示不等待。清空手填后保存并重开，可查看新的生效值。"),
        caption("通用手填 · 各站独立计数，同一站所有下载器共用额度"),
        fields(model, "*", rules.get("*", EMPTY)),
        caption("已保存的生效值 · 展开站点编辑手填值和建议"),
        {"component": "VExpansionPanels", "props": {"variant": "accordion"}, "content": panels},
    ], model
