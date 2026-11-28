"""存储后端识别：本地磁盘 / 网络挂载。

整理规则（日期、事件、月分类、清单、守恒核对、回滚）对两种盘完全一样，
真正的差别只在「怎么把文件挪到新路径」：

* **本地磁盘**：``os.replace`` 就是原子改名，一步到位。只有跨挂载点时才会退化成
  复制 + 删除，交给 ``shutil.move`` 处理。
* **网络挂载**（rclone/WebDAV、NFS、SMB、sshfs）：``MOVE`` 可能「目标已生成、源仍在」
  却返回成功，深目录还可能直接 ``Input/output error``。所以要先两步移动、事后核对源
  是否消失、必要时删掉残留副本——细节见 apply.py 顶部的注释。

判定读 ``/proc/self/mountinfo``，取与路径匹配的最长挂载点。**认不出来时按网络处理**：
在本地盘上多走两步只是慢一点，反过来把网络盘当成原子的，会留下成倍的重复文件。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

LOCAL = "local"
NETWORK = "network"

#: 命令行/环境变量用它强制指定，跳过探测（测试、或宿主挂载形态认不出来时用）。
OVERRIDE_VALUES = ("auto", LOCAL, NETWORK)
ENV = "PHOTO_ORGANIZER_TRANSPORT"

MOUNTINFO = "/proc/self/mountinfo"

#: 明确的网络/远端文件系统。命中就按网络处理。
_NETWORK_FSTYPES = frozenset({
    "nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "smbfs",
    "afs", "9p", "davfs", "davfs2", "glusterfs", "ceph", "cephfs",
    "fuse.rclone", "fuse.sshfs", "fuse.s3fs", "fuse.davfs2", "fuse.davfs",
    "fuse.gcsfuse", "fuse.juicefs", "fuse.goofys", "fuse.s3ql",
    "fuse.curlftpfs", "fuse.webdavfs", "fuse.mergerfs",
})

#: 不可能是网络盘的本地文件系统。``fuseblk`` 是 ntfs-3g 挂的本地外置盘，不是网络。
_LOCAL_FSTYPES = frozenset({
    "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs",
    "vfat", "msdos", "exfat", "ntfs", "ntfs3", "fuseblk", "hfs", "hfsplus",
    "apfs", "ufs", "tmpfs", "ramfs", "overlay", "squashfs", "isofs", "udf",
})

_UNESCAPE = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True)
class Transport:
    """照片库所在文件系统的搬运方式。"""

    name: str                    # LOCAL / NETWORK
    fstype: str                  # 挂载类型；手动指定时是 "manual"
    mountpoint: str              # 命中的挂载点
    reason: str = ""             # 判定依据，便于排错

    @property
    def staged(self) -> bool:
        """是否需要「两步移动 + 事后核对」。"""
        return self.name == NETWORK

    def describe(self) -> str:
        where = f"{self.fstype} @ {self.mountpoint}" if self.mountpoint else self.fstype
        if self.name == LOCAL:
            return f"本地磁盘（{where}）· 单步原子改名"
        return f"网络挂载（{where}）· 两步移动 + 事后核对"

    def probe_batch(self) -> tuple[int, int]:
        """``(每块文件数, 每块超时秒)``，给 exiftool 批量探测用。

        本地盘没有网络往返，进程启动开销占大头，所以一块放更多；网络盘上单次延迟高、
        坏文件更容易卡住，小步走更稳。
        """
        if self.name == LOCAL:
            return 400, 300
        return 25, 240


def read_mounts(text: str | None = None) -> list[tuple[str, str, str]]:
    """返回 ``(挂载点, 文件系统类型, 设备)``，按 mountinfo 顺序。"""
    if text is None:
        try:
            with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as handle:
                text = handle.read()
        except OSError:
            return []

    mounts: list[tuple[str, str, str]] = []
    for line in text.splitlines():
        fields = line.split(" ")
        if "-" not in fields:
            continue
        split = fields.index("-")
        # 前 6 项固定；"-" 之后依次是 fstype、设备、挂载选项。
        if split < 6 or len(fields) < split + 2:
            continue
        mountpoint = _unescape(fields[4])
        fstype = fields[split + 1]
        source = fields[split + 2] if len(fields) > split + 2 else ""
        mounts.append((mountpoint, fstype, source))
    return mounts


def classify(fstype: str) -> str:
    """把挂载类型分成 LOCAL / NETWORK。未知类型一律当网络。"""
    if not fstype:
        return NETWORK
    if fstype in _NETWORK_FSTYPES:
        return NETWORK
    if fstype in _LOCAL_FSTYPES:
        return LOCAL
    if fstype.startswith("fuse"):
        # fuse 系的默认再保守一点：除 fuseblk 外都当网络。
        return NETWORK
    # ext3dev、zfs_member 之类的变体按前缀认。
    if fstype.split(".")[0] in _LOCAL_FSTYPES:
        return LOCAL
    return NETWORK


def detect(root: str, override: str | None = None,
           mounts: list[tuple[str, str, str]] | None = None) -> Transport:
    """判定 ``root`` 落在哪类文件系统上。

    ``mounts`` 只给测试用，正常调用留空即可。
    """
    override = (override or os.environ.get(ENV) or "auto").strip().lower()
    if override in (LOCAL, NETWORK):
        return Transport(override, "manual", os.path.abspath(root),
                         reason=f"手动指定 {override}")

    real = os.path.realpath(root)
    if mounts is None:
        mounts = read_mounts()
    if not mounts:
        return Transport(NETWORK, "unknown", real,
                         reason=f"读不到 {MOUNTINFO}，按网络盘处理")

    best: tuple[str, str, str] | None = None
    for mountpoint, fstype, source in mounts:
        if real == mountpoint or real.startswith(mountpoint.rstrip("/") + "/"):
            if best is None or len(mountpoint) > len(best[0]):
                best = (mountpoint, fstype, source)

    if best is None:
        return Transport(NETWORK, "unknown", real, reason="没有匹配的挂载点")

    mountpoint, fstype, _source = best
    return Transport(classify(fstype), fstype, mountpoint, reason="mountinfo")


def _unescape(value: str) -> str:
    """mountinfo 把空格等字符写成八进制转义（``\\040``）。"""
    return _UNESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)
