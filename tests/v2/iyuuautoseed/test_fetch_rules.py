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
    hosts = [NS(id=81001, name="Example", is_active=True, domain=DOMAIN, url=SITE["url"])]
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
        hosts.append(NS(id=81003, domain=DOMAIN, is_active=True, url=SITE["url"]))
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
    if fault == "valid":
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
    other = dict(id=81002, domain="second.invalid", url="https://second.invalid/")
    hosts.append(NS(**other, name="Another", is_active=True))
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


def test_registered_alias_preview(smart):
    app, _, hosts = smart
    hosts[0].url = "https://entry.invalid:8443/"
    index = dict(SITE, url=hosts[0].url)
    result = app._IYUUAutoSeed__fetch_plan(index)
    assert not result.blocked and result.limits == (3, 12, 17)


@pytest.mark.parametrize("url", ["http://fixture.invalid", "https://fixture.invalid:444"])
def test_same_host_other_origin(smart, url):
    app, _, hosts = smart
    hosts[0].url = SITE["url"]
    assert app._IYUUAutoSeed__fetch_plan(dict(SITE, url=url)).blocked


@pytest.mark.parametrize("entry", [DOMAIN, "https://entry.invalid/", "https://fixture.invalid/"])
def test_registered_entry_on_both_modes(smart, monkeypatch, entry):
    from app.plugins.iyuuautoseed.dual import targets

    app, _, hosts = smart
    hosts[0].url = "https://entry.invalid:443/"
    site = dict(SITE, domain=entry, url="https://ENTRY.invalid/api/")
    monkeypatch.setattr(mod, "SitesHelper", lambda: NS(get_indexers=lambda: [site]))
    catalog = {"7": dict(base_url=DOMAIN, is_https=1)}
    app.iyuu_helper = NS(strict_catalog=lambda: catalog)
    record = dict(roles=dict(primary=dict(instanceKey="p", siteIds=[81001])))
    assert "17 次" in app.get_page()[0]["text"]
    expected = app._IYUUAutoSeed__smart_targets()["7"]
    for enabled in (True, False):
        app._smart_fetch = enabled
        assert targets(record, [81001], [site], catalog, hosts, [])["7"] == ("p", expected)
    alias = {"7": dict(base_url="entry.invalid", is_https=1)}
    assert targets(record, [81001], [site], alias, hosts, [])["7"][0] == "p"


@pytest.mark.parametrize("fault", [
    "no-url", "alias", "origin", "port", "downgrade", "credentials", "collision", "catalog-duplicate",
    "catalog-id", "catalog-port", "catalog-protocol", "flag", "index-duplicate", "index-source",
    "id-type", "inactive", "shadow", "api", "empty-port", "zero-port", "scheme-relative",
])
def test_reject_unproved_targets(smart, fault):
    from app.plugins.iyuuautoseed.dual import targets

    _, _, hosts = smart
    hosts[0].url = "https://entry.invalid/"
    record = dict(roles=dict(primary=dict(instanceKey="p", siteIds=[81001])))
    site = dict(SITE, url=hosts[0].url)
    indexes, custom = [site], []
    row = dict(base_url="https://fixture.invalid", id=7)
    catalog = {"7": row}
    if fault == "no-url":
        hosts[0].url = None
    if fault == "alias":
        site["domain"] = site["url"] = row["base_url"] = "https://alien.invalid/"
    if fault == "origin":
        site["domain"] = "https://alien.invalid/"
    if fault == "collision":
        hosts.append(NS(id=2, domain="other.invalid", url=site["url"], is_active=False))
    if fault == "catalog-duplicate":
        catalog["8"] = dict(base_url=site["url"])
    if fault == "catalog-id":
        row["id"] = 9
    if fault == "catalog-port":
        row["base_url"] += ":444"
    if fault == "catalog-protocol":
        row["base_url"] = "http://fixture.invalid"
    if fault == "flag":
        row["is_https"] = 0
    if fault == "index-duplicate":
        indexes.append(site.copy())
    if fault == "index-source":
        site["source"] = "custom"
    if fault == "id-type":
        site["id"] = "81001"
    if fault == "inactive":
        hosts[0].is_active = False
    if fault == "shadow":
        custom.append(dict(site, id="81001"))
    urls = dict(port="https://entry.invalid:444", downgrade="http://entry.invalid",
                credentials="https://user@entry.invalid", api="https://other.invalid/api")
    urls.update({"empty-port": "https://entry.invalid:", "zero-port": "https://entry.invalid:0",
                 "scheme-relative": "//entry.invalid/"})
    if fault in urls:
        site["url"] = urls[fault]
    with pytest.raises(ValueError):
        targets(record, [81001], indexes, catalog, hosts, custom)


