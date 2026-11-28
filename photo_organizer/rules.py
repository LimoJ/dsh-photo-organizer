"""照片库整理内核。

设计原则（全部来自一次真实整理 7,900 个文件踩出来的教训）：

1. **日期只认 EXIF**。文件修改时间在这类库里普遍是上传时间，实测 2,895 个带日期文件里
   只有 58% 与文件名日期一致，p95 偏差 309 天。默认绝不使用 mtime。
2. **不要相信目录名**。实测 35% 的文件所在年份与 EXIF 不符，2026 目录里 141 张全是
   2018–2021 年的。任何已有目录都要能重新校验。
3. **事件优先于月份**。事件目录保持原样，不按文件的 EXIF 月份拆开。
4. **没有日期就不要猜**。落 ``待确认事件`` 或 ``无日期``，保留可复核状态。
"""

from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass, field
from typing import Iterable

# ---------------------------------------------------------------- 目录约定

YEAR_RE = re.compile(r"^\d{4}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
EVENT_MULTI_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_至_\d{4}-\d{2}-\d{2}_.+$")
EVENT_SINGLE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_.+$")
CATEGORY_RE = re.compile(r"^\d{2}_.+$")
DUP_DIR_RE = re.compile(r"\(\d+\)$")          # 云端「YYYY-MM(1)」这类重复批次目录

PENDING_DIR = "待确认事件"
DATING_DIR = "无日期"
DUP_DIR = "重复待删"
ARCHIVE_DIR = "_归档清单"

DEFAULT_CATEGORY = "10_其他待分类"

# 系统/缓存目录：不参与整理，也不算结构问题。首项来自 fnOS 备份目录里的 cache/，
# 其余是各家 NAS 与回收站的老面孔。
JUNK_DIRS = frozenset({
    "cache", ".thumbnails", "@eaDir", "#recycle", "@Recycle", "$RECYCLE.BIN",
    "System Volume Information", "lost+found", "thumbnails",
})


def is_junk_dir(name: str) -> bool:
    return name in JUNK_DIRS


def is_junk_name(name: str) -> bool:
    """点开头的隐藏文件（.hidden / .inside / .camera.jpg.bgm）不是照片。"""
    return name.startswith(".")

# 旧分类目录名 → 编号分类。用于把历史上的分类目录并入年份结构。
LEGACY_CATEGORY = {
    "人物": "02_人物",
    "风景": "01_风景",
    "美食": "03_美食",
    "动物": "04_动物",
    "场所": "05_建筑街景",
    "建筑与街景": "05_建筑街景",
    "家居": "07_家庭",
    "交通工具": "10_其他待分类",
    "其他": "10_其他待分类",
    "视频": "10_其他待分类",
}

CATEGORIES = [
    "01_风景", "02_人物", "03_美食", "04_动物", "05_建筑街景",
    "06_聚会活动", "07_家庭", "08_工作学习", "09_截图文档", "10_其他待分类",
]


# ---------------------------------------------------------------- 日期

_NAME_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_]?(\d{2})[-_]?(\d{2})(?!\d)")
# 微信导出常见形态：日期和时分秒连成一串（微信图片_20220305123456.jpg）。
# 纯数字尾部让上面的 _NAME_DATE 的 (?!\d) 守卫挡住，这里单独认一次。
_DATE_TIME = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(\d{6})(?!\d)")
_IMG_DATE = re.compile(r"IMG[_-]?(\d{4})(\d{2})(\d{2})[_-]")
_MMEXPORT = re.compile(r"mmexport(\d{10,13})")
# 13 位毫秒时间戳嵌在名字里：wx_camera_1594468683225.jpg、microMsg.1620531954888.jpg、
# mmexport<md5>_1620400426290.jpeg。这是国产 App 导出最常见的形态之一。
_MS_EPOCH = re.compile(r"(?<!\d)(1\d{12})(?!\d)")
_EPOCH_STEM = re.compile(r"^(\d{10})(?:[^0-9]|$)")


def _valid(y: int, m: int, d: int) -> bool:
    return 1990 <= y <= 2035 and 1 <= m <= 12 and 1 <= d <= 31


