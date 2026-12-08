"""QQ 官方机器人 Markdown 图文发送。

QQ 官方机器人的 markdown 里不能直接写本地文件路径，图片必须是 QQ 认得的资源：
这里沿用塔罗牌插件的做法，先把图片上传成临时素材（media-images），拿到链接后
写进 markdown 正文，发送时再带 force_verify_image_resource 让 QQ 服务端转存。
少了这个参数，群里看到的就是裂图。

按钮不在这里构造，统一用 buttons.py（和塔罗 / 占卜插件同一套键盘格式）。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
from collections import OrderedDict
from typing import Any

import aiohttp
from astrbot.api import logger

from .image_hosting import CosImageHosting, upload_with_fallback

try:  # Pillow 是 AstrBot 的既有依赖，缺失时退化为原图上传
    from PIL import Image as PILImage
except Exception:  # pragma: no cover - 环境缺 Pillow 时不影响文字回复
    PILImage = None  # type: ignore[assignment]

# 支持原生 markdown + 内联键盘的平台
MD_PLATFORMS = {"qq_official", "qq_official_webhook"}

# QQ markdown 正文上限约 5KB，留余量给表情和转义
MAX_MD_CHARS = 4500

# 单张图片上传上限（QQ 临时素材限制）
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# 临时素材库最多 100 张，缓存超过这个数就删最旧的
MEDIA_CACHE_SIZE = 60

# 上传前压缩：长边 1280 足够手机上看得清，又能把 5MB 的原图压到几百 KB
UPLOAD_MAX_SIDE = 1280
UPLOAD_QUALITY = 86

CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

# QQ 临时素材真正接受的格式，其余一律转 jpg
UPLOAD_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def supports_markdown(event: Any) -> bool:
    """当前会话是不是 QQ 官方机器人"""
    try:
        return event.get_platform_name() in MD_PLATFORMS
    except Exception:
        return False


def _media_route(method: str, path: str, **params: Any) -> Any:
    """临时素材接口走 api.bot.qq.com，而不是默认的 sgroup 域名"""
    from botpy.http import Route

    class MediaRoute(Route):
        DOMAIN = "api.bot.qq.com"

    return MediaRoute(method, path, **params)


def _qq_group_route(method: str, path: str, **params: Any) -> Any:
    """群管理类接口（禁言等）同样走 api.bot.qq.com

    和群管插件用的是同一个域名，默认的 sgroup 域名不提供这些接口。
    """
    from botpy.http import Route

    class GroupRoute(Route):
        DOMAIN = "api.bot.qq.com"

    return GroupRoute(method, path, **params)


def markdown_image(url: str, alt: str, width: int, height: int | None = None) -> str:
    """拼 QQ 认的图片语法：![说明 #宽px #高px](链接)"""
    alt = (alt or "图片").replace("[", "(").replace("]", ")")
    if height:
        return f"![{alt} #{width}px #{height}px]({url})"
    return f"![{alt} #{width}px]({url})"


def fit_size(width: int, height: int, max_width: int) -> tuple[int, int]:
    """按最大宽度等比缩放，避免竖图被拉成一条"""
    if width <= 0 or height <= 0:
        return max_width, max_width
    if width <= max_width:
        return width, height
    return max_width, max(1, round(height * max_width / width))


def truncate_markdown(content: str, limit: int = MAX_MD_CHARS) -> str:
    """超长时截断，但不把 ![](...) 图片语法切坏（切坏会被 QQ 整条拒发）"""
    if len(content) <= limit:
        return content
    head = content[: limit - 20]
    # 若截断点落在图片语法中间，退回到这张图之前
    start = head.rfind("![")
    if start != -1 and head.find("](", start) != -1 and head.find(")", start) == -1:
        head = head[:start]
    return head.rstrip() + "\n\n*（内容过长，已省略部分）*"


def compress_image(data: bytes, suffix: str) -> tuple[bytes, str, int, int]:
    """压缩图片，返回 (数据, 文件名后缀, 宽, 高)

    失败或没有 Pillow 时原样返回，由上传接口自己判断大小。
    """
    if PILImage is None:
        return data, suffix or ".jpg", 0, 0
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            width, height = im.size
            im = im.convert("RGB")
            if max(width, height) > UPLOAD_MAX_SIDE:
                ratio = UPLOAD_MAX_SIDE / max(width, height)
                width, height = round(width * ratio), round(height * ratio)
                im = im.resize((width, height), PILImage.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=UPLOAD_QUALITY, optimize=True)
            compressed = out.getvalue()
        # 压完反而更大（本来就是小图）时用原图，但 bmp 这类 QQ 不认的格式
        # 必须统一转成 jpg，否则上传会被拒。
        if len(compressed) >= len(data) and suffix.lower() in UPLOAD_SUFFIXES:
            with PILImage.open(io.BytesIO(data)) as im:
                return data, suffix or ".jpg", im.size[0], im.size[1]
        return compressed, ".jpg", width, height
    except Exception:
        logger.debug("[老婆MD] 图片压缩失败，改用原图", exc_info=True)
        return data, suffix or ".jpg", 0, 0


class QQMarkdownSender:
    """把本地图片传成临时素材，再以 markdown + 内联键盘发出去"""

    def __init__(self, hosting: CosImageHosting | None = None) -> None:
        # 图床兜底（QQ 临时素材满额时改用 COS 签名链接），None 表示只用素材
        self._hosting = hosting
        # (bot 自身 id, md5) -> (url, image_id, 宽, 高)
        self._cache: OrderedDict[tuple[str, str], tuple[str, str, int, int]] = (
            OrderedDict()
        )
        self._lock = asyncio.Lock()

    # ---------- 上传 ----------

    @staticmethod
    def _api(event: Any) -> Any:
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        if api is None:
            raise RuntimeError("QQ 官方 Bot API 未就绪")
        return api

    async def url_for(self, event: Any, path: str) -> tuple[str, int, int] | None:
        """本地图片 -> (markdown 可用链接, 宽, 高)；失败返回 None"""
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            logger.warning(f"[老婆MD] 读不到图片：{path}")
            return None
        if not data:
            return None

        suffix = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path else ".jpg"
        data, suffix, width, height = await asyncio.to_thread(
            compress_image, data, suffix
        )
        if len(data) > MAX_UPLOAD_BYTES:
            logger.warning(f"[老婆MD] 图片超过 10MB，跳过：{path}")
            return None

        digest = hashlib.md5(data).hexdigest()
        bot_id = str(getattr(event, "get_self_id", lambda: "")() or "")
        key = (bot_id, digest)
        async with self._lock:
            cached = self._cache.get(key)
            if cached:
                self._cache.move_to_end(key)
                return cached[0], cached[2] or width, cached[3] or height

        try:
            url, image_id = await self._upload(event, data, path, suffix)
        except Exception:
            logger.error(f"[老婆MD] 上传图片失败：{path}", exc_info=True)
            return None

        async with self._lock:
            self._cache[key] = (url, image_id, width, height)
            overflow = []
            while len(self._cache) > MEDIA_CACHE_SIZE:
                _, (_, old_id, _, _) = self._cache.popitem(last=False)
                overflow.append(old_id)
        for old_id in overflow:
            asyncio.create_task(self._delete(event, old_id))
        return url, width, height

    async def _upload(
        self, event: Any, data: bytes, path: str, suffix: str
    ) -> tuple[str, str]:
        """QQ 临时素材优先；满额/失败时回退 COS 签名 URL（可在插件配置里关）"""

        async def _qq() -> tuple[str, str]:
            return await self._upload_qq(event, data, path, suffix)

        return await upload_with_fallback(
            self._hosting, _qq, data, suffix, tag="图文"
        )

    async def _upload_qq(
        self, event: Any, data: bytes, path: str, suffix: str
    ) -> tuple[str, str]:
        """media-images 三步上传：prepare -> PUT -> complete，返回 (url, image_id)"""
        api = self._api(event)
        content_type = CONTENT_TYPES.get(suffix, "image/jpeg")
        # 文件名后缀必须和 content_type 完全一致：压缩后多半变成 .jpg，
        # 若还沿用原图的 .png，QQ 会直接拒收（40035001 格式不支持）。
        stem = path.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in stem:
            stem = stem.rsplit(".", 1)[0]
        name = f"{stem}{suffix}"

        prepare = await api._http.request(
            _media_route("POST", "/v2/media-images/prepare"),
            json={
                "file_name": name,
                "file_size": len(data),
                "content_type": content_type,
                "md5": hashlib.md5(data).hexdigest(),
                "sha1": hashlib.sha1(data).hexdigest(),
            },
        )
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.put(
                prepare["presigned_url"],
                data=data,
                headers={"Content-Type": content_type},
            ) as response:
                if response.status >= 300:
                    raise RuntimeError(f"图片上传失败：HTTP {response.status}")
                etag = str(response.headers.get("ETag") or "").strip('"') or hashlib.md5(
                    data
                ).hexdigest()
        done = await api._http.request(
            _media_route("POST", "/v2/media-images/complete"),
            json={"upload_id": prepare["upload_id"], "md5": etag},
        )
        return done["url"], str(done.get("image_id") or "")

    async def _delete(self, event: Any, image_id: str) -> None:
        """清理临时素材；素材库有上限，不删会攒满"""
        if not image_id:
            return
        try:
            await self._api(event)._http.request(
                _media_route(
                    "DELETE", "/v2/media-images/{image_id}/delete", image_id=image_id
                )
            )
        except Exception as exc:
            logger.debug(f"[老婆MD] 临时素材 {image_id} 清理失败：{exc}")

    # ---------- 发送 ----------

    async def send(
        self,
        event: Any,
        content: str,
        keyboard: dict | None = None,
    ) -> bool:
        """发送 markdown（可带键盘），成功返回 True

        普通消息用 msg_id 被动回复；按钮点击是 Interaction，只认 event_id。
        """
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if raw is None:
            return False
        api = self._api(event)

        group_openid = getattr(raw, "group_openid", None)
        author = getattr(raw, "author", None)
        user_openid = getattr(raw, "user_openid", None) or getattr(
            author, "user_openid", None
        )

        payload: dict[str, Any] = {
            "markdown": {
                "content": truncate_markdown(content),
                # 没有这个参数，qqbot-media:// 不会被转存，群里看到的就是裂图
                "force_verify_image_resource": True,
            },
            "msg_type": 2,
            "msg_seq": random.randint(1, 10000),
        }

        message_id = str(
            getattr(getattr(event, "message_obj", None), "message_id", None)
            or getattr(raw, "id", None)
            or ""
        )
        if message_id:
            payload["msg_id"] = message_id
        else:
            event_id = str(getattr(raw, "event_id", None) or "")
            if event_id:
                payload["event_id"] = event_id

        if keyboard and keyboard.get("content", {}).get("rows"):
            payload["keyboard"] = keyboard

        try:
            if group_openid:
                await api.post_group_message(group_openid=group_openid, **payload)
            elif user_openid:
                await api.post_c2c_message(openid=user_openid, **payload)
            else:
                logger.warning("[老婆MD] 无法识别会话场景")
                return False
        except Exception as exc:
            text = str(exc)
            retryable = any(
                key in text
                for key in ("40034027", "不能回复消息", "msg_id", "事件不能回复")
            )
            if not retryable:
                logger.error(f"[老婆MD] 发送失败：{text[:200]}")
                return False
            # 被动回复窗口过期时改成主动消息，至少把内容发出去
            retry = dict(payload)
            retry.pop("msg_id", None)
            retry.pop("event_id", None)
            retry["msg_seq"] = random.randint(1, 10000)
            try:
                if group_openid:
                    await api.post_group_message(group_openid=group_openid, **retry)
                else:
                    await api.post_c2c_message(openid=user_openid, **retry)
            except Exception as retry_exc:
                logger.error(f"[老婆MD] 主动消息发送也失败：{retry_exc}")
                return False

        try:
            event._has_send_oper = True
        except Exception:
            pass
        return True
