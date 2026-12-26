"""显式双端辅种。每轮只保存身份快照，授权以提交时重读为准。"""
from contextlib import contextmanager

from . import binding as b
from .resources import Ledger
from .claims import inventory
from .site_identity import target


def targets(record, selected, indexers, catalog, hosts, custom):
    """以本地 ID 和精确域名交叉核对，不接受站名、子串、重名或全量回退。"""
    b.require(isinstance(selected, list) and selected and len(set(selected)) == len(selected))
    result = {}
    for site_id in selected:
        b.positive(site_id)
        sid, site = target(site_id, indexers, catalog, hosts, custom)
        role, = [r for r in record["roles"].values() if site_id in r["siteIds"]]
        b.require(sid not in result)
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
            self.version = self.ledger.observe(record, digest, readonly=True)
            clients = b.clients(record, self.rows(), self.services())
            check()
            yield record, clients, check

    def plan(self, selected, indexers, catalog, hosts, custom):
        with self.snapshot() as (record, clients, _):
            inventory(clients)
            self.routes = targets(record, selected, indexers, catalog, hosts, custom)
            return clients
