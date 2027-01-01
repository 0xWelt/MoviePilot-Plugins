"""辅种仅消费 MoviePilot 下载器和站点配置，不修改分流。"""

from collections.abc import Mapping
from pathlib import Path


def site_key(value):
    """数字站点的整数、字符串和前导零写法指向同一登记与请求额度。"""
    key = str(value)
    return (key.lstrip("0") or "0") if key.isascii() and key.isdecimal() else key


def source_allowed(labels, excluded, added):
    """排除刷流、已有辅种与用户指定标签，普通的单个整理标签不能代表辅种。"""
    tags = {label.strip() for label in labels if label and label.strip()}
    if "辅种" in tags or any(t == "刷流" or t.startswith("刷流-") for t in tags):
        return False
    own = {tag.strip() for tag in (added or "").split(",") if tag.strip()}
    blocked = {tag.strip() for tag in (excluded or "").split(",") if tag.strip()}
    return not (blocked & tags or (own and own <= tags))


def target_name(site, registered, fallback, configs):
    """站点指定优先；否则使用插件原分离目标或宿主默认下载器。"""
    key = site_key(site.get("id"))
    matches = [row for row in registered if site_key(row.id) == key]
    if len(matches) > 1 or (matches and not matches[0].is_active):
        return None
    name = matches[0].downloader if matches else site.get("downloader")
    if matches and site.get("downloader") and name != site["downloader"]:
        return None
    default = next((c.name for c in configs.values() if c.default), None)
    return name or fallback or default or next(iter(configs), None)


def reuse_path(source, target, directory):
    """两端挂载不同时先还原到 MP 路径，再用目标端原生映射下发。"""
    if not directory or not Path(directory).is_absolute() or ".." in Path(directory).parts:
        return None
    if source.name == target.name or not any(
        getattr(service.config, "path_mapping", None) for service in (source, target)
    ):
        return directory
    original = source.module.normalize_return_path(Path(directory), source.name)
    if not original or not Path(original).is_absolute():
        return None
    mapped = target.module.normalize_path(Path(original), target.name)
    if not mapped or not Path(mapped).is_absolute():
        return None
    if target.module.normalize_return_path(Path(mapped), target.name) != original:
        return None
    return mapped


def source_manifest(files):
    """qB 使用字典条目，Transmission 返回 File 对象。"""
    result = {}
    for file in files or ():
        if isinstance(file, Mapping):
            name, size = file["name"], file["size"]
            if file.get("priority") == 0 or file.get("progress", 1) != 1:
                return {}
        else:
            name, size = file.name, file.size
            if not file.selected or file.completed != size:
                return {}
        if not name or name in result or Path(name).is_absolute() or ".." in Path(name).parts:
            return {}
        result[name] = size
    return result
