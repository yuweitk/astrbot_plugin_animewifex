"""图库审核页的后端接口（以 Mixin 形式挂到主插件类上）。

返回统一信封 ``{"status": "ok"|"error", "data": ..., "message": ...}``，
和 AstrBot 面板其它接口保持一致，前端不用做特判。

接口清单（注册在 /astrbot_plugin_animewifex/ 下）：
    GET  gallery/list      待审 + 已入库统计
    GET  gallery/image     单张图（缩略图或原图）
    POST gallery/approve   通过（可批量）
    POST gallery/reject    拒绝（可批量）
    POST gallery/edit      改作品名 / 角色名后再入库
    POST gallery/crawl     手动触发一次抓图
    GET  gallery/status    抓图任务状态
    GET  gallery/config    读取图库相关配置
    POST gallery/config    保存「额外图库路径」
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from astrbot.api import logger
from astrbot.api.web import request

from .gallery_store import PENDING, file_md5, scan_pending
from .widgets import stat_dirs

IMAGE_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def _kw_match(item: dict[str, Any], kw: str) -> bool:
    """列表搜索：角色 / 作品 / 作者 / 标签 / 文件名都能命中。"""
    if not kw:
        return True
    tags = item.get("tags") or []
    hay = " ".join(
        [
            str(item.get("character") or ""),
            str(item.get("series") or ""),
            str(item.get("author") or ""),
            str(item.get("title") or ""),
            str(item.get("file") or ""),
            " ".join(str(t) for t in tags),
        ]
    ).lower()
    return kw in hay


def ok(data: Any = None, message: str = "") -> dict[str, Any]:
    return {"status": "ok", "message": message, "data": data}


def fail(message: str) -> dict[str, Any]:
    return {"status": "error", "message": message, "data": None}


class GalleryApiMixin:
    """图库审核的 Web API"""

    def _register_gallery_api(self) -> None:
        prefix = "/astrbot_plugin_animewifex"
        routes = (
            ("gallery/list", self.api_gallery_list, ["GET"], "待审图库列表"),
            ("gallery/image", self.api_gallery_image, ["GET"], "图库图片"),
            ("gallery/thumb", self.api_gallery_thumb, ["GET"], "图库缩略图"),            ("gallery/approve", self.api_gallery_approve, ["POST"], "通过审核"),
            ("gallery/reject", self.api_gallery_reject, ["POST"], "拒绝图片"),
            ("gallery/edit", self.api_gallery_edit, ["POST"], "改名后入库"),
            ("gallery/crawl", self.api_gallery_crawl, ["POST"], "手动抓图"),
            ("gallery/library", self.api_gallery_library, ["GET"], "已入库图片"),
            ("gallery/rejected", self.api_gallery_rejected, ["GET"], "拒绝区图片"),
            ("gallery/preview", self.api_gallery_preview, ["GET"], "预览图库图片"),
            ("gallery/reclaim", self.api_gallery_reclaim, ["POST"], "回收已入库图片"),
            ("gallery/restore", self.api_gallery_restore, ["POST"], "从拒绝区恢复"),
            ("gallery/purge", self.api_gallery_purge, ["POST"], "永久删除拒绝区图片"),
            ("gallery/duplicates", self.api_gallery_duplicates, ["GET"], "查找重复图片"),
            ("gallery/status", self.api_gallery_status, ["GET"], "抓图状态"),
            ("gallery/config", self.api_gallery_get_config, ["GET"], "图库配置"),
            ("gallery/config", self.api_gallery_save_config, ["POST"], "保存图库配置"),
            ("gallery/delete", self.api_gallery_delete, ["POST"], "删除已入库图片"),
            ("gallery/trash", self.api_gallery_trash, ["GET"], "回收站列表"),
            ("gallery/trash/restore", self.api_gallery_trash_restore, ["POST"], "从回收站恢复"),
            ("gallery/trash/purge", self.api_gallery_trash_purge, ["POST"], "永久删除回收站图片"),
            ("gallery/trash/clear", self.api_gallery_trash_clear, ["POST"], "清空回收站"),
        )
        for route, handler, methods, desc in routes:
            self.context.register_web_api(f"{prefix}/{route}", handler, methods, desc)

    # ---------- 辅助 ----------

    def _gallery(self):
        gallery = getattr(self, "gallery", None)
        if gallery is None:
            from .gallery_store import GalleryStore

            from astrbot.api.star import StarTools

            plugin_dir = StarTools.get_data_dir("astrbot_plugin_animewifex")
            gallery = GalleryStore(os.path.join(plugin_dir, "img"))
            self.gallery = gallery
        return gallery

    def _load_items(self, gallery):
        index = gallery.load_index()
        items = scan_pending(gallery, index)
        gallery.save_index(index)
        return index, items

    # ---------- 列表 ----------

    async def api_gallery_list(self) -> dict[str, Any]:
        gallery = self._gallery()
        try:
            index, items = await asyncio.to_thread(self._load_items, gallery)
        except Exception as exc:
            logger.error("[老婆图库] 读取待审列表失败", exc_info=True)
            return fail(f"读取列表失败：{exc}")

        pending = [i for i in items if i.status == PENDING]
        pending.sort(key=lambda i: i.created_at, reverse=True)
        pending = pending[:120]  # 一次最多回 120 张，再多就分页了
        rows = await self._inline_thumbs(gallery, pending)
        widths = [i.confidence for i in pending if i.character]
        stats = await asyncio.to_thread(stat_dirs, gallery)
        return ok(
            {
                "pending": rows,
                "total_pending": len(items),
                "avg_confidence": round(sum(widths) / len(widths), 3) if widths else 0,
                "named": len(widths),
                "library": stats,
                "dirs": {
                    "library": gallery.wife_dir,
                    "pending": gallery.pending_root,
                },
            }
        )

    async def _inline_thumbs(self, gallery, pending) -> list[dict[str, Any]]:
        """把缩略图转成 data URL 一起返回

        插件页是带令牌路径加载的，图片再走一个 HTTP 请求要额外处理鉴权；
        缩略图本来就只有几十 KB，直接内联最省事，前端也不用等第二个请求。
        只能用缩略图（228x304）——待审区一次最多 120 张，直接内联原图
        会生成几十 MB 的响应，页面卡死在那里，看见的就是一片灰框。
        """
        import base64

        rows: list[dict[str, Any]] = []
        for item in pending:
            data = item.to_dict()
            path = gallery.thumbnail_path(item)
            if not os.path.isfile(path):
                path = gallery.pending_path(item)
            thumb = self._cached_thumb(item.item_id, path if os.path.isfile(path) else None)
            if not thumb:
                # 通用缓存没命中时，抓图阶段已经在 _thumb/ 存过一张专用缩略图，
                # 直接内联它，卡片就不会是灰的（最后才退回原图）。
                for candidate in (
                    gallery.thumbnail_path(item),
                    gallery.pending_path(item),
                ):
                    if not os.path.isfile(candidate):
                        continue
                    try:
                        with open(candidate, "rb") as handle:
                            raw = handle.read()
                    except OSError:
                        continue
                    if raw[:3] == b"\xff\xd8\xff" or raw[:8] == b"\x89PNG\r\n\x1a\n":
                        mime = "image/jpeg" if raw[0] == 0xFF else "image/png"
                        thumb = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
                        break
            data["thumb"] = thumb
            rows.append(data)
        return rows

    async def api_gallery_image(self) -> dict[str, Any]:
        """按 item_id 取原图（用于点开看大图），返回 data URL"""
        import base64

        gallery = self._gallery()
        item_id = str(request.query.get("id") or "")
        index = await asyncio.to_thread(gallery.load_index)
        item = index.get(item_id)
        if item is None:
            return fail("找不到这张图")
        path = gallery.pending_path(item)
        if not os.path.isfile(path):
            return fail("图片文件已不存在")
        ext = os.path.splitext(path)[1].lower()
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError as exc:
            return fail(f"读取失败：{exc}")
        mime = IMAGE_MIME.get(ext, "image/jpeg")
        src = f"data:{mime};base64,{base64.b64encode(raw).decode()}"
        return ok({"url": src, "series": item.series, "character": item.character})

    # ---------- 审核 ----------

    async def api_gallery_approve(self) -> dict[str, Any]:
        body = await request.json(default={}) or {}
        ids = _as_ids(body)
        if not ids:
            return fail("没有选中任何图片")
        gallery = self._gallery()
        index = await asyncio.to_thread(gallery.load_index)
        moved = 0
        for item_id in ids:
            item = index.get(item_id)
            if item is None or item.status != PENDING:
                continue
            name = await asyncio.to_thread(gallery.approve, item)
            if name:
                index.pop(item_id, None)
                moved += 1
        await asyncio.to_thread(gallery.save_index, index)
        await asyncio.to_thread(gallery.purge_empty_dirs)
        if moved:
            self._invalidate_pool()
        return ok({"moved": moved}, f"已入库 {moved} 张")

    async def api_gallery_reject(self) -> dict[str, Any]:
        body = await request.json(default={}) or {}
        ids = _as_ids(body)
        if not ids:
            return fail("没有选中任何图片")
        gallery = self._gallery()
        index = await asyncio.to_thread(gallery.load_index)
        moved = 0
        for item_id in ids:
            item = index.get(item_id)
            if item is None or item.status != PENDING:
                continue
            await asyncio.to_thread(gallery.reject, item)
            index.pop(item_id, None)
            moved += 1
        await asyncio.to_thread(gallery.save_index, index)
        await asyncio.to_thread(gallery.purge_empty_dirs)
        return ok({"moved": moved}, f"已拒绝 {moved} 张")

    async def api_gallery_edit(self) -> dict[str, Any]:
        """改名字后入库：审核时发现 AI 认错了就在这里纠正"""
        body = await request.json(default={}) or {}
        item_id = str(body.get("id") or "")
        gallery = self._gallery()
        index = await asyncio.to_thread(gallery.load_index)
        item = index.get(item_id)
        if item is None:
            return fail("找不到这张图")
        series = str(body.get("series") or "").strip() or item.series
        character = str(body.get("character") or "").strip() or item.character
        if not character:
            return fail("角色名不能为空")
        item.series, item.character = series, character
        item.source = "manual"
        name = await asyncio.to_thread(gallery.approve, item)
        if not name:
            return fail("入库失败，图片文件可能已被移动")
        index.pop(item_id, None)
        await asyncio.to_thread(gallery.save_index, index)
        await asyncio.to_thread(gallery.purge_empty_dirs)
        self._invalidate_pool()
        return ok({"file": name}, f"已入库：{name}")

    async def api_gallery_delete(self) -> dict[str, Any]:
        """从正式图库里删掉一张图（移入回收站，可恢复）"""
        body = await request.json(default={}) or {}
        rel = str(body.get("file") or "").strip()
        if not rel or ".." in rel:
            return fail("文件名不合法")
        gallery = self._gallery()
        moved = await asyncio.to_thread(gallery.move_to_trash, rel)
        if not moved:
            return fail("文件不存在")
        self._invalidate_pool()
        return ok({"file": moved}, "已移入回收站")

    # ---------- 回收站 ----------

    async def api_gallery_trash(self) -> dict[str, Any]:
        """列出回收站里的图片"""
        gallery = self._gallery()
        rows = await asyncio.to_thread(gallery.list_trash)
        await self._attach_gallery_thumbs(rows, "trash")
        return ok({"items": rows})

    async def api_gallery_trash_restore(self) -> dict[str, Any]:
        """把回收站里的图恢复到图库"""
        body = await request.json(default={}) or {}
        files = [str(f) for f in (body.get("files") or []) if f]
        if not files:
            return fail("没有选择图片")
        gallery = self._gallery()
        restored, failed = [], []
        for rel in files:
            if ".." in rel:
                failed.append(rel)
                continue
            got = await asyncio.to_thread(gallery.restore_from_trash, rel)
            (restored if got else failed).append(got or rel)
        self._invalidate_pool()
        msg = f"已恢复 {len(restored)} 张"
        if failed:
            msg += f"，{len(failed)} 张失败"
        return ok({"restored": restored, "failed": failed}, msg)

    async def api_gallery_trash_purge(self) -> dict[str, Any]:
        """彻底删除回收站里的图（不可恢复）"""
        body = await request.json(default={}) or {}
        files = [str(f) for f in (body.get("files") or []) if f]
        if not files:
            return fail("没有选择图片")
        gallery = self._gallery()
        deleted = 0
        for rel in files:
            if ".." in rel:
                continue
            if await asyncio.to_thread(gallery.delete_from_trash, rel):
                deleted += 1
        self._invalidate_pool()
        return ok({"deleted": deleted}, f"已永久删除 {deleted} 张")

    async def api_gallery_trash_clear(self) -> dict[str, Any]:
        """清空回收站"""
        body = await request.json(default={}) or {}
        if not body.get("confirm"):
            return fail("清空回收站不可恢复，需要二次确认")
        gallery = self._gallery()
        n = await asyncio.to_thread(gallery.clear_trash)
        self._invalidate_pool()
        return ok({"deleted": n}, f"已清空回收站，删除 {n} 张")

    # ---------- 抓图 ----------

    async def _attach_gallery_thumbs(self, rows: list[dict[str, Any]], kind: str) -> None:
        """只把「已经有缓存」的缩略图内联进列表，缺的留给前端逐张补

        一次性现场生成 36 张缩略图太慢（大图解码要几秒），请求会卡在那儿，
        页面就一直停在“正在加载”。所以列表接口只负责快：缓存命中就带上，
        没命中的前端再调 gallery/thumb 一张张补，边补边显示。
        """
        if not rows:
            return
        gallery = self._gallery()
        for row in rows:
            rel = row.get("file") or ""
            path = (
                gallery.rejected_path(rel)
                if kind == "rejected"
                else gallery.library_path(rel)
            )
            row["thumb"] = self._cached_thumb(rel, path)

    def _cached_thumb(self, rel: str, path: str | None) -> str:
        """读缓存里的缩略图，返回 data URL；没有缓存返回空串（不生成）"""
        import base64

        store = getattr(self, "thumbs", None)
        if store is None or not path:
            return ""
        try:
            cache = store._cache_path(rel, path)
            with open(cache, "rb") as handle:
                data = handle.read()
        except (OSError, AttributeError):
            return ""
        if not data:
            return ""
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    async def api_gallery_thumb(self) -> dict[str, Any]:
        """补一张缩略图（缓存里有就直接给，没有才现场生成）"""
        gallery = self._gallery()
        kind = str(request.query.get("kind") or "library")
        rel = str(request.query.get("file") or "")
        if kind == "pending":
            key = str(request.query.get("id") or "")
            index = await asyncio.to_thread(gallery.load_index)
            item = index.get(key)
            if item is None:
                return fail("找不到这张图")
            path = gallery.thumbnail_path(item)
            if not os.path.isfile(path):
                path = gallery.pending_path(item)
            if not os.path.isfile(path):
                return fail("图片文件已不存在")
        else:
            key = rel
            if not key:
                return fail("缺少文件名")
            if kind == "rejected":
                path = gallery.rejected_path(key)
            elif kind == "trash":
                path = gallery.trash_path(key)
            else:
                path = gallery.library_path(key)
            if not path:
                return fail("图片不存在")
        cached = await asyncio.to_thread(self._cached_thumb, key, path)
        if cached:
            return ok({"url": cached})
        store = getattr(self, "thumbs", None)
        if store is None:
            return fail("缩略图服务不可用")
        try:
            thumbs = await store.load({key: (path, None)})
        except Exception as exc:
            logger.warning(f"[老婆图库] 生成缩略图失败：{key}", exc_info=True)
            return fail(f"生成缩略图失败：{exc}")
        return ok({"url": thumbs.get(key, "")})

    async def api_gallery_library(self) -> dict[str, Any]:
        """已入库的全部图片（分页，避免一次回几千张）"""
        gallery = self._gallery()
        page = 1
        try:
            page = max(1, int(str(request.query.get("page") or 1)))
        except (TypeError, ValueError):
            page = 1
        size = 36
        kw = str(request.query.get("kw") or "").strip().lower()
        rows = await asyncio.to_thread(gallery.list_library)
        if kw:
            rows = [r for r in rows if _kw_match(r, kw)]
        total = len(rows)
        start = (page - 1) * size
        chunk = rows[start : start + size]
        await self._attach_gallery_thumbs(chunk, "library")
        return ok(
            {
                "items": chunk,
                "total": total,
                "page": page,
                "page_size": size,
                "pages": max(1, (total + size - 1) // size),
            }
        )

    async def api_gallery_rejected(self) -> dict[str, Any]:
        """拒绝区列表"""
        gallery = self._gallery()
        try:
            page = max(1, int(str(request.query.get("page") or 1)))
        except (TypeError, ValueError):
            page = 1
        size = 36
        kw = str(request.query.get("kw") or "").strip().lower()
        rows = await asyncio.to_thread(gallery.list_rejected)
        if kw:
            rows = [r for r in rows if _kw_match(r, kw)]
        total = len(rows)
        chunk = rows[(page - 1) * size : page * size]
        await self._attach_gallery_thumbs(chunk, "rejected")
        return ok(
            {
                "items": chunk,
                "total": total,
                "page": page,
                "page_size": size,
                "pages": max(1, (total + size - 1) // size),
            }
        )

    async def api_gallery_preview(self) -> dict[str, Any]:
        """预览正式图库或拒绝区里的某张图，返回 data URL"""
        import base64

        gallery = self._gallery()
        kind = str(request.query.get("kind") or "library")
        rel = str(request.query.get("file") or "")
        if not rel:
            return fail("缺少文件名")
        if kind == "rejected":
            path = gallery.rejected_path(rel)
        elif kind == "trash":
            path = gallery.trash_path(rel)
        else:
            path = gallery.library_path(rel)
        if not path:
            return fail("图片不存在")
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError as exc:
            return fail(f"读取失败：{exc}")
        ext = os.path.splitext(path)[1].lower()
        mime = IMAGE_MIME.get(ext, "image/jpeg")
        return ok({"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"})

    async def api_gallery_reclaim(self) -> dict[str, Any]:
        """把已入库的图收回拒绝区（等于「复审不通过」）"""
        body = await request.json(default={}) or {}
        files = body.get("files")
        if isinstance(files, str):
            files = [files]
        files = [str(f) for f in (files or []) if f]
        if not files:
            return fail("没有选中图片")
        gallery = self._gallery()
        moved = 0
        batch = gallery.new_batch()
        for rel in files:
            path = gallery.library_path(rel)
            if not path:
                continue
            folder = os.path.join(gallery.rejected_root, batch)
            os.makedirs(folder, exist_ok=True)
            dst = os.path.join(folder, os.path.basename(path))
            stem, ext = os.path.splitext(dst)
            counter = 1
            while os.path.exists(dst):
                dst = f"{stem}_{counter}{ext}"
                counter += 1
            try:
                os.replace(path, dst)
                moved += 1
            except OSError as exc:
                logger.warning(f"[老婆图库] 回收 {rel} 失败：{exc}")
        if moved:
            self._invalidate_pool()
        return ok({"moved": moved}, f"已回收 {moved} 张到拒绝区")

    async def api_gallery_restore(self) -> dict[str, Any]:
        """把拒绝区的图恢复：直接回图库，或者放回待审区重新审核"""
        body = await request.json(default={}) or {}
        files = body.get("files")
        if isinstance(files, str):
            files = [files]
        files = [str(f) for f in (files or []) if f]
        if not files:
            return fail("没有选中图片")
        to_library = bool(body.get("to_library", True))
        gallery = self._gallery()
        moved = 0
        for rel in files:
            try:
                if await asyncio.to_thread(
                    gallery.restore_rejected, rel, to_library=to_library
                ):
                    moved += 1
            except OSError as exc:
                logger.warning(f"[老婆图库] 恢复 {rel} 失败：{exc}")
        if moved:
            await asyncio.to_thread(gallery.purge_empty_dirs)
            if to_library:
                self._invalidate_pool()
        return ok(
            {"moved": moved},
            f"已恢复 {moved} 张" + ("到图库" if to_library else "到待审区"),
        )

    async def api_gallery_purge(self) -> dict[str, Any]:
        """从拒绝区永久删除图片，不可恢复

        这是唯一真正删文件的操作，所以要求请求里带 confirm: true，
        一是让前端必须弹出确认，二是防止误构造请求。
        """
        body = await request.json(default={}) or {}
        if not body.get("confirm"):
            return fail("删除不可恢复，需要二次确认")
        files = body.get("files")
        if isinstance(files, str):
            files = [files]
        files = [str(f) for f in (files or []) if f]
        if not files:
            return fail("没有选中图片")
        gallery = self._gallery()
        deleted = 0
        for rel in files:
            path = gallery.rejected_path(rel)
            if not path:
                continue
            try:
                os.remove(path)
                deleted += 1
            except OSError as exc:
                logger.warning(f"[老婆图库] 删除 {rel} 失败：{exc}")
        await asyncio.to_thread(gallery.purge_empty_dirs)
        return ok({"deleted": deleted}, f"已永久删除 {deleted} 张")

    async def api_gallery_duplicates(self) -> dict[str, Any]:
        """按文件名找重复图

        图库里同一个角色可能有多张（换老婆抽到同一个人、不同批次重复抓），
        文件名格式是「作品!角色」，所以按去掉序号后缀后的基名分组就能找出重复。
        可选 ?md5=1 改成按内容比对，更准但要读完整个图库，慢一些。
        """
        from collections import defaultdict

        import re as _re

        gallery = self._gallery()
        by_md5 = str(request.query.get("md5") or "") in ("1", "true", "yes")
        kind = str(request.query.get("kind") or "library")

        def collect() -> dict[str, list[dict[str, Any]]]:
            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            if kind == "rejected":
                rows = gallery.list_rejected()
                for row in rows:
                    key = _dup_key(row["file"]) if not by_md5 else ""
                    if by_md5:
                        path = gallery.rejected_path(row["file"])
                        key = file_md5(path) if path else ""
                    if key:
                        groups[key].append(row)
            else:
                rows = gallery.list_library()
                for row in rows:
                    key = _dup_key(row["file"]) if not by_md5 else ""
                    if by_md5:
                        path = gallery.library_path(row["file"])
                        key = file_md5(path) if path else ""
                    if key:
                        groups[key].append(row)
            return groups

        groups = await asyncio.to_thread(collect)
        dupes = [
            {"key": key, "items": items, "count": len(items)}
            for key, items in groups.items()
            if len(items) > 1
        ]
        dupes.sort(key=lambda g: g["count"], reverse=True)
        # 重复图的卡片同样只需要缩略图；缓存没有的前端会自己来补
        for group in dupes[:200]:
            for row in group["items"]:
                path = (
                    gallery.rejected_path(row["file"])
                    if kind == "rejected"
                    else gallery.library_path(row["file"])
                )
                row["thumb"] = self._cached_thumb(row["file"], path)
        # 分组分页：一组里可能有七八张，一次全铺开页面直接卡住
        try:
            page = max(1, int(str(request.query.get("page") or 1)))
        except (TypeError, ValueError):
            page = 1
        size = 8
        total_groups = len(dupes)
        start = (page - 1) * size
        page_groups = dupes[start : start + size]
        extra = sum(g["count"] - 1 for g in dupes)
        return ok(
            {
                "groups": page_groups,
                "group_count": total_groups,
                "total": total_groups,
                "page": page,
                "page_size": size,
                "pages": max(1, (total_groups + size - 1) // size),
                "extra_count": extra,
                "by": "md5" if by_md5 else "name",
            },
            f"找到 {total_groups} 组重复，共多出 {extra} 张",
        )

    async def api_gallery_crawl(self) -> dict[str, Any]:
        service = getattr(self, "crawl_service", None)
        if service is None:
            return fail("抓图服务未初始化")
        if service.running:
            return fail("已经有一个抓图任务在跑了，等它结束再试")
        body = await request.json(default={}) or {}
        num = int(body.get("num") or self.crawl_num or 10)
        tags = body.get("tags") or self.config.get("crawl_tags") or DEFAULT_HOT_TAGS
        keyword = str(body.get("keyword") or "").strip() or self._crawl_options()[3]
        service.start(
            num=max(1, min(num, 20)),
            tags=tags,
            keyword=keyword,
            auto_approve=False,
        )
        return ok({"started": True}, f"已开始抓取 {num} 张，稍后刷新列表")

    async def api_gallery_status(self) -> dict[str, Any]:
        service = getattr(self, "crawl_service", None)
        if service is None:
            return ok({"running": False, "report": None})
        report = service.last_report
        return ok(
            {
                "running": service.running,
                "last_run_at": service.last_run_at,
                "report": {
                    "summary": report.summary(),
                    "fetched": report.fetched,
                    "added": report.added,
                    "duplicated": report.duplicated,
                    "failed": report.failed,
                    "auto_named": report.auto_named,
                    "auto_approved": report.auto_approved,
                }
                if report
                else None,
                "scheduled": bool(getattr(self, "crawl_enabled", False)),
                "interval_hours": getattr(self, "crawl_interval_hours", 0),
            }
        )

    # ---------- 配置 ----------

    async def api_gallery_get_config(self) -> dict[str, Any]:
        extra = self.config.get("extra_img_dirs")
        if isinstance(extra, str):
            extra = [line for line in extra.splitlines() if line.strip()]
        return ok(
            {
                "extra_img_dirs": extra or [],
                "main_dir": self._gallery().wife_dir,
                "crawl_enabled": bool(getattr(self, "crawl_enabled", False)),
                "crawl_interval_hours": getattr(self, "crawl_interval_hours", 24),
                "crawl_num": getattr(self, "crawl_num", 10),
                "crawl_tags": self.config.get("crawl_tags") or "",
                "crawl_keyword": self.config.get("crawl_keyword") or "",
                "crawl_size": getattr(self, "crawl_size", "regular"),
                "crawl_proxy": getattr(self, "crawl_proxy", "i.pixiv.nl"),
                "crawl_use_vision": bool(getattr(self, "crawl_use_vision", True)),
                "crawl_allow_r18": bool(getattr(self, "crawl_allow_r18", False)),
                "vision_model": self._vision_label(),
            }
        )

    def _vision_label(self) -> str:
        tagger = getattr(self, "tagger", None)
        if tagger and tagger.ready:
            return tagger.model
        return ""

    async def api_gallery_save_config(self) -> dict[str, Any]:
        """保存图库设置：路径 + 抓图标签等参数

        所有字段都是可选的，只更新请求里带了的那些，没带的保持原样。
        """
        body = await request.json(default={}) or {}
        patch: dict[str, Any] = {}

        if "extra_img_dirs" in body:
            dirs = body.get("extra_img_dirs")
            if isinstance(dirs, str):
                dirs = [line for line in dirs.splitlines() if line.strip()]
            clean: list[str] = []
            for entry in dirs if isinstance(dirs, list) else []:
                path = os.path.expanduser(str(entry or "").strip())
                if not path:
                    continue
                if not os.path.isdir(path):
                    return fail(f"目录不存在：{path}")
                real = os.path.abspath(path)
                if real not in clean:
                    clean.append(real)
            patch["extra_img_dirs"] = clean

        # 抓图相关：标签是逗号 / & 分隔的字符串，直接存
        if "crawl_tags" in body:
            tags = body.get("crawl_tags")
            if isinstance(tags, list):
                tags = ",".join(str(t).strip() for t in tags if str(t).strip())
            patch["crawl_tags"] = str(tags or "").strip()
        if "crawl_keyword" in body:
            patch["crawl_keyword"] = str(body.get("crawl_keyword") or "").strip()
        for key, low, high in (
            ("crawl_num", 1, 20),
            ("crawl_interval_hours", 1, 720),
        ):
            if key in body:
                try:
                    value = int(body.get(key))
                except (TypeError, ValueError):
                    return fail(f"{key} 不是有效数字")
                patch[key] = max(low, min(high, value))
        if "crawl_enabled" in body:
            patch["crawl_enabled"] = bool(body.get("crawl_enabled"))
        if "crawl_size" in body:
            size = str(body.get("crawl_size") or "").strip()
            if size not in ("original", "regular", "small", "thumb", "square_medium", "medium"):
                return fail("尺寸选项不合法")
            patch["crawl_size"] = size

        if not patch:
            return fail("没有要保存的内容")

        try:
            for key, value in patch.items():
                self.config[key] = value
            await self.config.save_config_async(patch)
        except Exception as exc:
            logger.error("[老婆图库] 保存配置失败", exc_info=True)
            return fail(f"保存失败：{exc}")

        # 让内存里的配置与刚存的一致，不用重启插件
        if "extra_img_dirs" in patch:
            self.extra_img_dirs = self._resolve_extra_dirs()
            self._invalidate_pool()
            await self._refresh_pool_async()
        if "crawl_tags" in patch:
            self.crawl_tags = patch["crawl_tags"]
        if "crawl_num" in patch:
            self.crawl_num = patch["crawl_num"]
        if "crawl_interval_hours" in patch:
            self.crawl_interval_hours = patch["crawl_interval_hours"]
        if "crawl_enabled" in patch:
            self.crawl_enabled = patch["crawl_enabled"]
        if "crawl_size" in patch:
            self.crawl_size = patch["crawl_size"]
        return ok(patch, "已保存")

    def _invalidate_pool(self) -> None:
        """图库变了，让下次抽老婆重新扫盘"""
        self._list_tried_at = 0.0
        try:
            self._wife_pool_cache = None
        except Exception:
            pass

    async def _refresh_pool_async(self) -> None:
        try:
            lines, stale = self._read_wife_pool()
            logger.info(f"[老婆图库] 图片池已更新，当前 {len(lines)} 张")
        except Exception:
            logger.error("[老婆图库] 重新扫描图片池失败", exc_info=True)


def _dup_key(rel: str) -> str:
    """把文件名归一成「作品!角色」的基名，用来发现同一角色的重复图

    去掉扩展名和 `_1`、`_2` 这类为了防重名加上的序号后缀，
    所以「原神!胡桃.jpg」和「原神!胡桃_1.jpg」会被认成一组。
    """
    import os as _os
    import re as _re

    name = _os.path.basename(rel)
    stem, _ext = _os.path.splitext(name)
    return _re.sub(r"_\d+$", "", stem).strip().lower()


def _as_ids(body: dict[str, Any]) -> list[str]:
    ids = body.get("ids")
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list):
        single = body.get("id")
        ids = [single] if single else []
    return [str(i) for i in ids if i]
