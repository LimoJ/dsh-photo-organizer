"""照片库清单：扫描、读写 TSV。

清单是整个流程的事实来源。后续所有判断都基于它，避免在慢速挂载上反复 stat——
实测在 rclone 挂载上逐文件 stat 会击穿目录缓存，比批量操作慢十倍以上。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import rules

HEADER = "size\tmtime\tpath"


@dataclass(frozen=True)
class Entry:
    size: int
    mtime: str
    path: str          # 相对照片库根目录


def scan(root: str) -> list[Entry]:
    """遍历整个照片库，返回文件清单（按路径排序）。"""
    entries: list[Entry] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # 系统/缓存目录整枝跳过（cache/、@eaDir/、回收站…）
        dirnames[:] = [d for d in dirnames
                       if not rules.is_junk_dir(d) and not d.startswith(".")]
        for name in filenames:
            if rules.is_junk_name(name):
                continue
            full = os.path.join(dirpath, name)
            try:
                stat = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if rel.startswith("_归档清单/"):
                continue
            entries.append(Entry(size=stat.st_size,
                                 mtime=_fmt_mtime(stat.st_mtime),
                                 path=rel))
    entries.sort(key=lambda e: e.path)
    return entries


def _fmt_mtime(value: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def write(entries: list[Entry], path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(HEADER + "\n")
        for entry in entries:
            handle.write(f"{entry.size}\t{entry.mtime}\t{entry.path}\n")


def read(path: str) -> list[Entry]:
    entries: list[Entry] = []
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        for index, line in enumerate(handle):
            if index == 0 and line.startswith("size\t"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 3:
                continue
            entries.append(Entry(size=int(fields[0]), mtime=fields[1], path=fields[2]))
    return entries


def multiset(entries: list[Entry]) -> dict[tuple[int, str], int]:
    """用于完整性核对的 (字节数, 文件名) 多重集。"""
    counts: dict[tuple[int, str], int] = {}
    for entry in entries:
        key = (entry.size, os.path.basename(entry.path))
        counts[key] = counts.get(key, 0) + 1
    return counts


def compare(before: list[Entry], after: list[Entry]) -> tuple[dict, dict]:
    """返回 ``(多出, 缺少)`` 两个字典；值表示份数差。"""
    left = multiset(before)
    right = multiset(after)
    added = {k: v - left.get(k, 0) for k, v in right.items() if v > left.get(k, 0)}
    lost = {k: v - right.get(k, 0) for k, v in left.items() if v > right.get(k, 0)}
    return added, lost
