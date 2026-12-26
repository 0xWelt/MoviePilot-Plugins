"""共用站规读取契约与自动刷流边界。仅使用合成站点和下载器。"""
import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from app.plugins import brushflow as mod
from app.plugins.brushflow import BrushTaskPayload
from app.plugins.brushflow.site_rules import read_site_rules
from .test_admission import strict
from .test_routing import dual, send

NOW = 1900000100
DOMAIN = "fixture.invalid"
IDENTITY = dict(source="moviepilot", domain=DOMAIN)


def vector():
    data = json.loads(Path(__file__).with_name("site_rules_v1.json").read_bytes())
    data["identities"] = {"81001": IDENTITY, "81002": dict(IDENTITY, domain="second.invalid")}
    return data


def save(root, data):
    path = root / "site-rules.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_vector(tmp_path):
    raw = save(tmp_path, vector()).read_bytes()
    original = set(tmp_path.iterdir())
    def read():
        return read_site_rules(tmp_path, 81001, **IDENTITY, now=NOW)
    rules = read()
    assert rules == read()
    assert rules.upload_kib(None) == 1464 and rules.upload_kib(1024) == 1024
    assert [(r["countObject"], r["windowSeconds"], r["value"])
            for r in rules.hard if r["kind"] == "fetch"] == [("torrent", 45, 3), ("request", 86400, 17)]
    assert [r["value"] for r in rules.advisory] == [8]
    assert [r["value"] for r in rules.expired] == [37]
    second = read_site_rules(tmp_path, 81002, source="moviepilot", domain="second.invalid", now=NOW)
    assert second.upload_kib(None) is None and second.upload_kib(512) == 512
    assert (tmp_path / "site-rules.json").read_bytes() == raw
    assert set(tmp_path.iterdir()) == original


@pytest.mark.parametrize("case", [
    "unknown", "duplicate", "malformed", "source", "alias", "missing", "version", "domain",
    "noncanonical", "no-pin", "bool", "bad-time", "count", "nan", "invalid-unit",
])
def test_untrusted_input(tmp_path, case):
    data = vector()
    rules = data["sites"]["81001"]
    if case == "source":
        data["identities"]["81001"] = dict(IDENTITY, source="custom")
    if case == "alias":
        data["identities"]["81002"] = dict(IDENTITY, domain=DOMAIN.upper())
    if case == "version":
        data["schemaVersion"] = True
    if case == "domain":
        data["identities"]["81001"] = dict(IDENTITY, domain="changed.invalid")
    if case == "noncanonical":
        for key in ("identities", "sites"):
            data[key]["081001"] = data[key].pop("81001")
    if case == "no-pin":
        del data["identities"]
    if case == "bool":
        rules[0]["value"] = True
    if case == "bad-time":
        rules[0]["verifiedAt"] = rules[0]["validUntil"]
    if case == "count":
        rules[3]["windowSeconds"] = False
    if case == "nan":
        rules[0]["value"] = float("nan")
    if case == "invalid-unit":
        rules[0]["unit"] = "speed"
    if case != "missing":
        path = save(tmp_path, data)
        if case == "duplicate":
            path.write_text('{"sites":{},' + path.read_text()[1:])
        if case == "malformed":
            path.write_text("{")
    with pytest.raises(ValueError):
        read_site_rules(tmp_path, 81003 if case == "unknown" else 81001, **IDENTITY, now=NOW)


@pytest.mark.parametrize("unit,value,expected", [
    ("MB/s", 1, 976), ("MiB/s", 1, 1024), ("KiB/s", 2, 2), ("Mbps", 12, 1464),
    ("B/s", 1023, None), ("B/s", 1024, 1), ("B/s", 2047, 1),
])
def test_conversion(tmp_path, unit, value, expected):
    data = vector()
    data["sites"]["81001"][0].update(unit=unit, value=value)
    save(tmp_path, data)
    limits = read_site_rules(tmp_path, 81001, **IDENTITY, now=NOW)
    if expected is None:
        with pytest.raises(ValueError):
            limits.upload_kib(None)
    else:
        assert limits.upload_kib(None) == expected