@pytest.mark.parametrize("mode", ["smart", "dual", "both"])
@pytest.mark.parametrize("fault", ["ok", "port", "host", "downgrade", "drift", "directory", "flag", "index", "stop"])
def test_guard_at_actual_send(smart, monkeypatch, mode, fault):
    from app.plugins.iyuuautoseed.site_identity import target

    app, _, hosts = smart
    app._smart_fetch, app._dual_mode = mode != "dual", mode != "smart"
    app._request_rules = {"*": (0, 10, 30)}
    app._event = NS(is_set=lambda: False)
    catalog = {"7": dict(base_url=DOMAIN, is_https=1)}
    app.iyuu_helper = NS(current_catalog=lambda: catalog)
    hosts[0].url = "https://entry.invalid/"
    index = dict(SITE, url=hosts[0].url)
    monkeypatch.setattr(mod, "SitesHelper", lambda: NS(get_indexers=lambda: [index]))
    _, site = target(81001, [index], catalog, hosts, [])
    key, cap, reason = app._IYUUAutoSeed__site_budget_status(site, DOMAIN)
    assert key == "81001" and not reason
    helper = object.__new__(site_limit.LimitedTorrentHelper)
    helper.key, helper.budget, helper.limits = key, app._site_budget, cap
    helper.cache_only_reason = helper.refresh = None
    submission = NS(active=lambda: True) if app._dual_mode else None
    helper.authorize = app._IYUUAutoSeed__authorize_fetch(site, 7, submission, cap)

    def transport(self, port, site, **opts):
        if fault == "drift":
            hosts[0].url = "https://changed.invalid/"
        if fault == "directory":
            catalog["7"]["base_url"] = "https://entry.invalid/"
        if fault == "flag":
            catalog["7"]["is_https"] = 2
        if fault == "index":
            index["url"] = "https://other.invalid/"
        if fault == "stop":
            app._generation = object()
        return port.request(**opts)

    monkeypatch.setattr(site_limit.TorrentHelper, "_request_torrent", transport)
    send = Mock()
    url = dict(port="https://entry.invalid:444/file", host="https://alien.invalid/file",
               downgrade="http://entry.invalid/file").get(fault, "https://entry.invalid:443/file")
    if fault == "ok":
        helper._request_torrent(send, site, url=url, method="GET")
        helper._request_torrent(send, site, url=url, method="POST")
        assert send.request.call_count == 2 and helper.budget._counts == {key: 2}
        site["_iyuu_request"] = (helper.authorize, helper.budget, key, cap)
        mod._site_request(site, send.post, url)
        send.post.assert_called_once_with(url, allow_redirects=False)
        assert helper.budget._counts == {key: 3}
        with pytest.raises(SiteLimitReached):
            mod._site_request(site, send.post, "https://alien.invalid/other")
        assert send.post.call_count == 1 and helper.budget._counts == {key: 3}
    else:
        with pytest.raises(SiteLimitReached):
            helper._request_torrent(send, site, url=url, method="GET")
        send.request.assert_not_called()
        assert not helper.budget._counts


@pytest.mark.parametrize("entry", [DOMAIN, "entry.invalid", "https://entry.invalid/"])
def test_https_catalog_flag_two_keeps_registered_endpoint(smart, monkeypatch, entry):
    from app.plugins.iyuuautoseed.dual import targets

    app, _, hosts = smart
    hosts[0].url = "https://entry.invalid/"
    site = dict(SITE, domain=hosts[0].url, url=hosts[0].url)
    catalog = {"7": dict(base_url=entry, is_https=2)}
    monkeypatch.setattr(mod, "SitesHelper", lambda: NS(get_indexers=lambda: [site]))
    app.iyuu_helper = NS(strict_catalog=lambda: catalog)
    expected = app._IYUUAutoSeed__smart_targets()["7"]
    assert expected["_iyuu_catalog"] == ("7", entry, 2)
    assert expected["_iyuu_identity"].endpoint == ("https", "entry.invalid", 443)
    record = dict(roles=dict(primary=dict(instanceKey="p", siteIds=[81001])))
    assert targets(record, [81001], [site], catalog, hosts, [])["7"] == ("p", expected)


@pytest.mark.parametrize("scheme, flag", [
    ("http", 2), ("https", 0), ("https", True), ("https", 2.0), ("https", "2"), ("https", 3),
])
def test_catalog_rejects_protocol_mismatch_and_invalid_flags(scheme, flag):
    from app.plugins.iyuuautoseed.site_identity import Identity

    identity = Identity(1, DOMAIN, (scheme, "entry.invalid", 443 if scheme == "https" else 80))
    with pytest.raises(ValueError):
        identity.catalog({"7": dict(base_url=DOMAIN, is_https=flag)})
