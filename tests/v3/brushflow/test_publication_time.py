"""发布时间按绝对时刻比较，未标时区的旧输入沿用任务偏移。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.plugins import brushflow as module
from .test_admission import strict
from .test_preview import api, sample
from .test_routing import dual, offer, send


@pytest.fixture
def clock(monkeypatch):
    now = datetime(2026, 1, 2, 0, 15, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now.timestamp(), tz)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(module.time, "time", now.timestamp)
    return now


@pytest.mark.parametrize("value, accepted", [
    ("2026-01-01T23:45:00Z", True),
    ("2026-01-02T07:45:00+08:00", True),
    ("2026-01-02T07:45:00+08", True),
    ("2026-01-01 18:15:00-0530", True),
    ("2026-01-02T00:14:00Z", True),
    ("2026-01-01T19:15:00-04:00", True),
    ("2026-01-02T00:14:00.001Z", False),
    ("2026-01-01T23:14:59Z", False),
])
def test_publication_window(strict, clock, value, accepted):
    plugin, task, candidate, *_ = strict
    task.pubtime, task.timezone_offset = "1-60", 3
    candidate.pubdate = value
    candidate.freedate = (clock + timedelta(hours=12)).isoformat()
    task.min_free_minutes = 720
    assert plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[0] is accepted
    candidate.freedate = "2026-01-02T20:14:59+08:00"
    assert "免费" in plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[1]


@pytest.mark.parametrize("value", [None, "", "bad", "2026-01-02T00:15:01Z",
                                  "2026-01-02T00:00:00+00:60", "2026-01-02T00:00:00+24:00"])
def test_invalid_or_future_does_not_pass_upper_bound(strict, clock, value):
    plugin, task, candidate, *_ = strict
    task.pubtime = "60"
    candidate.pubdate = value
    candidate.freedate = (clock + timedelta(hours=1)).isoformat()
    assert not plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[0]


def test_naive_local_offset(strict, clock):
    plugin, task, candidate, *_ = strict
    task.pubtime, task.timezone_offset = "1-60", 2
    candidate.freedate = (clock + timedelta(hours=1)).isoformat()
    local = datetime.fromtimestamp(clock.timestamp())
    candidate.pubdate = (local - timedelta(minutes=150)).isoformat(" ")
    assert plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[0]
    task.timezone_offset = 0
    assert not plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[0]


def test_preview_publication_time(sample, api):
    task = sample[0]
    plugin, _, payload = api
    task.pubtime, task.timezone_offset = "1-60", 4
    now = datetime.now(timezone.utc)
    payload.pubdate = (now - timedelta(minutes=30)).isoformat()
    assert plugin.preview_reclaim(task.id, payload).data["freed"] == 40
    payload.pubdate = (now - timedelta(minutes=61)).isoformat()
    assert plugin.preview_reclaim(task.id, payload).data["freed"] == 0
    plugin._save_task_data.assert_not_called()


def test_browse_orders_absolute_times(strict, clock, monkeypatch):
    plugin, task, candidate, qb, chain, _ = strict
    task.pubtime = "1-60"
    candidate.pubdate = "2026-01-01T23:55:00Z"
    candidate.freedate = (clock + timedelta(hours=1)).isoformat()
    older = module.TorrentInfo(**dict(vars(candidate), pubdate="2026-01-02T07:45:00+08:00"))
    monkeypatch.setattr(module, "TorrentsChain", lambda: SimpleNamespace(browse=lambda **kw: [older, candidate]))
    monkeypatch.setattr(plugin, "_BrushFlow__filter_torrents_contains_subscribe", lambda rows, _: rows)
    selected = []
    monkeypatch.setattr(plugin, "_BrushFlow__download", lambda item, records: selected.append(item))
    plugin._BrushFlow__brush_site_torrents(SimpleNamespace(name="demo", domain="example.invalid"),
                                          {}, {}, set(), plugin._new_run_report("brush"), 0)
    assert selected == [candidate]
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()


@pytest.mark.parametrize("wait", [0, 1])
def test_recheck_publication_after_fetch(strict, clock, monkeypatch, wait):
    plugin, task, candidate, qb, chain, _ = strict
    task.pubtime, task.timezone_offset = "1-60", 3
    candidate.pubdate = "2026-01-02T07:15:00+08:00"
    candidate.freedate = (clock + timedelta(hours=1)).isoformat()
    qb.add_torrent.return_value = (True, [])
    qb.get_torrent_id_by_tag.return_value = "pending"

    def fetch(_):
        monkeypatch.setattr(module.time, "time", lambda: clock.timestamp() + wait)
        return b"sample", None, None

    chain.download_torrent.side_effect = fetch
    result = plugin._BrushFlow__download(candidate, {})
    assert bool(result) == (wait == 0)
    assert qb.add_torrent.call_count == (1 if wait == 0 else 0)


def test_dual_submission_uses_absolute_time(dual):
    dual.task.pubtime, dual.task.timezone_offset = "1-60", -3
    candidate = offer()
    candidate.pubdate = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    assert send(dual, candidate) == dual.key
    dual.a.add_torrent.assert_not_called()
    dual.b.add_torrent.assert_called_once()
