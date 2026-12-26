"""仅以共用合成向量验证本地预览和逐请求计数。"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.plugins import iyuuautoseed as mod
from app.plugins.iyuuautoseed import site_limit, site_rules
from app.plugins.iyuuautoseed.fetch_rules import plan
from app.plugins.iyuuautoseed.site_limit import SiteBudget, SiteLimitReached

NOW = 1900000100
DOMAIN = "fixture.invalid"
IDENTITY = dict(source="moviepilot", domain=DOMAIN)
SITE = dict(id=81001, domain=DOMAIN, url=f"https://{DOMAIN}/", name="Example")


def vector():
    data = json.loads(Path(__file__).with_name("site_rules_v1.json").read_bytes())
    data["identities"] = {"81001": IDENTITY, "81002": dict(IDENTITY, domain="second.invalid")}
    return data


def save(root, data):
    temp = root / "new"
    temp.write_text(json.dumps(data))
    temp.replace(root / "site-rules.json")


def test_protocol():
    for source, other, expected in [
        (Path(site_rules.__file__), Path("plugins.v3/brushflow/site_rules.py"),
         "437e3f2135fa71d5fccd9c710557db0b8690adf454e2d7358df2e85d196954e8"),
        (Path(__file__).with_name("site_rules_v1.json"), Path("tests/v3/brushflow/site_rules_v1.json"),
         "00a2d81f7c13995a6eb32bd8a0d1ed0b54fc0a9f12436c5e8f7c9ad207e98be0"),
    ]:
        assert hashlib.sha256(source.read_bytes()).hexdigest() == expected
        if other.exists():
            assert source.read_bytes() == other.read_bytes()


@pytest.fixture
def smart(tmp_path, monkeypatch):
    data = vector()
    save(tmp_path, data)
    hosts = [NS(id=81001, name="Example", is_active=True, domain=DOMAIN)]
    monkeypatch.setattr(mod, "SiteOper", lambda: NS(list_order_by_pri=lambda: hosts))
    monkeypatch.setattr(mod, "SitesHelper", lambda: NS(get_indexers=lambda: [SITE]))
    monkeypatch.setattr(mod, "settings", NS(CONFIG_PATH=tmp_path))
    monkeypatch.setattr(site_rules, "time", NS(time=lambda: NOW))
    app = object.__new__(mod.IYUUAutoSeed)
    app.get_data_path = lambda: tmp_path
    app.get_config = lambda *_: None
    app.update_config = Mock()
    app.init_plugin(dict(smart_fetch=True, enabled=False, sites=[81001],
                         site_request_limits="* 3 12 40", downloaders=["one"], auto_downloader="two"))
    return app, data, hosts


def test_preview_and_live(smart, tmp_path):
    app, data, _ = smart
    before = (tmp_path / "site-rules.json").read_bytes()
    app.update_config.reset_mock()
    page = app.get_page()
    assert page == app.get_page() and "17 次" in page[0]["text"]
    assert "账号余量未知" in page[0]["text"] and "种子数不折算" in page[0]["text"]
    assert not (tmp_path / "site_requests.sqlite3").exists()
    key, decision, reason = app._IYUUAutoSeed__site_budget_status(SITE, DOMAIN)
    assert reason is None and key == "81001" and decision.describe() in page[0]["text"]
    assert decision.limits == (3, 12, 17) and not decision.windows
    assert (tmp_path / "site-rules.json").read_bytes() == before
    assert not app._enabled and not app._dual_mode and app._downloaders == ["one"] and app._auto_downloader == "two"
    assert app._site_request_limits == "* 3 12 40" and app._request_rules == {"*": (3, 12, 40)}
    app.update_config.assert_not_called()
    app._request_rules["81001"] = (41, 2, 5)
    assert app._IYUUAutoSeed__fetch_plan(SITE).limits == (41, 2, 5)
    data["sites"]["81001"][6]["validUntil"] += 1
    save(tmp_path, data)
    assert app._IYUUAutoSeed__fetch_plan(SITE).limits == (41, 2, 5)
    app._request_rules.pop("81001")
    assert app._IYUUAutoSeed__fetch_plan(SITE).limits == (37, 12, 17)


@pytest.mark.parametrize("fault", ["domain", "duplicate", "ambiguous", "source", "stale", "disabled",
                                   "window", "conditional", "missing", "no-id", "custom", "valid"])
def test_identity(smart, tmp_path, fault):
    app, data, hosts = smart
    site, custom = SITE.copy(), []
    if fault == "domain":
        site["url"] = "https://other.invalid"
    if fault == "duplicate":
        custom.append(SITE)
    if fault == "ambiguous":
        hosts.append(NS(id=81003, domain=DOMAIN, is_active=True))
    if fault in {"source", "custom"}:
        hosts.clear()
        custom.append(SITE)
        if fault == "custom":
            data["identities"]["81001"] = dict(IDENTITY, source="custom")
    if fault == "disabled":
        hosts[0].is_active = False
    if fault == "window":
        data["sites"]["81001"][4]["windowType"] = "fixed"
    if fault == "conditional":
        data["sites"]["81001"][4]["when"] = {"specific": True}
    if fault == "no-id":
        site.pop("id")
    save(tmp_path, data)
    if fault == "missing":
        (tmp_path / "site-rules.json").unlink()
    decision = plan(tmp_path, site, None, hosts, custom, now=1900100000 if fault == "stale" else NOW)
    if fault in ("valid", "custom"):
        assert not decision.blocked and decision.limits == (0, None, 17)
    else:
        assert decision.blocked
    app._smart_fetch = False
    assert app.get_page() == []
    assert app._IYUUAutoSeed__site_budget_status(SITE, DOMAIN)[1:] == ((3, 12, 40), None)


def test_real_window_keeps_existing_counts(smart, monkeypatch, tmp_path):
    app, data, hosts = smart
    now = NOW
    monkeypatch.setattr(site_limit, "time", NS(time=lambda: now))
    rows = data["sites"]["81001"]
    rows.append(dict(rows[4], windowSeconds=45, value=2))
    save(tmp_path, data)
    decision = app._IYUUAutoSeed__fetch_plan(SITE)
    assert decision.windows == ((45, 2),)
    first = SiteBudget(tmp_path)
    first.check("81001", (3, 12, 40), reserve=True)
    now += 3
    second = SiteBudget(tmp_path)
    second.check("81001", decision, reserve=True)
    now += 3
    with pytest.raises(SiteLimitReached, match="45 秒"):
        first.check("81001", decision, reserve=True)
    now += 39
    first.check("81001", decision, reserve=True)
    first.check("81002", decision, reserve=True)


def test_revalidate_at_transport(smart, tmp_path, monkeypatch):
    app, data, _ = smart
    helper = object.__new__(site_limit.LimitedTorrentHelper)
    helper.cache_only_reason = None
    helper.refresh = lambda: app._IYUUAutoSeed__fetch_plan(SITE)
    helper.key, helper.limits, _ = app._IYUUAutoSeed__site_budget_status(SITE, DOMAIN)
    helper.budget = app._site_budget
    port = Mock()
    def redirect(self, http_port, site, **kwargs):
        data["sites"]["81001"][4].update(value=1)
        save(tmp_path, data)
        return http_port.request()
    monkeypatch.setattr(site_limit.TorrentHelper, "_request_torrent", redirect)
    with pytest.raises(SiteLimitReached, match="变化"):
        helper._request_torrent(port, SITE)
    port.request.assert_not_called()
    assert not app._site_budget._counts


def test_unchanged_manual_and_other_actions(smart, tmp_path):
    app, data, hosts = smart
    other = dict(id=81002, domain="second.invalid")
    hosts.append(NS(id=81002, name="Another", domain="second.invalid", is_active=True))
    original = app._IYUUAutoSeed__fetch_plan(other)
    assert not original.blocked and original.limits == (3, 12, 40)
    data["sites"]["81001"][4]["windowType"] = "fixed"
    save(tmp_path, data)
    assert app._IYUUAutoSeed__fetch_plan(SITE).blocked
    assert app._IYUUAutoSeed__fetch_plan(other) == original
    app._request_rules["81002"] = (0, 2, 22)
    assert app._IYUUAutoSeed__fetch_plan(other).limits == (0, 2, 22)


def test_form_and_explicit_opt_in(smart, tmp_path, monkeypatch):
    app, _, _ = smart
    monkeypatch.setattr(mod, "DownloaderHelper", lambda: NS(get_configs=lambda: {}))
    form, defaults = app.get_form()
    assert defaults["smart_fetch"] is False and '"smart_fetch"' in json.dumps(form)
    saved = {}
    app.update_config = saved.update
    app._IYUUAutoSeed__update_config()
    assert saved["smart_fetch"] is True and saved["site_request_limits"] == "* 3 12 40"
    assert saved["auto_downloader"] == "two" and saved["downloaders"] == ["one"]
    app.init_plugin(dict(saved, smart_fetch=False))
    monkeypatch.setattr(mod, "SiteOper", lambda: pytest.fail("不应读取站点或站规"))
    assert app.get_page() == []
    assert app._IYUUAutoSeed__site_budget_status(SITE, DOMAIN)[1:] == ((3, 12, 40), None)


def test_daily_only_and_expiry(smart, tmp_path):
    _, data, hosts = smart
    data["sites"]["81001"][4]["value"] = 1
    save(tmp_path, data)
    initial = plan(tmp_path, SITE, None, hosts, [], now=NOW)
    assert initial.limits == (0, None, 1)
    SiteBudget(tmp_path).check("81001", initial, reserve=True)
    with pytest.raises(SiteLimitReached):
        SiteBudget(tmp_path).check("81001", initial, reserve=True)
    assert plan(tmp_path, SITE, None, hosts, [], now=1900100000).blocked
