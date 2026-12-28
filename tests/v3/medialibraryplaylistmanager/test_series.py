"""
合成的 Emby 分页、元数据和故障，禁止实际网络与订阅。
"""
import copy
import logging
import time
from pathlib import Path

import pytest

from app.plugins.medialibraryplaylistmanager import MediaLibraryPlaylistManager
from app.plugins.medialibraryplaylistmanager.emby import EmbyAPIError, EmbyClient
from app.plugins.medialibraryplaylistmanager.host import Host
from app.plugins.medialibraryplaylistmanager.series import UnsafeSeries
from app.plugins.medialibraryplaylistmanager.series_sync import STORE, exclusive
from app.runtime.extensions.plugin.loader import PluginLoader
from app.sdk.plugin.base import _PluginBase


def movie(key, number):
    """
    合成单个足长正片及其当前身份。
    """
    return dict(Type="Movie", Id=key, Name=f"影片{number}", ProductionYear=2020,
                ProviderIds={"Tmdb": str(number)}, LockData=False, LockedFields=[], RunTimeTicks=60_000_000_000,
                Path=f"影片{number} (2020).mkv")


class Server:
    """
    通过真实客户端的传输接口回放分页，保持服务端成员独立。
    """

    def __init__(self):
        """
        初始为两部正片、一个版本和一部独立电影。
        """
        self.movies = {"1": movie("1", 11), "2": movie("2", 12), "3": movie("3", 11), "4": movie("4", 44)}
        self.boxes, self.members, self.writes = {}, {}, []
        self.calls, self.details = [], []
        self.failure = None
        self.machine = "synthetic"
        self.omitted = {}
        self.detail_overrides = {}

    def box(self, members, number="91", name="系列甲"):
        """
        建立已有合集或空外部编号的手工合集。
        """
        self.boxes["9"] = dict(Id="9", Type="BoxSet", Name=name, LockData=False, LockedFields=[],
                               DateCreated="2020-01-01", ProviderIds={"Tmdb": number} if number else {})
        self.members["9"] = list(members)

    def movie_detail(self, number):
        """
        电影 44 无系列，其他属同一测试系列。
        """
        self.details.append(number)
        return dict(id=number, title=f"影片{number}", runtime=100, release_date="2020-01-01",
                    belongs_to_collection=None if number == 44 else dict(id=91, name="系列甲"))

    @staticmethod
    def collection(number):
        """
        合集中有一部尚未入库的影片。
        """
        assert number == 91
        return [dict(tmdb_id=i, media_type="movie") for i in (11, 12, 13)]

    def request(self, method, path, params, **_kwargs):
        """
        严格限定允许的读写操作，所有变更仅施加到内存。
        """
        self.calls.append((method, path, params))
        if method != "GET":
            self.writes.append((method, path, params))
            ids = params["Ids"].split(",")
            if path == "emby/Collections":
                assert not self.boxes
                self.box(ids, "", params["Name"])
                if self.failure == "timeout":
                    raise TimeoutError
                return {"Id": "9"}
            assert path == "emby/Collections/9/Items"
            if method == "DELETE":
                if self.failure == "delete":
                    self.failure = None
                    raise EmbyAPIError("拒绝写入", status=403)
                for key in ids:
                    self.members["9"].remove(key)
            else:
                self.members["9"].extend(ids)
                if self.failure == "race":
                    self.members["9"].append("4")
            return {}
        if path == "emby/System/Info":
            return {"Id": self.machine}
        if path.startswith("emby/Users/u/Items/"):
            key = path.split("/")[-1]
            return copy.deepcopy((self.movies | self.boxes)[key] | self.detail_overrides.get(key, {}))
        if path == "emby/Library/VirtualFolders/Query":
            values = [dict(ItemId="7", CollectionType="movies"), dict(ItemId="8", CollectionType="tvshows")]
        elif path == "emby/Items" and params.get("IncludeItemTypes") == "BoxSet":
            values = list(self.boxes.values())
        elif path == "emby/Items" and params["ParentId"] == "7":
            values = list(self.movies.values())
        else:
            assert path == "emby/Items" and params["ParentId"] == "9" and "IncludeItemTypes" not in params
            values = [self.movies[key] for key in self.members["9"]]
        start = params["StartIndex"]
        page = copy.deepcopy(values[start:start + params["Limit"]])
        if path == "emby/Items":
            requested = params["Fields"].split(",")
            for row in page:
                for field in ("ProductionYear", "Path", "ProviderIds", "DateCreated", "LockData", "LockedFields"):
                    source = "Settings" if field in ("LockData", "LockedFields") else field
                    if source not in requested:
                        row.pop(field, None)
                for field in self.omitted.get(row["Id"], []):
                    row.pop(field, None)
        return dict(Items=page, TotalRecordCount=len(values), StartIndex=start)