def _valid_time(value: str) -> bool:
    """``HHMMSS``：时分秒都得在范围内，否则这串数字不可能是拍摄时间。"""
    return (int(value[0:2]) < 24 and int(value[2:4]) < 60 and int(value[4:6]) < 60)


def date_from_name(filename: str) -> str | None:
    """从文件名猜日期，返回 ``YYYY-MM-DD``。只认能通过合法性校验的候选。"""
    m = _IMG_DATE.search(filename)
    if m and _valid(int(m[1]), int(m[2]), int(m[3])):
        return f"{m[1]}-{m[2]}-{m[3]}"

    m = _MMEXPORT.search(filename)
    if m:
        return _from_epoch(int(m[1]))

    for m in _DATE_TIME.finditer(filename):
        if _valid(int(m[1]), int(m[2]), int(m[3])) and _valid_time(m[4]):
            return f"{m[1]}-{m[2]}-{m[3]}"

    for m in _MS_EPOCH.finditer(filename):
        day = _from_epoch(int(m[1]))
        if day and _valid(int(day[:4]), int(day[5:7]), int(day[8:10])):
            return day

    for m in _NAME_DATE.finditer(filename):
        if _valid(int(m[1]), int(m[2]), int(m[3])):
            return f"{m[1]}-{m[2]}-{m[3]}"

    m = _EPOCH_STEM.match(filename)
    if m:
        return _from_epoch(int(m[1]))
    return None


def _from_epoch(value: int) -> str | None:
    if value > 10**12:            # 毫秒
        value //= 1000
    try:
        return dt.datetime.fromtimestamp(value).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def normalise_exif(value: str | None) -> str | None:
    """把 exiftool 的时间串收敛成 ``YYYY-MM-DD``；非法值（如 0000:00:00）返回 None。"""
    if not value or value.startswith("-"):
        return None
    value = value.strip()
    if re.match(r"^0000", value):
        return None
    m = re.match(r"^(\d{4})[:-](\d{2})[:-](\d{2})", value)
    if not m:
        return None
    y, mo, d = int(m[1]), int(m[2]), int(m[3])
    return f"{y:04d}-{mo:02d}-{d:02d}" if _valid(y, mo, d) else None


# ---------------------------------------------------------------- 目标路径

@dataclass(frozen=True)
class Event:
    """一个事件的时间窗。``end`` 为空表示单日事件。"""

    start: str
    name: str
    end: str | None = None

    def contains(self, day: str) -> bool:
        return self.start <= day <= (self.end or self.start)

    def dirname(self) -> str:
        if self.end and self.end != self.start:
            return f"{self.start}_至_{self.end}_{self.name}"
        return f"{self.start}_{self.name}"


def load_events(path: str) -> list[Event]:
    """读取事件定义。每行 ``起 止 名称``，制表符或空格分隔，``#`` 开头为注释。

    这是唯一能让工具创建事件目录的入口——事件名字必须由人给出，工具不去编。
    """
    events: list[Event] = []
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = re.split(r"[\t]+|\s{2,}", line)
            if len(parts) < 2:
                raise ValueError(f"事件定义无法解析: {line!r}（需要：起 止 名称）")
            start = parts[0]
            if len(parts) == 2:
                events.append(Event(start=start, name=parts[1]))
            else:
                end = parts[1] if parts[1] != "-" else None
                name = " ".join(parts[2:])
                events.append(Event(start=start, end=end, name=name))
    return events


def category_for(path_parts: Iterable[str]) -> str:
    """按路径里出现过的旧分类目录名或编号分类目录推断分类。"""
    result = DEFAULT_CATEGORY
    for part in path_parts:
        if CATEGORY_RE.match(part):
            result = part
        elif part in LEGACY_CATEGORY:
            result = LEGACY_CATEGORY[part]
    return result


