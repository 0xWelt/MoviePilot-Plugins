"""本机已核站规 v1。仅依赖标准库，供独立插件同源打包，不保存读取结果。"""
import json
import math
import re
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

VERSION = 1
_UNITS = {"B/s": 8, "KiB/s": 8192, "MiB/s": 8388608, "MB/s": 8000000, "Mbps": 1000000}


def _check(valid):
    if not valid:
        raise ValueError("站规格式、身份或适用范围无法确认")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _check(key not in result)
        result[key] = value
    return result


def _identity(source, domain):
    _check(source in ("moviepilot", "custom") and isinstance(domain, str))
    host = domain.removesuffix(".").lower()
    _check(host.isascii() and len(host) <= 253 and "." in host and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
    ))
    return source, host


def _positive(value):
    return type(value) is int and value > 0


def _validate(row):
    fields = {"kind", "scope", "unit", "value", "source", "constraint", "verifiedAt", "validUntil"}
    _check(isinstance(row, dict) and fields <= row.keys())
    _check(row["constraint"] in ("hard", "advisory") and row["scope"] in ("torrent", "account", "site"))
    _check(isinstance(row["source"], str) and row["source"].strip())
    _check(type(row["verifiedAt"]) is int and _positive(row["validUntil"])
           and 0 <= row["verifiedAt"] < row["validUntil"])
    kind, unit, value = row["kind"], row["unit"], row["value"]
    when = row.get("when", {})
    _check(isinstance(when, dict))
    if kind == "fetch":
        fields.add("countObject")
        _check(row.get("countObject") in ("torrent", "request") and _positive(value))
        if unit == "count":
            fields.update(("windowType", "windowSeconds"))
            _check(row.get("windowType") in ("rolling", "fixed") and _positive(row.get("windowSeconds")))
        else:
            _check(unit == "s")
    elif kind == "upload":
        _check(unit in _UNITS and type(value) in (int, float) and math.isfinite(value) and value > 0)
    elif kind == "hr":
        if unit == "percent":
            _check(row["scope"] == "torrent" and _positive(value) and value <= 100
                   and set(when) == {"marked"} and when["marked"] is True)
        else:
            _check(unit == "policy" and (
                (value == "all" and row["scope"] == "site" and not when)
                or (value == "exempt" and row["scope"] == "torrent" and set(when) == {"label"}
                    and isinstance(when["label"], str) and when["label"].strip() == when["label"] != "")
            ))
    else:
        _check(kind == "free" and row["scope"] == "torrent" and unit == "policy" and value == "until_end")
    _check(row.keys() <= fields | {"when"})


@dataclass(frozen=True)
class SiteRules:
    identity: tuple
    hard: tuple
    advisory: tuple
    expired: tuple

    def upload_kib(self, manual):
        """仅合并同口径上限，正值小于 1 KiB/s 时不能下发零。"""
        limits = []
        if manual is not None:
            _check(type(manual) in (int, float) and math.isfinite(manual) and manual > 0)
            limits.append(int(manual))
        for row in self.hard:
            if row["kind"] == "upload" and row["scope"] == "torrent" and not row.get("when"):
                limits.append(Fraction(str(row["value"])) * _UNITS[row["unit"]] // 8192)
        if limits and min(limits) < 1:
            raise ValueError("单种上限不足 1 KiB/s")
        return min(limits, default=None)


def read_site_rules(config_path, site_id, *, source, domain, now=None):
    """每次重开同一文件。调用方须从当前宿主站点记录独立投影身份。"""
    try:
        _check(_positive(site_id))
        path = Path(config_path) / "site-rules.json"
        _check(not path.is_symlink() and path.is_file())
        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        _check(len(raw) <= 1024 * 1024)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=lambda _: _check(False))
        _check(set(data) == {"schemaVersion", "identities", "sites"} and type(data["schemaVersion"]) is int
               and data["schemaVersion"] == VERSION)
        identities, sites = data["identities"], data["sites"]
        _check(isinstance(identities, dict) and isinstance(sites, dict) and identities.keys() == sites.keys())
        key = str(site_id)
        wanted = _identity(source, domain)
        matches = []
        for sid, item in identities.items():
            _check(re.fullmatch("[1-9][0-9]*", sid) and isinstance(item, dict) and set(item) == {"source", "domain"})
            if _identity(item["source"], item["domain"]) == wanted:
                matches.append(sid)
        _check(matches == [key] and isinstance(sites[key], list) and sites[key])
        stamp = int(time.time()) if now is None else now
        _check(type(stamp) is int)
        hard, advisory, expired = [], [], []
        for row in sites[key]:
            _validate(row)
            if not row["verifiedAt"] <= stamp < row["validUntil"]:
                expired.append(row)
            elif row["constraint"] == "hard":
                hard.append(row)
            else:
                advisory.append(row)
        return SiteRules((site_id, *wanted), tuple(hard), tuple(advisory), tuple(expired))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError("本地站规不可用，请核对站点身份、文件和版本") from None
