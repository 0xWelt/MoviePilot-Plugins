"""从宿主本地站规中识别单种上传建议，不依赖其他插件。"""

import json
import time
from decimal import Decimal
from fractions import Fraction

from .limits import as_bytes


_FACTORS = {"B/s": 1, "KiB/s": 1024, "MiB/s": 1048576, "MB/s": 1000000, "Mbps": 125000}


def _unique(pairs):
    """重复字段会让同一条规则产生歧义。"""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _domain(value):
    """按完整主域匹配，不用站名或访问地址代替。"""
    if not isinstance(value, str) or not value or value.endswith(".."):
        raise ValueError
    return value.lower().removesuffix(".")


def _suggestion(data, site, sites, now):
    """只识别当前站点、有效期内、无额外条件的单种上传硬限。"""
    if type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1:
        return None
    if not site.is_active or site.public not in (0, False) or type(site.id) is not int or site.id <= 0:
        return None
    domain = _domain(site.domain)
    if not domain or [s.id for s in sites if s.domain and _domain(s.domain) == domain] != [site.id]:
        return None
    key = str(site.id)
    identities = data["identities"]
    if [k for k, v in identities.items()
            if v["source"] == "moviepilot" and _domain(v["domain"]) == domain] != [key]:
        return None
    limits = []
    for row in data["sites"][key]:
        if (row["kind"] != "upload" or row["scope"] != "torrent" or row["constraint"] != "hard"
                or row.get("when", {}) != {}):
            continue
        start, end = row["verifiedAt"], row["validUntil"]
        if type(start) is not int or type(end) is not int or not 0 <= start <= now < end:
            continue
        value = row["value"]
        if type(value) not in (int, Decimal) or not 0 < value <= 2147483647 or value < Decimal("1e-12"):
            return None
        cap = int(Fraction(value) * _FACTORS[row["unit"]])
        if not 1 <= cap <= 2147483647:
            return None
        limits.append(cap)
    return min(limits, default=None)


def resolve(manual, smart, folder, site, sites):
    """手填优先，包括显式不限。建议只在读取时产生，绝不写进手填字段。"""
    value = as_bytes(manual)
    if value is not None or smart is not True:
        return value
    try:
        path = folder / "site-rules.json"
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(1048577)
        if len(raw) > 1048576:
            return None
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_float=Decimal)
        return _suggestion(data, site, sites, int(time.time()))
    except (OSError, ValueError, TypeError, LookupError, AttributeError, RecursionError, ArithmeticError):
        return None
