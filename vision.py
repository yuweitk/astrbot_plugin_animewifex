"""用视觉模型给新图认角色。

单靠标签不可靠（一张图可能贴着十几个泛用标签，一个角色名都没有），
单靠模型也不可靠（冷门角色、原创角色经常认错）。所以两步走：

1. 把图源给的候选标签一起塞进提示词，让模型「在候选里选」而不是凭空回忆；
2. 模型给出的置信度低于阈值，或者它自己也说认不出，就留空等人工审核。

模型输出的永远是 JSON，解析失败就当没认出来，绝不让一个坏回复卡住整个流程。
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from dataclasses import dataclass
from typing import Any

import aiohttp

from astrbot.api import logger

# 单张图传给模型前先缩到这个尺寸，省 token 也够看清人物
VISION_MAX_SIDE = 768
VISION_QUALITY = 82
VISION_TIMEOUT = 90

# 低于这个置信度就不自动命名，直接进待审
MIN_CONFIDENCE = 0.6

PROMPT = """你是二次元图库的图片标注员。请看这张图，判断图中人物是哪个作品里的哪个角色。

参考信息（来自图源标签，可能是角色名、作品名，也可能只是泛用标签）：
{candidates}

只输出一个 JSON，不要任何解释：
{{"character": "角色中文名或日文名，认不出就填空字符串",
  "series": "作品名，认不出就填空字符串",
  "confidence": 0到1之间的小数,
  "nsfw": 是否是露骨色情内容 true/false,
  "note": "十个字以内的判断依据"}}

要求：
- character 和 series 必须是你能确认的，拿不准就留空，不要瞎猜
- 原创角色（不属于任何作品）把 series 填 "原创"
- confidence 是你对 character 判断的把握，不是对图片质量的评价"""


@dataclass
class VisionResult:
    character: str = ""
    series: str = ""
    confidence: float = 0.0
    nsfw: bool = False
    note: str = ""
    ok: bool = False  # 调用本身是否成功（与「认没认出来」无关）

    @property
    def usable(self) -> bool:
        """名字够可靠，可以直接用来命名文件"""
        return bool(self.character) and self.confidence >= MIN_CONFIDENCE and not self.nsfw


class VisionTagger:
    """把图发给 OpenAI 兼容的视觉模型，拿回角色 / 作品名"""

    def __init__(
        self,
        api_base: str,
        api_key: str,
        model: str,
        *,
        verify_nsfw: bool = True,
    ) -> None:
        self.api_base = (api_base or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.verify_nsfw = verify_nsfw

    @property
    def ready(self) -> bool:
        return bool(self.api_base and self.api_key and self.model)

    async def tag(
        self,
        session: aiohttp.ClientSession,
        image: bytes,
        candidates: list[str] | None = None,
    ) -> VisionResult:
        if not self.ready:
            return VisionResult(note="视觉模型未配置")
        payload = self._payload(image, candidates or [])
        for attempt in range(1, 3):
            try:
                async with session.post(
                    f"{self.api_base}/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    timeout=aiohttp.ClientTimeout(total=VISION_TIMEOUT),
                ) as response:
                    response.raise_for_status()
                    body = await response.json()
                text = (
                    body.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )
                return self._parse(text)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning(f"[老婆识别] 视觉模型请求失败（{attempt}/2）：{exc}")
                await asyncio.sleep(2 * attempt)
            except Exception as exc:
                logger.warning(f"[老婆识别] 视觉模型返回异常：{exc}")
                break
        return VisionResult(note="视觉模型调用失败")

    def _payload(self, image: bytes, candidates: list[str]) -> dict[str, Any]:
        mime = _guess_mime(image)
        data_uri = f"data:{mime};base64,{base64.b64encode(image).decode()}"
        ref = "、".join(candidates) if candidates else "（无）"
        return {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_uri}},
                        {"type": "text", "text": PROMPT.format(candidates=ref)},
                    ],
                }
            ],
            "max_tokens": 200,
            "temperature": 0.2,
        }

    @staticmethod
    def _parse(text: str) -> VisionResult:
        match = re.search(r"\{.*\}", text or "", re.S)
        if not match:
            return VisionResult(note="模型没有返回 JSON")
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return VisionResult(note="模型返回的 JSON 解析失败")
        try:
            confidence = float(data.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        return VisionResult(
            character=str(data.get("character") or "").strip(),
            series=str(data.get("series") or "").strip(),
            confidence=max(0.0, min(1.0, confidence)),
            nsfw=bool(data.get("nsfw")) if data.get("nsfw") is not None else False,
            note=str(data.get("note") or "").strip()[:40],
            ok=True,
        )


def _guess_mime(data: bytes) -> str:
    if data[:8].startswith(b"\x89PNG"):
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def shrink_for_vision(data: bytes) -> bytes:
    """缩到能看清人物的大小；缩不了就原样传"""
    try:
        from PIL import Image as PILImage
        import io
    except Exception:
        return data
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            width, height = im.size
            if max(width, height) > VISION_MAX_SIDE:
                ratio = VISION_MAX_SIDE / max(width, height)
                im = im.resize(
                    (round(width * ratio), round(height * ratio)), PILImage.LANCZOS
                )
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=VISION_QUALITY, optimize=True)
        return out.getvalue()
    except Exception:
        return data

