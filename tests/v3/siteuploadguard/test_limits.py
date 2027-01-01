"""原生限速的表单、实例选择与任务写入合同。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.plugins import siteuploadguard as plugin
from app.plugins.siteuploadguard import limits


@pytest.fixture
def setup_guard(monkeypatch):
    """替换下载器和站点入口，禁止访问实际服务。"""
    names = ["one", "two"]
    configs = [SimpleNamespace(name=name, enabled=True, type="qbittorrent", default=name == "two") for name in names]
    first = SimpleNamespace(id=1, name="A", domain="a.invalid", url="https://a.invalid/",
                            downloader="one", public=False, is_active=True)
    second = SimpleNamespace(id=2, name="B", domain="b.invalid", url="https://b.invalid/",
                             downloader=None, public=False, is_active=True)
    clients = {}
    for name in names:
        client = Mock()
        client.transfer_upload_limit.return_value = 1234
        client.transfer_set_upload_limit.side_effect = (
            lambda limit, qb=client: setattr(qb.transfer_upload_limit, "return_value", limit)
        )
        clients[name] = client
    services = [SimpleNamespace(name=name, type="qbittorrent", instance=SimpleNamespace(qbc=clients[name]))
                for name in names]
    monkeypatch.setattr(plugin, "ServiceConfigHelper", SimpleNamespace(get_downloader_configs=lambda: configs))
    monkeypatch.setattr(plugin, "DownloaderHelper", lambda: SimpleNamespace(iterate_module_instances=lambda: services))
    monkeypatch.setattr(plugin, "SiteOper", lambda: SimpleNamespace(list_order_by_pri=lambda: [first, second]))
    obj = object.__new__(plugin.SiteUploadGuard)
    obj.update_config = Mock(return_value=True)
    obj.init_plugin({})
    return obj, clients["one"], clients["two"], first


def _form(obj):
    """按界面标签定位本次保存字段。"""
    form, model = obj.get_form()
    def props(nodes):
        for node in nodes:
            yield node.get("props", {})
            yield from props(node.get("content", []))

    controls = list(props(form))
    keys = {p["label"]: p["model"] for p in controls if "model" in p}
    return model, keys, str(controls)


def _event(site, action="created"):
    """事件中的实际实例与配置分流不同。"""
    return SimpleNamespace(event_data={
        "downloader": "two", "hash": "a" * 40, "task_action": action,
        "context": SimpleNamespace(torrent_info=SimpleNamespace(site=site.id)),
    })


def test_global_only_and_no_replay(setup_guard):
    """单独修改非首端，不写首端，停用或重复初始化不恢复或重放。"""
    obj, one, two, _ = setup_guard
    model, keys, text = _form(obj)
    assert "two（默认）" in text and "未指定" in text and "B" in text
    assert limits.as_bytes(model[keys["one · 全局上传上限"]]) == 1234
    model[keys["two（默认） · 全局上传上限"]] = "0.5"
    obj.init_plugin(model)
    assert two.transfer_upload_limit.call_count == 3
    two.transfer_set_upload_limit.assert_called_once_with(limit=512)
    one.transfer_set_upload_limit.assert_not_called()
    assert not any(k.startswith("edit_") for k in obj.update_config.call_args.args[0])
    obj.stop_service()
    obj.init_plugin(model)
    assert two.transfer_set_upload_limit.call_count == 1
    assert not obj.get_service()


def test_stale_global_and_offline_peer(setup_guard):
    """表单打开后原值变化或读取失败时不覆盖。"""
    obj, one, two, _ = setup_guard
    one.transfer_upload_limit.side_effect = TimeoutError
    model, keys, text = _form(obj)
    assert "无法读取" in text
    model[keys["two（默认） · 全局上传上限"]] = "16"
    two.transfer_upload_limit.return_value = 333
    obj.init_plugin(model)
    one.transfer_set_upload_limit.assert_not_called()
    two.transfer_set_upload_limit.assert_not_called()
    assert "未确认" in str(obj.get_page())


@pytest.mark.parametrize("previous", [512, 4096])
def test_native_created_only(setup_guard, previous):
    """只对实际下载器的新任务改限，允许调高和调低。"""
    obj, one, two, site = setup_guard
    obj.init_plugin({"enabled": True, limits.site_key(site): "1.5"})
    two.torrents_upload_limit.side_effect = [{"a" * 40: previous}, {"a" * 40: 1536}]
    obj.download_added(_event(site, "resumed"))
    obj.download_added(_event(site))
    obj.stop_service()
    obj.download_added(_event(site))
    two.torrents_set_upload_limit.assert_called_once_with(torrent_hashes="a" * 40, limit=1536)
    assert not one.mock_calls
    two.torrents_info.assert_not_called()
    two.transfer_set_upload_limit.assert_not_called()


def test_manual_batch_selects_one_instance_and_one_site(setup_guard):
    """手动批量不依赖下载历史，跨站、伪后缀及非选中实例不处理。"""
    obj, one, two, site = setup_guard
    model, keys, _ = _form(obj)
    model.update(enabled=True)
    model[keys["A · one"]] = "2"
    model[keys["two · 选择站点"]] = limits.site_key(site)
    two.torrents_info.return_value = [{"hash": ch * 40} for ch in "abcd"]
    first = {"url": "https://tracker.a.invalid/announce"}
    other = {"url": "https://b.invalid/announce"}
    two.torrents_trackers.side_effect = [[first], [first, other], [other], [{"url": "https://ba.invalid/"}]]
    two.torrents_upload_limit.side_effect = [{"a" * 40: 0}, {"a" * 40: 2048}]
    obj.init_plugin(model)
    obj.init_plugin(model)
    two.torrents_set_upload_limit.assert_called_once_with(torrent_hashes="a" * 40, limit=2048)
    two.torrents_info.assert_called_once()
    one.torrents_info.assert_not_called()
    for client in [one, two]:
        client.transfer_set_upload_limit.assert_not_called()


@pytest.mark.parametrize("value", [True, "-1", "NaN", "0.000001", "2097152"])
def test_invalid_rate(value):
    """不把非法正限或格式错误解释为无限速。"""
    with pytest.raises(ValueError):
        limits.as_bytes(value)

def test_timeout_reads_back_without_resending(setup_guard):
    """单台设置超时不重投，仍回读并继续处理另一台。"""
    obj, one, two, _ = setup_guard
    model, keys, _ = _form(obj)
    one.transfer_set_upload_limit.side_effect = TimeoutError
    model[keys["one · 全局上传上限"]] = "3"
    model[keys["two（默认） · 全局上传上限"]] = "0"
    obj.init_plugin(model)
    one.transfer_set_upload_limit.assert_called_once_with(limit=3072)
    assert one.transfer_upload_limit.call_count == 3
    two.transfer_set_upload_limit.assert_called_once_with(limit=0)
    assert "未确认" in str(obj.get_page())


def test_form_units_and_invalid_save(setup_guard):
    """单位跟随字段，错误输入不污染配置，也不触发同次的全局和批量写入。"""
    obj, one, two, site = setup_guard
    key = limits.site_key(site)
    before = {"enabled": True, key: "16"}
    obj.init_plugin(before)
    model, keys, text = _form(obj)
    assert "error-messages" in text and "请填写全局上限" in text
    assert "KiB/s" in text and "手填优先" in text and "B · 未指定" in text
    model.update(enabled=True)
    model[key] = "-2"
    model[keys["one · 全局上传上限"]] = "8"
    model[keys["one · 选择站点"]] = key
    obj.init_plugin(model)
    assert obj._config == before and obj.get_state()
    obj.update_config.assert_called_once_with(before)
    assert "输入无效" in _form(obj)[2]
    one.transfer_set_upload_limit.assert_not_called()
    one.torrents_info.assert_not_called()


def test_inline_trackers_avoid_unrelated_requests(setup_guard):
    """原生列表有完整 Tracker 时不再逐个查询。"""
    _, one, _, site = setup_guard
    one.torrents_info.return_value = [{"hash": "a" * 40, "trackers": [{"url": "https://a.invalid/"}]}]
    one.torrents_upload_limit.return_value = {"a" * 40: 1024}
    assert limits.apply_batch(one, [site], site, 1024) == (0, 0)
    one.torrents_trackers.assert_not_called()
    one.torrents_set_upload_limit.assert_not_called()


def test_preview_distinguishes_missing_from_unlimited(setup_guard):
    obj, one, two, site = setup_guard
    one.transfer_upload_limit.return_value = 0
    two.transfer_upload_limit.side_effect = TimeoutError
    obj.init_plugin({"enabled": True, limits.site_key(site): "1024"})
    page = str(obj.get_page())
    assert "手填 · 1 MiB/s" in page and "全局 不限" in page
    assert "默认 two" in page and "全局 读取失败" in page
    one.torrents_info.assert_not_called()
    two.torrents_info.assert_not_called()
