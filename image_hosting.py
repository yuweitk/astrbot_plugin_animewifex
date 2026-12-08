"""腾讯云 COS 图床兜底。

QQ 官方机器人的临时素材库只有 100 张（每个机器人），发图多了会报 40035007。
这里的策略是：**优先走 QQ 临时素材**，失败/满额时把图片传到 COS，改用
带签名的 HTTPS 链接（默认 3 天有效期）写进 markdown 正文。

配置项（在插件配置面板里改，`_conf_schema.json` 已声明）：

    image_hosting_enabled      总开关，关掉就只走 QQ 素材（老行为）
    image_hosting_env_path     凭证文件路径，默认 /root/AstrBot/data/image_hosting.env
    image_hosting_signed_ttl   签名有效期（秒），默认 259200 = 3 天
    image_hosting_force_cos    强制走 COS，用于测试兜底链路

凭证文件是 KEY=VALUE 的 env 格式，至少要有：

    TENCENT_COS_SECRET_ID / TENCENT_COS_SECRET_KEY
    TENCENT_COS_BUCKET / TENCENT_COS_REGION
    TENCENT_COS_PREFIX（可选，默认 bot-images/）
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger

DEFAULT_ENV_PATH = "/root/AstrBot/data/image_hosting.env"
DEFAULT_TTL = 259200  # 3 天

REQUIRED_KEYS = (
    "TENCENT_COS_SECRET_ID",
    "TENCENT_COS_SECRET_KEY",
    "TENCENT_COS_BUCKET",
    "TENCENT_COS_REGION",
)

CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


@dataclass
class HostingConfig:
    """从插件配置里读出来的图床设置"""

    enabled: bool = True
    env_path: str = DEFAULT_ENV_PATH
    ttl: int = DEFAULT_TTL
    force_cos: bool = False

    @property
    def disabled(self) -> bool:
        return not self.enabled and not self.force_cos


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "开启", "是")
    return bool(value)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def from_plugin_config(config: Any) -> HostingConfig:
    """把插件配置 dict 转成 HostingConfig，缺项走默认值"""
    get = config.get if isinstance(config, dict) else (lambda _k, d=None: d)
    return HostingConfig(
        enabled=_as_bool(get("image_hosting_enabled", True), True),
        env_path=str(get("image_hosting_env_path", DEFAULT_ENV_PATH) or DEFAULT_ENV_PATH),
        ttl=_as_int(get("image_hosting_signed_ttl", DEFAULT_TTL), DEFAULT_TTL),
        force_cos=_as_bool(get("image_hosting_force_cos", False), False),
    )


def _data_dir() -> Path:
    """插件目录的上一级就是 AstrBot 的 data 目录"""
    return Path(__file__).resolve().parent.parent


def resolve_env_path(env_path: str) -> Path:
    """支持 ~、绝对路径，以及相对于 data 目录的写法（如 image_hosting.env）"""
    raw = (env_path or DEFAULT_ENV_PATH).strip()
    path = Path(os.path.expanduser(raw))
    if path.is_absolute():
        return path
    return _data_dir() / path


def load_env(env_path: str, extra_candidates: tuple[str, ...] = ()) -> dict[str, str]:
    """读凭证：先用配置里的路径，再试几个历史默认位置，最后让 os.environ 覆盖"""
    values: dict[str, str] = {}
    candidates = [resolve_env_path(env_path), *map(Path, extra_candidates)]
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            for line in candidate.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
            if values:
                break
        except OSError as exc:
            logger.warning(f"[图床] 读取凭证失败 {candidate}: {exc}")
    for key in (*REQUIRED_KEYS, "TENCENT_COS_PREFIX", "TENCENT_COS_SIGNED_TTL"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


class CosImageHosting:
    """把本地图片传到 COS，返回可直接放进 markdown 的签名链接"""

    def __init__(self, config: HostingConfig, tag: str = "bot") -> None:
        self.config = config
        self.tag = tag or "bot"
        self._env_cache: dict[str, str] | None = None

    # ---------- 状态 ----------

    @property
    def env(self) -> dict[str, str]:
        if self._env_cache is None:
            self._env_cache = load_env(self.config.env_path)
        return self._env_cache

    def missing_keys(self) -> list[str]:
        return [key for key in REQUIRED_KEYS if not self.env.get(key)]

    @property
    def ready(self) -> bool:
        if self.missing_keys():
            return False
        try:
            import qcloud_cos  # noqa: F401
        except ImportError:
            return False
        return True

    def status_text(self) -> str:
        missing = self.missing_keys()
        if missing:
            return f"凭证不完整（缺 {', '.join(missing)}，路径 {resolve_env_path(self.config.env_path)}）"
        try:
            import qcloud_cos  # noqa: F401
        except ImportError:
            return "cos-python-sdk-v5 未安装"
        return f"就绪（{self.env.get('TENCENT_COS_BUCKET')}）"

    # ---------- 上传 ----------

    def _client(self) -> Any:
        from qcloud_cos import CosConfig, CosS3Client

        return CosS3Client(
            CosConfig(
                Region=self.env["TENCENT_COS_REGION"],
                SecretId=self.env["TENCENT_COS_SECRET_ID"],
                SecretKey=self.env["TENCENT_COS_SECRET_KEY"],
                Scheme="https",
            )
        )

    def build_key(self, suffix: str) -> str:
        prefix = (self.env.get("TENCENT_COS_PREFIX") or "bot-images/").strip("/")
        tag = "".join(ch for ch in self.tag if ch.isalnum() or ch in "-_") or "bot"
        return f"{prefix}/{tag}/{datetime.now():%Y%m%d}/{uuid.uuid4().hex}{suffix}"

    def upload_sync(self, data: bytes, suffix: str) -> str:
        """同步上传，调用方需自己放进线程池（QQ 侧代码都是 async）"""
        missing = self.missing_keys()
        if missing:
            raise RuntimeError(
                f"图床凭证未配置（缺 {', '.join(missing)}），"
                f"请在插件配置里检查 image_hosting_env_path"
            )
        try:
            client = self._client()
        except ImportError as exc:  # pragma: no cover - 依赖缺失
            raise RuntimeError(f"cos-python-sdk-v5 未安装：{exc}") from exc

        suffix = (suffix or ".jpg").lower()
        if suffix not in CONTENT_TYPES:
            suffix = ".jpg"
        key = self.build_key(suffix)
        ttl = self.config.ttl if self.config.ttl and self.config.ttl > 0 else DEFAULT_TTL

        client.put_object(
            Bucket=self.env["TENCENT_COS_BUCKET"],
            Key=key,
            Body=data,
            ContentType=CONTENT_TYPES[suffix],
        )
        return client.get_presigned_url(
            Bucket=self.env["TENCENT_COS_BUCKET"],
            Key=key,
            Method="GET",
            Expired=ttl,
        )

    async def upload(self, data: bytes, suffix: str) -> str:
        """异步入口：上传不阻塞事件循环"""
        return await asyncio.to_thread(self.upload_sync, data, suffix)


async def upload_with_fallback(
    hosting: CosImageHosting | None,
    upload_qq: Any,
    data: bytes,
    suffix: str,
    tag: str = "图片",
) -> tuple[str, str]:
    """通用编排：QQ 素材优先，失败回退 COS。

    upload_qq 是一个无参可等待对象（lambda: self._upload_qq(...)），
    返回 (url, image_id)。回退成功时 image_id 为空串。
    """
    if hosting is not None and hosting.config.force_cos:
        url = await hosting.upload(data, suffix)
        logger.info(f"[图床] {tag} 强制走 COS：{url.split('?')[0]}")
        return url, ""

    try:
        return await upload_qq()
    except Exception as exc:
        if hosting is None or hosting.config.disabled:
            raise
        logger.warning(f"[图床] {tag} QQ 临时素材失败（{exc}），改走 COS")
        url = await hosting.upload(data, suffix)
        logger.info(f"[图床] {tag} COS 兜底成功：{url.split('?')[0]}")
        return url, ""
