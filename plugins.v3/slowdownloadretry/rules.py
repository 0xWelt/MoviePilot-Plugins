"""低速观察和资源匹配，不依赖下载器会话。"""

import json
import math
from decimal import Decimal

OBSERVABLE = {"downloading", "stalledDL", "forcedDL"}


def origin(value):
    if not isinstance(value, str) or not value.startswith("Subscribe|"):
        return {}
    try:
        item = json.loads(value.split("|", 1)[1])
        if (
            isinstance(item, dict)
            and isinstance(item.get("id"), int)
            and item["id"] > 0
        ):
            return item
    except ValueError:
        pass
    return {}


def allowed(task, tags, maximum):
    actual = {
        s.strip().casefold()
        for s in str(task.get("tags") or "").split(",")
        if s.strip()
    }
    return (
        task["state"] in OBSERVABLE
        and task["amount_left"] > 0
        and task["seeding_time"] == 0
        and 0 <= Decimal(str(task["progress"])) * 100 <= Decimal(str(maximum))
        and task["progress"] < 1
        and not actual.intersection(tags)
    )


def observe(old, identity, now, progress, period, window, minimum):
    """只比较不晚于窗口起点的最近一次实测；断档、回退或换选集重新观察。"""
    points = old.get("points", []) if old.get("identity") == identity else []
    if points and (
        not 0 < now - points[-1][0] <= period * 1.5 or progress < points[-1][1]
    ):
        points = []
    points = points + [[now, progress]]
    while len(points) > 1 and points[1][0] <= now - window:
        points.pop(0)
    delta = (Decimal(str(progress)) - Decimal(str(points[0][1]))) * 100
    hit = points[0][0] <= now - window and delta < Decimal(str(minimum))
    return {"identity": identity, "points": points}, hit, float(delta)


def options(config):
    defaults = {
        "enabled": False,
        "notify": True,
        "tags": "HNR, KEEP",
        "interval": 30,
        "hours": 6,
        "growth": 1,
        "maximum": 10,
        "days": 7,
    }
    values = {**defaults, **(config or {})}
    for key in ("interval", "hours", "growth", "maximum", "days"):
        try:
            n = float(values[key])
        except (ValueError, TypeError) as exc:
            raise ValueError(key) from exc
        if not math.isfinite(n) or n <= 0 or (key in ("growth", "maximum") and n > 100):
            raise ValueError(key)
        if key == "interval" and not n.is_integer():
            raise ValueError(key)
        values[key] = n
    if values["interval"] > values["hours"] * 60:
        raise ValueError("interval")
    return values


def matches(rule, source, torrent, hashes, now):
    if rule["until"] <= now or source.get("id") not in rule["subscriptions"]:
        return False
    if set(rule["hashes"]).intersection(str(h).lower() for h in hashes):
        return True
    return bool(
        torrent
        and torrent.site_name == rule["site"]
        and torrent.title == rule["torrent"]
    )
