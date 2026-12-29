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


def edited_limits(text, config):
    """只覆盖实际提交的字段，未展示的站点保留原值。"""
    rules = parse_limits(text)
    changes = {}
    for name, value in config.items():
        match = re.fullmatch(r"fetch_(default|[0-9]+)_(interval|round|daily)", name)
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


def resolve(rules, key):
    """站点手填逐项优先于通用值。"""
    values = tuple(v if v is not None else base for v, base in
                   zip(rules.get(key, EMPTY), rules.get("*", EMPTY)))
    return values if values != EMPTY else None


def fields(model, key, values):
    cols = []
    for field, label, value in zip(FIELDS, LABELS, values):
        name = f"fetch_{'default' if key == '*' else key}_{field}"
        model[name] = "" if value is None else str(value)
        props = {"model": name, "label": label, "type": "number", "step": 1,
                 "min": 0 if field == "interval" else 1, "clearable": True,
                 "density": "compact", "variant": "outlined"}
        if field == "interval":
            props["max"] = 86400
        cols.append({"component": "VCol", "props": {"cols": 12, "md": 4},
                     "content": [{"component": "VTextField", "props": props}]})
    return {"component": "VRow", "props": {"dense": True}, "content": cols}


def build_form(options, rules, text):
    """按站点折叠展示，旧配置损坏时保留原文供修复。"""
    model = {"site_request_limits": text}
    if rules is None:
        return [{"component": "VTextarea", "props": {
            "model": "site_request_limits", "label": "限频配置无效，取种已暂停",
            "hint": "逐行填写站点 ID 或 *、间隔秒数、每轮上限、滚动 24 小时上限。空项写 -。",
            "persistent-hint": True}}], model
    panels = []
    sites = {site_key(o["value"]): o["title"] for o in options}
    for key, title in sites.items():
        if not key.isascii() or not key.isdecimal():
            continue
        panels.append({"component": "VExpansionPanel", "content": [
            {"component": "VExpansionPanelTitle", "text": title},
            {"component": "VExpansionPanelText", "content": [
                fields(model, key, rules.get(key, EMPTY))
            ]}
        ]})
    return [
        {"component": "div", "props": {"class": "text-subtitle-1 mb-1"}, "text": "取种限制 · 通用值"},
        {"component": "div", "props": {"class": "text-body-2 mb-3"},
         "text": "各站独立计数，同一站所有下载器共用额度。展开站点可逐项覆盖。全部留空沿用原策略。"},
        fields(model, "*", rules.get("*", EMPTY)),
        {"component": "VExpansionPanels", "props": {"variant": "accordion"}, "content": panels},
    ], model
