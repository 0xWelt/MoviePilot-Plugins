"""按 MoviePilot 现有下载器和站点设置上传上限。"""

import json
from threading import RLock
from uuid import uuid4

from app.db.oper.site import SiteOper
from app.schemas.types import EventType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.plugin.base import _PluginBase
from app.sdk.services import DownloaderHelper, ServiceConfigHelper

from .known import resolve
from .limits import apply_batch, apply_one, as_bytes, as_kib, global_limit, set_global, site_key


def _field(component, model, label, **props):
    """构造宿主原生表单控件。"""
    return {"component": component, "props": {"model": model, "label": label, **props}}


def _text(message):
    """只展示说明，不将实例连接或分流加入配置。"""
    return {"component": "VAlert", "props": {"variant": "tonal", "text": message}}


def _grid(controls, width=6):
    """宽屏并排展示短字段，小屏自动换为单列。"""
    return {"component": "VRow", "props": {"dense": True, "class": "mb-2"}, "content": [
        {"component": "VCol", "props": {"cols": 12, "sm": width}, "content": [control]}
        for control in controls
    ]}


def _panel(title, content):
    """低频操作按需展开。"""
    return {"component": "VExpansionPanel", "content": [
        {"component": "VExpansionPanelTitle", "text": title},
        {"component": "VExpansionPanelText", "content": content},
    ]}


def _section(title, note):
    return {"component": "VAlert", "props": {
        "variant": "tonal", "density": "compact", "border": "start", "border-color": "primary",
        "class": "mb-3 mt-2", "title": title, "text": note,
    }}


def _rate(key, label, hint):
    """用宿主原生绑定给出即时提示，保存时仍按整数 B/s 独立校验。"""
    # 只引用内部生成的模型键，不把用户输入、下载器名或站点名拼进表达式。
    value = f"model[{json.dumps(key)}]"
    blank = '""' if key.startswith("site_") else '"请填写全局上限，0 表示不限"'
    error = (
        "{{ "
        f'String({value} ?? "").trim() === "" ? {blank} : '
        f'Number({value}) === 0 || (Number({value}) >= 1 / 1024 && Number({value}) < 2097152) '
        '? "" : "请输入非负数，正值范围为 1 B/s 至 2,147,483,647 B/s" }}'
    )
    return _field("VTextField", key, label, suffix="KiB/s", inputmode="decimal",
                  density="compact", hint=hint, **{"persistent-hint": True, "error-messages": error})


def _display(value):
    if not value:
        return "不限"
    if value % 1000000 == 0:
        return f"{value // 1000000} MB/s"
    if value % 1048576 == 0:
        return f"{value // 1048576} MiB/s"
    return f"{as_kib(value)} KiB/s"


def _clients():
    """只复用已启用且名称唯一的 qB 实例，不能按默认端回退。"""
    configs = ServiceConfigHelper.get_downloader_configs()
    services = list(DownloaderHelper().iterate_module_instances())
    clients = {}
    for conf in configs:
        if not conf.enabled or conf.type != "qbittorrent" or not conf.name:
            continue
        matches = [s for s in services if s.name == conf.name and s.type == conf.type]
        if len(matches) == 1 and sum(c.name == conf.name for c in configs) == 1:
            client = getattr(matches[0].instance, "qbc", None)
            if client is not None:
                clients[conf.name] = client
    return configs, clients


def _sites():
    """每次从宿主读取站点，未指定下载器时保留空归属。"""
    return SiteOper().list_order_by_pri()


def _manual(config, site):
    """兼容旧版按编号和名称匹配的手填值，清空后的显式空值不再回退。"""
    key = site_key(site)
    if key in config:
        return config[key]
    try:
        rows = json.loads(config.get("rules") or "[]")
        row, = [r for r in rows if r.get("site") == site.id and r.get("site_name") == site.name]
        return row.get("limit_kib", "")
    except (TypeError, AttributeError, ValueError):
        return ""