@pytest.fixture
def setup(tmp_path):
    """
    使用本地临时锁目录及合成传输，不调用任何真实服务。
    """
    plugin = MediaLibraryPlaylistManager()
    plugin.init_plugin({"enabled": True})
    plugin.get_data_path = lambda *_args: tmp_path
    server = Server()
    plugin._host = server
    plugin._server_configs = lambda: {"test": dict(kind="emby")}
    plugin._clients["test"] = EmbyClient("http://example.invalid", "dummy", "u", server, page_size=2)
    yield plugin, server
    plugin.stop_service()


def preview(plugin, **params):
    """
    通过真实预览入口建立一次性授权。
    """
    return plugin._series.run(dict(action="preview", server_id="test", library_ids=["7"]) | params)


def apply(plugin, result):
    """
    应用服务端保存的计划，不发送客户端成员。
    """
    return plugin._series.run(dict(action="apply", token=result["token"]))


def test_create_incremental_repeat_and_replay(setup):
    """
    两部不同正片建一个合集，重复事件不产生新的远端写入。
    """
    plugin, server = setup
    plan = preview(plugin, automatic=True)
    assert plan["changes"][0]["add"] == ["1", "2"]
    assert not server.writes and ".mkv" not in str(plan)
    apply(plugin, plan)
    with pytest.raises(UnsafeSeries):
        apply(plugin, plan)
    assert len(server.writes) == 1
    assert not apply(plugin, preview(plugin))["applied"]
    server.movies["5"] = movie("5", 13)
    server.details.clear()
    for _ in range(2):
        result = plugin._series_attempt({"13"}, None, True)
        assert result["results"][0]["success"]
    assert 44 not in server.details
    assert server.members["9"] == ["1", "2", "5"] and len(server.writes) == 2
    assert plugin._series_attempt({"88"}, None, True)["retry"]
    assert plugin._lists == [] and plugin._subscriptions == {}
    assert plugin.get_data(STORE)["automatic"]["selection"]["adopt"] == {}


def test_exact_takeover_dedupe_and_revert(setup):
    """
    无授权阻止同名接管。明确授权后保留一版，回滚恢复原成员。
    """
    plugin, server = setup
    server.box(["3", "1"])
    assert not preview(plugin)["changes"]
    assert not preview(plugin, adopt={"91": "8"})["changes"]
    plan = preview(plugin, adopt={"91": "9"})
    change = plan["changes"][0]
    assert change["action"] == "adopt" and change["remove"] == ["3"] and change["add"] == ["2"]
    snapshot = apply(plugin, plan)["applied"][0]
    assert server.members["9"] == ["1", "2"]
    plugin._series.run(dict(action="rollback", snapshot_id=snapshot))
    assert sorted(server.members["9"]) == ["1", "3"]
    assert not preview(plugin)["changes"]


def test_only_correct_verified_managed_member(setup):
    """
    原条目重新确认成系列外电影时才允许纠正。手工增项阻止接管。
    """
    plugin, server = setup
    apply(plugin, preview(plugin))
    server.movies["2"] = movie("2", 44)
    server.movies["5"] = movie("5", 13)
    plan = preview(plugin)
    assert plan["changes"][0]["remove"] == ["2"]
    apply(plugin, plan)
    assert server.members["9"] == ["1", "5"]
    server.members["9"].append("4")
    assert not preview(plugin)["changes"]


