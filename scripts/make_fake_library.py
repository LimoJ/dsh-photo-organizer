#!/usr/bin/env python3
"""生成一个「人造照片库」，在没有真实照片的机器上做端到端测试。

刻意复刻真实照片库里见过的脏数据形态——这些正是规则要处理的东西：

* EXIF 与文件名打架（目录里 `IMG_20180722_...` 的 EXIF 其实是 2021 年）
* 目录年份是错的（`2026/` 里全是 2018–2021 年的照片）
* 云端合并产生的 `2018-07(1)` 重复批次目录
* 没有 EXIF，只有文件名里有日期（微信图片、相机导出）
* 既没有 EXIF 也没有日期（只能留给人）
* 事件目录跨月（4-28 ~ 5-3），且里面混着拍在 7 月的照片
* 零字节坏文件、CJK 与空格文件名、大写扩展名
* 视频的 creation_time（UTC）与没有 creation_time 的视频
* 同名同大小但内容不同的两个文件（指针比对必须分清）
* 完全相同的两个文件（应被隔离，不删除）

用法::

    python3 scripts/make_fake_library.py /tmp/fake-lib
    python3 scripts/stress_test.py /tmp/fake-lib    # 会去读 /tmp/fake-lib.fixture.json

产物：照片库 + ``<root>.fixture.json``（每个文件的期望落点，供断言用）。
期望值是**按规则文档独立算出来的**，不调用 photo_organizer.rules，避免自证。
"""

from __future__ import annotations

import base64
import json
import os
import random
import subprocess
import sys

SEED = 20261128

# 1x1 的最小合法 JPEG，作为所有"照片"的底子
BASE_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)

# 旧目录名 → 编号分类（照抄规则文档，不 import rules）
LEGACY = {
    "人物": "02_人物", "风景": "01_风景", "美食": "03_美食", "动物": "04_动物",
    "场所": "05_建筑街景", "其他": "10_其他待分类", "视频": "10_其他待分类",
}

fixture: list[dict] = []


def expected_target(day: str, category: str, filename: str) -> str:
    return f"{day[:4]}/{day[:7]}/{category}/{filename}"


def write_photo(root: str, rel: str, exif: str | None, trailer: bytes = b"") -> None:
    """写一张图；``exif`` 是 ``YYYY-MM-DD``，写入 DateTimeOriginal。"""
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as handle:
        handle.write(BASE_JPEG)
    if exif:
        stamp = exif.replace("-", ":") + " 10:00:00"
        subprocess.run(
            ["exiftool", "-q", "-m", "-overwrite_original",
             f"-DateTimeOriginal={stamp}", full],
            check=True, capture_output=True,
        )
    if trailer:
        # EXIF 写完再追加，保证每个文件字节不同（否则去重会把它当重复文件）
        with open(full, "ab") as handle:
            handle.write(trailer)


def add(root: str, rel: str, kind: str, target: str, exif: str | None = None,
        trailer: bytes = b"") -> None:
    write_photo(root, rel, exif, trailer)
    fixture.append({"src": rel, "kind": kind, "target": target})


