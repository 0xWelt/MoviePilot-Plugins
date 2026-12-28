"""qBittorrent 原生限速与手动批量匹配。"""

import re
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from urllib.parse import urlsplit


def site_key(site):
    """仅保存站点的单种值，避免编号复用时继承另一站的限速。"""
    domain = (site.domain or site.url).lower().rstrip(".")
    return f"site_{site.id}_{sha256(domain.encode()).hexdigest()[:16]}"


def as_bytes(value):
    """KiB/s 按原精度向下取整到 B/s，正数不得变成解除限制。"""
    if value is None or not str(value).strip():
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError from exc
    if not amount.is_finite() or not 0 <= amount < 2097152:
        raise ValueError
    if not amount:
        return 0
    if amount < Decimal("0.0009765625"):
        raise ValueError
    numerator, denominator = amount.as_integer_ratio()
    result = numerator * 1024 // denominator
    return result


def as_kib(value):
    """精确显示整字节下载器上限。"""
    return format(Decimal(value) / 1024, "f")


def global_limit(client):
    """读取实例原生全局上传上限。"""
    value = client.transfer_upload_limit()
    if type(value) is not int or value < -1:
        raise ValueError
    return max(0, value)


def set_global(client, previous, value):
    """只提交发生变化的值，不覆盖打开表单后的外部修改。"""
    if previous is None:
        raise ValueError
    current = global_limit(client)
    if current == value:
        return
    if current != previous:
        raise ValueError
    try:
        client.transfer_set_upload_limit(limit=value)
    finally:
        # 即使响应丢失也只回读，不重复下发。
        observed = global_limit(client)
    if observed != value:
        raise ValueError


def apply_one(client, digest, limit, previous_manual=None):
    """只写一个确定存在的任务，并按原哈希读回。"""
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", digest):
        raise ValueError
    digest = digest.lower()

    def current():
        """缺项或异常响应不能当成无限速。"""
        value = client.torrents_upload_limit(torrent_hashes=digest)[digest]
        if type(value) is not int or value < -1:
            raise ValueError
        return max(0, value)

    original = current()
    if original == limit or (previous_manual is not None and original not in (0, previous_manual)):
        return False
    client.torrents_set_upload_limit(torrent_hashes=digest, limit=limit or -1)
    if current() != limit:
        raise ValueError
    return True


def _belongs(trackers, sites, selected):
    """直加任务要求每个有效 Tracker 主机唯一对应同一个站点。"""
    found = False
    for tracker in trackers:
        url = tracker["url"]
        if url in {"** [DHT] **", "** [PeX] **", "** [LSD] **"}:
            continue
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http", "udp"} or not parsed.hostname:
            return False
        host = parsed.hostname.lower().rstrip(".")
        matches = []
        for site in sites:
            domains = (site.domain, urlsplit(site.url).hostname)
            if any(host == d or host.endswith("." + d) for d in
                   (v.lower().rstrip(".") for v in domains if v)):
                matches.append(site.id)
        if matches != [selected.id]:
            return False
        found = True
    return found


def apply_batch(client, sites, selected, limit, previous_manual=None):
    """仅用户提交存量操作时列举所选实例，逐条确认归属与结果。"""
    changed = failed = 0
    # 宿主支持随列表返回 Tracker，旧版本缺少该字段时才逐条查询。
    for row in client.torrents_info(include_trackers=True):
        try:
            digest = row["hash"]
            trackers = row.get("trackers")
            if trackers is None:
                trackers = client.torrents_trackers(torrent_hash=digest)
            if _belongs(trackers, sites, selected):
                changed += apply_one(client, digest, limit, previous_manual)
        except Exception:
            failed += 1
    return changed, failed
