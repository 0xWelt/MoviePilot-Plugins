"""仅处理下载历史可唯一归属的原订阅。"""

import os
import stat
from datetime import datetime
from pathlib import Path

from app.application.subscription.mutation import SubscriptionActor
from app.chain.subscribe import SubscribeChain
from app.domain.torrent import (
    ConfirmedSelection,
    EpisodeSelection,
    torrent_file_episodes,
)
from app.schemas.types import MediaType
from app.sdk import queries
from app.sdk.config import settings
from app.sdk.services import DownloaderHelper

from .rules import origin


class Skip(Exception):
    """证据不足时保留任务，原因在插件页显示。"""


def require(condition, reason):
    if not condition:
        raise Skip(reason)


def inventory(expected=()):
    """完整读取全部已启用客户端，以免范围外任务的文件被误删。"""
    helper = DownloaderHelper()
    services = helper.get_services()
    result = {}
    configs = helper.get_configs(include_disabled=True)
    complete = (
        bool(configs)
        and set(expected) <= set(configs)
        and set(services) == set(configs)
    )
    mapped = any(config.path_mapping for config in configs.values())
    for name, config in configs.items():
        if not config.enabled:
            complete = False
            continue
        svc = services.get(name)
        if (
            not svc
            or not helper.is_downloader("qbittorrent", service=svc)
            or not svc.instance
        ):
            complete = False
            continue
        torrents, error = svc.instance.get_torrents()
        require(not error and torrents is not None, "下载器未响应")
        for t in torrents:
            key = (name, t["hash"].lower())
            require(key not in result, "下载任务不唯一")
            result[key] = (svc.instance, t)
    return result, complete, complete and not mapped


def files_for(client, task):
    files = client.get_files(task["hash"])
    require(files, "文件清单不可用")
    return files


def media_key(row):
    return {"media_source": row.media_source, "media_id": row.media_id}


def confirmed_files(row, name, task, source, complete, copies):
    note = row.note or {}
    selection = ConfirmedSelection.from_note(note)
    require(complete and copies == 1, "无法确认跨端唯一性")
    if row.downloader != name:
        link = note.get("subscription_download") or {}
        require(
            row.downloader
            and row.download_hash == task["hash"]
            and link.get("subscription_id") == source["id"]
            and len(selection.downloaders) == 1
            and selection.files_for(row.downloader),
            "缺少原下载器的订阅或选集凭据",
        )
        try:
            created = datetime.strptime(row.date, "%Y-%m-%d %H:%M:%S").timestamp()
        except (TypeError, ValueError):
            raise Skip("缺少下载时间") from None
        require(abs(created - task["added_on"]) <= 60, "任务可能已重新添加")
    return selection.files_for(row.downloader)


def searchable(state):
    return state in ("N", "R", "P")


def resolve(name, t, files, sites, complete, copies):
    entries = queries.list_download_history({"download_hash": t["hash"]})
    require(entries.total == 1, "没有唯一的下载历史")
    row = entries.items[0]
    note = row.note or {}
    source = origin(note.get("source"))
    require(row.torrent_site in sites, "原站点未参与")
    require(source and row.torrent_name, "无法确认原订阅来源")
    confirm = confirmed_files(row, name, t, source, complete, copies)
    require(
        row.media_id
        and row.media_source
        and row.type in (MediaType.MOVIE.value, MediaType.TV.value),
        "无法确认媒体",
    )
    require(
        str(source.get("media_id")) == str(row.media_id)
        and source.get("media_source") == row.media_source
        and source.get("type") == row.type,
        "媒体身份不符",
    )
    sid = source["id"]
    season = source.get("season")
    tv = row.type == MediaType.TV.value
    require(not tv or isinstance(season, int), "缺少订阅季号")
    selected = [f for f in files if f["priority"] > 0]
    require(
        t["added_on"] > 0 and not t.get("completion_on", 0) > 0, "已有上传或完成记录"
    )
    require(
        selected
        and (
            set(confirm) == {f["index"] for f in selected}
            if confirm
            else len(selected) == len(files)
        ),
        "选集与下载历史不一致",
    )
    query = media_key(row)
    if tv:
        query["season"] = season
    current = queries.get_subscription(sid)
    if not current:
        require(queries.list_subscriptions(query).total == 0, "已有其他同季订阅")
        archive = queries.list_subscription_history(query)
        require(archive.total == 1, "无唯一归档订阅")
        sub = archive.items[0]
        require(
            sub.username == row.username
            and sub.date
            and row.date
            and sub.date >= row.date,
            "归档归属不明确",
        )
    else:
        sub = current
        require(searchable(current.state), "原订阅暂停或不可搜索")
    require(
        media_key(sub) == media_key(row)
        and sub.type == row.type
        and sub.season == season
        and sub.episode_group == row.episode_group,
        "订阅范围已变化",
    )
    done = set()
    missing = set()
    videos = [
        f for f in selected if Path(f["name"]).suffix.lower() in settings.RMT_MEDIAEXT
    ]
    require(videos, "无法识别正片")
    for f in videos:
        eps = (
            torrent_file_episodes(
                Path(f["name"]).name,
                (sub.custom_words or "").splitlines(),
                EpisodeSelection(season),
            )
            if tv
            else {1}
        )
        require(eps and not eps.intersection(done | missing), "无法唯一映射文件集数")
        (done if f["progress"] == 1 else missing).update(eps)
    if tv:
        require(
            sub.total_episode
            and all(
                (sub.start_episode or 1) <= e <= sub.total_episode
                for e in missing | done
            ),
            "集号超出订阅范围",
        )
    history = queries.list_transfer_history(
        {"download_hash": t["hash"]}, page={"count": 200}
    )
    require(history.total == len(history.items), "整理记录不完整")
    for item in history.items:
        require(item.status and media_key(item) == media_key(row), "存在整理冲突")
        if not tv:
            raise Skip("电影已入库")
        eps = torrent_file_episodes(
            item.episodes or "", episode_selection=EpisodeSelection(season)
        )
        require(eps, "整理集号不明确")
        missing -= eps
    require(missing, "没有待补内容")
    if tv and not current:
        require(
            set(range(sub.start_episode or 1, sub.total_episode + 1))
            <= done
            | missing
            | set().union(
                *(
                    torrent_file_episodes(
                        i.episodes or "", episode_selection=EpisodeSelection(season)
                    )
                    for i in history.items
                )
            ),
            "无法确认整季归档进度",
        )
    return row, sub, source, sorted(missing), bool(current)