@pytest.mark.parametrize("case", ["sample", "short", "wrong_file", "title", "year", "foreign_id",
                                  "missing", "locked", "no_details", "bad_series", "not_in_parts"])
def test_unconfirmed_is_not_a_second_film(setup, case):
    """
    单片多版本、样片及证据不完整的影片均不能凑足门槛。
    """
    plugin, server = setup
    item = server.movies["2"]
    item.update(dict(sample=dict(Path="影片12 (2020)-sample.mkv"), short=dict(RunTimeTicks=100),
                     wrong_file=dict(Path="影片44 (2020).mkv"), title=dict(Name="错误"),
                     year=dict(ProductionYear=1999), foreign_id=dict(ProviderIds={"Tmdb": "12", "Imdb": "tt99"}),
                     missing=dict(ProviderIds={}), locked=dict(LockData=True)).get(case, {}))
    if case in ("no_details", "bad_series"):
        original = server.movie_detail
        server.movie_detail = lambda n: original(n) if n != 12 else (
            {} if case == "no_details" else original(n) | dict(belongs_to_collection={}))
    if case == "not_in_parts":
        server.collection = lambda _cid: [dict(tmdb_id=11, media_type="movie")]
    plan = preview(plugin)
    assert not plan["changes"] and plan["skipped"] and not server.writes


@pytest.mark.parametrize("case", ["unknown", "mixed", "manual", "lock", "field", "no_lock", "wrong", "partial"])
def test_protect_existing(setup, case):
    """
    即使提供远端编号也不能覆盖不可靠的对象。
    """
    plugin, server = setup
    server.box(["1"])
    box = server.boxes["9"]
    if case in ("unknown", "mixed", "manual"):
        server.members["9"].append("4")
        server.movies["4"].update({"unknown": dict(ProviderIds={}), "mixed": dict(Type="Series"),
                                   "manual": {}}[case])
        if case == "mixed":
            server.movies["4"] = movie("4", 44)
            original = server.request

            def mixed(method, path, params, **kwargs):
                """
                模拟仅存在于合集中的电视剧。
                """
                result = original(method, path, params, **kwargs)
                if params.get("ParentId") == "9":
                    result["Items"][1]["Type"] = "Series"
                return result
            server.request = mixed
    if case == "no_lock":
        del box["LockData"]
    box.update(dict(lock=dict(LockData=True), field=dict(LockedFields=["Name"]), wrong=dict(ProviderIds={}),
                    partial=dict(ChildCount=2)).get(case, {}))
    assert not preview(plugin, adopt={"91": "9"})["changes"] and not server.writes


@pytest.mark.parametrize("case", ["duplicate", "truncated", "offset", "total", "missing_total"])
def test_bad_paging_stops_before_write(setup, case):
    """
    对所有分页验证重复身份、起点、记录总数和完整性。
    """
    plugin, server = setup
    original = server.request

    def bad_page(method, path, params, **kwargs):
        """
        仅破坏第二页。
        """
        result = original(method, path, params, **kwargs)
        if params.get("ParentId") == "7" and params["StartIndex"]:
            if case == "duplicate":
                result["Items"][0] = server.movies["1"]
            if case == "missing_total":
                del result["TotalRecordCount"]
            result.update(dict(truncated=dict(Items=[]), offset=dict(StartIndex=0),
                               total=dict(TotalRecordCount=5)).get(case, {}))
        return result

    server.request = bad_page
    with pytest.raises((EmbyAPIError, UnsafeSeries)):
        preview(plugin)
    assert not server.writes


@pytest.mark.parametrize("case", ["expiry", "changed", "server", "save", "lock"])
def test_invalidate_or_contend(setup, case):
    """
    过期、变化、锁竞争及快照落盘失败都不能写入。
    """
    plugin, server = setup
    plan = preview(plugin)
    if case == "expiry":
        plugin._series.preview["expires"] = 0
    if case == "changed":
        server.movies["2"]["Name"] = "已变化"
    if case == "server":
        server.machine = "replacement"
    if case == "save":
        plugin.save_data = lambda *_args: None
    if case == "lock":
        with exclusive(plugin), pytest.raises(UnsafeSeries):
            apply(plugin, plan)
    else:
        with pytest.raises(UnsafeSeries):
            apply(plugin, plan)
    assert not server.writes


