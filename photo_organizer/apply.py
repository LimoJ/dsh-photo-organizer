"""执行搬迁。

搬运分两条路，由 :mod:`photo_organizer.backend` 按文件系统自动选：

**本地磁盘**——``os.replace`` 就是原子改名，一步到位；只有跨挂载点时才退化成
复制 + 删除。不需要临时名、不需要事后核对残留。

**网络挂载**（以下四条都是踩坑换来的，改动前请先读）：

* **两步移动**：在 fnOS 的 rclone/WebDAV 网关（百度网盘挂载）上，从 ``其他/`` 这类目录
  直接 MOVE 到 ``2019/2019-09/10_其他待分类/`` 会返回 ``Input/output error``，即使路径
  存在、权限正常。先移到目标月份根目录、再进分类子目录就成功。
* **临时名不能以点开头**：``.stage_xxx.tmp`` 会被百度网盘直接拒绝（``Input/output error``），
  换成 ``stage_xxx`` 就正常。
* **移动后必须校验源是否消失**：``mv`` 在这些挂载上会「目标已生成、源仍在」却返回成功，
  一次 10 个文件的试点里出现了 4 个。不校验就会在云端留下成倍的重复文件。
* **不要逐文件 stat**：每多一次 stat 都会让 rclone 的目录缓存失效并重新列目录，上千个文件
  的目录上单次操作会从 1 秒退化到 13 秒。校验放到事后一次性做（见 verify）。
"""

from __future__ import annotations

import errno
import os
import random
import shutil
from dataclasses import dataclass

from . import backend as bk
from .rules import ARCHIVE_DIR
from .plan import PlanRow

STAGE_SUFFIX = "stage"
MAX_NAME_BYTES = 200


@dataclass
class Result:
    moved: int = 0
    cleaned: int = 0
    skipped: int = 0
    conflict: int = 0
    failed: int = 0
    pruned: int = 0
    reviewed: int = 0
    details: list[str] = None

    def __post_init__(self) -> None:
        self.details = self.details or []


def apply(root: str, rows: list[PlanRow], *, dry_run: bool = False,
          batch: int | None = None, log_path: str | None = None,
          transport: bk.Transport | str | None = None,
          prune_empty: bool = False) -> Result:
    bus = _transport(root, transport)
    result = Result()
    # review = 「算不出日期，但目标就是 无日期/ 那个出口」。这类也要搬：留在库根目录
    # 既不便于人工处理，也会让结构检查一直报「散落文件」。日期仍然不猜，只是归档到
    # 约定的待办目录。
    todo = [row for row in rows if row.action in ("move", "review") and row.target != row.source]
    if batch is not None:
        todo = todo[:batch]

    forward: list[tuple[str, str]] = []
    for row in todo:
        source = os.path.join(root, row.source)
        target = os.path.join(root, row.target)

        if not os.path.exists(source):
            result.skipped += 1
            continue

        target = _avoid_collision(target)
        if dry_run:
            result.moved += 1
            forward.append((row.source, os.path.relpath(target, root)))
            continue

        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            _move_into_place(root, source, target, bus)
        except OSError as exc:
            result.failed += 1
            result.details.append(f"FAILED {row.source} -> {row.target}: {exc}")
            continue

        if os.path.exists(source):
            if bus.staged and _settle_leftover(source, target):
                result.cleaned += 1
                forward.append((row.source, os.path.relpath(target, root)))
            else:
                result.conflict += 1
                result.details.append(f"CONFLICT {row.source} -> {row.target}")
        else:
            result.moved += 1
            if row.action == "review":
                result.reviewed += 1
            forward.append((row.source, os.path.relpath(target, root)))

    if prune_empty and not dry_run:
        result.pruned = _prune_empty_dirs(root)

    if log_path and not dry_run:
        _write_maps(log_path, forward)
    return result


def _prune_empty_dirs(root: str) -> int:
    """删掉被搬空的目录（不含 ``_`` 开头的产物目录与根目录本身）。

    真实库里这一步能把「人物/」「其他/」「2019/2018-07(1)/」这些搬空的脚手架清掉，
    否则整理完的库看起来还是一团旧目录。只在目录确实为空时删，删不掉就跳过。
    """
    expected = {os.path.abspath(root), os.path.abspath(os.path.join(root, ARCHIVE_DIR))}
    removed = 0
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        full = os.path.abspath(dirpath)
        if full in expected:
            continue
        name = os.path.basename(full)
        if name.startswith("_"):
            continue
        try:
            if not os.listdir(full):
                os.rmdir(full)
                removed += 1
        except OSError:
            continue
    return removed


