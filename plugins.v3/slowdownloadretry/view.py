"""原生设置和只读记录。文本与子组件分开传给宿主。"""

from datetime import datetime

from .rules import options


def node(component, content=None, **props):
    result = {"component": component, "props": props}
    if isinstance(content, str):
        result["text"] = content
    elif content is not None:
        result["content"] = content
    return result


def line(text, css="text-body-2"):
    return node("div", text, **{"class": css})


def grid(*children):
    return node("VRow", list(children), dense=True, **{"class": "mb-2"})


def col(child, width=12):
    return node("VCol", [child], cols=12, sm=width)


def _feedback(key, label):
    """仅插入固定字段名和文案。输入值由宿主表单响应式读取。"""
    value = f"Number(model.{key})"
    tests = [
        (f"!String(model.{key} ?? '').trim()", f"请填写{label}"),
        (f"!Number.isFinite({value}) || {value} <= 0", f"{label}必须大于 0"),
    ]
    if key in ("maximum", "growth"):
        tests.append((f"{value} > 100", f"{label}不能超过 100"))
    if key == "interval":
        tests.append((f"!Number.isInteger({value})", "检查间隔须为整数分钟"))
    if key in ("interval", "hours"):
        tests.append(
            (
                "Number(model.hours) > 0 && Number(model.interval) > Number(model.hours) * 60",
                "检查间隔不能超过观察时长",
            )
        )
    return (
        "{{ "
        + "".join(f"({condition}) ? '{message}' : " for condition, message in tests)
        + "'' }}"
    )


def form(sites, downloaders):
    defaults = options({})
    defaults.update(sites=list(sites), downloaders=downloaders)

    def field(model, label, kind="VTextField", width=6, **props):
        return col(
            node(kind, model=model, label=label, density="comfortable", **props), width
        )

    def number(key, label, unit, width=6):
        limits = {"max": 100} if key in ("growth", "maximum") else {}
        return field(
            key,
            label,
            width=width,
            type="number",
            suffix=unit,
            min=1 if key == "interval" else 0,
            step=1 if key == "interval" else "any",
            required=True,
            **{"error-messages": _feedback(key, label), "hide-details": "auto"},
            **limits,
        )

    advanced = grid(
        number("interval", "检查间隔", "分钟"), number("days", "黑名单有效期", "天")
    )
    return [
        node(
            "VForm",
            [
                grid(
                    field("enabled", "启用换源", "VSwitch"),
                    field("notify", "通知", "VSwitch"),
                ),
                grid(
                    number("hours", "观察时长", "小时", 4),
                    number("growth", "最低增长", "个百分点", 4),
                    number("maximum", "进度上限", "%", 4),
                ),
                node(
                    "VAlert",
                    text="增长低于最低值才换源。超过进度上限或命中排除标签的任务会保留。",
                    variant="tonal",
                    density="compact",
                    type="info",
                    **{"class": "mb-4"},
                ),
                grid(
                    field(
                        "downloaders",
                        "下载器",
                        "VSelect",
                        items=downloaders,
                        multiple=True,
                        chips=True,
                        clearable=True,
                    ),
                    field(
                        "sites",
                        "参与站点",
                        "VSelect",
                        items=[{"title": v, "value": k} for k, v in sites.items()],
                        multiple=True,
                        chips=True,
                        clearable=True,
                        hint="按原下载站点筛选，留空全部跳过。补搜沿用原订阅。",
                        **{"persistent-hint": True},
                    ),
                ),
                grid(
                    field(
                        "tags",
                        "排除标签",
                        width=12,
                        clearable=True,
                        hint="按完整标签匹配，逗号分隔。请为保种任务添加保护标签。",
                        **{"persistent-hint": True},
                    )
                ),
                node(
                    "VAlert",
                    text="换源会移除原任务并清理独占的未完成文件。共享或归属不明的文件保留。",
                    type="warning",
                    variant="tonal",
                    density="compact",
                    **{"class": "mb-3"},
                ),
                node(
                    "VExpansionPanels",
                    [
                        node(
                            "VExpansionPanel",
                            [
                                node("VExpansionPanelTitle", "检查与黑名单"),
                                node(
                                    "VExpansionPanelText",
                                    [
                                        advanced,
                                        line(
                                            "黑名单到期后资源可再次入选，换源记录永久保留。",
                                            "text-caption",
                                        ),
                                    ],
                                ),
                            ],
                        )
                    ],
                    variant="accordion",
                ),
            ],
        )
    ], defaults


def page(enabled, report, history):
    state = "监测中" if enabled else "监测已关闭"
    last = "上次检查 " + report["date"] if report.get("date") else "暂无检查记录"
    rows = [
        node(
            "VAlert",
            title=state,
            text=last,
            type="success" if enabled else "info",
            variant="tonal",
            density="compact",
        )
    ]

    def section(title, lines, empty):
        rows.append(
            line(
                f"{title} · {len(lines)}", "text-subtitle-1 font-weight-bold mt-4 mb-2"
            )
        )
        rows.append(
            node(
                "VCard",
                [line(item, "text-body-2 pa-3") for item in lines[:30] or [empty]],
                variant="outlined",
            )
        )
        if len(lines) > 30:
            rows.append(line(f"显示最近 30 条，共 {len(lines)} 条", "text-caption"))

    section("观察中的下载", report.get("rows", []), "暂无观察任务")
    section("跳过原因", report.get("skipped", []), "暂无跳过记录")
    section(
        "换源记录",
        [
            f"{r['date']}　{r['title']} · {r['site']} · {r['client']}　{r['reason']}　{r['result']}　排除至 {datetime.fromtimestamp(r['until']):%Y-%m-%d %H:%M}"
            for r in reversed(history)
        ],
        "暂无换源记录",
    )
    return [node("div", rows, **{"class": "pb-12"})]
