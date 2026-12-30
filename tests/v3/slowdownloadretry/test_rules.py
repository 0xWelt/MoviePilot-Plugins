"""低速判据、名单范围及触发边界。"""

import pytest
from app.plugins.slowdownloadretry import SlowDownloadRetry
from app.plugins.slowdownloadretry.rules import (
    allowed,
    matches,
    observe,
    options,
    origin,
)


@pytest.mark.parametrize(
    "progress,expected", [(0.038, True), (0.04, False), (0.041, False)]
)
def test_window(progress, expected):
    old = {}
    for n in range(13):
        old, hit, _ = observe(
            old, ["original"], n * 1800, progress if n == 12 else 0.03, 1800, 21600, 1
        )
        assert hit is (n == 12 and expected)
    assert not observe(old, ["other"], 23400, progress, 1800, 21600, 1)[1]
    assert not observe(old, ["original"], 30000, progress, 1800, 21600, 1)[1]


def test_guard():
    task = {
        "state": "downloading",
        "amount_left": 100,
        "seeding_time": 0,
        "progress": 0.1,
        "tags": "KEEPER",
    }
    for state in ("downloading", "forcedDL", "stalledDL"):
        assert allowed(dict(task, state=state), {"keep"}, 10)
    for change in (
        {"state": "pausedDL"},
        {"state": "checkingDL"},
        {"state": "queuedDL"},
        {"tags": "TV, KEEP"},
        {"progress": 0.1001},
        {"seeding_time": 1},
        {"amount_left": 0},
    ):
        assert not allowed({**task, **change}, {"keep"}, 10)
    assert options({})["enabled"] is False


def test_history_blacklist():
    rule = {"until": 7, "subscriptions": [1], "hashes": ["demo"]}
    assert matches(rule, origin('Subscribe|{"id":1}'), None, ["DEMO"], 6)
    assert not matches(rule, origin("Manual"), None, ["demo"], 6)
    assert not matches(rule, {"id": 2}, None, ["demo"], 6)
    assert not matches(rule, {"id": 1}, None, ["demo"], 7)


def test_disabled():
    plugin = SlowDownloadRetry()
    plugin.init_plugin({})
    assert not plugin.get_state()
    assert plugin.get_service() == []


def test_preview_and_form():
    from app.plugins.slowdownloadretry.view import form, page

    children = page(False, {"skipped": ["命中排除标签"]}, [])[0]["content"]
    assert children[0]["props"]["title"] == "监测已关闭"
    assert children[4]["content"][0]["text"] == "命中排除标签"
    controls, defaults = form({"7": "示例"}, ["demo"])
    assert defaults["sites"] == ["7"] and defaults["downloaders"] == ["demo"]
    rows = controls[0]["content"]
    assert rows[1]["content"][0]["content"][0]["props"]["error-messages"]
    assert rows[-1]["component"] == "VExpansionPanels"
    with pytest.raises(ValueError, match="hours"):
        options({"hours": ""})


@pytest.mark.parametrize("field", ["hours", "growth", "maximum", "interval", "days"])
def test_live_feedback(field):
    from app.plugins.slowdownloadretry.view import form

    def controls(nodes):
        for node in nodes:
            if "model" in node["props"]:
                yield node["props"]["model"], node["props"]
            if isinstance(node.get("content"), list):
                yield from controls(node["content"])

    ui, defaults = form({}, [])
    message = dict(controls(ui))[field]["error-messages"]
    assert message.startswith("{{") and message.endswith("}}")
    assert f"model.{field}" in message
    for bad in ("", 0, -1, None):
        with pytest.raises(ValueError):
            options({**defaults, field: bad})
    if field == "interval":
        with pytest.raises(ValueError):
            options({field: 1.25})
    else:
        assert options({field: "1.25"})[field] == 1.25
    assert options(defaults)[field] == defaults[field]


def test_renamed_client():
    from types import SimpleNamespace
    from datetime import datetime
    from app.plugins.slowdownloadretry.tasks import confirmed_files, searchable, Skip

    row = SimpleNamespace(
        downloader="old",
        download_hash="abc",
        date="2026-01-01 12:00:00",
        note={
            "subscription_download": {"subscription_id": 3},
            "confirmed_selection": {"version": 3, "downloaders": {"old": [[1, 2]]}},
        },
    )
    task = {"hash": "abc", "added_on": datetime(2026, 1, 1, 12).timestamp()}
    args = (row, "new", task, {"id": 3})
    assert confirmed_files(*args, True, 1) == {1, 2}
    for complete, copies in [(False, 1), (True, 2)]:
        with pytest.raises(Skip):
            confirmed_files(*args, complete, copies)
    task["added_on"] += 61
    with pytest.raises(Skip):
        confirmed_files(*args, True, 1)
    assert searchable("P") and not searchable("S")


def test_inventory_mapping(monkeypatch):
    from types import SimpleNamespace as NS
    from app.plugins.slowdownloadretry import tasks

    configs = {
        "a": NS(enabled=True, path_mapping=[]),
        "b": NS(enabled=True, path_mapping=[("x", "y")]),
    }
    data = {"a": ([{"hash": "abc"}], False), "b": ([], False)}
    services = {k: NS(instance=NS(get_torrents=lambda k=k: data[k])) for k in data}
    helper = NS(
        get_services=lambda: services,
        get_configs=lambda **kw: configs,
        is_downloader=lambda *a, **kw: True,
    )
    monkeypatch.setattr(tasks, "DownloaderHelper", lambda: helper)
    rows, complete, clean = tasks.inventory(["a", "b"])
    assert len(rows) == 1 and complete and not clean
    configs["b"].path_mapping = []
    assert tasks.inventory()[1:] == (True, True)
    assert tasks.inventory(["missing"])[1:] == (False, False)
    data["b"] = ([{"hash": "ABC"}], False)
    rows, complete, _ = tasks.inventory()
    with pytest.raises(tasks.Skip):
        tasks.confirmed_files(
            NS(note={}, downloader="a"),
            "a",
            {},
            {},
            complete,
            sum(k[1] == "abc" for k in rows),
        )
    for response in [
        (None, False),
        ([], True),
        ([{"hash": "a"}, {"hash": "a"}], False),
    ]:
        data["b"] = response
        with pytest.raises(tasks.Skip):
            tasks.inventory()
    del services["b"]
    assert tasks.inventory()[1:] == (False, False)
