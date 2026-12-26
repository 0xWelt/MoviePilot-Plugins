"""显式双端辅种。每轮只保存身份快照，授权以提交时重读为准。"""
from contextlib import contextmanager
from urllib.parse import urlsplit

from . import binding as b
from .resources import Ledger
from .claims import audit, inventory


def _host(value):
    value = b.text(value)
    parsed = urlsplit(value if "://" in value else "//" + value)
    b.require(parsed.hostname and not parsed.username and not parsed.password)
    return parsed.hostname.lower().rstrip(".")


def targets(record, selected, indexers, catalog):
    """以本地 ID 和精确域名交叉核对，不接受站名、子串、重名或全量回退。"""
    b.require(isinstance(selected, list) and selected and len(set(selected)) == len(selected))
    result = {}
    for site_id in selected:
        b.positive(site_id)
        site, = [s for s in indexers if s["id"] == site_id]
        domain = _host(site["domain"])
        b.require(_host(site.get("url") or site["domain"]) == domain)
        b.require(sum(_host(s["domain"]) == domain for s in indexers) == 1)
        role, = [r for r in record["roles"].values() if site_id in r["siteIds"]]
        sid, = [str(k) for k, meta in catalog.items()
                if meta.get("base_url") and _host(meta["base_url"]) == domain]
        b.require(sid.isdecimal() and str(b.positive(int(sid))) == sid and sid not in result)
        result[sid] = (role["instanceKey"], site)
    return result


class Dual:
    def __init__(self, root, rows, services):
        self.root, self.rows, self.services = root, rows, services
        self.version = None
        self.ledger = Ledger(root / "resources.sqlite3")

    @contextmanager
    def snapshot(self):
        with b.authority(self.root, seen=self.version) as (record, check):
            _, digest = check()
            self.ledger.inspect()
            self.version = self.ledger.observe(record, digest, readonly=True)
            clients = b.clients(record, self.rows(), self.services())
            check()
            yield record, clients, check

    def plan(self, selected, indexers, catalog):
        with self.snapshot() as (record, clients, _):
            self.previous = audit(self.ledger, inventory(clients))
            self.routes = targets(record, selected, indexers, catalog)
            return clients
