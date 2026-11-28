"""元数据探测：EXIF（图片）与 creation_time（视频）。

**批处理、分块、带超时。** 后两个参数由存储后端决定（本地盘一块 400 个、网络盘 25 个，
见 :mod:`photo_organizer.backend`），因为网络挂载上单次往返更贵、坏文件更容易卡住。

* 逐文件调 ``exiftool`` 比批量慢一个数量级（进程启动开销）。
* 单个坏文件能把整批卡死；带硬超时的分块让坏块只损失一块。
* ``-T`` 与 ``-p`` 同时用会把制表符输出成字面量 ``\\t``，且 ``-SourceFile`` 在
  ``-T`` 模式下输出 ``-``。用标签列 + ``-Directory -FileName`` 才拿得到路径。
"""

from __future__ import annotations

import json
import os
import subprocess

from . import backend as bk
from .rules import date_from_name, normalise_exif

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".wmv", ".flv"}

_DEFAULT_BATCH = (25, 240)      # 网络盘的保守默认，仅用于函数签名默认值


def have(cmd: str) -> bool:
    from shutil import which
    return which(cmd) is not None


def probe_dates(root: str, relpaths: list[str],
                transport: bk.Transport | str | None = None) -> dict[str, str]:
    """返回 ``{相对路径: YYYY-MM-DD}``。探测不到的路径不出现在结果里。"""
    images = [p for p in relpaths if os.path.splitext(p)[1].lower() in IMAGE_EXT]
    videos = [p for p in relpaths if os.path.splitext(p)[1].lower() in VIDEO_EXT]

    chunk, timeout = _batch(root, transport)
    result: dict[str, str] = {}
    if images and have("exiftool"):
        result.update(_probe_images(root, images, chunk, timeout))
    if videos:
        result.update(_probe_videos(root, videos))
    return result


def _batch(root: str, transport: bk.Transport | str | None) -> tuple[int, int]:
    if isinstance(transport, bk.Transport):
        bus = transport
    else:
        bus = bk.detect(root, transport)
    return bus.probe_batch()


def _probe_images(root: str, relpaths: list[str], chunk_size: int = _DEFAULT_BATCH[0],
                  timeout: int = _DEFAULT_BATCH[1]) -> dict[str, str]:
    found: dict[str, str] = {}
    for start in range(0, len(relpaths), chunk_size):
        chunk = relpaths[start:start + chunk_size]
        argv = [
            "exiftool", "-q", "-m", "-T", "-charset", "filename=utf8",
            "-d", "%Y-%m-%d",
            "-DateTimeOriginal", "-CreateDate", "-Directory", "-FileName",
        ]
        try:
            proc = subprocess.run(argv + ["-@", "-"], cwd=root, input="\n".join(chunk),
                                  capture_output=True, text=True,
                                  errors="surrogateescape", timeout=timeout)
        except subprocess.TimeoutExpired:
            continue
        for line in proc.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) < 4:
                continue
            day = normalise_exif(fields[0]) or normalise_exif(fields[1])
            if not day:
                continue
            directory, filename = fields[2], fields[3]
            rel = filename if directory in (".", "") else f"{directory}/{filename}"
            found[rel.lstrip("./")] = day
    return found


def _probe_videos(root: str, relpaths: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    if not have("ffprobe"):
        return found
    for rel in relpaths:
        try:
            proc = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json",
                 "-show_entries", "format_tags=creation_time:stream_tags=creation_time", rel],
                cwd=root, capture_output=True, text=True,
                errors="surrogateescape", timeout=60)
        except subprocess.TimeoutExpired:
            continue
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            continue
        stamp = (data.get("format") or {}).get("tags", {}).get("creation_time")
        if not stamp:
            for stream in data.get("streams", []):
                stamp = (stream.get("tags") or {}).get("creation_time")
                if stamp:
                    break
        day = _utc_to_local_day(stamp)
        if day:
            found[rel] = day
    return found


def _utc_to_local_day(stamp: str | None) -> str | None:
    """ffprobe 给的是 UTC，转成本地日期。"""
    if not stamp:
        return None
    import datetime as dt
    try:
        moment = dt.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return (moment + dt.timedelta(hours=8)).strftime("%Y-%m-%d")


def resolve_day(relpath: str, probed: dict[str, str], *, trust_mtime: bool = False,
                mtime: str | None = None) -> tuple[str | None, str]:
    """按优先级定日期，返回 ``(日期, 来源)``。

    顺序：EXIF/视频元数据 → 文件名 → （仅在显式信任时）修改时间。
    """
    day = probed.get(relpath)
    if day:
        return day, "exif"
    day = date_from_name(os.path.basename(relpath))
    if day:
        return day, "filename"
    if trust_mtime and mtime:
        day = normalise_exif(mtime)
        if day:
            return day, "mtime"
    return None, "none"
