"""命令行入口。"""

from __future__ import annotations

import argparse
import os
import sys

from . import apply as ap
from . import backend as bk
from . import dedupe as dd
from . import manifest as mf
from . import plan as pl
from . import rules
from . import verify as vf

ARCHIVE = "_归档清单"
MANIFEST_NAME = "photo-manifest.tsv"
PLAN_NAME = "photo-plan.tsv"
MAP_NAME = "apply.map"


def _default(root: str, name: str) -> str:
    """默认把产物放进照片库的 _归档清单，而不是当前工作目录。"""
    folder = os.path.join(root, ARCHIVE)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, name)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        parser.error(f"照片库目录不存在: {root}")

    transport = bk.detect(root, getattr(args, "transport", None))
    handler = {
        "scan": _cmd_scan,
        "plan": _cmd_plan,
        "apply": _cmd_apply,
        "verify": _cmd_verify,
        "dedupe": _cmd_dedupe,
        "lint": _cmd_lint,
        "rollback": _cmd_rollback,
    }[args.command]
    if args.command != "lint":
        print(f"存储后端: {transport.describe()}")
    return handler(args, root, transport)


def _add_transport(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--transport", choices=bk.OVERRIDE_VALUES, default="auto",
        help="搬运方式：auto 按挂载类型自动判断（默认），也可强制 local / network",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photo-organizer",
        description="按「年份 → 事件 → 月份 → 分类」整理照片库，带计划、清单与回滚。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="扫描并写出清单")
    scan.add_argument("root")
    scan.add_argument("-o", "--out")
    _add_transport(scan)

    plan = sub.add_parser("plan", help="生成搬迁计划（只读，不动文件）")
    plan.add_argument("root")
    plan.add_argument("-m", "--manifest")
    plan.add_argument("-o", "--out")
    plan.add_argument("-e", "--events", help="事件定义文件：每行 起 止 名称")
    plan.add_argument("--trust-mtime", action="store_true",
                      help="允许用文件修改时间兜底（默认关闭：实测多为上传时间）")
    plan.add_argument("--candidates", action="store_true", help="额外输出事件候选簇")
    _add_transport(plan)

    ap_cmd = sub.add_parser("apply", help="执行搬迁")
    ap_cmd.add_argument("root")
    ap_cmd.add_argument("-p", "--plan")
    ap_cmd.add_argument("--dry-run", action="store_true")
    ap_cmd.add_argument("--batch", type=int, help="只处理前 N 条")
    ap_cmd.add_argument("--map", help="写出正反映射的位置（默认 _归档清单/apply.map）")
    ap_cmd.add_argument("--prune-empty", action="store_true",
                        help="顺手删掉被搬空的旧目录（人物/、其他/ 这类脚手架）")
    _add_transport(ap_cmd)

    verify = sub.add_parser("verify", help="核对内容守恒与结构合规")
    verify.add_argument("root")
    verify.add_argument("-m", "--manifest")

    dedupe = sub.add_parser("dedupe", help="识别并隔离重复文件")
    dedupe.add_argument("root")
    dedupe.add_argument("-m", "--manifest")
    dedupe.add_argument("--apply", action="store_true")
    _add_transport(dedupe)

    lint = sub.add_parser("lint", help="只检查目录结构")
    lint.add_argument("root")

    rollback = sub.add_parser("rollback", help="按映射回滚")
    rollback.add_argument("root")
    rollback.add_argument("--map", required=True)
    _add_transport(rollback)
    return parser


def _cmd_scan(args, root: str, transport: bk.Transport) -> int:
    out = args.out or _default(root, MANIFEST_NAME)
    entries = mf.scan(root)
    mf.write(entries, out)
    print(f"已扫描 {len(entries)} 个文件 -> {out}")
    return 0


def _cmd_plan(args, root: str, transport: bk.Transport) -> int:
    manifest_path = args.manifest or _default(root, MANIFEST_NAME)
    entries = mf.read(manifest_path) if os.path.exists(manifest_path) else mf.scan(root)
    if entries and _stale(root, entries):
        print(f"清单 {manifest_path} 与磁盘不符（多半是 apply 之前的旧快照），重新扫描")
        entries = mf.scan(root)
    events = rules.load_events(args.events) if args.events else []
    rows = pl.build(root, entries, events, trust_mtime=args.trust_mtime, transport=transport)
    out = args.out or _default(root, PLAN_NAME)
    pl.write(rows, out)

    counts = pl.summary(rows)
    print(f"计划已写出 -> {out}")
    print(f"  搬迁 {counts.get('move', 0)} | 保持 {counts.get('keep', 0)} | 待人工 {counts.get('review', 0)}")

    if args.candidates:
        candidates = pl.event_candidates(rows)
        print(f"\n事件候选 {len(candidates)} 个（需要人工命名后写入 -e 事件文件）:")
        for start, end, count in candidates:
            print(f"  {start} ~ {end}  {count:4d} 张")
    return 0


def _stale(root: str, entries: list[mf.Entry], sample: int = 40) -> bool:
    """抽样确认清单还对应磁盘现状。

    ``_归档清单/photo-manifest.tsv`` 同时充当 verify 的「搬迁前快照」，apply 之后它必然
    与磁盘不符。plan 若照它算，会生成一堆源路径已经不存在的搬迁项——所以先抽样验证。
    """
    picks = entries[:: max(1, len(entries) // sample)][:sample]
    missing = sum(1 for entry in picks if not os.path.lexists(os.path.join(root, entry.path)))
    return missing * 2 > len(picks)


def _cmd_apply(args, root: str, transport: bk.Transport) -> int:
    plan_path = args.plan or _default(root, PLAN_NAME)
    if not os.path.exists(plan_path):
        print(f"找不到计划 {plan_path}，先运行 plan 生成并审阅", file=sys.stderr)
        return 2
    rows = pl.read(plan_path)
    map_path = args.map or _default(root, MAP_NAME)
    result = ap.apply(root, rows, dry_run=args.dry_run, batch=args.batch,
                      log_path=map_path, transport=transport,
                      prune_empty=args.prune_empty)
    prefix = "[试运行] " if args.dry_run else ""
    print(f"{prefix}搬迁 {result.moved} | 清理源副本 {result.cleaned} | "
          f"跳过 {result.skipped} | 冲突 {result.conflict} | 失败 {result.failed}")
    if result.reviewed:
        print(f"其中无日期、按约定归档到 {rules.DATING_DIR}/ 的 {result.reviewed} 个")
    if result.pruned:
        print(f"删除被搬空的目录 {result.pruned} 个")
    for line in result.details[:20]:
        print("  " + line)
    if not args.dry_run:
        print(f"映射已写出 -> {map_path} / {map_path}.rev")
    return 0 if result.conflict == 0 and result.failed == 0 else 1


def _cmd_verify(args, root: str, transport: bk.Transport) -> int:
    manifest_path = args.manifest or _default(root, MANIFEST_NAME)
    if not os.path.exists(manifest_path):
        print(f"找不到清单 {manifest_path}，先用 scan 生成", file=sys.stderr)
        return 2
    before = mf.read(manifest_path)
    report = vf.check(root, before)
    print(vf.render(report))
    return 0 if report.ok else 1


def _cmd_dedupe(args, root: str, transport: bk.Transport) -> int:
    manifest_path = args.manifest or _default(root, MANIFEST_NAME)
    entries = mf.read(manifest_path) if os.path.exists(manifest_path) else mf.scan(root)
    duplicates = dd.find(root, entries)
    total = sum(item.size for item in duplicates)
    print(f"重复文件 {len(duplicates)} 个，可释放 {total / 1e9:.2f} GB")
    for item in duplicates[:15]:
        print(f"  移走 {item.drop}    (保留 {item.keep})")
    if args.apply:
        moved = dd.apply(root, duplicates, transport=transport)
        print(f"已隔离 {moved} 个到 _待整理/{rules.DUP_DIR}/")
    else:
        print("（未执行；加 --apply 隔离到 _待整理/重复待删/）")
    return 0


def _cmd_lint(args, root: str, transport: bk.Transport | None = None) -> int:
    issues = rules.inspect_structure(root)
    print(f"结构问题 {len(issues)} 处")
    for issue in issues[:40]:
        print(f"  ! [{issue.kind}] {issue.path} — {issue.detail}")
    return 0 if not issues else 1


def _cmd_rollback(args, root: str, transport: bk.Transport) -> int:
    rev_path = args.map if args.map.endswith(".rev") else args.map + ".rev"
    if not os.path.exists(rev_path):
        print(f"找不到反向映射 {rev_path}（apply 时用 --map 指定的位置）", file=sys.stderr)
        return 2
    restored = ap.rollback(root, rev_path, transport=transport)
    print(f"已回滚 {restored} 个文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