def test_compensate_only_verified_progress(setup):
    """
    第一步成功，第二步未执行，撤销已确认的增项。
    """
    plugin, server = setup
    server.box(["1", "3"])
    server.failure = "delete"
    with pytest.raises(UnsafeSeries, match="已回滚"):
        apply(plugin, preview(plugin, adopt={"91": "9"}))
    assert server.members["9"] == ["1", "3"] and not plugin._series.status()["pending"]


@pytest.mark.parametrize("case", ["timeout", "race"])
def test_ambiguous_writes_freeze(setup, case):
    """
    创建超时或写后发生并发修改，不推测结果或覆盖其他写入。
    """
    plugin, server = setup
    if case == "race":
        server.box(["1"])
    server.failure = case
    with pytest.raises(UnsafeSeries, match="不确定"):
        apply(plugin, preview(plugin, adopt={"91": "9"} if case == "race" else {}))
    assert plugin._series.status()["pending"]
    with pytest.raises(UnsafeSeries):
        apply(plugin, preview(plugin))
    assert len(server.writes) == 1


def test_host_chain_and_plugin_loader(monkeypatch):
    """
    用真实宿主发现插件，并在模块边界替换 TMDB 调用。
    """
    from app.chain.tmdb import TmdbChain
    from app.schemas.types import MediaType

    root = Path(__file__).resolve().parents[3] / "plugins.v3"
    loader = PluginLoader(plugins_root=root, import_preparer=lambda **_kwargs: None,
                          import_scanner=lambda **_kwargs: None, log=logging.getLogger(__name__))
    assert loader.load("MediaLibraryPlaylistManager", [], lambda cls: issubclass(cls, _PluginBase)) == [
        MediaLibraryPlaylistManager]
    monkeypatch.setattr(TmdbChain, "run_module_strict", lambda _self, method, **kw:
                        {"media_type": kw["mtype"], "id": kw["tmdbid"]} if method == "tmdb_info" else None)
    assert Host.movie_detail(11) == {"media_type": MediaType.MOVIE, "id": 11}


def test_async_management_and_event_gate(setup):
    """
    关闭时事件无行为，开启后仅发送电影编号；API 任务和片单发布互斥。
    """
    plugin, server = setup
    calls = []
    plugin._series_batch.notify = lambda keys, _ids: calls.append(keys)
    event = dict(mediainfo=dict(tmdb_id=11, type="movie"))
    plugin.on_transfer_complete(event)
    assert not calls and not server.calls
    with plugin._publish_lock:
        assert plugin.api_series({"action": "preview"})["error_code"] == "busy"
    job = plugin.api_series(dict(action="preview", server_id="test", library_ids=["7"], automatic=True))
    for _ in range(200):
        status = plugin.api_job(job["job_id"])
        if status["status"] != "running":
            break
        time.sleep(.01)
    assert status["status"] == "success"
    apply(plugin, status["series"])
    plugin.on_transfer_complete(event)
    plugin.on_transfer_complete(dict(mediainfo=dict(tmdb_id=22, type="tv")))
    assert calls == [{"11"}]
    plugin._series.run(dict(action="disable"))
    plugin.on_transfer_complete(event)
    assert calls == [{"11"}]


def test_reconcile_requires_exact_restoration_and_scope(setup):
    """
    超时创建不可盲目清除，人工核验复原后允许重新预览。
    """
    plugin, server = setup
    server.failure = "timeout"
    with pytest.raises(UnsafeSeries):
        apply(plugin, preview(plugin))
    pending = plugin._series.status()["pending"]
    with pytest.raises(UnsafeSeries):
        plugin._series.run(dict(action="reconcile", pending_id=pending["id"]))
    server.boxes.clear()
    server.members.clear()
    with pytest.raises(UnsafeSeries):
        plugin._series.run(dict(action="reconcile", pending_id="wrong"))
    plugin._series.run(dict(action="reconcile", pending_id=pending["id"]))
    assert not plugin._series.status()["pending"] and len(server.writes) == 1


