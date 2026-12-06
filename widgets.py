"""图库统计的小工具。

单独放一个文件是为了让 gallery_api 保持「只有接口」，
统计逻辑也能被指令（比如「老婆图库」查看入库进度）复用。
"""

from __future__ import annotations

import os

from .gallery_store import IMAGE_EXTS, GalleryStore


def dir_size(folder: str) -> tuple[int, int]:
    """返回 (文件数, 字节数)，只算图片"""
    count = 0
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if not name.lower().endswith(IMAGE_EXTS):
                continue
            try:
                total += os.path.getsize(os.path.join(root, name))
                count += 1
            except OSError:
                continue
    return count, total


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def stat_dirs(store: GalleryStore) -> dict[str, object]:
    """正式图库 + 待审区的规模，审核页顶部用"""
    lib_count, lib_bytes = dir_size(store.wife_dir)
    pending_count, pending_bytes = dir_size(store.pending_root)
    rejected_count, _ = dir_size(store.rejected_root)
    return {
        "library_count": lib_count,
        "library_size": human_size(lib_bytes),
        "pending_count": pending_count,
        "pending_size": human_size(pending_bytes),
        "rejected_count": rejected_count,
    }