def setup_rules(monkeypatch, root, task, *, include_label=False):
    site = NS(id=task.site_id, is_active=True, domain=DOMAIN, public=False)
    monkeypatch.setattr(mod, "SiteOper", lambda: NS(list_order_by_pri=lambda: [site], get=lambda _: site))
    monkeypatch.setattr(mod, "settings", NS(CONFIG_PATH=root, PROXY=None))
    task.smart_mode = True
    key = str(task.site_id)
    rules = vector()["sites"]["81001"][:3]
    now = int(time.time())
    for row in rules:
        row.update(verifiedAt=now-30, validUntil=now+300)
    if include_label:
        rules.append(dict(rules[2], unit="policy", value="exempt", when={"label": "exempt"}))
    data = dict(schemaVersion=1, identities={key: IDENTITY}, sites={key: rules})
    save(root, data)
    return site, data, rules


def preview(plugin, task):
    return plugin.preview_rules(BrushTaskPayload.model_validate(task.to_dict())).data


@pytest.mark.parametrize("manual,expected", [(None, 1500000), (1024, 1048576), (2000, 1500000)])
def test_single_preview_submit(strict, monkeypatch, tmp_path, manual, expected):
    plugin, task, torrent, qb, chain, _ = strict
    setup_rules(monkeypatch, tmp_path, task)
    task.up_speed = manual
    before = copy.deepcopy(task.to_dict())
    result = preview(plugin, task)
    assert preview(plugin, task) == result
    assert not result["blocked"] and result["submit_limit"] == expected
    assert result["upload"] == expected // 1024
    assert any("15%" in text for text in result["notes"])
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()
    qb.add_torrent.return_value = (True, [])
    qb.get_torrent_id_by_tag.return_value = "pending"
    assert plugin._BrushFlow__download(torrent, {}) == "pending"
    assert qb.add_torrent.call_args.kwargs["upload_limit"] == expected
    assert plugin._current_task_data("torrents")["pending"]["hit_and_run"] is True
    assert task.to_dict() == before and not (tmp_path / "dual-qb").exists()


@pytest.mark.parametrize("change", ["expired", "public", "disabled", "rebound", "fetch", "account",
                                    "unsafe", "not-strict", "missing-time", "label", "duplicate"])
def test_block_before_request(strict, monkeypatch, tmp_path, change):
    plugin, task, torrent, qb, chain, _ = strict
    site, data, rows = setup_rules(monkeypatch, tmp_path, task)
    if change == "expired":
        for row in rows:
            row["validUntil"] = int(time.time())
    if change == "public":
        site.public = True
    if change == "disabled":
        site.is_active = False
    if change == "rebound":
        site.domain = "new.invalid"
    if change == "fetch":
        rows.append(dict(rows[0], kind="fetch", unit="count", scope="account", countObject="request",
                         windowType="rolling", windowSeconds=86400))
    if change == "account":
        rows[0]["scope"] = "account"
    if change == "unsafe":
        rows[0].update(value=0.5, unit="B/s")
    if change == "not-strict":
        task.strict_admission = False
    if change == "missing-time":
        task.min_free_minutes = None
    if change == "label":
        task.site_hr_active, task.hr, task.non_hr_label = False, "yes", "ordinary"
        torrent.labels = ["ordinary"]
        torrent.hit_and_run = False
    if change == "duplicate":
        monkeypatch.setattr(mod, "SiteOper", lambda: NS(list_order_by_pri=lambda: [site, site]))
    save(tmp_path, data)
    assert preview(plugin, task)["blocked"]
    assert not plugin._BrushFlow__download(torrent, {})
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()


def test_manual_does_not_read(strict, monkeypatch):
    plugin, task, torrent, qb, chain, _ = strict
    monkeypatch.setattr(mod, "read_site_rules", lambda *a, **kw: pytest.fail("手动不能读站规"))
    task.up_speed = 99
    assert preview(plugin, task)["submit_limit"] == 99 * 1024
    qb.add_torrent.return_value = (True, [])
    qb.get_torrent_id_by_tag.return_value = "pending"
    assert plugin._BrushFlow__download(torrent, {}) == "pending"
    assert qb.add_torrent.call_args.kwargs["upload_limit"] == 99 * 1024
    assert "smart_mode" not in task.to_dict()