def test_release_preserves_created_box_and_legacy_settings(setup):
    """
    解除管理保留原对象，配置重载不升级自动权限。
    """
    plugin, server = setup
    old = copy.deepcopy(plugin._stored_config)
    snap = apply(plugin, preview(plugin, series_ids=["91"]))["applied"][0]
    plugin.init_plugin(old)
    plugin._clients["test"] = EmbyClient("http://example.invalid", "dummy", "u", server)
    assert not plugin._series.automatic and not apply(plugin, preview(plugin))["applied"]
    plugin._series.run(dict(action="rollback", snapshot_id=snap))
    assert not preview(plugin)["changes"] and server.members["9"] == ["1", "2"]
    assert plugin._stored_config == old and len(server.writes) == 1


def test_multiple_servers_and_invalid_selection(setup):
    """
    未选中的服务不应创建客户端，禁止切到其它协议或非电影库。
    """
    plugin, server = setup
    plugin._server_configs = lambda: {"test": dict(kind="emby"), "other": dict(kind="plex")}
    for bad in (dict(library_ids=[]), dict(library_ids=["8"]), dict(library_ids=["7,8"]),
                dict(server_id="other"), dict(automatic="false"), dict(adopt={"91": "9", "92": "9"})):
        with pytest.raises(UnsafeSeries):
            preview(plugin, **bad)
    assert list(plugin._clients) == ["test"] and not server.writes


def test_corrupt_reversal_and_stale_remote_protected(setup):
    """
    正反向证据冲突，或同号对象重建后，不允许根据历史自动删除。
    """
    plugin, server = setup
    apply(plugin, preview(plugin))
    server.movies["5"] = movie("5", 13)
    original = server.movie_detail
    server.movie_detail = lambda n: original(n) if n != 12 else original(n) | dict(belongs_to_collection=None)
    assert not preview(plugin)["changes"]
    server.movie_detail = original
    server.boxes["9"]["DateCreated"] = "new"
    assert not preview(plugin)["changes"] and len(server.writes) == 1


def test_provider_failure_never_interpreted_as_removal(setup):
    """
    超时与冷却不能变成空成员差异，错误不向外暴露。
    """
    plugin, server = setup
    apply(plugin, preview(plugin))
    server.movies["5"] = movie("5", 13)
    original = server.movie_detail

    def unavailable(number):
        """
        仅让已纳管的一部电影查询失败。
        """
        if number == 12:
            raise TimeoutError("do-not-echo")
        return original(number)

    server.movie_detail = unavailable
    plan = preview(plugin)
    assert "do-not-echo" not in str(plan) and not plan["changes"]
    assert len(server.writes) == 1


def test_rollback_refuses_drift(setup):
    """
    恢复前若成员变化，拒绝覆盖新加入的电影。
    """
    plugin, server = setup
    server.box(["1"])
    snap = apply(plugin, preview(plugin, adopt={"91": "9"}))["applied"][0]
    server.members["9"].append("4")
    with pytest.raises(UnsafeSeries):
        plugin._series.run(dict(action="rollback", snapshot_id=snap))
    assert len(server.writes) == 1


def test_movie_fields_and_coverage_across_pages(setup):
    """
    服务只投影请求的可选字段，正常分页不应为每部电影回查详情。
    """
    plugin, server = setup
    plan = preview(plugin)
    pages = [p for _, _, p in server.calls if p.get("IncludeItemTypes") == "Movie"]
    assert [p["StartIndex"] for p in pages] == [0, 2]
    assert all({"ProviderIds", "Path", "Settings", "ProductionYear"} <= set(p["Fields"].split(",")) for p in pages)
    assert plan["coverage"] == dict(total=4, outside=0, confirmed=4, distinct=3, unconfirmed=0, detail_reads=0)
    assert not any("Users/" in path for _, path, _ in server.calls)
    assert plan["changes"][0]["action"] == "create" and not plan["blocked"]


