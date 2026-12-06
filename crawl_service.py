"""把「抓图 → 认角色 → 落到待审区」串起来，并负责定时任务。

抽图和识别都是慢活儿（一次十几秒到几分钟），全部放在后台任务里跑，
不占用群聊消息的处理线程。同一时刻只允许一个抓图任务，重复点击直接忽略。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from astrbot.api import logger

from .crawler import DEFAULT_HOT_TAGS, FetchedImage, SetuClient, candidate_tags, now_ts
from .gallery_store import GalleryStore, PendingItem, wife_filename
from .vision import VisionTagger, shrink_for_vision

# 这类标签一出现就说明是露骨图，不必再看模型怎么说
NSFW_TAGS = {
    "r-18", "r18", "r-18g", "r18g", "成人向け", "成年向", "nsfw", "エロ",
    "全裸", "半裸", "nipple", "裸", "パンツ", "下着", "性行為", "sex",
}


@dataclass
class CrawlReport:
    """一次抓图的成果，用于在群里 / 网页上汇报"""

    requested: int = 0
    fetched: int = 0
    added: int = 0
    duplicated: int = 0
    failed: int = 0
    auto_named: int = 0
    auto_approved: int = 0
    batch: str = ""
    message: str = ""
    running: bool = False

    def summary(self) -> str:
        if self.message:
            return self.message
        parts = [f"本次共抓取 {self.fetched} 张，入库待审 {self.added} 张"]
        if self.duplicated:
            parts.append(f"跳过重复 {self.duplicated} 张")
        if self.failed:
            parts.append(f"失败 {self.failed} 张")
        if self.auto_named:
            parts.append(f"其中 {self.auto_named} 张已自动识别出角色")
        if self.auto_approved:
            parts.append(f"{self.auto_approved} 张高置信度图已直接入库")
        return "，".join(parts) + "。"


class CrawlService:
    """抓图服务，供定时任务、群指令与网页审核页共用"""

    def __init__(
        self,
        store: GalleryStore,
        *,
        client: SetuClient,
        tagger: VisionTagger | None,
        use_vision: bool = True,
    ) -> None:
        self.store = store
        self.client = client
        self.tagger = tagger
        self.use_vision = use_vision
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[CrawlReport] | None = None
        self.last_report = CrawlReport(message="还没有抓取过")
        self.last_run_at = 0.0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(
        self,
        *,
        num: int = 10,
        tags: Any = None,
        keyword: str = "",
        auto_approve: bool = False,
    ) -> asyncio.Task[CrawlReport]:
        """在后台起一次抓图；已经在跑时返回同一个任务，不会叠着抓"""
        if self.running and self._task is not None:
            return self._task
        self._task = asyncio.create_task(
            self.run(num=num, tags=tags, keyword=keyword, auto_approve=auto_approve)
        )
        return self._task

    async def run(
        self,
        *,
        num: int = 10,
        tags: Any = None,
        keyword: str = "",
        auto_approve: bool = False,
    ) -> CrawlReport:
        async with self._lock:
            report = await self._run_once(
                num=num, tags=tags, keyword=keyword, auto_approve=auto_approve
            )
            self.last_report = report
            self.last_run_at = now_ts()
            return report

    async def _run_once(
        self,
        *,
        num: int,
        tags: Any,
        keyword: str,
        auto_approve: bool,
    ) -> CrawlReport:
        report = CrawlReport(requested=num, batch=self.store.new_batch())
        logger.info(f"[老婆抓图] 开始，目标 {num} 张，批次 {report.batch}")

        known_md5 = await asyncio.to_thread(self.store.existing_md5)
        index = await asyncio.to_thread(self.store.load_index)
        pending_md5 = {item.md5 for item in index.values() if item.md5}

        async with aiohttp.ClientSession() as session:
            images = await self.client.fetch(
                session, num=num, tags=tags, keyword=keyword
            )
            report.fetched = len(images)
            if not images:
                report.message = "图源这次没返回图片，可能是标签太窄了，换几个标签试试。"
                return report

            for image in images:
                if image is None:
                    report.failed += 1
                    continue
                digest = _md5(image.data)
                if digest in known_md5 or digest in pending_md5:
                    report.duplicated += 1
                    continue

                item = await self._accept(image, report)
                if item is None:
                    report.failed += 1
                    continue
                known_md5.add(digest)
                pending_md5.add(digest)
                index[item.item_id] = item
                report.added += 1
                if item.source == "vision" and item.character:
                    report.auto_named += 1

                if auto_approve and item.source == "vision" and item.confidence >= 0.8:
                    # 只自动放行「模型高置信度认出」的图，其余一律等人工
                    if await asyncio.to_thread(self.store.approve, item):
                        index.pop(item.item_id, None)
                        report.auto_approved += 1
                # 每处理完一张就落盘，抓图中途崩了也不会全丢
                await asyncio.to_thread(self.store.save_index, index)

        await asyncio.to_thread(self.store.purge_empty_dirs)
        return report

    def _tags_are_nsfw(self, tags: list[str]) -> bool:
        """标签里出现明确的分级词就认定是露骨图

        宁可错拦几张，也不要让这类图进群。审核页里还能从 rejected 目录捡回来。
        """
        if not tags:
            return False
        lowered = {t.strip().lower() for t in tags}
        return bool(lowered & NSFW_TAGS)

    async def _accept(
        self, image: FetchedImage, report: CrawlReport
    ) -> PendingItem | None:
        """认角色、写缩略图、登记到索引"""
        series, character, source, confidence, note, nsfw = "", "", "", 0.0, "", False

        if self.use_vision and self.tagger and self.tagger.ready:
            async with aiohttp.ClientSession() as session:
                result = await self.tagger.tag(
                    session, shrink_for_vision(image.data), candidate_tags(image.tags)
                )
            if result.ok:
                if result.nsfw:
                    # 色情图直接挡在门外，不进待审区，免得审核时误放
                    logger.info(f"[老婆抓图] 跳过露骨图 pid={image.pid}")
                    return None
                if result.usable:
                    series = result.series or ""
                    character = result.character
                    source = "vision"
                    confidence = result.confidence
                    note = result.note

        if not character:
            # 模型没认出来，退回用标签凑一个能看的名字，等人工审核时改。
            # 取第一个「看起来像名字」的标签：中日文专有名词通常比英文通用词靠谱
            usable = candidate_tags(image.tags)
            if usable:
                usable.sort(key=lambda t: (0 if any("\u3040" <= c <= "\u9fff" for c in t) else 1, -len(t)))
                character = usable[0]
                series = next((t for t in usable[1:] if t != character), "")
                source = "tag"
                confidence = 0.3
            else:
                character = f"未知_{image.pid}"
                source = "tag"
                confidence = 0.0

        # 标签里带分级词说明大概率是露骨图，即使模型没认出来也要拦下
        if not nsfw and self._tags_are_nsfw(image.tags):
            logger.info(f"[老婆抓图] 跳过疑似露骨图 pid={image.pid}")
            return None

        suffix = image.suffix or ".jpg"
        filename = wife_filename(series, character, suffix)
        meta = {
            "pid": image.pid,
            "title": image.title,
            "author": image.author,
            "tags": image.tags,
            "series": series,
            "character": character,
            "source": source,
            "confidence": confidence,
            "ai_note": note or ("可能包含不宜内容" if nsfw else ""),
        }

        def build() -> PendingItem:
            item = self.store.save_pending(report.batch, filename, image.data, meta)
            width, height = self.client.probe_size(image.data)
            item.width, item.height = width, height
            thumb = self.store.thumbnail_path(item)
            os.makedirs(os.path.dirname(thumb), exist_ok=True)
            with open(thumb, "wb") as handle:
                handle.write(self.client.make_thumbnail(image.data))
            return item

        try:
            return await asyncio.to_thread(build)
        except OSError as exc:
            logger.error(f"[老婆抓图] 保存图片失败：{exc}")
            return None


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class CrawlScheduler:
    """按「每隔 N 小时」跑一次的定时器，不用 cron 表达式，够用且好懂"""

    def __init__(self, service: CrawlService, get_options) -> None:
        self.service = service
        self._get_options = get_options  # 返回 (interval_hours, num, tags, keyword)
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        # 启动后先等一会儿，别和插件加载抢资源
        await asyncio.sleep(120)
        while True:
            try:
                interval, num, tags, keyword = self._get_options()
                if interval <= 0:
                    await asyncio.sleep(3600)
                    continue
                report = await self.service.run(
                    num=num, tags=tags, keyword=keyword, auto_approve=False
                )
                logger.info(f"[老婆抓图] 定时任务完成：{report.summary()}")
                await asyncio.sleep(max(600, int(interval * 3600)))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("[老婆抓图] 定时任务出错，10 分钟后重试", exc_info=True)
                await asyncio.sleep(600)


def start_time_label(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "从未"
