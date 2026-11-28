"""重复文件识别。

只看「同名同大小」远不够：一次实测里 1,112 个带 ``(n)`` 的文件中只有 134 组真正同名同大小，
而其中还有同名但内容完全不同的（例如同名的两个视频，字节数差 5 倍）。

因此用「头部 256 KiB + 尾部 64 KiB」指纹。全量 md5 太慢、只比大小会误判，这个折中在
照片和视频上都够用。指纹一致才移动，绝不删除——重复文件先移到 ``_待整理/重复待删``。
"""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from dataclasses import dataclass

from . import backend as bk
from . import manifest as mf
from . import rules

_HEAD = 256 * 1024
_TAIL = 64 * 1024


def fingerprint(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        digest.update(handle.read(_HEAD))
        size = os.fstat(handle.fileno()).st_size
        if size > _HEAD + _TAIL:
            handle.seek(-_TAIL, os.SEEK_END)
            digest.update(handle.read(_TAIL))
        digest.update(str(size).encode())
    return digest.hexdigest()


@dataclass
class Duplicate:
    keep: str
    drop: str
    size: int


def find(root: str, entries: list[mf.Entry]) -> list[Duplicate]:
    by_name = defaultdict(list)
    for entry in entries:
        by_name[(os.path.basename(entry.path), entry.size)].append(entry.path)

    duplicates: list[Duplicate] = []
    for _key, paths in by_name.items():
        if len(paths) < 2:
            continue
        groups: dict[str, list[str]] = defaultdict(list)
        for path in paths:
            try:
                groups[fingerprint(os.path.join(root, path))].append(path)
            except OSError:
                continue
        for same in groups.values():
            if len(same) < 2:
                continue
            same.sort(key=_rank)
            for path in same[1:]:
                duplicates.append(Duplicate(keep=same[0], drop=path,
                                            size=os.path.getsize(os.path.join(root, same[0]))))
    return duplicates


def _rank(path: str) -> tuple:
    """越小越优先保留：不在暂存区、不在 (n) 副本目录、分类更具体、路径更短。"""
    return (path.startswith("_待整理"),
            bool(rules.DUP_DIR_RE.search(path)),
            rules.DEFAULT_CATEGORY in path,
            len(path), path)


def apply(root: str, duplicates: list[Duplicate], *, dry_run: bool = False,
          transport: "bk.Transport | str | None" = None) -> int:
    from . import apply as ap          # 放在函数里：apply 依赖 plan，避免导入期成环

    stage = os.path.join(root, "_待整理", rules.DUP_DIR)
    if not dry_run:
        os.makedirs(stage, exist_ok=True)
    moved = 0
    taken: set[str] = set()
    for item in duplicates:
        if item.drop.startswith("_待整理"):
            continue                     # 已在暂存区，留给人工确认
        name = os.path.basename(item.drop)
        target = os.path.join(stage, name)
        index = 2
        while target in taken or os.path.exists(target):
            stem, ext = os.path.splitext(name)
            target = os.path.join(stage, f"{stem}_{index}{ext}")
            index += 1
        taken.add(target)
        if dry_run:
            moved += 1
            continue
        if ap.move_file(root, item.drop, os.path.relpath(target, root), transport):
            moved += 1
    return moved
