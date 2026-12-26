"""
以 MoviePilot 现有 qBittorrent 实例为新增私有任务设置上传上限。
"""

import re
from threading import RLock

from app.db.oper.site import SiteOper
from app.schemas.types import EventType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin.base import _PluginBase
from app.sdk.queries import list_download_history
from app.sdk.services import DownloaderHelper
from qbittorrentapi import APIError

from .guard import load, preview, receipt, reconcile, suspend
from .policy import parse_rules
from .speed import decide, describe


class SiteUploadGuard(_PluginBase):
    """
    单下载器上传保护，默认关闭。事件和宿主调度共用串行入口。
    """

    plugin_name = "私有任务上传保护"
    plugin_desc = "核对私有来源，可按本地已核站规和手填值收紧新增任务的单种上传上限。"
    plugin_icon = "Qbittorrent_A.png"
    plugin_version = "1.2.0"
    plugin_author = "0xWelt"
    author_url = "https://github.com/0xWelt"
    plugin_config_prefix = "siteuploadguard_"
    plugin_order = 50
    auth_level = 1
    _enabled = False
    _mode = "preview"
    _name = ""
    _restore = ""
    _rules = None
    _smart = False
    _details = ()
    _summary = "尚未运行"
    _lock = RLock()

    def init_plugin(self, config=None):
        """
        配置无效时保持停用。预览和单项恢复均不注册后台调度。
        """
        self.stop_service()
        with self._lock:
            config = config or {}
            self._summary = "已停用"
            self._details = ()
            try:
                if config.get("enabled") is not True or config.get("mode") != "new":
                    suspend(self.get_data_path())
                if config.get("enabled") is not True:
                    return
                self._name = config["downloader"].strip()
                self._smart = config.get("smart_mode", False)
                if type(self._smart) is not bool:
                    raise ValueError
                self._rules = parse_rules(config["rules"])
                self._mode = config.get("mode", "preview")
                self._restore = config.get("restore", "")
                if not self._name or self._mode not in ("preview", "new", "restore"):
                    raise ValueError
                if self._mode == "restore" and not re.fullmatch("[a-f0-9]{64}", self._restore):
                    raise ValueError
            except (ValueError, TypeError, KeyError, AttributeError, OSError):
                self._summary = "配置无效，已停用。正单种上限须能向下换算为有效整数 B/s"
                logger.warning(self._summary)
                return
            self._enabled = True
            self._run()

    def _history(self, key, site_name):
        """
        外部直加允许无历史。已有记录须与下载器和来源全部相符。
        """
        page = list_download_history({"download_hash": key})
        return (
            not page.has_next
            and len(page.items) == page.total
            and all(
                item.downloader == self._name and item.torrent_site == site_name
                for item in page.items
            )
        )

    def _decision(self, rule):
        """
        显式智能时才读取当前站点表与本机规则，手动无需站点服务。
        """
        if not self._smart:
            return decide(rule)
        return decide(rule, settings.CONFIG_PATH, lambda: SiteOper().list_order_by_pri())

    @staticmethod
    def _global_limit(client):
        """
        总限只读显示，不纳入单种换算。读取异常不猜测额度。
        """
        try:
            value = client.transfer_upload_limit()
            if type(value) is int and value >= 0:
                return f"{value} B/s" if value else "无限"
        except (AttributeError, OSError, APIError, ValueError, TypeError, RuntimeError):
            return "待核"
        return "待核"

    def _run(self, hint=None):
        """
        只复用宿主已登录实例，不重建客户端，不输出原始错误内容。
        """
        with self._lock:
            if not self._enabled:
                return
            try:
                service = DownloaderHelper().get_service(name=self._name, type_filter="qbittorrent")
                client = service.instance.qbc
                host = service.config.config["host"]
                if not client or not host:
                    raise ValueError
                decisions = None
                proposed = {}
                self._details = ()
                if self._mode != "restore":
                    decisions = {key: self._decision(rule) for key, rule in self._rules.items()}
                if self._mode == "preview":
                    result = preview(client, self._rules, self._history, decisions=decisions, proposed=proposed)
                else:
                    result = reconcile(
                        client,
                        self._rules,
                        self.get_data_path(),
                        [self._name, host, service.config.config.get("port")],
                        history=self._history,
                        decisions=decisions,
                        proposed=proposed,
                        recheck=self._decision if self._smart else None,
                        hint=hint,
                        running=self.get_state,
                        restore=self._restore if self._mode == "restore" else "",
                    )
                if decisions is not None:
                    self._details = (
                        f"qB 全局总限（只读） {self._global_limit(client)} · 站点合计保障待核",
                        *(
                            f"规则 {n} · {describe(rule, decisions[key], proposed.get(key))} · 同值或更低实限保留"
                            for n, (key, rule) in enumerate(self._rules.items(), 1)
                        ),
                    )
                self._summary = f"{self._mode} {result}"
                if self._mode != "new" or result.get("tightened") or "baseline" in result:
                    logger.info(f"上传保护 {self._summary}")
            except Exception:
                self._details = ()
                self._summary = "本轮中止，请核对下载器、配置或待核记录"
                logger.warning(self._summary)

    @eventmanager.register(EventType.DownloadAdded)
    def download_added(self, event: Event):
        """
        事件只加速核验；对复用、追加、来源缺失或冲突的新增候选拒绝接管。
        """
        payload = getattr(event, "event_data", None) or {}
        if not self._enabled or self._mode != "new" or payload.get("downloader") != self._name:
            return
        key = payload.get("hash")
        if not isinstance(key, str) or not re.fullmatch("[0-9a-fA-F]{40}", key):
            return
        torrent = getattr(payload.get("context"), "torrent_info", None)
        site = getattr(torrent, "site", None)
        if payload.get("task_action") != "created" or type(site) is not int:
            site = None
        self._run((key.lower(), site))

    def get_state(self):
        """
        返回启用状态。
        """
        return self._enabled

    def get_service(self):
        """
        外部直加和漏事件由宿主定时补查。
        """
        if self._enabled and self._mode == "new":
            return [
                {
                    "id": "reconcile",
                    "name": "新增私有任务上传保护",
                    "trigger": "interval",
                    "func": self._run,
                    "kwargs": {"seconds": 60, "max_instances": 1, "coalesce": True},
                }
            ]
        return []

    def stop_service(self):
        """
        停止接管；停用或卸载不得自动放宽任何上限。
        """
        self._enabled = False
        with self._lock:
            self._enabled = False

    def get_api(self):
        """
        不暴露写入接口。
        """
        return []

    def get_form(self):
        """
        使用宿主表单和配置存储。
        """
        fields = [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用"}},
            {"component": "VTextField", "props": {"model": "downloader", "label": "qB 下载器名称"}},
            {
                "component": "VSelect",
                "props": {
                    "model": "mode",
                    "label": "模式",
                    "items": [
                        {"title": "存量预览", "value": "preview"},
                        {"title": "仅新增", "value": "new"},
                        {"title": "恢复单项", "value": "restore"},
                    ],
                },
            },
            {"component": "VSwitch", "props": {"model": "smart_mode", "label": "智能模式（本地已核站规）"}},
            {"component": "VTextarea", "props": {"model": "rules", "label": "规则 JSON（KiB/s）"}},
            {"component": "VTextField", "props": {"model": "restore", "label": "单项恢复回执"}},
            {
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "text": "保存后在详情查看单种依据与只读总限。恢复可能解除本插件设置的限制。新增保护有延迟，站点预算只覆盖核实并成功分配的任务。",
                },
            },
        ]
        return [{"component": "VForm", "content": fields}], {
            "enabled": False,
            "downloader": "",
            "mode": "preview",
            "smart_mode": False,
            "rules": "[]",
            "restore": "",
        }

    def get_page(self):
        """
        仅显示计数和脱敏恢复凭据，不暴露任务或站点地址。
        """
        messages = [self._summary, *self._details]
        try:
            data = load(self.get_data_path() / "journal.json")
            for token, record in data.get("records", {}).items():
                if record["status"] == "owned":
                    messages.append(
                        f"原值 {record['prior']} → {record['current']} B/s，回执 "
                        f"{receipt(data, token, record)}"
                    )
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            messages.append("记录不可用")
        return [{"component": "VAlert", "props": {"text": msg}} for msg in messages]
