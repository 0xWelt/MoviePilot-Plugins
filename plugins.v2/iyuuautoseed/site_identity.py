"""登记主域只用于身份和站规，网络权限只来自同一条启用登记的入口。"""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


def require(ok):
    if not ok:
        raise ValueError("站点身份或访问入口无法核实")


def hostname(value):
    require(isinstance(value, str) and value.isascii())
    host = value.lower().removesuffix(".")
    require("." in host and len(host) <= 253 and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
    ))
    return host


def origin(value):
    require(isinstance(value, str) and not re.search(r"[\x00-\x20\x7f\\]", value))
    parsed = urlsplit(value)
    require(parsed.scheme in ("http", "https") and parsed.hostname and not parsed.fragment
            and not parsed.netloc.endswith(":") and parsed.username is None and parsed.password is None)
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    require(port > 0)
    return parsed.scheme, hostname(parsed.hostname), port


@dataclass(frozen=True)
class Identity:
    site_id: int
    domain: str
    endpoint: tuple

    def reference(self, value):
        """索引及目录可以声明主域或已登记入口，不能据此扩充实际出站范围。"""
        require(isinstance(value, str))
        if "://" not in value:
            return hostname(value) == self.domain
        scheme, host, port = origin(value)
        return (scheme, port) == (self.endpoint[0], self.endpoint[2]) and host in (self.domain, self.endpoint[1])

    def catalog(self, entries):
        matches = []
        for sid, meta in entries.items():
            url = meta.get("base_url")
            if not url:
                continue
            flag = meta.get("is_https")
            try:
                # 裸域名只是目录标识。访问别名还必须能由协议标志还原出精确入口。
                if "://" not in url and self.endpoint[1] != self.domain and hostname(url) == self.endpoint[1]:
                    if flag is None or origin(("https://" if flag else "http://") + url) != self.endpoint:
                        continue
                elif not self.reference(url):
                    continue
            except (TypeError, ValueError):
                continue
            if flag is not None:
                # 与拼接 API 入口的规则一致，1 和 2 都表示 HTTPS。保留原值供发送前复核。
                require(type(flag) is int and flag in (0, 1, 2))
                require((flag != 0) == (self.endpoint[0] == "https"))
            key = str(sid)
            require(re.fullmatch("[1-9][0-9]*", key) and str(meta.get("id", sid)) == key)
            matches.append((key, url, flag))
        match, = matches
        return match


def resolve(site, hosts, custom):
    """拒绝原始记录、入口和主域的跨站碰撞，包括禁用项与自定义同 ID。"""
    key = site["id"]
    require(type(key) is int and key > 0 and site.get("source", "moviepilot") == "moviepilot")
    row, = [s for s in hosts if str(s.id) == str(key)]
    require(type(row.id) is int and row.is_active is True)
    result = Identity(key, hostname(row.domain), origin(row.url))
    names = {result.domain, result.endpoint[1]}
    others = [(s.id, s.domain, s.url) for s in hosts if s is not row]
    others.extend((s["id"], s.get("domain"), s.get("url")) for s in custom)
    for other_id, domain, url in others:
        require(str(other_id) != str(key))
        for value in (domain, url):
            if value:
                require(hostname(urlsplit(value if "://" in value else "//" + value).hostname) not in names)
    require(result.reference(site["domain"]) and origin(site["url"]) == result.endpoint)
    return result


def registered(site_id, indexers, hosts, custom):
    """原始索引按 ID 唯一对应，禁止同一入口出现在不同索引中。"""
    require(type(site_id) is int and site_id > 0)
    site, = [s for s in indexers if str(s.get("id")) == str(site_id)]
    identity = resolve(site, hosts, custom)
    for other in indexers:
        if other is site:
            continue
        for value in (other.get("domain"), other.get("url")):
            if value:
                require(hostname(urlsplit(value if "://" in value else "//" + value).hostname) not in
                        (identity.domain, identity.endpoint[1]))
    return dict(site, _iyuu_identity=identity)


class CatalogMismatch(ValueError):
    """本地登记已核实，但本轮目录无法与之唯一匹配。"""


def target(site_id, indexers, catalog, hosts, custom):
    site = registered(site_id, indexers, hosts, custom)
    try:
        match = site["_iyuu_identity"].catalog(catalog)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise CatalogMismatch("目录与登记入口不匹配") from None
    site["_iyuu_catalog"] = match
    return match[0], site