@pytest.mark.parametrize("field", ["ProductionYear", "RunTimeTicks", "Path", "LockedFields", "LockData"])
def test_missing_required_field_reads_only_exact_detail(setup, field):
    """
    即便列表的锁定字段完整，缺年份或片长仍需读取同一影片的详情。
    """
    plugin, server = setup
    server.omitted["2"] = [field]
    plan = preview(plugin)
    assert [p for _, p, _ in server.calls if "Users/" in p] == ["emby/Users/u/Items/2"]
    assert plan["coverage"]["detail_reads"] == 1 and plan["coverage"]["confirmed"] == 4
    assert plan["changes"][0]["add"] == ["1", "2"]
    apply(plugin, plan)
    assert not apply(plugin, preview(plugin))["applied"] and len(server.writes) == 1


@pytest.mark.parametrize("override", [
    dict(ProductionYear=None), dict(RunTimeTicks=None), dict(Path="其他 (2020).mkv"), dict(Name="其他"),
    dict(ProviderIds={"Tmdb": "11"}), dict(ProviderIds={"Tmdb": "12", "Imdb": "tt99"}),
    dict(Id="3"), dict(ServerId="other"), dict(Type="Series"), dict(LockedFields=["Name"]), dict(LockData=True),
    dict(LockedFields=None), dict(ExtraType="Trailer"), dict(LocationType="Virtual"),
])
def test_detail_does_not_overwrite_conflicting_or_incomplete_evidence(setup, override):
    """
    身份、来源、锁定或必要字段不可靠时保留未确认项。
    """
    plugin, server = setup
    server.omitted["2"] = ["ProductionYear"]
    server.detail_overrides["2"] = override
    plan = preview(plugin)
    assert plan["coverage"]["unconfirmed"] == 1
    assert plan["skipped"][0]["item"] == "2"
    assert not plan["changes"] and not server.writes


def test_incomplete_library_cannot_authorize_automation(setup):
    """
    详情仍缺年时禁止把全跳过误报为无变化，不允许沿用旧令牌。
    """
    plugin, server = setup
    server.omitted = {k: ["ProductionYear"] for k in server.movies}
    old = preview(plugin)
    assert old["coverage"]["detail_reads"] == 4 and old["changes"]
    server.detail_overrides = {k: dict(ProductionYear=None) for k in server.movies}
    plan = preview(plugin, automatic=True)
    assert plan["blocked"] and plan["token"] is None and "无法判断" in plan["blocked_reason"]
    assert plan["coverage"] == dict(total=4, outside=0, confirmed=0, distinct=0, unconfirmed=4, detail_reads=4)
    assert all("年份" in row["reason"] for row in plan["skipped"])
    for value in (old, plan):
        with pytest.raises(UnsafeSeries):
            apply(plugin, value)
    assert not server.writes and not plugin._series.automatic


def test_filtered_coverage_and_detail_change_before_apply(setup):
    """
    限定范围时区分未命中与未核实，详情在应用前变化会中止。
    """
    plugin, server = setup
    server.omitted["2"] = ["ProductionYear"]
    plan = preview(plugin, series_ids=["91"])
    assert plan["coverage"] == dict(total=4, outside=1, confirmed=3, distinct=2, unconfirmed=0, detail_reads=1)
    server.detail_overrides["2"] = dict(ProductionYear=2021)
    with pytest.raises(UnsafeSeries, match="预览"):
        apply(plugin, plan)
    assert not server.writes


def test_trial_allows_only_reversible_addition_and_replay(setup):
    """
    单组试迁只增补原合集，重复执行不写，撤销后恢复原成员和原授权。
    """
    plugin, server = setup
    server.box(["1"])
    args = dict(trial=True, series_ids=["91"], adopt={"91": "9"})
    plan = preview(plugin, **args)
    snap = apply(plugin, plan)["applied"][0]
    assert server.members["9"] == ["1", "2"] and not plugin._series.automatic
    assert not apply(plugin, preview(plugin, **args))["applied"]
    assert len(server.writes) == 1
    plugin._series.run(dict(action="rollback", snapshot_id=snap))
    assert server.members["9"] == ["1"] and len(server.writes) == 2
    assert not preview(plugin, series_ids=["91"])["changes"]


