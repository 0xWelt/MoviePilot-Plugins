"""仅本地合成样例，核实编辑草稿、预览和实际下载器调用的单位。"""
from types import SimpleNamespace as NS

import pytest

from app.plugins import brushflow as m
from app.plugins.brushflow.smart import upload_bps
from .test_admission import strict
from .test_binding import publish
from .test_routing import dual, send
from .test_site_rules import setup_rules, save, preview


@pytest.mark.parametrize("manual,bps", [(0.5, 512), (1.5, 1536), (1 / 1024, 1), (0.01, 10), (None, None), (0, None)])
@pytest.mark.parametrize("smart", [True, False])
def test_qb_precision(strict, monkeypatch, tmp_path, manual, bps, smart):
    plugin, task, torrent, qb, _, _ = strict
    if smart:
        setup_rules(monkeypatch, tmp_path, task)
    task.up_speed = manual
    model = m.BrushTaskPayload.model_validate(task.to_dict())
    task.up_speed = m.BrushTaskConfig(m.BrushTaskPayload.model_validate_json(model.model_dump_json()).model_dump()).up_speed
    expected = 1500000 if smart and bps is None else bps
    draft = preview(plugin, task)
    assert draft["rule_bps"] == (1500000 if smart else None)
    assert draft["torrent_bps"] == expected and draft["submit_limit"] == expected and draft["submit_unit"] == "B/s"
    qb.add_torrent.return_value = (True, [])
    qb.get_torrent_id_by_tag.return_value = "pending"
    assert plugin._BrushFlow__download(torrent, {}) == "pending"
    assert qb.add_torrent.call_args.kwargs["upload_limit"] == expected


@pytest.mark.parametrize("smart", [True, False])
@pytest.mark.parametrize("manual,bps", [(0.5, 512), (None, 4096), (10, 4096)])
def test_dual_ceiling(dual, tmp_path, monkeypatch, smart, manual, bps):
    d = dual
    if smart:
        setup_rules(monkeypatch, tmp_path, d.task, include_label=True)
    d.task.up_speed = manual
    draft = preview(d.app, d.task)
    assert draft["submit_limit"] == bps and not draft["blocked"]
    if manual is None:
        assert draft["torrent_bps"] == (1500000 if smart else None)
    d.b.qbc.transfer_upload_limit.assert_not_called()
    assert send(d)
    assert d.b.add_torrent.call_args.kwargs["upload_limit"] == bps
    d.a.add_torrent.assert_not_called()


@pytest.mark.parametrize("manual,limit", [(0.5, None), (1.5, 1), (1, 1)])
def test_transmission_precision(strict, manual, limit):
    plugin, task, torrent, tr, chain, _ = strict
    task.strict_admission = False
    task.up_speed = manual
    m.DownloaderHelper().is_downloader.side_effect = lambda kind, **kw: kind == "transmission"
    tr.add_torrent.return_value = NS(hashString="ok")
    draft = preview(plugin, task)
    result = plugin._BrushFlow__download(torrent, {})
    if limit is None:
        assert not result and draft["blocked"]
        tr.add_torrent.assert_not_called()
        chain.download_torrent.assert_not_called()
    else:
        assert result and draft["submit_unit"] == "KB/s"
        assert draft["submit_limit"] == tr.change_torrent.call_args.kwargs["upload_limit"] == limit


@pytest.mark.parametrize("value", [0.1, 1, 1023, 1024])
def test_rule_bytes(strict, tmp_path, monkeypatch, value):
    plugin, task, torrent, qb, chain, _ = strict
    _, data, rules = setup_rules(monkeypatch, tmp_path, task)
    rules[0].update(value=value, unit="B/s")
    save(tmp_path, data)
    draft = preview(plugin, task)
    qb.add_torrent.return_value = (True, [])
    qb.get_torrent_id_by_tag.return_value = "pending"
    result = plugin._BrushFlow__download(torrent, {})
    if value < 1:
        assert draft["blocked"] and not result
        qb.add_torrent.assert_not_called()
        chain.download_torrent.assert_not_called()
    else:
        assert result and draft["submit_limit"] == qb.add_torrent.call_args.kwargs["upload_limit"] == value


def test_unknown_role(dual, tmp_path, monkeypatch):
    d = dual
    setup_rules(monkeypatch, tmp_path, d.task, include_label=True)
    d.task.instance_key = "unregistered"
    draft = preview(d.app, d.task)
    assert draft["blocked"] and "submit_limit" not in draft
    assert not send(d)
    d.b.add_torrent.assert_not_called()
    d.a.add_torrent.assert_not_called()


