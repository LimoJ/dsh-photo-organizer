"""核心规则测试：不依赖网络、不依赖 EXIF，用文件名驱动。"""

from __future__ import annotations

import os
import tempfile
import unittest

from photo_organizer import apply as ap
from photo_organizer import backend as bk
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
            for rel in ("人物/a.jpg", "2019/2019-05(1)/b.jpg",
                        "2019/2019-05_哈尔滨日常/c.jpg"):
                full = os.path.join(root, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                open(full, "wb").close()
            open(os.path.join(root, "loose.jpg"), "wb").close()

            kinds = {issue.kind for issue in rules.inspect_structure(root)}
            self.assertIn("非法一级目录", kinds)
            self.assertIn("重复批次目录", kinds)
            self.assertIn("月份+主题目录", kinds)
            self.assertIn("散落文件", kinds)

    def test_empty_dirs_are_not_issues(self):
        """搬空的旧目录不承载内容，不该让整理完的库永远"结构不合规"。"""
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "人物"))
            os.makedirs(os.path.join(root, "2019", "2019-05(1)"))
            os.makedirs(os.path.join(root, "2020", "2020-03", "01_风景"))
            self.assertEqual(rules.inspect_structure(root), [])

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



class MessyFilenameTest(unittest.TestCase):
    """真实备份目录里出现过的形态——每一条都曾经让文件被判成"无日期"。"""

    def test_millisecond_epoch_embedded(self):
        for name, day in [
            ("wx_camera_1594468683225.jpg", "2020-07-11"),
            ("microMsg.1620531954888.jpg", "2021-05-09"),
            ("image_editor_1669100424955.jpg", "2022-11-22"),
            ("mmexport9ab9347afd5fef5fa54d13da9ed1e36d_1620400426290.jpeg", "2021-05-07"),
        ]:
            self.assertEqual(rules.date_from_name(name), day, name)

    def test_wechat_date_with_clock(self):
        self.assertEqual(rules.date_from_name("微信图片_20220305123456.jpg"), "2022-03-05")

    def test_hash_is_not_a_date(self):
        self.assertIsNone(rules.date_from_name("f15e348c13a34f3fa4ac34ad0f482ea6.jpg"))
        self.assertIsNone(rules.date_from_name("qqshare_thm.jpg"))

    def test_clock_out_of_range_is_rejected(self):
        # 后面 6 位不是合法时分秒，就不能当日期
        self.assertIsNone(rules.date_from_name("微信图片_20220305999999.jpg"))


class JunkTest(unittest.TestCase):
    """cache/ 与点开头的隐藏文件不参与整理，也不算结构问题。"""

    def test_scan_skips_cache_and_hidden(self):
        with tempfile.TemporaryDirectory() as root:
            for rel in ("cache/latest/IMG_20220512_211710.thumbnail",
                        ".hidden", ".inside", ".camera.jpg.bgm",
                        "IMG_20220512_211710.jpg"):
                full = os.path.join(root, rel)
                os.makedirs(os.path.dirname(full) or root, exist_ok=True)
                open(full, "wb").close()
            paths = {entry.path for entry in mf.scan(root)}
            self.assertEqual(paths, {"IMG_20220512_211710.jpg"})

    def test_lint_ignores_hidden_and_junk_dirs(self):
        with tempfile.TemporaryDirectory() as root:
            open(os.path.join(root, ".hidden"), "wb").close()
            os.makedirs(os.path.join(root, "cache"))
            open(os.path.join(root, "cache", "x.thumbnail"), "wb").close()
            self.assertEqual(rules.inspect_structure(root), [])