def target_path(day: str | None, filename: str, category: str,
                events: list[Event] | None = None, *,
                pending_year: str | None = None) -> str:
    """算出目标相对路径。

    day 为 None 时落到 ``待确认事件``（有年份线索）或 ``无日期``。
    """
    events = events or []
    if day is None:
        if pending_year:
            return f"{pending_year}/{PENDING_DIR}/{filename}"
        return f"{DATING_DIR}/{filename}"

    for event in events:
        if event.contains(day):
            return f"{event.start[:4]}/{event.dirname()}/{filename}"

    return f"{day[:4]}/{day[:7]}/{category}/{filename}"


# ---------------------------------------------------------------- 结构判定

@dataclass
class StructureIssue:
    path: str
    kind: str
    detail: str = ""


def inspect_structure(root: str) -> list[StructureIssue]:
    """只读扫描目录结构，报出违反约定的位置。"""
    issues: list[StructureIssue] = []
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if is_junk_name(entry.name):
            continue                       # 隐藏文件不是照片，scan 也不收
        if not entry.is_dir(follow_symlinks=False):
            issues.append(StructureIssue(entry.name, "散落文件",
                                         "文件直接位于照片库根目录"))
            continue
        if _is_empty_dir(entry.path):
            # 搬空的旧目录不承载任何内容，不算违规（要不要删是 --prune-empty 的事）
            continue
        name = entry.name
        if name.startswith("_"):
            continue
        if is_junk_dir(name):
            continue
        if name == DATING_DIR:
            # target_path 对既无日期也无线索的文件就是落这里，必须认作合法出口，
            # 否则工具刚整理完的库会被自己的 lint 判成违规。
            continue
        if DUP_DIR_RE.search(name):
            issues.append(StructureIssue(name, "重复批次目录",
                                         "云端合并产生的 YYYY-MM(n) 目录"))
            continue
        if not YEAR_RE.match(name):
            issues.append(StructureIssue(name, "非法一级目录",
                                         "一级目录必须是四位年份"))
            continue
        for sub in sorted(os.scandir(entry.path), key=lambda e: e.name):
            if not sub.is_dir(follow_symlinks=False):
                issues.append(StructureIssue(f"{name}/{sub.name}", "散落文件",
                                             "文件直接位于年份目录"))
                continue
            if _is_empty_dir(sub.path):
                continue
            sname = sub.name
            if DUP_DIR_RE.search(sname):
                issues.append(StructureIssue(f"{name}/{sname}", "重复批次目录",
                                             "云端合并产生的 YYYY-MM(n) 目录"))
                continue
            if sname == PENDING_DIR:
                continue
            if EVENT_MULTI_RE.match(sname) or EVENT_SINGLE_RE.match(sname):
                if "_至_" in sname:
                    left, rest = sname.split("_至_", 1)
                    right = rest[:10]
                    if left[:4] != right[:4]:
                        issues.append(StructureIssue(
                            f"{name}/{sname}", "跨年事件",
                            "跨年事件应放在起始年份，并在结束年份登记指针"))
                    if _span_days(left[:10], right) > 45:
                        issues.append(StructureIssue(
                            f"{name}/{sname}", "事件跨度超标",
                            "超过 45 天的事件应拆回月份"))
                continue
            if MONTH_RE.match(sname):
                for cat in sorted(os.scandir(sub.path), key=lambda e: e.name):
                    if cat.is_dir(follow_symlinks=False) and not CATEGORY_RE.match(cat.name):
                        issues.append(StructureIssue(
                            f"{name}/{sname}/{cat.name}", "非法分类目录",
                            "月份下只能是两位数字前缀的分类目录"))
                continue
            if re.match(r"^\d{4}-\d{2}_.+$", sname):
                issues.append(StructureIssue(
                    f"{name}/{sname}", "月份+主题目录",
                    "YYYY-MM_主题 是长期日常，应降级为月份目录"))
                continue
            issues.append(StructureIssue(f"{name}/{sname}", "非法二级目录",
                                         "既不是月份、事件，也不是待确认事件"))
    return issues


def _is_empty_dir(path: str) -> bool:
    try:
        with os.scandir(path) as scan:
            return next(scan, None) is None
    except OSError:
        return False


def _span_days(start: str, end: str) -> int:
    try:
        a = dt.date.fromisoformat(start)
        b = dt.date.fromisoformat(end)
    except ValueError:
        return 0
    return (b - a).days
