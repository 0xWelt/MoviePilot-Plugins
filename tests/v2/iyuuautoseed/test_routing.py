from types import SimpleNamespace

from app.plugins.iyuuautoseed.routing import reuse_path, source_allowed, source_manifest, target_name


def test_routing_and_path_roundtrip():
    first = SimpleNamespace(name="one", default=False, path_mapping=[("/shared", "/downloads")])
    second = SimpleNamespace(name="two", default=True, path_mapping=[])
    configs = {c.name: c for c in (first, second)}
    site = {"id": 7}
    rows = [SimpleNamespace(id=7, is_active=True, downloader=None)]
    assert target_name(site, rows, "", configs) == "two"
    assert target_name(site, rows, "one", configs) == "one"
    rows[0].downloader = "two"
    assert target_name(site, rows, "one", configs) == "two"
    assert target_name(site, rows * 2, "", configs) is None
    src = SimpleNamespace(config=first, name="one", module=SimpleNamespace(
        normalize_return_path=lambda path, name: str(path).replace("/downloads", "/shared")))
    dst = SimpleNamespace(config=second, name="two", module=SimpleNamespace(
        normalize_path=lambda path, name: str(path), normalize_return_path=lambda path, name: str(path)))
    assert reuse_path(src, dst, "/downloads/TV") == "/shared/TV"
    dst.module.normalize_return_path = lambda path, name: "/wrong"
    assert reuse_path(src, dst, "/downloads/TV") is None
    assert reuse_path(src, dst, "../TV") is None


def test_source_filters_and_files():
    assert source_allowed(["已整理"], "", "已整理,辅种")
    for label in ["刷流", "刷流-任务", "辅种", "跳过"]:
        assert not source_allowed([label], "跳过", "归档")
    file = {"name": "video.mkv", "size": 42, "progress": 1, "priority": 1}
    assert source_manifest([file]) == {"video.mkv": 42}
    assert not source_manifest([file, file])
    assert not source_manifest([dict(file, priority=0)])
    assert not source_manifest([dict(file, progress=0.99)])
    assert not source_manifest([dict(file, name="../video.mkv")])
    assert source_manifest([SimpleNamespace(name="video.mkv", size=42, completed=42, selected=True)]) == {"video.mkv": 42}