def _transport(root: str, transport: bk.Transport | str | None) -> bk.Transport:
    if isinstance(transport, bk.Transport):
        return transport
    return bk.detect(root, transport)


def move_file(root: str, source: str, target: str,
              transport: bk.Transport | str | None = None) -> bool:
    """把库内 ``source`` 挪到 ``target``（都是相对路径）。返回源是否已消失。"""
    bus = _transport(root, transport)
    full_source = os.path.join(root, source)
    full_target = os.path.join(root, target)
    os.makedirs(os.path.dirname(full_target), exist_ok=True)
    _move_into_place(root, full_source, full_target, bus)
    return not os.path.exists(full_source)


def _move_into_place(root: str, source: str, target: str, transport: bk.Transport) -> None:
    """按后端选搬运方式：本地一步改名，网络两步走。"""
    if transport.staged:
        _move_two_step(root, source, target)
    else:
        _move_local(source, target)


def _move_local(source: str, target: str) -> None:
    """本地盘：原子改名；跨挂载点（EXDEV）才退化成复制 + 删除。"""
    try:
        os.replace(source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    if not _mv(source, target):
        raise OSError(f"无法移动 {source} -> {target}")


def _move_two_step(root: str, source: str, target: str) -> None:
    """先到目标月份根，再进分类子目录；失败时退回直接移动。"""
    month_root = os.path.dirname(os.path.dirname(target))
    if not os.path.isdir(month_root):
        month_root = os.path.dirname(target)

    staging = os.path.join(month_root, f"{STAGE_SUFFIX}_{random.randint(10000, 99999)}"
                                       f"{os.path.splitext(target)[1]}")
    if _mv(source, staging) and _mv(staging, target):
        return
    if os.path.exists(staging):
        _mv(staging, target)
        if not os.path.exists(staging):
            return
    _mv(source, target)


def _mv(source: str, target: str) -> bool:
    try:
        os.replace(source, target) if _same_fs(source, target) else shutil.move(source, target)
        return True
    except OSError:
        try:
            subprocess_mv(source, target)
            return True
        except OSError:
            return False


def subprocess_mv(source: str, target: str) -> None:
    """``mv -n``：目标已存在时静默跳过，避免覆盖。"""
    import subprocess
    proc = subprocess.run(["mv", "-n", source, target], capture_output=True, text=True)
    if proc.returncode != 0:
        raise OSError(proc.stderr.strip() or "mv failed")


def _same_fs(a: str, b: str) -> bool:
    try:
        return os.stat(os.path.dirname(a)).st_dev == os.stat(os.path.dirname(b)).st_dev
    except OSError:
        return False


def _settle_leftover(source: str, target: str) -> bool:
    """源仍在：内容一致就删源，不一致就保留并报冲突。"""
    try:
        src_size = os.path.getsize(source)
        dst_size = os.path.getsize(target)
    except OSError:
        return False
    if src_size != dst_size:
        return False
    try:
        os.remove(source)
        return True
    except OSError:
        return False


def _avoid_collision(target: str) -> str:
    if not os.path.exists(target):
        return target
    stem, ext = os.path.splitext(target)
    index = 2
    while os.path.exists(f"{stem}_dup{index}{ext}"):
        index += 1
    return f"{stem}_dup{index}{ext}"


def _write_maps(path: str, pairs: list[tuple[str, str]]) -> None:
    """累积写入映射：分批 apply 之后，一次 rollback 能撤掉全部批次。

    早先这里是覆盖写——先 --batch 20 试跑、再跑全量，试跑那 20 条的映射就没了，
    回滚只能撤回最后一批。改成读出现有映射再追加，`.rev` 按全量重新倒序生成。
    """
    merged = _read_pairs(path) + pairs
    with open(path, "w", encoding="utf-8") as handle:
        for source, target in merged:
            handle.write(f"{source}\t{target}\n")
    with open(f"{path}.rev", "w", encoding="utf-8") as handle:
        for source, target in reversed(merged):
            handle.write(f"{target}\t{source}\n")


def _read_pairs(path: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if not os.path.exists(path):
        return pairs
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        for line in handle:
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 2 and fields[0] and fields[1]:
                pairs.append((fields[0], fields[1]))
    return pairs


def rollback(root: str, rev_path: str, *,
             transport: bk.Transport | str | None = None) -> int:
    """按反向映射搬回去。"""
    bus = _transport(root, transport)
    restored = 0
    with open(rev_path, encoding="utf-8") as handle:
        for line in handle:
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 2:
                continue
            current, original = fields[0], fields[1]
            source = os.path.join(root, current)
            target = os.path.join(root, original)
            if not os.path.exists(source):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            _move_into_place(root, source, target, bus)
            if not os.path.exists(source):
                restored += 1
    return restored
