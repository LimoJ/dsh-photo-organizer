"""生成搬迁计划（只算不动）。

计划是一张表：``源路径  目标路径  依据  动作``。动作只有三种：

* ``move``  —— 需要搬
* ``keep``  —— 已经在正确位置
* ``review``—— 无日期，留给人工

事件目录里的文件一律 ``keep``：事件优先于月份，不按单张照片的 EXIF 月份拆开。
这条规则来自一次事故——早期的脚本把 460 张婚礼照片从事件目录里拉了出去。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import backend as bk
from . import manifest as mf
from . import probe as pb
from . import rules


@dataclass(frozen=True)
class PlanRow:
    source: str
    target: str
    day: str
    basis: str
    action: str
    category: str


def build(root: str, entries: list[mf.Entry], events: list[rules.Event] | None = None, *,
          trust_mtime: bool = False,
          transport: "bk.Transport | str | None" = None) -> list[PlanRow]:
    events = events or []
    pending = [e.path for e in entries if _needs_probe(e.path)]
    probed = pb.probe_dates(root, pending, transport)

    rows: list[PlanRow] = []
    for entry in entries:
        parts = entry.path.split("/")
        day, basis = pb.resolve_day(entry.path, probed,
                                    trust_mtime=trust_mtime, mtime=entry.mtime)
        category = rules.category_for(parts[:-1])

        if _inside_event(parts):
            rows.append(PlanRow(entry.path, entry.path, day or "", basis, "keep", category))
            continue

        pending_year = _pending_year(parts)
        target = rules.target_path(day, os.path.basename(entry.path), category,
                                   events, pending_year=pending_year)

        if target == entry.path:
            rows.append(PlanRow(entry.path, target, day or "", basis, "keep", category))
        elif day is None:
            rows.append(PlanRow(entry.path, target, "", basis, "review", category))
        else:
            rows.append(PlanRow(entry.path, target, day, basis, "move", category))
    return rows


def _needs_probe(path: str) -> bool:
    return not _inside_event(path.split("/"))


def _inside_event(parts: list[str]) -> bool:
    """``YYYY/<事件目录>/...`` 视为事件内部，不动。"""
    if len(parts) < 3:
        return False
    if not rules.YEAR_RE.match(parts[0]):
        return False
    second = parts[1]
    return bool(rules.EVENT_MULTI_RE.match(second) or rules.EVENT_SINGLE_RE.match(second))


def _pending_year(parts: list[str]) -> str | None:
    if parts and rules.YEAR_RE.match(parts[0]):
        return parts[0]
    return None


def write(rows: list[PlanRow], path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("# source\ttarget\tday\tbasis\taction\tcategory\n")
        for row in rows:
            handle.write(f"{row.source}\t{row.target}\t{row.day}\t{row.basis}\t{row.action}\t{row.category}\n")


def read(path: str) -> list[PlanRow]:
    rows: list[PlanRow] = []
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        for line in handle:
            if line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 6:
                continue
            rows.append(PlanRow(*fields[:6]))
    return rows


def summary(rows: list[PlanRow]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.action] = counts.get(row.action, 0) + 1
    return counts


def event_candidates(rows: list[PlanRow], *, min_photos: int = 5,
                     gap_days: int = 2, max_span: int = 45) -> list[tuple[str, str, int]]:
    """把连续日期的照片聚成候选事件，供人工命名。

    工具不自动编事件名——名字必须由人给，这条是产品决策，不是技术限制。
    """
    from datetime import date

    days = sorted({row.day for row in rows if row.day and row.action == "move"})
    if not days:
        return []

    clusters: list[list[str]] = [[days[0]]]
    for day in days[1:]:
        previous = date.fromisoformat(clusters[-1][-1])
        current = date.fromisoformat(day)
        if (current - previous).days <= gap_days:
            clusters[-1].append(day)
        else:
            clusters.append([day])

    result: list[tuple[str, str, int]] = []
    for cluster in clusters:
        span = (date.fromisoformat(cluster[-1]) - date.fromisoformat(cluster[0])).days
        count = sum(1 for row in rows if row.day in cluster and row.action == "move")
        if count >= min_photos and span <= max_span:
            result.append((cluster[0], cluster[-1], count))
    return result