def write_video(root: str, rel: str, creation: str | None) -> None:
    """生成 1 秒的 mp4；``creation`` 是 UTC 的 ``YYYY-MM-DDTHH:MM:SS``。"""
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    argv = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=16x16:d=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
    ]
    if creation:
        argv += ["-metadata", f"creation_time={creation}"]
    argv += [full]
    subprocess.run(argv, check=True, capture_output=True)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("用法: make_fake_library.py <照片库根目录>", file=sys.stderr)
        return 2
    root = os.path.abspath(argv[0])
    if os.path.exists(root) and os.listdir(root):
        print(f"{root} 非空，先删掉再造，避免污染已有文件", file=sys.stderr)
        return 2
    os.makedirs(root, exist_ok=True)

    for cmd in ("exiftool", "ffmpeg"):
        if subprocess.run(["which", cmd], capture_output=True).returncode != 0:
            print(f"缺少 {cmd}", file=sys.stderr)
            return 2

    rng = random.Random(SEED)
    seq = 0
    total = 0

    # ---- 1. 300 张：目录是旧分类，EXIF 与文件名里的日期故意不一致
    for legacy, count in [("人物", 90), ("风景", 80), ("美食", 50), ("动物", 40), ("其他", 40)]:
        for _ in range(count):
            seq += 1
            exif_day = _random_day(rng, 2013, 2026)
            name_day = _shifted_day(exif_day, rng)      # 名字里的日期是"错的"
            name = f"PXL_{name_day.replace('-', '')}_{seq:04d}.jpg"
            rel = f"{legacy}/{name}"
            add(root, rel, "move",
                expected_target(exif_day, LEGACY[legacy], name),
                exif=exif_day, trailer=f"case1-{seq:05d}".encode())
            total += 1

    # ---- 2. 60 张：没有 EXIF，只有相机文件名里的日期
    for _ in range(60):
        seq += 1
        day = _random_day(rng, 2015, 2025)
        name = f"IMG_{day.replace('-', '')}_{seq:04d}.jpg"
        rel = f"其他/{name}"
        add(root, rel, "move", expected_target(day, LEGACY["其他"], name),
            trailer=f"case2-{seq:05d}".encode())
        total += 1

    # ---- 3. 30 张：微信导出，日期+时分秒连成 14 位（真实形态）
    for _ in range(30):
        seq += 1
        day = _random_day(rng, 2018, 2024)
        clock = f"{rng.randint(0, 23):02d}{rng.randint(0, 59):02d}{rng.randint(0, 59):02d}"
        name = f"微信图片_{day.replace('-', '')}{clock}.jpg"
        rel = f"其他/{name}"
        add(root, rel, "move", expected_target(day, LEGACY["其他"], name),
            trailer=f"case3-{seq:05d}".encode())
        total += 1

    # ---- 3b. 10 张：mmexport + 秒级时间戳，只能从时间戳反推日期
    for _ in range(10):
        seq += 1
        day = _random_day(rng, 2017, 2023)
        epoch = _epoch_of(day, rng)
        name = f"mmexport{epoch}.jpg"
        rel = f"其他/{name}"
        add(root, rel, "move", expected_target(day, LEGACY["其他"], name),
            trailer=f"case3b-{seq:05d}".encode())
        total += 1

    # ---- 4. 30 张：既无 EXIF 也无日期 —— 必须原地留着，交给人
    for _ in range(30):
        seq += 1
        name = f"IMG_{seq:04d}.jpg"
        rel = f"无日期/{name}"
        add(root, rel, "stay", rel, trailer=f"case4-{seq:05d}".encode())
        total += 1

    # ---- 5. 40 张：躺在错误年份目录里（2026 里其实是 2018–2021 拍的）
    for _ in range(40):
        seq += 1
        day = _random_day(rng, 2018, 2021)
        name = f"PXL_{day.replace('-', '')}_{seq:04d}.jpg"
        rel = f"2026/{day[:7]}/01_风景/{name}"
        add(root, rel, "move", expected_target(day, "01_风景", name),
            exif=day, trailer=f"case5-{seq:05d}".encode())
        total += 1

    # ---- 6. 10 张：云端合并出来的 (1) 重复批次目录
    for _ in range(10):
        seq += 1
        day = f"2018-07-{rng.randint(1, 28):02d}"
        name = f"batch_{seq:03d}.jpg"
        rel = f"2019/2018-07(1)/01_风景/{name}"
        add(root, rel, "move", expected_target(day, "01_风景", name),
            exif=day, trailer=f"case6-{seq:05d}".encode())
        total += 1

    # ---- 7. 事件目录：跨两天（含 2 张拍在别的月份，仍不许拆）
    event_a = "2019/2019-06-12_至_2019-06-13_西藏行"
    for index in range(60):
        seq += 1
        day = rng.choice(["2019-06-12", "2019-06-13"])
        if index < 2:
            day = "2019-07-01"          # 事件里混进来的、EXIF 落在 7 月的照片
        name = f"xizang_{index:03d}.jpg"
        rel = f"{event_a}/{name}"
        add(root, rel, "stay", rel, exif=day, trailer=f"case7-{seq:05d}".encode())
        total += 1

    # ---- 8. 事件目录：跨月（4-28 ~ 5-03），必须整体保留
    event_b = "2020/2020-04-28_至_2020-05-03_五一"
    for index in range(60):
        seq += 1
        day = rng.choice(["2020-04-28", "2020-04-30", "2020-05-01", "2020-05-03"])
        name = f"may_{index:03d}.jpg"
        rel = f"{event_b}/{name}"
        add(root, rel, "stay", rel, exif=day, trailer=f"case8-{seq:05d}".encode())
        total += 1

    # ---- 9. 15 个视频：10 个有创建时间（UTC），5 个只有文件名
    for index in range(10):
        seq += 1
        local_day = _random_day(rng, 2017, 2024)
        # creation_time 用 UTC 表达，探测端会 +8 换算成本地日期
        utc_day = _minus_one_day(local_day) if index % 5 == 0 else local_day
        rel = f"视频/VID_{local_day.replace('-', '')}_{seq:04d}.mp4"
        write_video(root, rel, f"{utc_day}T16:30:00.000000Z")
        fixture.append({
            "src": rel, "kind": "move",
            "target": expected_target(local_day, LEGACY["视频"], os.path.basename(rel)),
        })
        total += 1
    for _ in range(5):
        seq += 1
        day = _random_day(rng, 2016, 2023)
        rel = f"视频/VID_{day.replace('-', '')}_{seq:04d}.MOV"
        write_video(root, rel, None)
        fixture.append({
            "src": rel, "kind": "move",
            "target": expected_target(day, LEGACY["视频"], os.path.basename(rel)),
        })
        total += 1

    # ---- 10. 10 个零字节坏文件：EXIF 探不出来，只能靠文件名
    for _ in range(10):
        seq += 1
        day = _random_day(rng, 2014, 2025)
        name = f"坏文件_{day.replace('-', '')}.jpg"
        rel = f"其他/{name}"
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        open(full, "wb").close()
        fixture.append({"src": rel, "kind": "move",
                        "target": expected_target(day, LEGACY["其他"], name)})
        total += 1

    # ---- 11. 6 个带空格/CJK 的文件名
    weird = [
        ("相册 2020-07-15 海边 1.jpg", "2020-07-15"),
        ("相册 2020-07-15 海边 2.jpg", "2020-07-15"),
        ("截图 2021-02-03 上午.png", "2021-02-03"),
        ("家庭 2022-12-25 圣诞.jpeg", "2022-12-25"),
        (" 前后空格 2023-03-08.jpg", "2023-03-08"),
        ("人物 2024-06-01 毕业.jpg", "2024-06-01"),
    ]
    for name, day in weird:
        seq += 1
        rel = f"人物/{name}"
        add(root, rel, "move", expected_target(day, "02_人物", name),
            trailer=f"case11-{seq:05d}".encode())
        total += 1

    # ---- 12. 真重复 + 假重复
    dup = BASE_JPEG + b"identical-duplicate-content"
    for sub in ("a", "b"):
        rel = f"无日期/{sub}/dup_photo.jpg"
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(dup)
        fixture.append({"src": rel, "kind": "stay", "target": rel})
        total += 1
    # 同名、同大小、不同内容：不能判成重复
    for sub, tail in (("c", b"AAA"), ("d", b"BBB")):
        rel = f"无日期/{sub}/twin.jpg"
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(BASE_JPEG + b"twin-" + tail)
        fixture.append({"src": rel, "kind": "stay", "target": rel})
        total += 1

    fixture.sort(key=lambda item: item["src"])
    fixture_path = root + ".fixture.json"
    with open(fixture_path, "w", encoding="utf-8") as handle:
        json.dump({"root": root, "files": fixture}, handle, ensure_ascii=False, indent=1)

    moves = sum(1 for item in fixture if item["kind"] == "move")
    print(f"已生成 {total} 个文件（应搬迁 {moves}，应原地 {total - moves}）")
    print(f"期望清单 -> {fixture_path}")
    return 0


def _random_day(rng: random.Random, first_year: int, last_year: int) -> str:
    year = rng.randint(first_year, last_year)
    month = rng.randint(1, 12)
    day = rng.randint(1, 28)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _shifted_day(day: str, rng: random.Random) -> str:
    """给同一个文件造一个"名字里写着、但其实是错的"日期。"""
    year = int(day[:4])
    wrong_year = rng.choice([year - 1, year + 1, year + 2])
    wrong_year = min(max(wrong_year, 2013), 2026)
    return f"{wrong_year:04d}-{day[5:]}"


def _epoch_of(day: str, rng: random.Random) -> int:
    """给某一天造一个秒级时间戳（和磁盘时区无关：直接用本地时间构造）。"""
    import datetime as dt
    moment = dt.datetime(int(day[:4]), int(day[5:7]), int(day[8:10]),
                         rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59))
    return int(moment.timestamp())


def _minus_one_day(day: str) -> str:
    import datetime as dt
    moment = dt.date.fromisoformat(day) - dt.timedelta(days=1)
    return moment.isoformat()


if __name__ == "__main__":
    raise SystemExit(main())