@pytest.mark.parametrize("members", [None, ["1", "3"], ["1", "2"]])
def test_trial_blocks_creation_removal_and_empty_takeover(setup, members):
    """
    缺少对象级安全删除保证，试迁禁止新建，也不移除既有成员或仅接管。
    """
    plugin, server = setup
    if members:
        server.box(members)
    plan = preview(plugin, trial=True, series_ids=["91"], adopt={"91": "9"} if members else {})
    assert plan["changes"] and plan["blocked"] and plan["token"] is None
    with pytest.raises(UnsafeSeries):
        apply(plugin, plan)
    for args in ({}, dict(series_ids=["91", "92"]), dict(series_ids=["91"], automatic=True)):
        with pytest.raises(UnsafeSeries):
            preview(plugin, trial=True, **args)
    assert not server.writes and not plugin._series.automatic


@pytest.mark.parametrize("name,filename,reference", [
    ("远航：迷途", "远航：迷途", "远航1：迷途"),
    ("远航1：迷途", "远航：迷途", "远航1：迷途"),
    ("远航Ⅱ", "远航2", "远航Ⅱ"),
    ("远航5：边界", "远航5：边界", "远航2：边界"),
    ("远航2", "远航2", "远航2：边界"),
])
def test_series_alias_needs_independent_evidence(setup, name, filename, reference):
    """
    序号、缺省副标题和发行顺序变体仍要独立编号、年份和双向系列证据。
    """
    plugin, server = setup
    row = server.movies["2"]
    row.update(Name=name, Path=f"{filename} (2020).mkv")
    original = server.movie_detail
    server.movie_detail = lambda n: original(n) if n != 12 else original(n) | dict(title=reference, imdb_id="tt012")
    assert not preview(plugin)["changes"]
    row["ProviderIds"]["Imdb"] = "tt012"
    assert preview(plugin)["changes"]
    row["Path"] = "远航7：另一个故事 (2020).mkv"
    assert not preview(plugin)["changes"]
    row["Path"] = f"{filename} (2020).mkv"
    server.collection = lambda _: [dict(tmdb_id=11, media_type="movie")]
    assert not preview(plugin)["changes"]


def _disc_list(clips):
    """构造最小的合成播放列表，时间单位为秒。"""
    import struct
    payload = struct.pack(">HHH", 0, len(clips), 0)
    for name, seconds in clips:
        payload += struct.pack(">H5s4sH1xII12x", 32, name, b"M2TS", 0, 0, seconds * 45000)
    return b"MPLS0200" + struct.pack(">I8xI", 20, len(payload)) + payload


def test_disc_feature_requires_unique_track_and_real_stream(tmp_path):
    """去掉重复片段、菜单和短片，等价列表可合并，不同剪辑不能猜测。"""
    from app.plugins.medialibraryplaylistmanager.disc import feature
    disc = tmp_path / "movies" / "光盘 (2020)"
    playlists = disc / "BDMV/PLAYLIST"
    streams = disc / "BDMV/STREAM"
    playlists.mkdir(parents=True)
    streams.mkdir()
    (playlists / "00000.mpls").write_bytes(_disc_list([(b"00002", 60)] * 100))
    (playlists / "00001.mpls").write_bytes(_disc_list([(b"00002", 30)]))
    for idx in ("00002", "00003"):
        (playlists / f"{idx}.mpls").write_bytes(_disc_list([(b"00001", 6000)]))
    with pytest.raises(FileNotFoundError):
        feature(disc, [tmp_path], 100)
    with (streams / "00001.m2ts").open("wb") as stream:
        stream.write((bytes(4) + b"\x47" + bytes(187)) * 4)
        stream.truncate(400_000_000)
    assert feature(disc, [tmp_path], 100) == (("00001", 0, 270000000),)
    with pytest.raises(ValueError):
        feature(disc, [tmp_path / "other"], 100)
    outside = tmp_path / "sources"
    outside.mkdir()
    target = streams / "00001.m2ts"
    target.rename(outside / target.name)
    target.symlink_to(outside / target.name)
    with pytest.raises(ValueError):
        feature(disc, [disc.parent], 100)
    assert feature(disc, [disc.parent], 100, [dict(library_path=disc.parent, download_path=outside)])
    (playlists / "00004.mpls").write_bytes(_disc_list([(b"00003", 6100)]))
    with pytest.raises(ValueError):
        feature(disc, [tmp_path], 100)


