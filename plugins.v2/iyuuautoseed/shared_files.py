"""只按完整选集、实际文件和目标挂载授权复用。"""
import os
from dataclasses import dataclass
from pathlib import Path

from torrentool.api import Bencode, Torrent

from . import binding as b
from .resources import access_keys, aliases, target_pieces


@dataclass(frozen=True)
class Layout:
    base: Path
    files: tuple
    keys: frozenset
    identity: tuple

    @property
    def selection(self):
        return sorted([str(self.base / name), size] for name, size in self.files)


def role_name(record, instance):
    name, = [k for k, r in record["roles"].items() if r["instanceKey"] == instance]
    return name


def validate_name(name):
    b.require(not {"", ".", ".."}.intersection(b.text(name).split("/")) and "\\" not in name)
    b.require(not name.casefold().endswith(".!qb") and ".unwanted" not in name.casefold().split("/"))
    return name


def checked_files(rows, *, complete):
    files = {}
    for item in rows:
        index = item["index"]
        b.require(type(index) is int and index not in files and b.positive(item["priority"]) in (1, 6, 7))
        progress = item["progress"]
        b.require(type(progress) in (int, float) and 0 <= progress <= 1 and (not complete or progress == 1))
        files[index] = (validate_name(item["name"]), b.positive(item["size"]))
    b.require(files and set(files) == set(range(len(files))))
    return tuple(files[n] for n in range(len(files)))


def layout(record, instance, base, files, *, target):
    role = role_name(record, instance)
    client = record["roles"][role]
    base = b.canonical(str(base))
    paths = [base / validate_name(name) for name, _ in files]
    b.require(paths and len({b.normalized(str(p)) for p in paths}) == len(files))
    if target:
        b.static_read(record, client, paths)
    else:
        b.scope(record, client, paths, "read")
    keys = access_keys(record, role, paths)
    identities = []
    for path, (_, size) in zip(paths, files):
        actual = Path(b.host_path(record, role, str(path)))
        info = actual.stat()
        b.require(info.st_size == b.positive(size) and info.st_nlink == 1)
        b.require(not os.path.lexists(actual.with_name(actual.name + ".!qB")))
        b.require(("inode", client["dataVolumeId"], str(info.st_ino)) in keys)
        identities.append((str(actual), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))
    return Layout(base, files, frozenset(keys), tuple(identities))


def reuse(record, origin, destination, source, files):
    """只允许逐项属于同一原种的文件，禁止通过同名或等长另选保存目录。"""
    originals = dict(zip(source.files, source.identity))
    b.require(all(item in originals for item in files))
    root = Path(b.host_path(record, role_name(record, origin), str(source.base)))
    bases = [root]
    for view in record.get("readViews", []):
        parent = b.canonical(view["sourceRoot"])
        if root.is_relative_to(parent):
            bases.append(b.canonical(view["root"]) / root.relative_to(parent))
    for base in bases:
        try:
            result = layout(record, destination, base, files, target=True)
        except b.Blocked:
            continue
        b.require(result.identity == tuple(originals[item] for item in files))
        return result
    raise b.Blocked("该文件集没有核准的只读入口")


def package(content):
    """用实际 v1 元数据确定文件和总片数。不猜测 v2 文件树、改名和链接布局。"""
    b.require(isinstance(content, bytes))
    torrent = Torrent.from_string(content)
    info = torrent._struct["info"]
    b.require(Bencode.encode(torrent._struct) == content and not info.get("attr"))
    b.require(not {"name.utf-8", "file tree", "meta version"}.intersection(info))
    b.require("/" not in validate_name(info["name"]))
    if "files" in info:
        b.require("length" not in info and info["files"])
        for row in info["files"]:
            b.require(not row.get("attr") and "path.utf-8" not in row and row["path"])
            b.require(all("/" not in validate_name(p) for p in row["path"]))
    files = tuple((validate_name(f.name), b.positive(f.length)) for f in torrent.files)
    size = sum(n for _, n in files)
    b.require(size == torrent.total_size and aliases(torrent.info_hash))
    pieces = info["pieces"]
    if isinstance(pieces, str):
        pieces = pieces.encode()
    return torrent.info_hash, files, target_pieces(pieces, size, info["piece length"]), info["piece length"]