@pytest.mark.parametrize("smart", [False, True])
def test_sub_byte_never_unlimits(strict, tmp_path, monkeypatch, smart):
    p, task, torrent, q, chain, _ = strict
    task.up_speed = 1 / 2048
    if smart:
        setup_rules(monkeypatch, tmp_path, task)
    assert preview(p, task)["blocked"]
    assert not p._BrushFlow__download(torrent, {})
    chain.download_torrent.assert_not_called()
    q.add_torrent.assert_not_called()


def test_role_cap_changed(dual, tmp_path, monkeypatch):
    d = dual
    setup_rules(monkeypatch, tmp_path, d.task, include_label=True)
    d.task.up_speed = None
    assert preview(d.app, d.task)["submit_limit"] == 4096
    d.b.qbc.transfer_upload_limit.return_value = 3000
    assert not send(d)
    d.b.add_torrent.assert_not_called()
    d.a.add_torrent.assert_not_called()


@pytest.mark.parametrize("scope", ["account", "site", "conditional", "interval"])
def test_blocked_preview_never_reports_submission(strict, tmp_path, monkeypatch, scope):
    plugin, task, torrent, qb, chain, _ = strict
    task.up_speed = 0.5
    _, data, rules = setup_rules(monkeypatch, tmp_path, task)
    if scope == "conditional":
        rules[0]["when"] = {"marked": True}
    elif scope == "interval":
        rules.append(dict(rules[0], kind="fetch", unit="s", scope="account", countObject="request"))
    else:
        rules[0]["scope"] = scope
    save(tmp_path, data)
    draft = preview(plugin, task)
    assert draft["blocked"] and "submit_limit" not in draft
    assert draft["rule_bps"] == (1500000 if scope == "interval" else None)
    assert draft["torrent_bps"] == 512
    assert not plugin._BrushFlow__download(torrent, {})
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()


def test_unknown_channel(strict):
    plugin, task, *_ = strict
    task.strict_admission = False
    task.up_speed = 0.5
    m.DownloaderHelper().is_downloader.return_value = False
    draft = preview(plugin, task)
    assert draft["blocked"] and "submit_limit" not in draft


@pytest.mark.parametrize("manual,expected", [(None, None), (0, None), (0.5, 512)])
def test_verified_unlimited_role_preserves_manual(dual, manual, expected):
    d = dual
    primary = d.binding["roles"]["primary"]
    d.task.downloader = primary["lookupName"]
    d.task.instance_key = primary["instanceKey"]
    d.task.site_id = primary["siteIds"][0]
    d.task.up_speed = manual
    d.task.save_path = str(d.folder)
    d.binding["scopes"][0]["ops"] = ["read", "write"]
    publish(d.home, d.binding)
    draft = preview(d.app, d.task)
    assert not draft["blocked"] and draft["submit_limit"] == expected
    assert any("不限" in text for text in draft["notes"])
    d.a.add_torrent.assert_not_called()
    d.b.add_torrent.assert_not_called()


@pytest.mark.parametrize("value,unit,want", [
    (0.5, "KiB/s", 512), (1.5, "KiB/s", 1536), (12, "Mbps", 1500000),
    (1.999, "B/s", 1), (2147483647, "B/s", 2147483647),
])
def test_exact_units(value, unit, want):
    assert upload_bps(value, unit) == want


@pytest.mark.parametrize("value", [0, -1, 0.999, True, None, float("nan"), float("inf"), 2147483648])
def test_reject_unrepresentable(value):
    with pytest.raises(ValueError):
        upload_bps(value, "B/s")


@pytest.mark.parametrize("smart", [True, False])
def test_overflow_stops_before_fetch(strict, tmp_path, monkeypatch, smart):
    plugin, task, torrent, qb, chain, _ = strict
    if smart:
        setup_rules(monkeypatch, tmp_path, task)
    task.up_speed = 2**21
    draft = preview(plugin, task)
    assert draft["blocked"] and "submit_limit" not in draft
    assert not plugin._BrushFlow__download(torrent, {})
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()


def test_role_out_of_range_before_fetch(dual):
    d = dual
    d.binding["roles"]["dedicated"]["uploadLimitBps"] = 2**31
    d.b.qbc.transfer_upload_limit.return_value = 2**31
    publish(d.home, d.binding)
    assert preview(d.app, d.task)["blocked"]
    assert not send(d)
    d.chain.download_torrent.assert_not_called()
    d.b.add_torrent.assert_not_called()
