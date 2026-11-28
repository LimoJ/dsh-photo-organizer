"""核心规则测试：不依赖网络、不依赖 EXIF，用文件名驱动。"""

from __future__ import annotations

import os
import tempfile
import unittest

from photo_organizer import apply as ap
from photo_organizer import dedupe as dd
from photo_organizer import manifest as mf
from photo_organizer import plan as pl
from photo_organizer import rules
from photo_organizer import verify as vf


class TargetPathTest(unittest.TestCase):
    def test_month_and_category(self):
        self.assertEqual(
            rules.target_path("2021-07-14", "a.jpg", "01_风景"),
            "2021/2021-07/01_风景/a.jpg",
        )

    def test_event_beats_month(self):
        events = [rules.Event("2018-06-12", "西藏行", "2018-06-13")]
        self.assertEqual(
            rules.target_path("2018-06-12", "a.jpg", "10_其他待分类", events),
            "2018/2018-06-12_至_2018-06-13_西藏行/a.jpg",
        )

    def test_single_day_event(self):
        events = [rules.Event("2024-07-28", "婚纱照")]
        self.assertEqual(
            rules.target_path("2024-07-28", "a.jpg", "02_人物", events),
            "2024/2024-07-28_婚纱照/a.jpg",
        )

    def test_undated_keeps_year_hint(self):
        self.assertEqual(
            rules.target_path(None, "a.jpg", "10_其他待分类", pending_year="2019"),
            "2019/待确认事件/a.jpg",
        )
        self.assertEqual(rules.target_path(None, "a.jpg", "10_其他待分类"),
                         "无日期/a.jpg")


class FilenameDateTest(unittest.TestCase):
    def test_img_pattern(self):
        self.assertEqual(rules.date_from_name("IMG_20190714_201509.jpg"), "2019-07-14")

    def test_spaced_pattern(self):
        self.assertEqual(rules.date_from_name("2016-03-17 163517.jpg"), "2016-03-17")

    def test_epoch_stem(self):
        self.assertEqual(rules.date_from_name("mmexport1391093524103.jpg")[:7], "2014-01")

    def test_rejects_implausible(self):
        self.assertIsNone(rules.date_from_name("550e8400-e29b-41d4.jpg"))
        self.assertIsNone(rules.date_from_name("429.MP4"))

    def test_invalid_exif(self):
        self.assertIsNone(rules.normalise_exif("0000:00:00 00:00:00"))
        self.assertEqual(rules.normalise_exif("2021:07:14 19:26:00"), "2021-07-14")


class CategoryTest(unittest.TestCase):
    def test_legacy_dir(self):
        self.assertEqual(rules.category_for(["人物", "日常人像"]), "02_人物")
        self.assertEqual(rules.category_for(["风景", "夜景"]), "01_风景")

    def test_numbered_dir_wins(self):
        self.assertEqual(rules.category_for(["2019", "2019-09", "04_动物"]), "04_动物")

    def test_default(self):
        self.assertEqual(rules.category_for([]), rules.DEFAULT_CATEGORY)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self._make("2026/2026-11/01_风景/IMG_20180613_120000.jpg")   # 放错年份
        self._make("2022/2022-03/02_人物/IMG_20220305_090000.jpg")   # 月份错
        self._make("2022/2022-05/02_人物/IMG_20220503_090000.jpg")   # 正确
        self._make("2022/2022-05-03_至_2022-05-04_珠海/a.jpg")       # 事件内部
        self._make("2019/待确认事件/unknown.jpg")                    # 无日期

    def tearDown(self):
        self.tmp.cleanup()

    def _make(self, rel: str, content: bytes = b"x" * 64) -> None:
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(content)

    def test_plan_actions(self):
        entries = mf.scan(self.root)
        rows = {row.source: row for row in pl.build(self.root, entries)}

        self.assertEqual(rows["2026/2026-11/01_风景/IMG_20180613_120000.jpg"].action, "move")
        self.assertTrue(rows["2026/2026-11/01_风景/IMG_20180613_120000.jpg"]
                        .target.startswith("2018/2018-06/01_风景/"))

        self.assertEqual(rows["2022/2022-03/02_人物/IMG_20220305_090000.jpg"].action, "keep")

        self.assertEqual(rows["2022/2022-05-03_至_2022-05-04_珠海/a.jpg"].action, "keep")
        self.assertEqual(rows["2019/待确认事件/unknown.jpg"].action, "keep")


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_move_and_no_leftover(self):
        rel = "2026/2026-11/10_其他待分类/IMG_20180613_120000.jpg"
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(b"data" * 100)

        rows = [pl.PlanRow(rel, "2018/2018-06/10_其他待分类/IMG_20180613_120000.jpg",
                           "2018-06-13", "filename", "move", "10_其他待分类")]
        result = ap.apply(self.root, rows, log_path=os.path.join(self.root, "map"))

        self.assertEqual(result.moved, 1)
        self.assertEqual(result.conflict, 0)
        self.assertFalse(os.path.exists(full))
        moved = os.path.join(self.root, rows[0].target)
        self.assertTrue(os.path.exists(moved))
        self.assertEqual(os.path.getsize(moved), 400)

    def test_rollback(self):
        rel = "2026/2026-11/10_其他待分类/a.jpg"
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(b"z" * 32)

        rows = [pl.PlanRow(rel, "2018/2018-06/10_其他待分类/a.jpg", "2018-06-13",
                           "filename", "move", "10_其他待分类")]
        map_path = os.path.join(self.root, "map.tsv")
        ap.apply(self.root, rows, log_path=map_path)
        restored = ap.rollback(self.root, map_path + ".rev")

        self.assertEqual(restored, 1)
        self.assertTrue(os.path.exists(full))


class VerifyTest(unittest.TestCase):
    def test_structure_issues(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "人物"))
            os.makedirs(os.path.join(root, "2019", "2019-05(1)"))
            os.makedirs(os.path.join(root, "2019", "2019-05_哈尔滨日常"))
            open(os.path.join(root, "loose.jpg"), "wb").close()

            kinds = {issue.kind for issue in rules.inspect_structure(root)}
            self.assertIn("非法一级目录", kinds)
            self.assertIn("重复批次目录", kinds)
            self.assertIn("月份+主题目录", kinds)
            self.assertIn("散落文件", kinds)

    def test_loss_detection(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "2019", "2019-05", "a.jpg")
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as handle:
                handle.write(b"x" * 10)
            before = mf.scan(root)
            os.remove(path)
            report = vf.check(root, before)
            self.assertFalse(report.ok)
            self.assertTrue(report.lost)


class DedupeTest(unittest.TestCase):
    def test_fingerprint_groups_identical_only(self):
        with tempfile.TemporaryDirectory() as root:
            for rel, content in [
                ("2019/2019-05/01_风景/a.jpg", b"A" * 500),
                ("2020/2020-05/01_风景/a.jpg", b"A" * 500),
                ("2020/2020-06/01_风景/a.jpg", b"B" * 500),   # 同名同大小但内容不同
            ]:
                full = os.path.join(root, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "wb") as handle:
                    handle.write(content)

            entries = mf.scan(root)
            duplicates = dd.find(root, entries)
            drops = {item.drop for item in duplicates}
            self.assertEqual(len(duplicates), 1)
            self.assertNotIn("2020/2020-06/01_风景/a.jpg", drops)


if __name__ == "__main__":
    unittest.main()