@pytest.mark.parametrize("ticks", [None, 180_000_000_000])
def test_disc_proof_rechecked_before_apply(setup, monkeypatch, ticks):
    """缺失或整盘时长偏差时复核剪辑链，变化后拒绝旧预览。"""
    from app.plugins.medialibraryplaylistmanager import series
    plugin, server = setup
    row = server.movies["2"]
    row.update(Path="/movies/影片12 (2020).iso", RunTimeTicks=ticks)
    row["ProviderIds"]["Imdb"] = "tt012"
    original = server.movie_detail
    server.movie_detail = lambda n: original(n) | dict(imdb_id="tt012")
    clips = [("00001", 0, 270000000)]
    monkeypatch.setattr(series, "feature", lambda *_: tuple(clips))
    result = preview(plugin)
    assert result["changes"]
    clips[0] = ("00002", 0, 270000000)
    with pytest.raises(UnsafeSeries):
        apply(plugin, result)
    assert not server.writes


def test_calibrate_created_collection_only_after_exact_single_selection(setup):
    """补全系列号及创建时间后，仅校准明确重选的同一组，保留其他历史。"""
    plugin, server = setup
    apply(plugin, preview(plugin, automatic=True))
    old = plugin.get_data(STORE)
    server.boxes["9"].update(DateCreated="2021-02-01", ProviderIds={"Tmdb": "91"})
    assert not preview(plugin)["changes"]
    assert not preview(plugin, adopt={"91": "9"})["changes"]
    selected = dict(series_ids=["91"], adopt={"91": "9"})
    assert not preview(plugin, **selected, automatic=True)["changes"]
    result = preview(plugin, **selected)
    change, = result["changes"]
    assert change["calibration"] and not change["add"] and not change["remove"]
    assert len(apply(plugin, result)["applied"]) == 1
    current = plugin.get_data(STORE)
    assert old["automatic"] == current["automatic"]
    assert current["snapshots"][:-1] == old["snapshots"]
    assert current["snapshots"][-1]["previous"] == next(iter(old["bindings"].values()))["91"]
    assert preview(plugin)["changes"][0]["action"] == "unchanged"
    assert len(server.writes) == 1


@pytest.mark.parametrize("case", ["member", "rename", "other", "conflict", "lock", "date_only", "race"])
def test_calibration_rejects_changed_server_evidence(setup, case):
    """成员、名称、锁定或外部编号冲突不得借校准覆盖。"""
    plugin, server = setup
    apply(plugin, preview(plugin, automatic=True))
    old = plugin.get_data(STORE)
    server.boxes["9"].update(DateCreated="2021-02-01", ProviderIds={"Tmdb": "91"})
    selected = dict(series_ids=["91"], adopt={"91": "9"})
    if case == "member":
        server.members["9"] = ["1", "3"]
    elif case == "rename":
        server.boxes["9"]["Name"] = "手工主题"
    elif case == "other":
        server.boxes["9"]["ProviderIds"] = {"Tmdb": "92"}
    elif case == "conflict":
        server.boxes["8"] = dict(server.boxes["9"], Id="8")
    elif case == "lock":
        server.boxes["9"]["LockData"] = True
    elif case == "date_only":
        server.boxes["9"]["ProviderIds"] = {}
    else:
        result = preview(plugin, **selected)
        server.members["9"].append("4")
        with pytest.raises(UnsafeSeries):
            apply(plugin, result)
    assert not preview(plugin, **selected)["changes"]
    assert old == plugin.get_data(STORE) and len(server.writes) == 1