def test_change_after_reservation(strict, monkeypatch, tmp_path):
    plugin, task, torrent, qb, chain, _ = strict
    _, data, rows = setup_rules(monkeypatch, tmp_path, task)
    persist = plugin._save_current_task_data
    def swap(key, value):
        persist(key, value)
        rows[0]["value"] = 1
        save(tmp_path, data)
    plugin._save_current_task_data = swap
    assert not plugin._BrushFlow__download(torrent, {})
    assert not plugin._current_task_data("torrents")
    qb.add_torrent.assert_not_called()
    assert preview(plugin, task)["upload"] == 122


@pytest.mark.parametrize("case", ["normal", "stale", "label", "hr", "unknown", "conflict"])
def test_dual(dual, monkeypatch, tmp_path, case):
    d = dual
    _, data, rows = setup_rules(monkeypatch, tmp_path, d.task, include_label=True)
    rows[0].update(value=2, unit="KiB/s")
    d.task.up_speed = 3
    if case == "conflict":
        d.task.non_hr_label = "different"
    before = d.task.to_dict()
    from .test_routing import offer
    item = offer()
    if case == "unknown":
        item.hit_and_run = None
    if case == "hr":
        item.hit_and_run = True
    if case == "label":
        item.labels = []
    if case == "stale":
        persist = d.app._save_current_task_data
        def swap(key, value):
            persist(key, value)
            rows[0].update(value=1)
            save(tmp_path, data)
        d.app._save_current_task_data = swap
    save(tmp_path, data)
    if case == "normal":
        assert preview(d.app, d.task)["upload"] == 2
        assert send(d, item)
        assert d.b.add_torrent.call_args.kwargs["upload_limit"] == 2048
    else:
        assert not send(d, item)
        d.b.add_torrent.assert_not_called()
    d.a.add_torrent.assert_not_called()
    assert d.task.to_dict() == before


def test_expiry_and_replacement(tmp_path):
    data = vector()
    save(tmp_path, data)
    def read(at):
        return read_site_rules(tmp_path, 81001, **IDENTITY, now=at)
    assert not read(1899899999).hard
    assert read(1899900000).hard
    assert not read(1900100000).hard
    assert read(NOW).upload_kib(None) == 1464
    data["sites"]["81001"].append(dict(data["sites"]["81001"][0], value=1024, unit="B/s"))
    save(tmp_path, data)
    assert read(NOW).upload_kib(None) == 1


@pytest.mark.parametrize("case", ["time", "tag", "source", "window", "uncertain", "stale-cap"])
def test_candidate_evidence(strict, monkeypatch, tmp_path, case):
    plugin, task, torrent, qb, chain, _ = strict
    _, data, rows = setup_rules(monkeypatch, tmp_path, task, include_label=True)
    task.site_hr_active, task.hr = False, "yes"
    torrent.hit_and_run, torrent.labels = False, ["exempt"]
    if case == "time":
        torrent.freedate = None
    if case == "tag":
        torrent.labels = ["exempt-other"]
    if case == "source":
        data["identities"]["7"] = dict(IDENTITY, source="custom")
    if case == "window":
        rows.append(dict(rows[0], kind="fetch", unit="count", scope="account", countObject="torrent",
                         windowType="rolling", windowSeconds=60))
    if case == "uncertain":
        torrent.hit_and_run = None
    if case == "stale-cap":
        rows[0]["validUntil"] = int(time.time())
    save(tmp_path, data)
    assert not plugin._BrushFlow__download(torrent, {})
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()


def test_verified_label_and_preserved_manual(strict, monkeypatch, tmp_path):
    plugin, task, candidate, *_ = strict
    setup_rules(monkeypatch, tmp_path, task, include_label=True)
    task.site_hr_active, task.hr = False, "yes"
    candidate.hit_and_run, candidate.labels = False, ["exempt"]
    assert preview(plugin, task)["label"] == "exempt" and task.non_hr_label is None
    assert plugin._strict_candidate(task, candidate) is None
    task.non_hr_label = "different"
    assert preview(plugin, task)["blocked"] and plugin._strict_candidate(task, candidate)
