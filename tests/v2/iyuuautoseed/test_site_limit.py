"""
单站取种额度的滚动窗口与并发边界。
"""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.plugins.iyuuautoseed import site_limit
from app.plugins.iyuuautoseed.site_limit import SiteBudget, SiteLimitReached, parse_limits


@pytest.mark.parametrize("text", ["1 1 2", "1 -1 2 3", "* 0 0 1", "* 0 1 0", "1 1 1 1\n01 2 2 2", []])
def test_bad_rules_are_rejected(text):
    """
    拒绝负值、重复站点与无效计数，避免静默回退到未限频行为。
    """
    with pytest.raises(ValueError):
        parse_limits(text)


def test_rolling_window_survives_new_round(tmp_path, monkeypatch):
    """
    换轮只清轮内计数，间隔与滚动上限均从磁盘恢复，恰满 24 小时才归还对应额度。
    """
    now = 0
    monkeypatch.setattr(site_limit, "time", SimpleNamespace(time=lambda: now))
    limits = (4, 1, 2)
    first = SiteBudget(tmp_path)
    first.check("a", limits, reserve=True)
    now = 3
    second = SiteBudget(tmp_path)
    with pytest.raises(SiteLimitReached, match="间隔"):
        second.check("a", limits, reserve=True)
    now = 4
    with pytest.raises(SiteLimitReached, match="本轮"):
        first.check("a", limits, reserve=True)
    second.check("a", limits, reserve=True)
    now = 86399
    third = SiteBudget(tmp_path)
    with pytest.raises(SiteLimitReached, match="24 小时"):
        third.check("a", limits, reserve=True)
    third.check("b", limits, reserve=True)
    now = 86400
    third.check("a", limits, reserve=True)
    with pytest.raises(SiteLimitReached, match="24 小时"):
        SiteBudget(tmp_path).check("a", limits, reserve=True)


def test_concurrent_rounds_share_one_last_slot(tmp_path):
    """
    并行实例竞争最后一次额度，只能有一个在发送前提交成功。
    """
    def attempt(_):
        """
        每次申请重新打开计数库，模拟独立轮次。
        """
        try:
            SiteBudget(tmp_path).check("a", (0, 2, 1), reserve=True)
            return True
        except SiteLimitReached:
            return False

    with ThreadPoolExecutor(max_workers=8) as workers:
        assert sum(workers.map(attempt, range(16))) == 1


def test_unavailable_budget_stops_requests(tmp_path):
    """
    计数文件损坏时不清空历史或放行。
    """
    budget = SiteBudget(tmp_path)
    budget.path.write_bytes(b"invalid")
    with pytest.raises(SiteLimitReached, match="不可用"):
        budget.check("a", (0, 2, 3), reserve=True)
    assert budget.path.read_bytes() == b"invalid"


def test_config_saved_and_reloaded(monkeypatch):
    """
    旧配置默认不启用，清除种子缓存也保留完整限频配置。
    """
    from app.plugins import iyuuautoseed

    plugin = object.__new__(iyuuautoseed.IYUUAutoSeed)
    saved = {}
    plugin.get_config = lambda plugin_id=None: None
    plugin.update_config = saved.update
    monkeypatch.setattr(iyuuautoseed, "SiteOper", lambda: SimpleNamespace(list_order_by_pri=lambda: []))
    plugin.init_plugin({"enabled": False})
    assert saved["site_request_limits"] == ""
    assert plugin._request_rules == {}
    text = "* 3 12 40\n7 0 5 20"
    plugin.init_plugin({"enabled": False, "clearcache": True, "site_request_limits": text})
    assert saved["site_request_limits"] == text
    plugin.init_plugin(saved.copy())
    assert plugin._request_rules == {"*": (3, 12, 40), "7": (0, 5, 20)}
    plugin.init_plugin({"enabled": False, "site_request_limits": "broken"})
    assert plugin._request_rules is None


def test_aliases_share_counts_and_old_rows(tmp_path):
    """多端下同站的数字 ID、字符串和旧零前缀记录共用同一预算。"""
    import sqlite3
    from contextlib import closing

    budget = SiteBudget(tmp_path)
    budget.check("007", (None, 1, None), reserve=True)
    with pytest.raises(SiteLimitReached, match="本轮"):
        budget.check(7, (None, 1, None))
    with closing(sqlite3.connect(budget.path)) as db, db:
        db.execute("UPDATE requests SET site = '007'")
    with pytest.raises(SiteLimitReached, match="24 小时"):
        SiteBudget(tmp_path).check("7", (None, None, 1))
    budget.check("8", (None, None, 1))


def test_partial_override_round_trip():
    from app.plugins.iyuuautoseed.fetch_form import build_form, edited_limits, resolve

    text = "* 6 4 20\n7 0 10 30\n9 1 2 3"
    _, model = build_form([{"value": 7, "title": "示例站"}], parse_limits(text), text)
    model.update(fetch_7_round=None, fetch_7_daily="", fetch_default_daily="35")
    rules = parse_limits(edited_limits(text, model))
    assert rules["7"] == (0, None, None)
    assert resolve(rules, "7") == (0, 4, 35)
    assert resolve(rules, "9") == (1, 2, 3)
    assert resolve({}, "7") is None
    for bad in ("-1", "0", "1.5", "1\n2 3 4 5"):
        with pytest.raises(ValueError):
            parse_limits(edited_limits(text, {"fetch_7_daily": bad}))