class SiteUploadGuard(_PluginBase):
    """下载器全局限速由 qB 保持，单种限速只处理新建事件和本次指定的存量。"""

    plugin_name = "站点上传限速"
    plugin_desc = "逐台设置全局上传上限，按站手填单种上限，智能模式仅补空白。"
    plugin_icon = "Qbittorrent_A.png"
    plugin_version = "2.1.2"
    plugin_author = "0xWelt"
    author_url = "https://github.com/0xWelt"
    plugin_config_prefix = "siteuploadguard_"
    plugin_order = 1
    auth_level = 1

    _enabled = False
    _result = "尚未执行"
    _lock = RLock()

    def init_plugin(self, config=None):
        """只消费本实例发出的表单，先清除一次性字段，防止启动、重载或重复保存重放。"""
        with self._lock:
            config = dict(config or {})
            forms = self.__dict__.setdefault("_forms", {})
            token = next((k for k in forms if any(key.startswith(k + "_") for key in config)), None)
            snapshot = forms.pop(token) if token else None
            if snapshot is not None:
                # 宿主先持久化表单再初始化。非法输入不能覆盖原规则或触发同次批量操作。
                try:
                    for key, raw in config.items():
                        if key.startswith("site_"):
                            as_bytes(raw)
                    for name, field, previous, _ in snapshot:
                        if previous is not None and as_bytes(config.get(field)) is None:
                            raise ValueError
                except ValueError:
                    restored = self.update_config(self._config)
                    self._result = ("输入无效，全局不可留空，上限须为非负数且正值至少为 1 B/s。"
                                    + ("已保留原配置" if restored else "原配置恢复未确认，请重新核对"))
                    return
            self._enabled = config.get("enabled") is True and config.get("mode", "new") == "new"
            previous_config = getattr(self, "_config", {})
            self._config = {k: v for k, v in config.items() if not k.startswith("edit_")}
            if snapshot is None:
                return
            self._config.pop("mode", None)
            self._enabled = config.get("enabled") is True
            if not self.update_config(self._config):
                self._result = "未确认保存，未操作下载器"
                return
            self._apply(config, snapshot, previous_config)

    def _limit(self, site, sites):
        """只在智能模式且手填为空时读取本地建议。"""
        return resolve(_manual(self._config, site), self._config.get("smart_mode"), settings.CONFIG_PATH, site, sites)

    def _apply(self, config, snapshot, previous_config):
        """逐台处理明确变更，故障只影响当前实例。"""
        notes = []
        try:
            _, clients = _clients()
        except Exception:
            self._result = "下载器列表不可用，未提交修改"
            return
        for name, field, previous, client in snapshot:
            if clients.get(name) is not client:
                notes.append(f"{name}：连接已变化，请重新打开设置")
                continue
            try:
                value = as_bytes(config.get(field))
                if value is not None and value != previous:
                    set_global(client, previous, value)
                    notes.append(f"{name}：全局已核实 {as_kib(value)} KiB/s")
            except Exception:
                notes.append(f"{name}：全局变更未确认，请重新读取")
            selected = config.get(field + "_site")
            if not selected:
                continue
            if not self._enabled:
                notes.append(f"{name}：单种限速未启用，已跳过存量")
                continue
            try:
                sites = _sites()
                site, = [s for s in sites if site_key(s) == selected]
                limit = self._limit(site, sites)
                if limit is None:
                    notes.append(f"{name}：未设单种上限，未应用")
                    continue
                # 手填切回自动的同一次保存，仅接管无限速和原站点手填值。
                prior = as_bytes(_manual(previous_config, site))
                switching = prior is not None and as_bytes(_manual(self._config, site)) is None
                changed, failed = apply_batch(client, sites, site, limit, prior if switching else None)
                notes.append(f"{name} · {site.name}：已修改 {changed}，未确认 {failed}")
            except Exception:
                notes.append(f"{name}：批量操作未完成")
        self._result = "；".join(notes) or "没有下载器变更"

    @eventmanager.register(EventType.DownloadAdded)
    def download_added(self, event: Event):
        """只接受新建任务的真实下载器、哈希和来源站点，不重定向到站点配置的实例。"""
        with self._lock:
            data = getattr(event, "event_data", None) or {}
            if not self._enabled or data.get("task_action") != "created":
                return
            torrent = getattr(data.get("context"), "torrent_info", None)
            sid = getattr(torrent, "site", None)
            if type(sid) is not int or not data.get("downloader"):
                return
            try:
                sites = _sites()
                site, = [s for s in sites if s.id == sid]
                limit = self._limit(site, sites)
                if limit is not None:
                    client = _clients()[1][data["downloader"]]
                    apply_one(client, data["hash"], limit)
            except Exception:
                self._result = "新增任务限速未确认，请按下载器和站点手动应用"

    def get_form(self):
        """在原生表单中分开展示全局值、单种规则和一次性选择。"""
        with self._lock:
            configs, clients = _clients()
            try:
                sites = _sites()
            except Exception:
                sites = []
            enabled = [c.name for c in configs if c.enabled]
            default = next((c.name for c in configs if c.enabled and c.default), next(iter(enabled), None))
            token = "edit_" + uuid4().hex
            snapshot, globals_, batches, rules = [], [], [], []
            model = {"enabled": False, "smart_mode": False}
            switches = [_field("VSwitch", "enabled", "启用单种限速", **{"hide-details": True})]
            switches.append(_field("VSwitch", "smart_mode", "智能模式", **{"hide-details": True}))
            fields = [_grid(switches)]
            if self._result != "尚未执行":
                fields.append(_text("上次操作 · " + self._result))
            options = [{"title": s.name, "value": site_key(s)} for s in sites]
            names = {c.name for c in configs}
            for idx, c in enumerate(configs):
                title = (c.name or "未命名") + ("（默认）" if default and c.name == default else "")
                group = [s.name for s in sites if c.name and s.downloader == c.name]
                route = "指定站点 · " + "、".join(group) if group else "无明确指定的站点"
                client = clients.get(c.name)
                if client is None:
                    reason = "未启用" if not c.enabled else "连接不可用"
                    globals_.append(_text(f"{title} · {reason}"))
                    continue
                field = f"{token}_{idx}"
                try:
                    current = global_limit(client)
                except Exception:
                    current = None
                if current is None:
                    globals_.append(_text(f"{title} · 无法读取当前全局上限"))
                else:
                    model[field] = as_kib(current)
                    globals_.append(_rate(field, f"{title} · 全局上传上限", f"当前{_display(current)} ｜ {route}"))
                if options:
                    model[field + "_site"] = None
                    batches.append(_field("VSelect", field + "_site", f"{c.name} · 选择站点",
                                          items=options, clearable=True, density="compact",
                                          **{"hide-details": True}))
                snapshot.append((c.name, field, current, client))
            fields.append(_section("单种覆盖", "留空按站规，无建议不下发。0 表示不限。未指定按实际下载器执行。"))
            for site in sites:
                key = site_key(site)
                model[key] = _manual(self._config, site)
                route = site.downloader or "未指定"
                if site.downloader and site.downloader not in names:
                    route += "（不可用）"
                suggested = resolve(None, True, settings.CONFIG_PATH, site, sites)
                automatic = f"智能站规 · {_display(suggested)}" if suggested else "无单种建议 · 不下发"
                blank = f'model.smart_mode ? {json.dumps(automatic, ensure_ascii=False)} : "智能已关 · 不下发"'
                value = f"model[{json.dumps(key)}]"
                hint = ("{{ !model.enabled ? '单种已停用' : "
                        f"String({value} ?? '').trim() ? (Number({value}) === 0 ? '手填 · 不限' : '手填优先') : "
                        + blank + " }}")
                rules.append(_rate(key, f"{site.name} · {route}", hint))
            fields.append(_grid(rules) if rules else _text("无可用站点，仍可设置全局上传上限"))
            panels = [_panel("下载器全局上限", [
                _text("由 qB 保留，0 表示不限。"), _grid(globals_) if globals_ else _text("未配置下载器")
            ])]
            if batches:
                panels.append(_panel("应用到存量 · 仅本次", [
                    _text("保存时更新选定站点的已有任务，留空跳过。"), _grid(batches)
                ]))
            fields.append({"component": "VExpansionPanels", "props": {"multiple": True}, "content": panels})
            forms = self.__dict__.setdefault("_forms", {})
            if len(forms) >= 16:
                forms.pop(next(iter(forms)))
            forms[token] = snapshot
            return [{"component": "VForm", "content": fields}], model

    def get_page(self):
        """按站点显示新增任务规则，原生上限只读一次，不扫描存量。"""
        with self._lock:
            try:
                sites = _sites()
            except Exception:
                return [_text("站点读取失败")]
            try:
                configs, clients = _clients()
            except Exception:
                configs, clients = [], {}
            active = [c for c in configs if c.enabled]
            default = next((c.name for c in active if c.default), active[0].name if active else None)
            caps = {}
            for name, client in clients.items():
                try:
                    caps[name] = _display(global_limit(client))
                except Exception:
                    caps[name] = "读取失败"
            cards = []
            for site in sites:
                name = site.downloader or default
                route = site.downloader or (f"默认 {name}" if name else "未指定")
                single = "已停用"
                if self._enabled:
                    try:
                        limit = self._limit(site, sites)
                        source = "手填" if as_bytes(_manual(self._config, site)) is not None else "智能站规"
                        single = "不下发" if limit is None else f"{source} · {_display(limit)}"
                    except ValueError:
                        single = "输入无效"
                cards.append(_section(f"{site.name} · {route}",
                                      f"单种 {single} ｜ 全局 {caps.get(name, '不可用')}"))
            page = [_text("新增任务按实际下载器执行，全局上限由下载器共享。"),
                    _grid(cards) if cards else _text("暂无站点")]
            if self._result != "尚未执行":
                page.append(_text(self._result))
            return page

    def get_state(self):
        """仅单种限速依赖插件运行状态。"""
        return self._enabled

    @staticmethod
    def get_api():
        """不额外开放端点。"""
        return []

    def stop_service(self):
        """停用时不撤销已保存的下载器上限。"""
        with self._lock:
            self._enabled = False
            self.__dict__.pop("_forms", None)
