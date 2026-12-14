"""老婆图库的落盘与状态管理。

新爬回来的图不直接进图片池，先落在待审区，人工或 AI 通过后才移进正式图库。
目录结构（都相对 plugin_data 下的 img 目录）::

    img/
      wife/           正式图库，抽老婆只读这里（旧图包就在这里，不用动）
      pending/<批次>/ 待审核的新图
      rejected/<批次>/ 被拒绝的新图（留着方便回头捞）

每张待审图旁边有一个同名 .json 元数据，记着来源 pid、作者、标签、
AI 识别结果。审核记录单独存 index.json，避免每次扫盘重算。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from astrbot.api import logger

# 图片池认的扩展名，和 storage.is_image_name 保持一致
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"

# 文件名里不能出现的字符：Windows 盘符、路径分隔符、以及会干扰图片语法的符号
_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\[\]()]')


def safe_name(text: str, fallback: str = "未知") -> str:
    """把角色名 / 作品名清理成能安全落盘的文件名片段"""
    text = (text or "").strip()
    text = _BAD_NAME_CHARS.sub("", text)
    text = text.replace(" ", "_")
    text = text.strip("._")
    return text[:40] or fallback


def wife_filename(series: str, character: str, suffix: str) -> str:
    """成品文件名，格式与现有图包一致：作品!角色.jpg"""
    series = safe_name(series, "未知作品")
    character = safe_name(character, "未知角色")
    suffix = suffix if suffix.lower() in IMAGE_EXTS else ".jpg"
    return f"{series}!{character}{suffix}"


def wife_key_from_name(name: str) -> tuple[str, str]:
    """从文件名反推 (作品, 角色)；解析不出来时都返回文件名本身"""
    stem = os.path.basename(str(name or "")).rsplit(".", 1)[0]
    if "!" in stem:
        series, character = stem.split("!", 1)
        return series, character
    return stem, stem


def file_md5(path: str, chunk: int = 1 << 20) -> str:
    """大图也算得快一点，分块读"""
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


@dataclass
class PendingItem:
    """一张待审核的新图"""

    item_id: str
    file: str  # 相对 pending 目录的路径，如 "20261206-1200/a.jpg"
    batch: str
    status: str = PENDING
    pid: int = 0
    title: str = ""
    author: str = ""
    tags: list[str] = field(default_factory=list)
    series: str = ""  # 作品名，优先来自标签，其次 AI
    character: str = ""  # 角色名，同上
    source: str = ""  # "tag" / "vision" / ""，标明名字是怎么来的
    confidence: float = 0.0
    ai_note: str = ""  # AI 给的理由，审核时参考
    md5: str = ""
    width: int = 0
    height: int = 0
    size: int = 0
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PendingItem":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


class GalleryStore:
    """待审区 + 正式图库的读写"""

    def __init__(self, img_root: str) -> None:
        self.root = img_root
        self.wife_dir = os.path.join(img_root, "wife")
        self.pending_root = os.path.join(img_root, "pending")
        self.rejected_root = os.path.join(img_root, "rejected")
        # 回收站：从正式图库删除的图先放这里，可恢复或彻底删除
        self.trash_root = os.path.join(img_root, "trash")
        self.index_file = os.path.join(img_root, "gallery_index.json")
        for path in (self.wife_dir, self.pending_root, self.rejected_root, self.trash_root):
            os.makedirs(path, exist_ok=True)

    # ---------- 索引 ----------

    def load_index(self) -> dict[str, PendingItem]:
        try:
            with open(self.index_file, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            return {}
        items: dict[str, PendingItem] = {}
        for item_id, data in (raw or {}).items():
            try:
                items[item_id] = PendingItem.from_dict(data)
            except (TypeError, ValueError):
                logger.debug(f"[老婆图库] 索引项 {item_id} 损坏，已跳过")
        return items

    def save_index(self, items: dict[str, PendingItem]) -> None:
        """先写临时文件再替换，中途崩了也不会留下半个 json"""
        tmp = self.index_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({k: v.to_dict() for k, v in items.items()}, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, self.index_file)

    # ---------- 已入库的指纹 ----------

    def existing_md5(self) -> set[str]:
        """正式图库里所有图的 md5，用来避免重复下载同一张图

        图像多（几千张）时要算一会儿，调用方应放到线程里跑。
        """
        seen: set[str] = set()
        for root, _dirs, files in os.walk(self.wife_dir):
            for name in files:
                if not name.lower().endswith(IMAGE_EXTS):
                    continue
                try:
                    seen.add(file_md5(os.path.join(root, name)))
                except OSError:
                    continue
        return seen

    def existing_names(self) -> set[str]:
        """正式图库里的文件名集合，用来给新图起不重名的名字"""
        names: set[str] = set()
        for root, _dirs, files in os.walk(self.wife_dir):
            names.update(files)
        return names

    # ---------- 待审区 ----------

    def new_batch(self) -> str:
        return time.strftime("%Y%m%d-%H%M%S")

    def save_pending(
        self, batch: str, filename: str, data: bytes, meta: dict[str, Any]
    ) -> PendingItem:
        """把一张新图写进待审区，返回登记好的条目"""
        folder = os.path.join(self.pending_root, batch)
        os.makedirs(folder, exist_ok=True)
        base = os.path.basename(filename)
        path = os.path.join(folder, base)
        stem, ext = os.path.splitext(base)
        counter = 1
        while os.path.exists(path):
            path = os.path.join(folder, f"{stem}_{counter}{ext}")
            counter += 1
        with open(path, "wb") as handle:
            handle.write(data)

        rel = f"{batch}/{os.path.basename(path)}"
        item = PendingItem(
            item_id=uuid.uuid4().hex[:12],
            file=rel,
            batch=batch,
            created_at=time.time(),
            size=len(data),
            md5=hashlib.md5(data).hexdigest(),
            **meta,
        )
        return item

    def pending_path(self, item: PendingItem) -> str:
        return os.path.join(self.pending_root, item.file)

    def thumbnail_path(self, item: PendingItem) -> str:
        """审核页展示用的小图，存在待审目录下的 _thumb 子目录"""
        folder = os.path.join(self.pending_root, item.batch, "_thumb")
        return os.path.join(folder, f"{item.item_id}.jpg")

    def approve(self, item: PendingItem) -> str | None:
        """移进正式图库，返回最终文件名；失败返回 None"""
        src = self.pending_path(item)
        if not os.path.exists(src):
            return None
        suffix = os.path.splitext(src)[1] or ".jpg"
        name = wife_filename(item.series, item.character, suffix)
        dst = os.path.join(self.wife_dir, name)
        stem, ext = os.path.splitext(name)
        counter = 1
        while os.path.exists(dst):
            dst = os.path.join(self.wife_dir, f"{stem}_{counter}{ext}")
            counter += 1
        shutil.move(src, dst)
        self._drop_sidecars(item)
        return os.path.basename(dst)

    def reject(self, item: PendingItem) -> None:
        """移到 rejected 目录，不删除，方便以后反悔"""
        src = self.pending_path(item)
        if not os.path.exists(src):
            return
        folder = os.path.join(self.rejected_root, item.batch)
        os.makedirs(folder, exist_ok=True)
        dst = os.path.join(folder, os.path.basename(src))
        stem, ext = os.path.splitext(dst)
        counter = 1
        while os.path.exists(dst):
            dst = f"{stem}_{counter}{ext}"
            counter += 1
        shutil.move(src, dst)
        self._drop_sidecars(item)

    def _drop_sidecars(self, item: PendingItem) -> None:
        """删掉这张图配套的缩略图，顺便清掉空的 _thumb 目录"""
        thumb = self.thumbnail_path(item)
        try:
            if os.path.exists(thumb):
                os.remove(thumb)
            thumb_dir = os.path.dirname(thumb)
            if os.path.isdir(thumb_dir) and not os.listdir(thumb_dir):
                os.rmdir(thumb_dir)
        except OSError:
            pass

    # ---------- 已入库 / 已拒绝 ----------

    def tag_lookup(self) -> dict[str, dict[str, Any]]:
        """把索引里记过的标签按文件名反查

        因为图是从待审区改名后移进图库的，原文件名对不上，
        所以用「角色名+作品名」做键，再退回文件名匹配。
        """
        lookup: dict[str, dict[str, Any]] = {}
        for item in self.load_index().values():
            info = {
                "tags": item.tags,
                "pid": item.pid,
                "author": item.author,
                "title": item.title,
                "ai_note": item.ai_note,
                "source": item.source,
                "confidence": item.confidence,
            }
            lookup[f"{item.series}!{item.character}".strip("!").lower()] = info
        return lookup

    def list_library(self) -> list[dict[str, Any]]:
        """列出正式图库里的全部图片（按文件名排序）"""
        lookup = self.tag_lookup()
        rows: list[dict[str, Any]] = []
        for root, _dirs, files in os.walk(self.wife_dir):
            rel_dir = os.path.relpath(root, self.wife_dir)
            prefix = "" if rel_dir == "." else rel_dir.replace(os.sep, "/") + "/"
            for name in files:
                if not name.lower().endswith(IMAGE_EXTS):
                    continue
                path = os.path.join(root, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                series, character = wife_key_from_name(name)
                info = lookup.get(f"{series}!{character}".lower(), {})
                rows.append(
                    {
                        "file": prefix + name,
                        "character": character,
                        "series": series,
                        "size": size,
                        "tags": info.get("tags", []),
                        "author": info.get("author", ""),
                        "pid": info.get("pid", 0),
                    }
                )
        rows.sort(key=lambda r: r["file"])
        return rows

    def library_path(self, rel: str) -> str | None:
        """正式图库里某个相对路径的绝对路径；越界返回 None"""
        base = os.path.abspath(self.wife_dir)
        path = os.path.abspath(os.path.join(base, rel))
        try:
            if os.path.commonpath([base, path]) != base:
                return None
        except ValueError:
            return None
        return path if os.path.isfile(path) else None

    # ---------- 回收站 ----------

    def trash_path(self, rel: str) -> str | None:
        """回收站里某个相对路径的绝对路径；越界返回 None"""
        base = os.path.abspath(self.trash_root)
        path = os.path.abspath(os.path.join(base, rel))
        try:
            if os.path.commonpath([base, path]) != base:
                return None
        except ValueError:
            return None
        return path if os.path.isfile(path) else None

    def move_to_trash(self, rel: str) -> str | None:
        """把正式图库里的图移入回收站，返回回收站内的相对路径。

        保留原目录层级，重名时自动加序号，绝不覆盖已有文件。
        """
        src = self.library_path(rel)
        if not src:
            return None
        rel_norm = rel.replace("\\", "/").lstrip("/")
        dst = os.path.join(self.trash_root, rel_norm)
        os.makedirs(os.path.dirname(dst) or self.trash_root, exist_ok=True)
        if os.path.exists(dst):
            stem, ext = os.path.splitext(dst)
            counter = 1
            while os.path.exists(f"{stem}_{counter}{ext}"):
                counter += 1
            dst = f"{stem}_{counter}{ext}"
        shutil.move(src, dst)
        self.purge_empty_dirs()
        return os.path.relpath(dst, self.trash_root).replace(os.sep, "/")

    def restore_from_trash(self, rel: str) -> str | None:
        """把回收站里的图恢复到正式图库，返回图库内相对路径。"""
        src = self.trash_path(rel)
        if not src:
            return None
        rel_norm = rel.replace("\\", "/").lstrip("/")
        dst = os.path.join(self.wife_dir, rel_norm)
        os.makedirs(os.path.dirname(dst) or self.wife_dir, exist_ok=True)
        if os.path.exists(dst):
            stem, ext = os.path.splitext(dst)
            counter = 1
            while os.path.exists(f"{stem}_{counter}{ext}"):
                counter += 1
            dst = f"{stem}_{counter}{ext}"
        shutil.move(src, dst)
        self.purge_empty_dirs()
        return os.path.relpath(dst, self.wife_dir).replace(os.sep, "/")

    def delete_from_trash(self, rel: str) -> bool:
        """彻底删除回收站里的一张图。"""
        src = self.trash_path(rel)
        if not src:
            return False
        try:
            os.remove(src)
        except OSError:
            return False
        self.purge_empty_dirs()
        return True

    def clear_trash(self) -> int:
        """清空回收站，返回删除的文件数。"""
        count = 0
        for path in iter_images(self.trash_root):
            try:
                os.remove(path)
                count += 1
            except OSError:
                continue
        self.purge_empty_dirs()
        return count

    def list_trash(self) -> list[dict[str, Any]]:
        """列出回收站里的图片"""
        rows: list[dict[str, Any]] = []
        for path in iter_images(self.trash_root):
            rel = os.path.relpath(path, self.trash_root).replace(os.sep, "/")
            name = os.path.basename(path)
            series, character = wife_key_from_name(name)
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            try:
                deleted_at = os.path.getmtime(path)
            except OSError:
                deleted_at = 0
            rows.append({
                "file": rel,
                "character": character,
                "series": series,
                "size": size,
                "deleted_at": deleted_at,
            })
        rows.sort(key=lambda r: r["deleted_at"], reverse=True)
        return rows

    def list_rejected(self) -> list[dict[str, Any]]:
        """列出拒绝区里的图片"""
        lookup = self.tag_lookup()
        rows: list[dict[str, Any]] = []
        for path in iter_images(self.rejected_root):
            rel = os.path.relpath(path, self.rejected_root).replace(os.sep, "/")
            batch = rel.split("/", 1)[0]
            name = os.path.basename(path)
            series, character = wife_key_from_name(name)
            try:
                mtime = os.path.getmtime(path)
                size = os.path.getsize(path)
            except OSError:
                mtime, size = 0.0, 0
            rows.append(
                {
                    "file": rel,
                    "batch": batch,
                    "character": character,
                    "series": series,
                    "size": size,
                    "created_at": mtime,
                    "tags": lookup.get(f"{series}!{character}".lower(), {}).get("tags", []),
                }
            )
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows

    def rejected_path(self, rel: str) -> str | None:
        base = os.path.abspath(self.rejected_root)
        path = os.path.abspath(os.path.join(base, rel))
        try:
            if os.path.commonpath([base, path]) != base:
                return None
        except ValueError:
            return None
        return path if os.path.isfile(path) else None

    def restore_rejected(self, rel: str, *, to_library: bool) -> str | None:
        """把拒绝区的图恢复出来

        to_library=True 直接放回正式图库，否则放回待审区重新过一遍。
        返回新位置的文件名 / 相对路径，失败返回 None。
        """
        src = self.rejected_path(rel)
        if not src:
            return None
        name = os.path.basename(src)
        if to_library:
            dst = os.path.join(self.wife_dir, name)
            stem, ext = os.path.splitext(name)
            counter = 1
            while os.path.exists(dst):
                dst = os.path.join(self.wife_dir, f"{stem}_{counter}{ext}")
                counter += 1
            shutil.move(src, dst)
            return os.path.basename(dst)

        batch = self.new_batch()
        folder = os.path.join(self.pending_root, batch)
        os.makedirs(folder, exist_ok=True)
        dst = os.path.join(folder, name)
        stem, ext = os.path.splitext(name)
        counter = 1
        while os.path.exists(dst):
            dst = os.path.join(folder, f"{stem}_{counter}{ext}")
            counter += 1
        shutil.move(src, dst)
        return f"{batch}/{os.path.basename(dst)}"



    def purge_empty_dirs(self) -> None:
        """删掉已经空了的批次目录，保持待审区清爽"""
        for parent in (self.pending_root, self.rejected_root):
            for entry in os.scandir(parent):
                if not entry.is_dir():
                    continue
                for sub in os.scandir(entry.path):
                    if sub.is_dir() and not os.listdir(sub.path):
                        try:
                            os.rmdir(sub.path)
                        except OSError:
                            pass
                if not os.listdir(entry.path):
                    try:
                        os.rmdir(entry.path)
                    except OSError:
                        pass


def scan_pending(store: GalleryStore, index: dict[str, PendingItem]) -> list[PendingItem]:
    """以磁盘为准核对索引：补上没登记的图，去掉已被手工挪走的条目"""
    seen_files: set[str] = set()
    for root, dirs, files in os.walk(store.pending_root):
        dirs[:] = [d for d in dirs if not d.startswith("_")]
        for name in files:
            if not name.lower().endswith(IMAGE_EXTS):
                continue
            rel = os.path.relpath(os.path.join(root, name), store.pending_root).replace(os.sep, "/")
            seen_files.add(rel)
            if any(item.file == rel for item in index.values()):
                continue
            batch = rel.split("/", 1)[0]
            path = os.path.join(store.pending_root, rel)
            series, character = wife_key_from_name(name)
            index[uuid.uuid4().hex[:12]] = PendingItem(
                item_id=uuid.uuid4().hex[:12],
                file=rel,
                batch=batch,
                series="" if series == os.path.splitext(name)[0] else series,
                character="" if character == os.path.splitext(name)[0] else character,
                created_at=os.path.getmtime(path),
                size=os.path.getsize(path),
            )
    # 去掉文件已经不存在的条目
    stale = [
        item_id
        for item_id, item in index.items()
        if item.status == PENDING and item.file not in seen_files
    ]
    for item_id in stale:
        index.pop(item_id, None)
    return list(index.values())


def iter_images(folder: str) -> Iterable[str]:
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if name.lower().endswith(IMAGE_EXTS):
                yield os.path.join(root, name)