def handoff(plan, bind):
    """仅撤回未完成集的记账，原生搜索继续核对媒体库。"""
    row, sub, _source, episodes, active = plan
    chain = SubscribeChain()
    targets = set(episodes)
    if active:

        def merge(latest):
            require(
                searchable(latest.state)
                and latest.season == sub.season
                and media_key(latest) == media_key(sub),
                "订阅已变化",
            )
            note = [
                e for e in latest.note or [] if str(e) not in {str(i) for i in targets}
            ]
            priorities = {
                k: v
                for k, v in (latest.episode_priority or {}).items()
                if str(k) not in {str(i) for i in targets}
            }
            return {
                "note": note,
                "episode_priority": priorities,
                "lack_episode": max(latest.lack_episode or 0, len(targets)),
            }

        with chain.sync_subscription_mutation_scope() as service:
            change = service.update(
                sub.id,
                merge(sub),
                SubscriptionActor(name="chain", is_superuser=True),
                scene="progress",
                rebase=merge,
            )
            require(change, "恢复订阅失败")
        sid = sub.id
    else:
        # 初始状态 R 避免新增时再自动排入一次新订阅搜索。
        fields = (
            "keyword",
            "filter",
            "include",
            "exclude",
            "quality",
            "audio_quality",
            "audio_format",
            "min_bitrate",
            "min_bit_depth",
            "min_sample_rate",
            "resolution",
            "effect",
            "sites",
            "filter_groups",
            "save_path",
            "custom_words",
            "episode_group",
            "search_imdbid",
            "best_version",
            "best_version_full",
            "start_episode",
            "total_episode",
            "media_category_id",
        )
        opts = {k: getattr(sub, k) for k in fields if getattr(sub, k, None) is not None}
        if row.type == MediaType.TV.value:
            opts["note"] = sorted(
                set(range(sub.start_episode or 1, sub.total_episode + 1)) - targets
            )
        opts["episode_priority"] = {
            k: v
            for k, v in (sub.episode_priority or {}).items()
            if str(k) not in {str(e) for e in targets}
        }
        sid, error = chain.add(
            title=sub.name,
            year=sub.year,
            mtype=MediaType(sub.type),
            season=sub.season,
            username=sub.username,
            message=False,
            state="R",
            lack_episode=len(targets),
            **media_key(row),
            **opts,
        )
        require(sid and not error, "无法恢复已归档订阅")
        bind(sid)
    chain.search(sid=sid, manual=True)
    return sid


def file_snapshot(task, files, original):
    """只记录有明确本地路径且未完成的独占普通文件，不跟随链接。"""
    base = Path(task["save_path"])
    found = {}
    # 路径必须与历史和当前下载器同时对应。异路径、链接和未证实的临时位置保留。
    content = Path(task.get("content_path") or "")
    if (
        not original
        or not content.is_absolute()
        or content.resolve() != content
        or Path(original) != content
        or not content.is_relative_to(base)
        or content == base
    ):
        return found
    if not base.is_absolute() or base.resolve() != base or base.parent == base:
        return found
    for f in files:
        if not f["priority"] or f["progress"] >= 1:
            continue
        for suffix in ("", ".!qB"):
            p = base / (f["name"] + suffix)
            if (
                Path(f["name"]).is_absolute()
                or ".." in Path(f["name"]).parts
                or not p.is_relative_to(base)
                or p.resolve() != p
                or not p.exists()
            ):
                continue
            st = p.lstat()
            canonical = base / f["name"]
            if not canonical.is_relative_to(content) or (suffix and canonical.exists()):
                continue
            if not suffix and f["progress"] == 0:
                continue
            if (
                stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
                and st.st_size <= f["size"]
            ):
                found[p] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    return found


def cleanup(task, found, remaining):
    """不递归删目录。引用不明、文件变化或已整理时保留。"""
    root = Path(task["save_path"])
    if not found:
        return 0
    for _, other in remaining.values():
        for key in ("content_path", "download_path"):
            value = other.get(key)
            if not value:
                if key == "content_path":
                    return 0
                continue
            p = Path(value).resolve()
            if any(x.is_relative_to(p) or x == Path(str(p) + ".!qB") for x in found):
                return 0
    removed = 0
    for p, stamp in found.items():
        if p.resolve() != p or not p.exists():
            continue
        if queries.list_transfer_history({"text": str(p).removesuffix(".!qB")}).total:
            continue
        st = os.lstat(p)
        if (
            st.st_nlink != 1
            or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != stamp
        ):
            continue
        p.unlink()
        removed += 1
        parent = p.parent
        while parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return removed
