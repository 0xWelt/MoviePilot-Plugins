"""对明确关联的原订阅执行一次低速换源。"""

import re
import threading
import time
from datetime import datetime

from app.schemas.types import ChainEventType
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.network import SitesHelper
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper

from .rules import allowed, matches, observe, options, origin
from .tasks import (
    Skip,
    cleanup,
    file_snapshot,
    files_for,
    handoff,
    inventory,
    require,
    resolve,
)


class SlowDownloadRetry(_PluginBase):
    plugin_name = "低速换源"
    plugin_desc = "按进度识别停滞的订阅下载，临时排除失败资源并交回原订阅补搜。"
    plugin_version = "1.0.4"
    plugin_icon = "Moviepilot_A.png"
    plugin_author = "0xWelt"
    author_url = "https://github.com/0xWelt"
    plugin_config_prefix = "slowdownloadretry_"
    plugin_order = 30
    auth_level = 1
    _lock = threading.RLock()
    _enabled = False

    def init_plugin(self, config=None):
        """配置不可解析时不注册任务。"""
        with self._lock:
            self._enabled = False
            try:
                self.cfg = options(config)
                self._enabled = self.cfg["enabled"] is True
            except (TypeError, ValueError):
                self.cfg = options({})
                logger.warning("低速换源配置无效，请检查时间和进度阈值")

    def get_state(self):
        return self._enabled

    def get_api(self):
        return []

    def stop_service(self):
        with self._lock:
            self._enabled = False

    def get_service(self):
        if not self._enabled:
            return []
        return [
            {
                "id": "SlowDownloadRetryCheck",
                "name": "检查订阅下载进度",
                "trigger": "interval",
                "func": self.check,
                "kwargs": {"minutes": int(self.cfg["interval"])},
            }
        ]

    @staticmethod
    def _sites():
        return {
            str(s["id"]): s["name"]
            for s in SitesHelper().get_indexers()
            if s.get("id") and s.get("name")
        }

    def _store(self, key, value):
        self.save_data(key, value)
        require(self.get_data(key) == value, "记录未确认")

    def check(self):
        """单轮快照只产生候选，移除前重新核对原任务与选集。"""
        if not self._lock.acquire(blocking=False):
            return
        try:
            if not self._enabled:
                return
            c = self.cfg
            names = set(c.get("downloaders", DownloaderHelper().get_configs()) or [])
            sites = self._sites()
            chosen = {
                sites[str(i)] for i in (c.get("sites", sites) or []) if str(i) in sites
            }
            tags = {
                v.strip().casefold()
                for v in re.split("[,，]", c.get("tags") or "")
                if v.strip()
            }
            now = int(time.time())
            old = self.get_data("watch") or {}
            watch = {}
            report = []
            skipped = []
            tasks, complete, _ = inventory(names)
            for (name, h), (client, t) in tasks.items():
                if (
                    t["state"] not in ("downloading", "stalledDL", "forcedDL")
                    or t["amount_left"] <= 0
                ):
                    continue
                reason = None
                if name not in names:
                    reason = "下载器未参与"
                elif not chosen:
                    reason = "未选择参与站点"
                elif not allowed(t, tags, c["maximum"]):
                    reason = (
                        "有做种记录"
                        if t["seeding_time"]
                        else (
                            "超过进度上限"
                            if t["progress"] * 100 > c["maximum"]
                            else "命中排除标签"
                        )
                    )
                if reason:
                    skipped.append(f"{name} · {t['name']} · {reason}")
                    continue
                key = name + "|" + h
                try:
                    files = files_for(client, t)
                    plan = resolve(
                        name, t, files, chosen, complete, sum(k[1] == h for k in tasks)
                    )
                    row, _sub, source, episodes, active = plan
                    ident = self._identity(t, files) + [
                        row.id,
                        source["id"],
                        episodes,
                        active,
                    ]
                    sample, hit, delta = observe(
                        old.get(key, {}),
                        ident,
                        now,
                        t["progress"],
                        c["interval"] * 60,
                        c["hours"] * 3600,
                        c["growth"],
                    )
                    if hit:
                        self._retry(
                            name, h, chosen, tags, ident, plan, delta, t["progress"]
                        )
                    else:
                        watch[key] = sample
                        report.append(
                            f"{row.title} · {name} · {t['progress']:.2%} · 已观察 {(now - sample['points'][0][0]) / 3600:.1f} 小时"
                        )
                except Skip as exc:
                    skipped.append(f"{name} · {t['name']} · {exc}")
                except Exception as exc:  # noqa: BLE001 - 隔离宿主异常，不输出可能含凭据的异常文本
                    skipped.append(f"{name} · 跳过，核实失败（{type(exc).__name__}）")
            self._store("watch", watch)
            self._store(
                "report", {"date": self._date(), "rows": report, "skipped": skipped}
            )
        except Exception as exc:  # noqa: BLE001 - 隔离宿主异常，不输出可能含凭据的异常文本
            logger.warning("低速换源检查未完成：%s", type(exc).__name__)
            self.save_data("watch", {})
        finally:
            self._lock.release()

    @staticmethod
    def _identity(t, files):
        return [
            t["added_on"],
            t["save_path"],
            t["size"],
            [[f["index"], f["name"], f["size"]] for f in files if f["priority"] > 0],
        ]

    @staticmethod
    def _date():
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _retry(self, name, h, chosen, tags, identity, plan, delta, plan_progress):
        row, _sub, src, episodes, _active = plan
        ledger = self.get_data("history") or []
        require(
            not any(
                r["history"] == row.id and r["added"] == identity[0] for r in ledger
            ),
            "该任务已有处置记录，未重复提交",
        )
        expected = self.cfg.get("downloaders") or ()
        tasks, complete, can_clean = inventory(expected)
        require(
            sum(k[1] == h for k in tasks) == 1 and (name, h) in tasks,
            "同种跨端或任务已变化",
        )
        client, t = tasks[name, h]
        files = files_for(client, t)
        fresh = resolve(name, t, files, chosen, complete, 1)
        require(
            self._identity(t, files) == identity[:4]
            and fresh == plan
            and allowed(t, tags, self.cfg["maximum"]),
            "订阅或选集已变化",
        )
        require(t["progress"] == plan_progress, "进度有变化，下轮复查")
        hashes = [
            v.lower()
            for v in {h, t.get("infohash_v1"), t.get("infohash_v2")}
            if v and v.strip("0")
        ]
        require(
            re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", h) and h in hashes,
            "资源身份不明确",
        )
        found = file_snapshot(t, files, row.path) if can_clean else {}
        record = {
            "history": row.id,
            "added": t["added_on"],
            "hashes": hashes,
            "subscriptions": [src["id"]],
            "site": row.torrent_site,
            "torrent": row.torrent_name,
            "title": row.title or row.torrent_name,
            "episodes": episodes,
            "client": name,
            "date": self._date(),
            "until": int(time.time() + self.cfg["days"] * 86400),
            "reason": f"{self.cfg['hours']:g} 小时增长 {delta:.3f} 个百分点",
            "result": "等待移除结果",
            "cleaned": 0,
        }
        ledger.append(record)

        def save():
            self._store("history", ledger)

        def bind(sid):
            record["subscriptions"].append(sid)
            save()

        save()
        try:
            require(
                client.delete_torrents(delete_file=False, ids=h), "移除结果未知，未重试"
            )
            remaining, verified, safe = inventory(expected)
            require(verified, "移除后清单不完整，未重复操作")
            require(not any(k[1] == h for k in remaining), "任务仍可见，未重复操作")
            record["result"] = "已移除，文件保留"
            if can_clean and safe:
                try:
                    record["cleaned"] = cleanup(t, found, remaining)
                except Exception:  # noqa: BLE001 - 清理异常不阻止原订阅补搜
                    logger.warning("低速换源未能确认文件独占，保留剩余文件")
            sid = handoff(plan, bind)
            record["result"] = f"已交回订阅 {sid} 补搜"
        except Exception as exc:  # noqa: BLE001 - 隔离宿主异常，不输出可能含凭据的异常文本
            record["result"] = (
                str(exc)
                if isinstance(exc, Skip)
                else f"{record['result']}，需核实（{type(exc).__name__}）"
            )
        finally:
            save()
        if self.cfg["notify"]:
            self.post_message(
                title="低速换源 · " + row.title,
                text=record["reason"] + "，" + record["result"],
            )

    def _blocked(self, data, ctx):
        src = origin(data.origin)
        if not src:
            return False
        return any(
            matches(
                r,
                src,
                getattr(ctx, "torrent_info", None),
                getattr(data, "hashes", []) or [],
                time.time(),
            )
            for r in self.get_data("history") or []
        )

    @eventmanager.register(ChainEventType.ResourceSelection)
    def filter_candidates(self, event):
        if not self._enabled:
            return
        d = event.event_data
        items = (
            d.updated_contexts
            if d.updated and d.updated_contexts is not None
            else d.contexts
        )
        kept = [item for item in items or [] if not self._blocked(d, item)]
        if len(kept) != len(items or []):
            d.updated = True
            d.updated_contexts = kept
            d.source = self.plugin_name

    @eventmanager.register(
        [ChainEventType.ResourceDownload, ChainEventType.ResourceSubmit]
    )
    def prevent_repeat(self, event):
        d = event.event_data
        if self._enabled and not d.cancel and self._blocked(d, d.context):
            d.cancel = True
            d.source = self.plugin_name
            d.reason = "原订阅的失败资源仍在排除期"

    def get_form(self):
        from .view import form

        return form(self._sites(), list(DownloaderHelper().get_configs()))

    def get_page(self):
        from .view import page

        return page(
            self._enabled, self.get_data("report") or {}, self.get_data("history") or []
        )