class BackendProbeTest(unittest.TestCase):
    def test_rename_probe_on_local_disk(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIs(bk.rename_probe(root), True)
            # 探测用的临时目录必须清理干净，不能污染照片库
            self.assertFalse(os.path.exists(os.path.join(root, "_归档清单")))

    def test_unknown_filesystem_uses_measured_behaviour(self):
        with tempfile.TemporaryDirectory() as root:
            bus = bk.detect(root, mounts=[(root, "trimafs", "/dev/x")])
            self.assertEqual(bus.name, bk.LOCAL)
            self.assertEqual(bus.reason, "改名探测")

    def test_probe_disabled_falls_back_to_network(self):
        with tempfile.TemporaryDirectory() as root:
            bus = bk.detect(root, mounts=[(root, "trimafs", "/dev/x")], probe=False)
            self.assertEqual(bus.name, bk.NETWORK)


class BackendClassifyTest(unittest.TestCase):
    """挂载类型 → 搬运方式。判错的代价不对称：把网络盘当成原子的会留下重复文件。"""

    def test_network_fstypes(self):
        for fstype in ("fuse.rclone", "fuse.sshfs", "nfs", "nfs4", "cifs", "smb3", "davfs2", "9p"):
            self.assertEqual(bk.classify(fstype), bk.NETWORK, fstype)

    def test_local_fstypes(self):
        for fstype in ("ext4", "xfs", "btrfs", "zfs", "vfat", "exfat", "fuseblk", "overlay", "apfs"):
            self.assertEqual(bk.classify(fstype), bk.LOCAL, fstype)

    def test_unknown_is_network(self):
        for fstype in ("", "fuse", "fuse.weirdthing", "somefuturefs"):
            self.assertEqual(bk.classify(fstype), bk.NETWORK, fstype)

    def test_probe_batch_favours_local(self):
        local = bk.Transport(bk.LOCAL, "ext4", "/vol1")
        network = bk.Transport(bk.NETWORK, "fuse.rclone", "/vol02/x")
        self.assertGreater(local.probe_batch()[0], network.probe_batch()[0])
        self.assertFalse(local.staged)
        self.assertTrue(network.staged)


class MountInfoTest(unittest.TestCase):
    def test_parse_and_unescape(self):
        text = (
            "36 35 98:0 / / rw,noatime - ext4 /dev/root rw\n"
            "77 36 0:50 / /vol02/1000-1-1d918ad2 rw,nosuid - fuse.rclone /dev/fuse rw\n"
            "88 36 0:51 / /vol00/GLOWAY\\040DISK rw,relatime - fuseblk /dev/sdd2 rw\n"
        )
        mounts = bk.read_mounts(text)
        self.assertEqual(mounts[0], ("/", "ext4", "/dev/root"))
        self.assertEqual(mounts[1][1], "fuse.rclone")
        self.assertEqual(mounts[2][0], "/vol00/GLOWAY DISK")
        self.assertEqual(bk.classify(mounts[2][1]), bk.LOCAL)

    def test_longest_mountpoint_wins(self):
        with tempfile.TemporaryDirectory() as root:
            mounts = [
                ("/", "ext4", "/dev/root"),
                (root, "fuse.rclone", "/dev/fuse"),
                (os.path.dirname(root), "ext4", "/dev/sdb1"),
            ]
            bus = bk.detect(root, mounts=mounts)
            self.assertEqual(bus.name, bk.NETWORK)
            self.assertEqual(bus.fstype, "fuse.rclone")

    def test_override_beats_detection(self):
        bus = bk.detect("/vol02/1000-1-1d918ad2", "local")
        self.assertEqual(bus.name, bk.LOCAL)
        self.assertFalse(bus.staged)


class LocalApplyTest(unittest.TestCase):
    """本地盘：一步原子改名，不留 stage_* 中间文件。"""

    def _library(self, root):
        for rel in ("photos/IMG_20190101_101010.jpg", "photos/IMG_20190202_202020.jpg"):
            full = os.path.join(root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as handle:
                handle.write(b"jpeg" * 100)

    def _rows(self):
        return [
            pl.PlanRow("photos/IMG_20190101_101010.jpg", "2019/2019-01/01_风景/a.jpg",
                       "2019-01-01", "filename", "move", "01_风景"),
            pl.PlanRow("photos/IMG_20190202_202020.jpg", "2019/2019-02/01_风景/b.jpg",
                       "2019-02-02", "filename", "move", "01_风景"),
        ]

    def test_single_step_move(self):
        with tempfile.TemporaryDirectory() as root:
            self._library(root)
            before = mf.scan(root)
            plan = os.path.join(tempfile.mkdtemp(), "plan.tsv")   # 别放进库里污染统计
            result = ap.apply(root, self._rows(), log_path=plan, transport="local")

            self.assertEqual(result.moved, 2)
            self.assertEqual(result.conflict, 0)
            self.assertEqual(result.failed, 0)
            self.assertTrue(os.path.exists(os.path.join(root, "2019/2019-01/01_风景/a.jpg")))
            self.assertFalse(os.path.exists(os.path.join(root, "photos/IMG_20190101_101010.jpg")))

            leftovers = [name for _dirpath, _dirs, names in os.walk(root)
                         for name in names if name.startswith("stage_")]
            self.assertEqual(leftovers, [], "本地盘不该产生两步移动的中间文件")

            after = mf.scan(root)
            self.assertEqual(len(after), len(before))
            self.assertEqual(sum(e.size for e in after), sum(e.size for e in before))

    def test_network_transport_still_works_locally(self):
        """强制 network 时两步移动在本地文件系统上也要能跑通（回归保护）。"""
        with tempfile.TemporaryDirectory() as root:
            self._library(root)
            result = ap.apply(root, self._rows(), transport="network")
            self.assertEqual(result.moved, 2)
            self.assertEqual(result.conflict, 0)

    def test_collision_keeps_both(self):
        with tempfile.TemporaryDirectory() as root:
            self._library(root)
            existing = os.path.join(root, "2019/2019-01/01_风景/a.jpg")
            os.makedirs(os.path.dirname(existing), exist_ok=True)
            with open(existing, "wb") as handle:
                handle.write(b"older")

            result = ap.apply(root, self._rows()[:1], transport="local")
            self.assertEqual(result.moved, 1)
            self.assertTrue(os.path.exists(existing))
            self.assertTrue(os.path.exists(os.path.join(root, "2019/2019-01/01_风景/a_dup2.jpg")))

    def test_review_rows_land_in_the_undated_bucket(self):
        """算不出日期的文件要归档到 无日期/，不能原地留在库根目录。"""
        with tempfile.TemporaryDirectory() as root:
            self._library(root)
            rows = [pl.PlanRow("photos/IMG_20190101_101010.jpg", "无日期/IMG_20190101_101010.jpg",
                               "", "none", "review", "10_其他待分类")]
            result = ap.apply(root, rows, transport="local")
            self.assertEqual(result.moved, 1)
            self.assertEqual(result.reviewed, 1)
            self.assertTrue(os.path.exists(os.path.join(root, "无日期/IMG_20190101_101010.jpg")))

    def test_maps_accumulate_across_batches(self):
        """分批 apply 后要能一次回滚全部批次，映射不能被后一批覆盖。"""
        with tempfile.TemporaryDirectory() as root:
            self._library(root)
            plan = os.path.join(tempfile.mkdtemp(), "batch.map")
            ap.apply(root, self._rows()[:1], log_path=plan, transport="local")
            ap.apply(root, self._rows()[1:], log_path=plan, transport="local")
            self.assertEqual(len(ap._read_pairs(plan)), 2)
            restored = ap.rollback(root, plan + ".rev", transport="local")
            self.assertEqual(restored, 2)
            self.assertTrue(os.path.exists(os.path.join(root, "photos/IMG_20190101_101010.jpg")))
            self.assertTrue(os.path.exists(os.path.join(root, "photos/IMG_20190202_202020.jpg")))

    def test_rollback_restores_original_paths(self):
        with tempfile.TemporaryDirectory() as root:
            self._library(root)
            plan = os.path.join(root, "apply.map")
            ap.apply(root, self._rows(), log_path=plan, transport="local")

            restored = ap.rollback(root, plan + ".rev", transport="local")
            self.assertEqual(restored, 2)
            self.assertTrue(os.path.exists(os.path.join(root, "photos/IMG_20190101_101010.jpg")))


if __name__ == "__main__":
    unittest.main()
