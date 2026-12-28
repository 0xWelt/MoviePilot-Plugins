"""只读核验本地蓝光播放列表及对应的实际片段。"""
from __future__ import annotations

import ctypes as c
import re
import struct
from contextlib import contextmanager
from pathlib import Path


class _Entry(c.Structure):
    """libudfread 目录条目。"""

    _fields_ = [("kind", c.c_uint), ("name", c.c_char_p)]


@contextmanager
def _iso(path):
    """用可选的系统 libudfread 只读打开 UDF，不挂载、不提取影片。"""
    lib = c.CDLL("libudfread.so.0")

    def bind(name, result, *args):
        """指定 C ABI，避免句柄截断。"""
        fn = getattr(lib, "udfread_" + name)
        fn.argtypes, fn.restype = args, result
        return fn

    ptr, string = c.c_void_p, c.c_char_p
    init = bind("init", ptr)
    start = bind("open", c.c_int, ptr, string)
    close = bind("close", None, ptr)
    opendir = bind("opendir", ptr, ptr, string)
    readdir = bind("readdir", ptr, ptr, c.POINTER(_Entry))
    closedir = bind("closedir", None, ptr)
    open_file = bind("file_open", ptr, ptr, string)
    size = bind("file_size", c.c_int64, ptr)
    read = bind("file_read", c.c_ssize_t, ptr, ptr, c.c_size_t)
    finish = bind("file_close", None, ptr)
    handle = init()
    if not handle:
        raise ValueError

    def sample(name, limit):
        """仅取播放列表或流头并核实实际长度。"""
        file = open_file(handle, ("/BDMV/" + name).encode())
        if not file:
            raise ValueError
        try:
            length = size(file)
            if length <= 0:
                raise ValueError
            buf = c.create_string_buffer(min(limit, length))
            if read(file, buf, len(buf)) != len(buf):
                raise ValueError
            return length, buf.raw
        finally:
            finish(file)

    try:
        if start(handle, bytes(path)) != 0:
            raise ValueError
        directory = opendir(handle, b"/BDMV/PLAYLIST")
        if not directory:
            raise ValueError
        try:
            names, entry = [], _Entry()
            while readdir(directory, c.byref(entry)):
                names.append(entry.name.decode("ascii"))
                if len(names) > 1024:
                    raise ValueError
        finally:
            closedir(directory)
        yield names, sample
    finally:
        close(handle)


def _playlist(data):
    """保留播放顺序、片段编号和 45 kHz 时间区间，排除循环菜单。"""
    if data[:8] not in (b"MPLS0100", b"MPLS0200", b"MPLS0300"):
        raise ValueError
    start, = struct.unpack_from(">I", data, 8)
    length, _, count = struct.unpack_from(">IHH", data, start)
    pos, end = start + 10, start + 4 + length
    if start < 20 or end > len(data) or not 1 <= count <= 128:
        return ()
    clips = []
    for _ in range(count):
        size, name, codec, flags, begin, stop = struct.unpack_from(">H5s4sH1xII", data, pos)
        if size < 32 or pos + size + 2 > end or not name.isdigit() or codec != b"M2TS":
            raise ValueError
        if flags & 16 or stop <= begin:
            return ()
        clips.append((name.decode("ascii"), begin, stop))
        pos += size + 2
    return tuple(clips) if len({x[0] for x in clips}) == len(clips) else ()


def _feature(names, sample, minutes):
    """合并同一剪辑链的多份播放列表。多个不同正片候选一律不选。"""
    choices = set()
    for name in names:
        if not re.fullmatch(r"[0-9]{5}\.mpls", name):
            continue
        size, data = sample("PLAYLIST/" + name, 256 * 1024)
        if size != len(data):
            raise ValueError
        clips = _playlist(data)
        duration = sum(stop - begin for _, begin, stop in clips) / 45000
        if duration >= 1200 and abs(duration / 60 - minutes) <= max(5, minutes * .15):
            choices.add(clips)
    if len(choices) != 1:
        raise ValueError
    clips, = choices
    for name, begin, stop in clips:
        size, head = sample("STREAM/" + name + ".m2ts", 768)
        if size < (stop - begin) / 45000 * 65536 or head[4::192] != b"\x47" * 4:
            raise ValueError
    return clips


def feature(path, roots, minutes, directories=()):
    """限制在所选库与 MP 同一目录配置的本地下载根，拒绝任意链接。"""
    source = Path(path)
    allowed = {Path(root) for root in roots if Path(root).is_absolute() and Path(root) != Path("/")
               and Path(root) in source.parents}
    if not allowed or ".." in source.parts:
        raise ValueError
    for item in directories:
        if isinstance(item, dict) and item.get("library_path") and Path(item["library_path"]) in allowed:
            download = Path(item.get("download_path") or "")
            if download.is_absolute() and download != Path("/"):
                allowed.add(download)

    def local(file):
        """只读解析允许范围内类型一致的普通文件。"""
        target = file.resolve(strict=True)
        if (not target.is_file() or file.suffix.lower() != target.suffix.lower()
                or not allowed.intersection(target.parents)):
            raise ValueError
        return target

    if source.is_file() and source.suffix.lower() == ".iso":
        with _iso(local(source)) as (names, sample):
            return _feature(names, sample, minutes)

    def sample(name, limit):
        """蓝光目录与 ISO 使用相同的片段校验。"""
        file = source / "BDMV" / name
        file = local(file)
        with file.open("rb") as handle:
            return file.stat().st_size, handle.read(limit)

    folder = source / "BDMV" / "PLAYLIST"
    if not source.is_dir() or folder.resolve(strict=True) != folder:
        raise ValueError
    names = [p.name for p in folder.iterdir()]
    if len(names) > 1024:
        raise ValueError
    return _feature(names, sample, minutes)
