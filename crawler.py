"""从图源抓新图。

核心逻辑取自 Raven95676/astrbot_plugin_setu：调 api.lolicon.app/setu/v2 拿图，
按标签筛选、按 size 选清晰度、走 pixiv 镜像下载。区别在于这里不是发给群聊，
而是把图连同元数据交给待审区，等审核通过才进图片池。

lolicon 返回的 tags 里同时带中/日/英三语标签（例如「胡桃」「Hu Tao」「原神」），
角色名和作品名优先从这里取，比让视觉模型硬认准得多。
"""

from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from astrbot.api import logger

try:
    from PIL import Image as PILImage
except Exception:  # pragma: no cover
    PILImage = None  # type: ignore[assignment]

API_ENDPOINT = "https://api.lolicon.app/setu/v2"

# 图库里没填关键词时的默认热搜角色（2026 原神人气 + 冬季新番榜）。
# 逗号是「或」，抓到谁算谁；只放图库里常见的角色，避免标签太窄抓不到图。
DEFAULT_HOT_TAGS = (
    "胡桃,雷电将军,芙宁娜,钟离,八重神子,初音未来,星野爱,芙莉莲,辛美尔,阿库亚"
)

# 标签里出现这些词说明是泛用标签，不能当角色或作品名用
GENERIC_TAGS = {
    "女の子", "女孩子", "girl", "1girl", "solo", "オリジナル", "原创", "original",
    "キャラクター", "character", "イラスト", "illustration", "マンガ", "漫画",
    "女の子一人", "制服", "かわいい", "可爱", "cute", "横断",
}
# 分级 / 体型 / 服装这类标签绝不能当角色名，否则会命名成「R-18」「巨乳」
BLOCKED_TAGS = {
    "r-18", "r18", "r-18g", "r18g", "成人向け", "成年向", "nsfw", "エロ", "裸",
    "巨乳", "貧乳", "ちっぱい", "large breasts", "small breasts", "bunny", "バニーガール",
    "水着", "スク水", "下着", "パンツ", "全裸", "半裸", "裸足", "足",
}
# 作品名常见标签的特征：这些词命中的基本是作品而非角色
SERIES_HINTS = {"project", "impact", "vocaloid", "fate", "arknights", "genshin"}

# 压缩待审图：审核页是缩略图网格，原图动辄几 MB，没必要全量传
THUMB_MAX_SIDE = 512
THUMB_QUALITY = 78

# 图片下载上限，防止拿到一张几百 MB 的巨图
MAX_IMAGE_BYTES = 20 * 1024 * 1024


@dataclass
class FetchedImage:
    """一次图源请求拿到的单张图（还没落盘）"""

    data: bytes
    suffix: str
    pid: int
    title: str
    author: str
    tags: list[str]
    width: int
    height: int


def normalize_proxies(value: Any) -> list[str]:
    """把镜像配置规范成列表：支持单个字符串、逗号分隔、或者列表

    空字符串表示「不用镜像、走图源默认地址」，需要保留，所以不能直接过滤掉。
    """
    if isinstance(value, str):
        parts = [p.strip() for p in value.replace("，", ",").split(",")]
    elif isinstance(value, (list, tuple)):
        parts = [str(p).strip() for p in value]
    else:
        parts = []
    parts = [p for p in parts if p]
    # 去掉 i.pixiv.nl 这类协议前缀，图源只要域名
    cleaned = []
    for p in parts:
        for prefix in ("https://", "http://"):
            if p.startswith(prefix):
                p = p[len(prefix):]
        p = p.rstrip("/")
        if p not in cleaned:
            cleaned.append(p)
    return cleaned


