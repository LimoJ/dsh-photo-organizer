#!/usr/bin/env python3
"""端到端压力测试：拿 make_fake_library.py 造出来的库走完整流程并逐条断言。

    python3 scripts/make_fake_library.py /tmp/fake-lib
    python3 scripts/stress_test.py /tmp/fake-lib

断言的六件事：

1. **内容守恒**：``(字节数, 相对路径)`` 集合在搬迁前后必须完全一致（多一个少一个都不行）。
2. **落点正确**：每个文件都在 fixture 里声明的路径上——而那份期望是按规则文档独立算的，
   不调用 photo_organizer.rules，所以能真的抓出规则实现的偏差。
3. **结构合规**：``verify`` 与 ``lint`` 都必须是 0 问题。
4. **没有中间文件**：本地盘一次原子改名，不该留下 ``stage_*``；也不该出现 ``_dup2`` 这种
   撞名改名（撞名说明日期/分类算错了）。
5. **回滚可逆**：``rollback`` 后每个文件的相对路径必须回到原样。
6. **去重只隔离不删除**：真重复隔离 1 个，同名同大小但内容不同的那一对必须都留着。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE = "_归档清单"
FAILURES: list[str] = []


def run(argv: list[str]) -> tuple[int, str, float]:
    started = time.time()
    env = dict(os.environ)
    env["PYTHONPATH"] = HERE + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run([sys.executable, "-m", "photo_organizer", *argv],
                          cwd=HERE, capture_output=True, text=True, env=env)
    elapsed = time.time() - started
    return proc.returncode, (proc.stdout + proc.stderr).strip(), elapsed


def check(condition: bool, message: str) -> None:
    if not condition:
        FAILURES.append(message)


def multiset(items: list[tuple[int, str]]) -> dict[tuple[int, str], int]:
    counts: dict[tuple[int, str], int] = {}
    for size, rel in items:
        key = (size, os.path.basename(rel))
        counts[key] = counts.get(key, 0) + 1
    return counts


def snapshot(root: str) -> list[tuple[int, str]]:
    """``(字节数, 相对路径)`` 全集，忽略产线产物目录。"""
    items: list[tuple[int, str]] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if rel.startswith(ARCHIVE + os.sep):
                continue
            items.append((os.path.getsize(full), rel))
    return sorted(items)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    root = os.path.abspath(argv[0])
    fixture_path = root + ".fixture.json"
    if not os.path.exists(fixture_path):
        print(f"找不到 {fixture_path}，先跑 make_fake_library.py", file=sys.stderr)
        return 2

    fixture = json.load(open(fixture_path, encoding="utf-8"))["files"]
    before = snapshot(root)
    print(f"库: {root}")
    print(f"文件 {len(before)} 个，期望搬迁 {sum(1 for f in fixture if f['kind'] == 'move')} 个\n")

    timings: list[tuple[str, float]] = []

    code, out, spent = run(["scan", root])
    timings.append(("scan", spent))
    check(code == 0, f"scan 退出码 {code}")
    print(out)

    code, out, spent = run(["plan", root])
    timings.append(("plan", spent))
    check(code == 0, f"plan 退出码 {code}")
    print(out)

    code, out, spent = run(["apply", root, "--prune-empty"])
    timings.append(("apply", spent))
    check(code == 0, f"apply 退出码 {code}")
    print(out)

    code, out, spent = run(["verify", root])
    timings.append(("verify", spent))
    print(out)
    check(code == 0, "verify 未通过（内容守恒或结构合规）")

    code, out, spent = run(["lint", root])
    timings.append(("lint", spent))
    print(out)
    check(code == 0, "lint 报告了结构问题")

    # ---- 1. 落点逐条核对
    missing = []
    relocated_wrong = []
    for item in fixture:
        src = os.path.join(root, item["src"])
        target = os.path.join(root, item["target"])
        if item["kind"] == "stay":
            if not os.path.exists(src):
                missing.append(item["src"])
        else:
            if not os.path.exists(target):
                missing.append(item["target"])
            if os.path.exists(src):
                relocated_wrong.append(item["src"])
    check(not missing, f"有 {len(missing)} 个文件不在期望位置，例如 {missing[:3]}")
    check(not relocated_wrong, f"有 {len(relocated_wrong)} 个源文件没被搬走，例如 {relocated_wrong[:3]}")

    # ---- 2. 结构上不该有意外文件
    expected_paths = {item["target"] if item["kind"] == "move" else item["src"] for item in fixture}
    actual_paths = {rel for _size, rel in snapshot(root)}
    unexpected = sorted(actual_paths - expected_paths)
    absent = sorted(expected_paths - actual_paths)
    check(not unexpected, f"多出 {len(unexpected)} 个意外文件：{unexpected[:5]}")
    check(not absent, f"缺少 {len(absent)} 个期望文件：{absent[:5]}")

    # ---- 3. 中间文件与撞名改名
    stage = [rel for _size, rel in snapshot(root) if os.path.basename(rel).startswith("stage_")]
    check(not stage, f"残留 {len(stage)} 个 stage_* 中间文件：{stage[:3]}")
    dup2 = [rel for _size, rel in snapshot(root) if "_dup" in os.path.basename(rel)]
    check(not dup2, f"出现 {len(dup2)} 个撞名改名文件（说明日期/分类算错）：{dup2[:3]}")

    # ---- 3b. 搬空的旧脚手架该被删掉（--prune-empty）
    leftover_roots = [name for name in ("人物", "风景", "其他", "视频")
                      if os.path.exists(os.path.join(root, name))]
    check(not leftover_roots, f"被搬空的旧目录还在：{leftover_roots}")
    check(not os.path.exists(os.path.join(root, "2019", "2018-07(1)")),
          "重复批次目录 2019/2018-07(1) 没被清掉")

    # ---- 4. 内容守恒（搬动会改路径，所以比「字节数 + 文件名」多重集）
    after = snapshot(root)
    check(multiset(before) == multiset(after),
          f"内容不守恒：前 {len(before)} 个文件，后 {len(after)} 个")
    if multiset(before) != multiset(after):
        lost = sorted(set(multiset(before)) - set(multiset(after)))[:5]
        extra = sorted(set(multiset(after)) - set(multiset(before)))[:5]
        check(False, f"  缺: {lost}  多: {extra}")

    # ---- 5. 回滚
    code, out, spent = run(["rollback", root, "--map", os.path.join(root, ARCHIVE, "apply.map")])
    timings.append(("rollback", spent))
    print(out)
    check(code == 0, f"rollback 退出码 {code}")
    restored = snapshot(root)
    check(sorted(before) == sorted(restored),
          f"回滚没有完全还原：原 {len(before)} 个，回滚后 {len(restored)} 个")
    if sorted(before) != sorted(restored):
        lost = sorted(set(before) - set(restored))[:5]
        extra = sorted(set(restored) - set(before))[:5]
        check(False, f"  缺: {lost}  多: {extra}")

    # ---- 6. 去重
    code, out, spent = run(["dedupe", root, "--apply"])
    timings.append(("dedupe", spent))
    print(out)
    check(code == 0, f"dedupe 退出码 {code}")

    kept_a = os.path.exists(os.path.join(root, "无日期/a/dup_photo.jpg"))
    kept_b = os.path.exists(os.path.join(root, "无日期/b/dup_photo.jpg"))
    isolated = os.path.exists(os.path.join(root, "_待整理/重复待删/dup_photo.jpg"))
    check(kept_a != kept_b, "两个完全相同文件的保留策略异常（应只留一个）")
    check(isolated, "真重复没有被隔离到 _待整理/重复待删")
    twin_c = os.path.exists(os.path.join(root, "无日期/c/twin.jpg"))
    twin_d = os.path.exists(os.path.join(root, "无日期/d/twin.jpg"))
    check(twin_c and twin_d, "同名同大小但内容不同的文件被误判成重复并移走了")

    # ---- 汇总
    print("\n耗时:")
    for name, spent in timings:
        print(f"  {name:<9} {spent:6.2f}s")

    if FAILURES:
        print(f"\n失败 {len(FAILURES)} 项:")
        for item in FAILURES:
            print(f"  ✗ {item}")
        return 1

    print("\n全部通过：内容守恒、落点正确、结构合规、无中间文件、可回滚、去重不误删。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
