"""仅用合成编号核实规则优先级和表单回读。"""

from types import SimpleNamespace

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed.fetch_form import build_form, edited_limits, parse_limits, resolve


def test_smart_request_fields_are_independent():
    rules = parse_limits("7 - 20 -")
    suggested = parse_limits("7 15 10 30")
    assert resolve(rules, "7", suggested) == (15, 20, 30)
    assert resolve(rules, "8", suggested) is None
    assert resolve(rules, "7") == (None, 20, None)
    assert resolve({"7": (0, 1, 2)}, "7", suggested) == (0, 1, 2)
    assert resolve({"*": (1, None, 50)}, "7", suggested) == (1, 10, 50)
    assert resolve(rules, "7", {"7": (1, 40, 5)}) == (1, 20, 5)
    assert rules == {"7": (None, 20, None)}


def test_clear_manual_and_change_suggestion():
    manual, auto = "7 - 20 -", "7 15 10 30"
    form, model = build_form([{"value": "007", "title": "示例站"}], parse_limits(manual),
                             manual, True, parse_limits(auto), auto)
    assert model["fetch_7_interval"] == "" and model["suggest_7_interval"] == "15"
    assert "每轮 20 次（单站手填）" in str(form)
    assert "间隔 15 秒（站规建议）" in str(form)
    model.update(fetch_7_round=None, suggest_7_round="8", suggest_7_daily="31")
    rules = parse_limits(edited_limits(manual, model))
    suggestions = parse_limits(edited_limits(auto, model, "suggest"))
    assert rules == {}
    assert resolve(rules, "7", suggestions) == (15, 8, 31)
    assert resolve(rules, "7") is None


def test_smart_mode_reloads_and_applies_to_request(monkeypatch, tmp_path):
    plugin = object.__new__(iyuuautoseed.IYUUAutoSeed)
    saved = {}
    plugin.update_config = saved.update
    plugin.get_data_path = lambda: tmp_path
    plugin.get_config = lambda plugin_id=None: None
    monkeypatch.setattr(iyuuautoseed, "SiteOper", lambda: SimpleNamespace(
        list_order_by_pri=lambda: [SimpleNamespace(id=7)]))
    plugin.init_plugin({"enabled": False, "smart_fetch": True, "sites": ["007"],
                        "site_request_limits": "7 - 20 -", "suggest_7_round": "10",
                        "suggest_7_interval": "15", "suggest_7_daily": "30"})
    assert saved["sites"] == [7]
    assert "suggest_7_interval" not in saved
    assert saved["site_request_limits"] == "7 - 20 -"
    plugin.init_plugin(saved.copy())
    check = plugin._IYUUAutoSeed__site_budget_status
    assert check({"id": "07"}, "example.org") == ("7", (15, 20, 30), None)
    plugin.init_plugin({**saved, "smart_fetch": False})
    assert check({"id": 7}, "example.org") == ("7", (None, 20, None), None)
    plugin.init_plugin({**saved, "smart_fetch": True, "site_request_suggestions": "bad"})
    assert check({"id": 7}, "example.org")[2]
