"""核对：内容守恒 + 结构合规。

内容守恒用「字节数 + 文件名」多重集比较，不做逐文件 stat——在云盘挂载上逐文件 stat
会击穿目录缓存，几百个文件就能拖到十几分钟。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import manifest as mf
from . import rules


@dataclass
class Report:
    total: int = 0
    added: dict = field(default_factory=dict)
    lost: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.added and not self.lost and not self.issues


def check(root: str, before: list[mf.Entry]) -> Report:
    after = mf.scan(root)
    added, lost = mf.compare(before, after)
    return Report(total=len(after), added=added, lost=lost,
                  issues=rules.inspect_structure(root))


def render(report: Report) -> str:
    lines = [f"文件总数: {report.total}"]
    lines.append(f"多出: {sum(report.added.values())} 个")
    for (size, name), count in list(report.added.items())[:10]:
        lines.append(f"  + {count}x {size:>10}  {name}")
    lines.append(f"缺少: {sum(report.lost.values())} 个")
    for (size, name), count in list(report.lost.items())[:10]:
        lines.append(f"  - {count}x {size:>10}  {name}")
    lines.append(f"结构问题: {len(report.issues)} 处")
    for issue in report.issues[:15]:
        lines.append(f"  ! [{issue.kind}] {issue.path} — {issue.detail}")
    lines.append("结论: " + ("通过" if report.ok else "需要处理"))
    return "\n".join(lines)