class SetuClient:
    """lolicon 图源客户端，字段与 setu 插件保持一致"""

    def __init__(
        self,
        *,
        size: str = "regular",
        proxy: str | list[str] = "i.pixiv.nl",
        r18: bool = False,
        exclude_ai: bool = True,
        timeout: int = 60,
    ) -> None:
        self.size = size or "regular"
        # 支持多个镜像，按顺序尝试；前一个挂了自动换下一个
        self.proxies = normalize_proxies(proxy)
        self.r18 = r18
        self.exclude_ai = exclude_ai
        self.timeout = timeout

    def parse_tags(self, tags: Any) -> list[list[str]]:
        """和 setu 插件同一套解析：逗号是「或」，& 是「且」，最多 3 组、每组 20 个"""
        if isinstance(tags, list):
            groups = [tags]
        elif isinstance(tags, str) and tags.strip():
            groups = tags.split("&")[:3]
        else:
            return []
        result: list[list[str]] = []
        for group in groups:
            parts = (
                [t.strip() for t in group.split(",")]
                if isinstance(group, str)
                else [str(t).strip() for t in group]
            )
            parts = [t for t in parts if t][:20]
            if parts:
                result.append(parts)
        return result

    async def fetch(
        self,
        session: aiohttp.ClientSession | None = None,
        *,
        num: int = 1,
        tags: Any = None,
        keyword: str = "",
    ) -> list[FetchedImage]:
        """请求图源并下载图片，失败返回空列表

        keyword 是给图源做文本检索用的，对应 lolicon 的 keyword 参数。
        配置了多个镜像时按顺序尝试，某个镜像连不上或一张都下不下来就换下一个。
        """
        payload: dict[str, Any] = {
            "r18": 2 if self.r18 else 0,
            "num": max(1, min(int(num), 20)),
            "size": [self.size],
            "tag": self.parse_tags(tags),
            "excludeAI": bool(self.exclude_ai),
        }
        if keyword:
            payload["keyword"] = keyword

        own_session = session is None
        session = session or aiohttp.ClientSession()
        try:
            proxies = self.proxies or [""]
            for index, proxy in enumerate(proxies):
                if proxy:
                    payload["proxy"] = proxy
                else:
                    payload.pop("proxy", None)
                data = await self._request_json(session, payload)
                if not data:
                    continue
                results = await asyncio.gather(
                    *(self._download(session, entry) for entry in data)
                )
                ok = [r for r in results if r is not None]
                if ok:
                    if index > 0:
                        logger.info(f"[老婆图源] 已切换到备用镜像 {proxy or '默认'}")
                    return ok
                logger.warning(f"[老婆图源] 镜像 {proxy or '默认'} 下载失败，尝试下一个")
            return []
        finally:
            if own_session:
                await session.close()

    @staticmethod
    async def _request_json(
        session: aiohttp.ClientSession, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        for attempt in range(1, 4):
            try:
                async with session.post(
                    API_ENDPOINT,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as response:
                    response.raise_for_status()
                    body = await response.json()
                if body.get("error"):
                    logger.warning(f"[老婆图源] 图源返回错误：{body['error']}")
                    return []
                return body.get("data") or []
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning(f"[老婆图源] 请求失败（{attempt}/3）：{exc}")
                await asyncio.sleep(attempt * 2)
            except ValueError as exc:
                logger.warning(f"[老婆图源] 返回的不是 JSON：{exc}")
                return []
        return []

    async def _download(
        self, session: aiohttp.ClientSession, entry: dict[str, Any]
    ) -> FetchedImage | None:
        urls = entry.get("urls") or {}
        url = urls.get(self.size) or urls.get("regular") or urls.get("original")
        if not url:
            return None
        for attempt in range(1, 4):
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=120)
                ) as response:
                    response.raise_for_status()
                    data = await response.read()
                if not data:
                    continue
                if len(data) > MAX_IMAGE_BYTES:
                    logger.warning(f"[老婆图源] 图片过大，跳过：pid={entry.get('pid')}")
                    return None
                ext = str(entry.get("ext") or "jpg").lower()
                return FetchedImage(
                    data=data,
                    suffix=f".{ext}" if not ext.startswith(".") else ext,
                    pid=int(entry.get("pid") or 0),
                    title=str(entry.get("title") or ""),
                    author=str(entry.get("author") or ""),
                    tags=[str(t) for t in (entry.get("tags") or [])],
                    width=int(entry.get("width") or 0),
                    height=int(entry.get("height") or 0),
                )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning(
                    f"[老婆图源] 下载失败（{attempt}/3）pid={entry.get('pid')}：{exc}"
                )
                await asyncio.sleep(attempt * 2)
        return None

    @staticmethod
    def make_thumbnail(data: bytes) -> bytes:
        """审核页缩略图；没有 Pillow 时原样返回，前端也能显示"""
        if PILImage is None:
            return data
        try:
            with PILImage.open(io.BytesIO(data)) as im:
                im = im.convert("RGB")
                width, height = im.size
                if max(width, height) > THUMB_MAX_SIDE:
                    ratio = THUMB_MAX_SIDE / max(width, height)
                    im = im.resize(
                        (round(width * ratio), round(height * ratio)),
                        PILImage.LANCZOS,
                    )
                out = io.BytesIO()
                im.save(out, format="JPEG", quality=THUMB_QUALITY, optimize=True)
            return out.getvalue()
        except Exception:
            logger.debug("[老婆图源] 缩略图生成失败，改用原图", exc_info=True)
            return data

    @staticmethod
    def probe_size(data: bytes) -> tuple[int, int]:
        """读出图片真实尺寸，图源给的宽高偶尔不准"""
        if PILImage is None:
            return 0, 0
        try:
            with PILImage.open(io.BytesIO(data)) as im:
                return int(im.size[0]), int(im.size[1])
        except Exception:
            return 0, 0


def candidate_tags(tags: list[str]) -> list[str]:
    """挑出可能表示角色 / 作品的标签，交给视觉模型当候选名单

    让模型在候选里选，比让它凭空回忆角色名准得多，也省 token。
    """
    blocked = GENERIC_TAGS | BLOCKED_TAGS
    return [
        t
        for t in tags
        if t and 2 <= len(t) <= 40 and t.lower() not in blocked and not t.isdigit()
    ][:16]


def now_ts() -> float:
    return time.time()
