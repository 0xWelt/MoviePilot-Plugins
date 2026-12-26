"""
仅为同一下载器内来源和 Tracker 一致的私有任务计算上传预算。
"""

import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from urllib.parse import urlsplit

from bencode import BTFailure, bdecode

from .speed import decide, upload_bps

_HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_HASH = re.compile(r"[0-9a-f]{40}")
_VIRTUAL = {"** [DHT] **", "** [PeX] **", "** [LSD] **"}


def digest(*values):
    """
    仅持久化不可直接用作下载器参数的摘要。
    """
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def unique_fields(pairs):
    """
    防止重复字段静默覆盖先前的规则。
    """
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def parse_rules(text):
    """
    校验完整的来源字符串、主机和正整数预算，拒绝交叉归属。
    """
    entries = json.loads(text, object_pairs_hook=unique_fields, parse_float=Decimal)
    if not isinstance(entries, list) or not entries:
        raise ValueError
    rules, hosts, sources = {}, set(), set()
    for rule in entries:
        if not isinstance(rule, dict) or set(rule) - {
            "site",
            "site_name",
            "trackers",
            "sources",
            "limit_kib",
            "budget_kib",
        }:
            raise ValueError
        site = rule["site"]
        if type(site) is not int or site < 1 or site in rules:
            raise ValueError
        if not isinstance(rule["site_name"], str) or not rule["site_name"].strip():
            raise ValueError
        if any(r["site_name"] == rule["site_name"] for r in rules.values()):
            raise ValueError
        for key, seen in (("trackers", hosts), ("sources", sources)):
            items = rule[key]
            if not isinstance(items, list) or not items:
                raise ValueError
            for item in items:
                if not isinstance(item, str) or not item.strip() or item in seen:
                    raise ValueError
                if key == "trackers" and not _HOST.fullmatch(item):
                    raise ValueError
                seen.add(item)
        if "limit_kib" in rule:
            value = rule["limit_kib"]
            if type(value) not in (int, Decimal) or value < 0:
                raise ValueError
            if value:
                upload_bps(value, "KiB/s")
        if "budget_kib" in rule:
            budget = rule["budget_kib"]
            if not rule.get("limit_kib") or type(budget) is not int or not 1 <= budget <= 2097151:
                raise ValueError
        rules[site] = rule
    return rules


def tracker_hosts(trackers):
    """
    仅忽略 qB 已知虚拟行，不丢弃畸形地址或未识别的层级。
    """
    hosts = []
    for tracker in trackers:
        tier, url = tracker["tier"], tracker["url"]
        if type(tier) is not int or not isinstance(url, str):
            raise ValueError
        if tier == -1 and url in _VIRTUAL:
            continue
        if tier < 0 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
            raise ValueError
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (
            parsed.scheme not in {"https", "http", "udp"}
            or not _HOST.fullmatch(host)
            or parsed.username is not None
            or parsed.port == 0
            or parsed.netloc.endswith(":")
        ):
            raise ValueError
        hosts.append(host)
    return sorted(hosts)


def identity(client, row, rules, history):
    """
    对照实时完整列表和 qB 本机导出的私有元数据，不向站点发送请求。
    """
    if row.get("private") is not True or row.get("has_metadata") is not True:
        return None
    try:
        hosts = tracker_hosts(row["trackers"])
        if not hosts or row["trackers_count"] != len(hosts):
            return None
        if (
            row.get("tracker")
            and tracker_hosts([{"tier": 0, "url": row["tracker"]}])[0] not in hosts
        ):
            return None
        site = next(
            (key for key, rule in rules.items() if set(hosts) <= set(rule["trackers"])), None
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if site is None:
        return None
    raw = client.torrents_export(torrent_hash=row["hash"])
    try:
        info = bdecode(raw, False)[b"info"]
        source = info[b"source"].decode("utf-8")
        if info[b"private"] != 1 or source not in rules[site]["sources"]:
            return None
    except (BTFailure, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not history(row["hash"], rules[site]["site_name"]):
        return None
    return site, digest(site, hosts, source, row["total_size"], row["added_on"])


def inventory(client):
    """
    读取同一时刻的任务列表。缺失上传值时停止，避免将未知值视为无限。
    """
    rows = {}
    for row in client.torrents_info(include_trackers=True):
        key = row["hash"]
        if not _HASH.fullmatch(key) or key in rows:
            raise ValueError
        if type(row["up_limit"]) is not int or row["up_limit"] < -1:
            raise ValueError
        if type(row["added_on"]) is not int or row["added_on"] <= 0:
            raise ValueError
        rows[key] = row
    return rows


def targets(rules, matched, decisions=None):
    """
    按整组任务数向下均分站点预算，包括暂停及存量任务。删除后不回升。
    """
    counts = Counter(site for site, _ in matched.values())
    caps = {}
    for site, count in counts.items():
        rule = rules[site]
        cap = (decisions[site] if decisions is not None else decide(rule)).cap
        if cap is not None and "budget_kib" in rule:
            share = rule["budget_kib"] * 1024 // count
            if share < 1024:
                raise ValueError
            cap = min(cap, share)
        caps[site] = cap
    return caps


def verify(client, row, rules, expected, history):
    """
    在写入两侧重读元数据、完整 Tracker 和限速，任何差异均中断。
    """
    key = row["hash"]
    (current,) = client.torrents_info(torrent_hashes=key, include_trackers=True)
    if current["hash"] != key or identity(client, current, rules, history) != expected:
        raise ValueError
    if tracker_hosts(client.torrents_trackers(torrent_hash=key)) != tracker_hosts(row["trackers"]):
        raise ValueError
    limit = client.torrents_upload_limit(torrent_hashes=key)[key]
    if type(limit) is not int or limit != row["up_limit"] or current["up_limit"] != limit:
        raise ValueError
