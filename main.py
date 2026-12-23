import asyncio
import os
import random
import re
import unicodedata
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp

from astrbot.api import logger, AstrBotConfig
from astrbot.api.star import Star, Context, StarTools
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.event.filter import EventMessageType
from astrbot.api.message_components import At, Plain, Image

from .buttons import build_keyboard, resolve_wake_prefix
from .nickname_norm import (
    candidate_keys as _candidate_keys,
    fold_name as _fold_name,
    loose_key as _loose_key,
    name_key as _name_key,
    similarity as _name_similarity,
)
from .crawl_service import CrawlScheduler, CrawlService
from .crawler import DEFAULT_HOT_TAGS, SetuClient
from .gallery_api import GalleryApiMixin
from .gallery_store import GalleryStore
from .vision import VisionTagger
from .image_hosting import CosImageHosting, from_plugin_config
from .qqmd import (
    QQMarkdownSender,
    _qq_group_route,
    fit_size,
    markdown_image,
    supports_markdown,
)
from .render import (
    DEFAULT_IMAGE_TYPE,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_RENDER_TIMEOUT,
    DEFAULT_SCALE,
    DEFAULT_TEMPLATE,
    IMAGE_TYPES,
    RANDOM_TEMPLATE,
    RENDER_ATTEMPTS,
    SCALE_LEVELS,
    ThumbnailStore,
    image_url,
    list_templates,
    load_card_template,
    load_rendered,
    render_options,
    store_card,
)
from .storage import (
    DataUnreadable,
    apply_gallery_cleanup,
    backup_file,
    format_wife,
    get_today,
    has_today_wife,
    is_image_name,
    load_json,
    migrate_wife_data,
    normalize_profile,
    parse_image_list,
    plan_gallery_cleanup,
    sanitize_group_records,
    save_json,
    save_text,
    seconds_until_next_midnight,
    split_wife_key,
    streak_count,
    unlock_stamp,
    wife_key,
)
from .texts import fill_text, load_texts, split_at
from .views import (
    ListView,
    gallery_view,
    group_gallery_view,
    group_wives_view,
    help_view,
    pick_boards,
    rank_view,
)

# 插件类必须定义在 main.py：这里放插件类、配置读取、指令分发，以及各条指令的处理
# （要加群锁、读写群数据的部分）。不保存状态的部分在别的文件里：
#   storage.py  数据文件的读写与记录结构
#   texts.py    帮助内容、可自定义的回复与提示文案
#   views.py    列表类回复（帮助、群老婆、图鉴、排行）的文字与卡片内容
#   render.py   图片渲染辅助（模板、截图参数、缩略图）

# IANA 时区数据由 requirements.txt 声明的 tzdata 保证
DEFAULT_TIMEZONE = "Asia/Shanghai"

# 下面四项是默认值，实际数值来自插件配置（见 _init_config）
# 图鉴每页显示的老婆数量
GALLERY_PAGE_SIZE = 20
# 综合排行每个榜单显示的人数 / 单独查看某个榜单时显示的人数
RANK_TOP_N = 5
RANK_SINGLE_TOP_N = 10
# 群老婆一览每页显示的老婆数，避免大群刷屏
GROUP_WIVES_MAX_LINES = 30

# 撞老婆播报中最多列出的群友数量
CLASH_MAX_NAMES = 5
# 清理图鉴的预览和结果里，改名、删除各举几个例子
CLEANUP_EXAMPLES = 5
# 清理图鉴的预览在这么多秒内有效：「清理图鉴 确认」只执行这段时间里预览过的方案
CLEANUP_CONFIRM_SECONDS = 600
# 图片列表缓存的有效期（秒），过期后下次抽老婆时在后台重新获取
LIST_CACHE_SECONDS = 3600
# 后台刷新图片列表的最短间隔（秒）：图床连不上时，不让每一次抽老婆都去连一遍
LIST_RETRY_SECONDS = 60

# 指令后面允许带的参数种类，用于判断一句话是不是指令（闲聊里碰巧以指令开头的不算）
ARG_NONE = "none"  # 不带文字参数（可以 @人）
ARG_NAME = "name"  # 可以空一格再写昵称
ARG_PAGE = "page"  # 可以带页码
ARG_BOARD = "board"  # 可以带榜单名
ARG_CONFIRM = "confirm"  # 可以带「确认」
CONFIRM_WORD = "确认"
# 指令末尾可以带的标点和语气符号，「抽老婆！」「抽老婆~」同样算指令
# 群成员身份查询：查到缓存 5 分钟，查不到（多半是接口没开权限）缓存半小时
ROLE_CACHE_SECONDS = 300
ROLE_FAIL_CACHE_SECONDS = 1800
ROLE_LOOKUP_TIMEOUT = 3

TRAILING_PUNCT = " \t\r\n!！?？。.~～,，、…"

def _distance(a: str, b: str) -> int:
    """编辑距离（只用于短昵称的相似提示）"""
    if a == b:
        return 0
    if not a or not b:
        return max(len(a), len(b))
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(
                min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            )
        prev = cur
    return prev[-1]

# 页码只认独立的一段（「2」「第2页」）；限制位数，避免超长数字串触发整数转换上限
PAGE_TOKEN = re.compile(r"第?(\d{1,6})页?")
# 榜单参数：若干个榜单名，可带「榜」字和分隔符；开头的「榜」是为了让「老婆排行榜」也能用
BOARD_ARG = re.compile(r"榜?(?:[\s/、,，]*(?:图鉴|牛王|苦主)榜?)*")

# 可以单独指定「始终发文字」的列表类指令
VIEW_COMMANDS = ("老婆帮助", "群老婆", "老婆图鉴", "群老婆图鉴", "老婆排行")


# ==================== QQ 官方 Markdown 按钮 ====================
# 和塔罗 / 占卜插件共用同一套键盘格式：command 动作直接发一条指令，
# 所以 value 里不能带斜杠，要跟 _init_commands 里的指令名完全一致。


def _md_button(button_id: str, label: str, value: str, style: str, row: int) -> dict:
    return {
        "id": button_id,
        "label": label,
        "action": "command",
        "value": value,
        "style": style,
        "row": row,
    }


# 主菜单：三行九键，抽/查/群看、牛/复仇/换、图鉴/群图鉴/排行
def _menu(draw="抽老婆", check="查老婆", group="群老婆",
          revenge="复仇", change="换老婆", swap="交换老婆",
          gallery="老婆图鉴", group_gallery="群老婆图鉴", rank="老婆排行",
          with_admin=True):
    """三行九宫格；默认在最下面再加一行管理键

    管理指令（重置次数、NTR 开关、清理图鉴）平时用不到，但总得有个入口，
    所以在每个指令的键盘末尾都挂一行，不用专门去记指令名。
    with_admin=False 用于管理层指令自己的键盘，避免重复堆叠。
    """
    buttons = [
        _md_button("draw", "抽老婆", draw, "primary", 0),
        _md_button("check", "查老婆", check, "default", 0),
        _md_button("group", "群老婆", group, "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "danger", 1),
        _md_button("revenge", "复仇", revenge, "default", 1),
        _md_button("change", "换老婆", change, "default", 1),
        _md_button("gallery", "老婆图鉴", gallery, "success", 2),
        _md_button("group_gallery", "群图鉴", group_gallery, "default", 2),
        _md_button("rank", "老婆排行", rank, "default", 2),
    ]
    if with_admin:
        buttons += _admin_row(3)
        buttons += _bottom_row(4, swap)
    return buttons


def _admin_row(row: int) -> list[dict]:
    """管理功能：第四行放重置与清理

    NTR 开关属于全群开关，和「交换老婆」一起放在最后一行，
    两个都是群级操作，凑一行看着也整齐。
    """
    return [
        _md_button("reset_ntr", "重置牛", "重置牛", "default", row),
        _md_button("reset_change", "重置换", "重置换", "default", row),
        _md_button("clean", "清理图鉴", "清理图鉴", "default", row),
    ]


def _bottom_row(row: int, swap: str = "交换老婆", label: str = "交换老婆") -> list[dict]:
    """最后一行：NTR 开关 + 交换老婆，两个群级操作并排

    swap 是按钮发出的指令，label 是按钮上显示的字（交换老婆页里叫「再发起交换」）。
    """
    return [
        _md_button("toggle_ntr", "NTR开关", "切换ntr开关状态", "default", row),
        _md_button("swap", label, swap, "default", row),
    ]


MD_BUTTONS = {
    "抽老婆": [
        _md_button("again", "再抽一次", "抽老婆", "primary", 0),
        _md_button("check", "查老婆", "查老婆", "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "danger", 0),
        _md_button("revenge", "复仇", "复仇", "default", 1),
        _md_button("change", "换老婆", "换老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
        _md_button("gallery", "老婆图鉴", "老婆图鉴", "success", 2),
        _md_button("group_gallery", "群图鉴", "群老婆图鉴", "default", 2),
        _md_button("rank", "老婆排行", "老婆排行", "default", 2),
        *_admin_row(3),
        *_bottom_row(4),
    ],
    "查老婆": _menu(),
    "群老婆": _menu(),
    "老婆图鉴": _menu(),
    "群老婆图鉴": _menu(),
    "老婆排行": _menu(),
    "老婆帮助": _menu(),
    # 牛老婆：牛的结果不带目标，所以这里的「牛老婆」键只给提示本身用
    "牛老婆": _menu(),
    "换老婆": _menu(),
    "复仇": _menu(),
    # 交换页：每行三个，长标签每行只有一个
    # 发起交换之后，收消息的人要能直接点：最后一行给同意 / 拒绝
    "交换老婆": [
        _md_button("requests", "查看请求", "查看交换请求", "primary", 0),
        _md_button("check", "查老婆", "查老婆", "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "danger", 0),
        _md_button("draw", "抽老婆", "抽老婆", "primary", 1),
        _md_button("change", "换老婆", "换老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
        _md_button("gallery", "老婆图鉴", "老婆图鉴", "success", 2),
        _md_button("group_gallery", "群图鉴", "群老婆图鉴", "default", 2),
        _md_button("rank", "老婆排行", "老婆排行", "default", 2),
        _md_button("agree", "同意交换", "同意交换", "success", 3),
        _md_button("reject", "拒绝交换", "拒绝交换", "danger", 3),
    ],
    # 交换请求列表里每一行都能一键同意 / 拒绝
    "查看交换请求": [
        _md_button("swap", "发起交换", "交换老婆", "primary", 0),
        _md_button("check", "查老婆", "查老婆", "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "danger", 0),
        _md_button("draw", "抽老婆", "抽老婆", "default", 1),
        _md_button("gallery", "老婆图鉴", "老婆图鉴", "success", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
    ],
    # 同意 / 拒绝交换：这两个指令要用 @ 指定对方，键盘代替不了，
    # 所以按钮只负责把指令打到输入框，剩下的由用户点人
    "同意交换": [
        _md_button("agree", "同意交换", "同意交换", "success", 0),
        _md_button("check", "查老婆", "查老婆", "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "danger", 0),
        _md_button("draw", "抽老婆", "抽老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
        _md_button("swap", "交换老婆", "交换老婆", "default", 1),
    ],
    "拒绝交换": [
        _md_button("reject", "拒绝交换", "拒绝交换", "danger", 0),
        _md_button("check", "查老婆", "查老婆", "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "danger", 0),
        _md_button("draw", "抽老婆", "抽老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
        _md_button("swap", "交换老婆", "交换老婆", "default", 1),
    ],
    # 管理类：重置次数
    "重置牛": [
        _md_button("reset_ntr", "再重置牛", "重置牛", "danger", 0),
        _md_button("reset_change", "重置换", "重置换", "default", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "default", 0),
        _md_button("draw", "抽老婆", "抽老婆", "primary", 1),
        _md_button("check", "查老婆", "查老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
    ],
    "重置换": [
        _md_button("reset_change", "再重置换", "重置换", "danger", 0),
        _md_button("reset_ntr", "重置牛", "重置牛", "default", 0),
        _md_button("change", "换老婆", "换老婆", "default", 0),
        _md_button("draw", "抽老婆", "抽老婆", "primary", 1),
        _md_button("check", "查老婆", "查老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
    ],
    # 切换 NTR 开关：指令表里有两种大小写，按钮统一用常见的那种
    "切换ntr开关状态": [
        _md_button("toggle", "再切换一次", "切换ntr开关状态", "danger", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "default", 0),
        _md_button("draw", "抽老婆", "抽老婆", "primary", 0),
        _md_button("check", "查老婆", "查老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
    ],
    "切换NTR开关状态": [
        _md_button("toggle", "再切换一次", "切换NTR开关状态", "danger", 0),
        _md_button("ntr", "牛老婆", "牛老婆", "default", 0),
        _md_button("draw", "抽老婆", "抽老婆", "primary", 0),
        _md_button("check", "查老婆", "查老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
    ],
    # 清理图鉴要带「确认」才执行，按钮直接把确认发过去
    "清理图鉴": [
        _md_button("clean_confirm", "确认清理", "清理图鉴 确认", "danger", 0),
        _md_button("draw", "抽老婆", "抽老婆", "primary", 0),
        _md_button("gallery", "老婆图鉴", "老婆图鉴", "success", 0),
        _md_button("check", "查老婆", "查老婆", "default", 1),
        _md_button("group", "群老婆", "群老婆", "default", 1),
    ],
}

# 没在表里的指令用这一套按钮
MD_BUTTONS_DEFAULT = _menu()

# markdown 正文里的标题
MD_TITLES = {
    "抽老婆": "今日老婆",
    "查老婆": "查老婆",
    "牛老婆": "牛老婆",
    "复仇": "复仇",
    "换老婆": "换老婆",
    "交换老婆": "交换老婆",
    "查看交换请求": "交换请求",
    "群老婆": "今日群老婆",
    "老婆图鉴": "老婆图鉴",
    "群老婆图鉴": "群老婆图鉴",
    "老婆排行": "老婆排行",
    "老婆帮助": "老婆帮助",
}



# ==================== 主插件类 ====================


class WifePlugin(GalleryApiMixin, Star):
    """二次元老婆插件主类"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._init_config()
        self._init_commands()
        self._init_storage()
        # QQ 官方机器人的 markdown 图片床（本地图先传临时素材再写进正文）
        self._hosting = CosImageHosting(
            from_plugin_config(self.config), tag="animewifex"
        )
        self.md_sender = QQMarkdownSender(self._hosting)
        # {群: (预览过的清理方案, 预览的时间)}，见 clean_gallery
        self._cleanup_previews = {}
        # {(group_openid, member_openid): (过期时间, 角色)}，QQ 官方机器人查身份用
        self._role_cache = {}
        self._daily_cleanup_task = None
        # 正在刷新图片列表的任务，以及最近一次开始刷新的时间（time.monotonic）
        self._list_refresh_task = None
        self._list_tried_at = None

    async def initialize(self):
        """插件加载完成后启动每天零点的清理任务、抓图定时任务与网页接口

        放在这里而不是 __init__：加载流程在实例化之后还有别的步骤，
        中途失败的话，__init__ 里启动的任务没有人来取消。
        """
        if self._daily_cleanup_task is None or self._daily_cleanup_task.done():
            self._daily_cleanup_task = asyncio.create_task(self._daily_cleanup_loop())
        self._init_gallery()
        self._register_gallery_api()

    def _init_gallery(self):
        """初始化抓图服务与定时任务"""
        client = SetuClient(
            size=self.crawl_size,
            proxy=self.crawl_proxies or "i.pixiv.nl",
            r18=self.crawl_allow_r18,
            exclude_ai=self.crawl_exclude_ai,
        )
        self.tagger = self._build_tagger()
        self.crawl_service = CrawlService(
            self.gallery,
            client=client,
            tagger=self.tagger,
            use_vision=self.crawl_use_vision,
        )
        self.crawl_scheduler = CrawlScheduler(self.crawl_service, self._crawl_options)
        if self.crawl_enabled:
            self.crawl_scheduler.start()
            logger.info(
                f"[老婆图库] 定时抓图已启用，每 {self.crawl_interval_hours} 小时 "
                f"{self.crawl_num} 张"
            )

    def _crawl_options(self) -> tuple[float, int, Any, str]:
        """定时任务每一轮读一次配置，改 WebUI 配置后无需重启即可生效"""
        interval = self._conf_int("crawl_interval_hours", 24, 1, 720)
        if not bool(self.config.get("crawl_enabled", False)):
            interval = 0
        return (
            interval,
            self._conf_int("crawl_num", 10, 1, 20),
            self.config.get("crawl_tags") or DEFAULT_HOT_TAGS,
            str(self.config.get("crawl_keyword") or "").strip(),
        )

    def _build_tagger(self) -> VisionTagger | None:
        """找到可用的视觉模型；找不到就返回 None，抓图时只按标签命名

        密钥与接口地址一律从 AstrBot 已配置的服务提供商里取，
        不在插件配置里再存一份，免得两处不一致。
        """
        if not self.crawl_use_vision:
            return None
        found = self._auto_vision_provider()
        if not found:
            logger.info("[老婆图库] 没有可用的视觉模型，新图将只按标签命名")
            return None
        api_base, api_key, model = found
        tagger = VisionTagger(api_base, api_key, model)
        return tagger if tagger.ready else None

    def _auto_vision_provider(self) -> tuple[str, str, str] | None:
        """从 AstrBot 已配置的模型里挑一个支持图片输入的，返回 (base, key, model)"""
        try:
            global_config = self.context.get_config()
        except Exception:
            return None
        providers = global_config.get("provider") or []
        sources = {
            str(s.get("id")): s for s in (global_config.get("provider_sources") or [])
        }
        wanted = self.vision_provider_id
        candidates = providers
        if wanted:
            candidates = [p for p in providers if str(p.get("id")) == wanted]
        for provider in candidates:
            modalities = provider.get("modalities") or []
            if "image" not in modalities:
                continue
            source = sources.get(str(provider.get("provider_source_id") or ""))
            if not source:
                continue
            key = source.get("key")
            key = key[0] if isinstance(key, list) and key else key
            base = str(source.get("api_base") or "").rstrip("/")
            model = str(provider.get("model") or "")
            if base and key and model:
                logger.info(f"[老婆图库] 视觉模型选用 {provider.get('id')}")
                return base, str(key), model
        return None

    def _init_config(self):
        """初始化配置参数（带默认值兜底，避免配置缺项导致加载失败）"""
        self.tz = self._resolve_timezone()
        admins = self.config.get("admins")
        self.admins = [str(x) for x in admins] if isinstance(admins, list) else []
        self.need_prefix = bool(self.config.get("need_prefix", False))
        self.ntr_max = self._conf_int("ntr_max", 3, 0)
        self.ntr_possibility = self._conf_float("ntr_possibility", 0.20, 0.0, 1.0)
        # 对同一人每连续牛成功一次，成功率降低的比例；0 表示不递减
        self.ntr_streak_penalty = self._conf_float("ntr_streak_penalty", 0.5, 0.0, 1.0)
        # 复仇成功率 = 牛老婆成功率 × 该倍率；0 表示关闭复仇
        self.revenge_multiplier = self._conf_float("revenge_multiplier", 2.0, 0.0)
        self.change_max_per_day = self._conf_int("change_max_per_day", 3, 0)
        self.swap_max_per_day = self._conf_int("swap_max_per_day", 2, 0)
        self.reset_max_uses_per_day = self._conf_int("reset_max_uses_per_day", 3, 0)
        self.reset_success_rate = self._conf_float("reset_success_rate", 0.30, 0.0, 1.0)
        self.reset_mute_duration = self._conf_int("reset_mute_duration", 300, 0)
        self.clash_notice = bool(self.config.get("clash_notice", True))
        # 列表类回复（帮助、群老婆、图鉴、排行）的展示方式："image" 或 "text"
        mode = str(self.config.get("render_mode", "image")).strip().lower()
        self.render_mode = "text" if mode in ("text", "文字") else "image"
        # 图片卡片用哪套模板；RANDOM_TEMPLATE 表示每次随机。名字是否有效到渲染时再核对
        self.card_template = (
            str(self.config.get("card_template") or DEFAULT_TEMPLATE).strip().lower()
        )
        # 「每次随机」时参与抽取的模板；空表示全部
        pool = self.config.get("random_templates")
        self.random_templates = (
            [str(x).strip().lower() for x in pool] if isinstance(pool, list) else []
        )
        # 图片输出：清晰度、格式、质量、超时、发送方式
        self.render_scale = self._conf_choice("render_scale", SCALE_LEVELS, DEFAULT_SCALE)
        self.render_image_type = self._conf_choice(
            "render_image_type", IMAGE_TYPES, DEFAULT_IMAGE_TYPE
        )
        self.render_jpeg_quality = self._conf_int(
            "render_jpeg_quality", DEFAULT_JPEG_QUALITY, 1, 100
        )
        self.render_timeout = self._conf_int(
            "render_timeout", DEFAULT_RENDER_TIMEOUT, 10, 120
        )
        # 成品图片怎么交给 AstrBot：存成本地文件，或在内存里转成 Base64
        self.render_send_mode = self._conf_choice(
            "render_send_mode", ("file", "base64"), "file"
        )
        # 图片由插件自己发出并检查结果，发送失败时这一次改发文字
        self.render_send_fallback = bool(self.config.get("render_send_fallback", True))
        # 图片模式下仍然始终发文字的指令
        text_commands = self.config.get("render_text_commands")
        self.render_text_commands = {
            str(x).strip()
            for x in (text_commands if isinstance(text_commands, list) else [])
        } & set(VIEW_COMMANDS)
        # 回复与提示文案 {文案键: 文字}：没填或填的不是文字时用默认文案
        self.reply_texts = load_texts(self.config)
        # 各类列表的条目上限；上限同时决定了图片的最大长度，所以限制在合理范围内
        self.group_wives_max = self._conf_int(
            "group_wives_max", GROUP_WIVES_MAX_LINES, 4, 40
        )
        self.gallery_page_size = self._conf_int(
            "gallery_page_size", GALLERY_PAGE_SIZE, 4, 40
        )
        self.rank_top_n = self._conf_int("rank_top_n", RANK_TOP_N, 3, 10)
        self.rank_single_top_n = self._conf_int(
            "rank_single_top_n", RANK_SINGLE_TOP_N, 3, 30
        )
        base_url = (
            self.config.get("image_base_url")
            or "https://cdn.jsdmirror.com/gh/monbed/wife@main"
        )
        self.image_base_url = str(base_url).rstrip("/") + "/"
        self.image_list_url = str(
            self.config.get("image_list_url") or "https://animewife.dpdns.org/list.txt"
        )
        # QQ 官方机器人：md 图文 + 按钮；其他平台仍走原来的图文消息链
        self.qq_md_enabled = bool(self.config.get("qq_md_enabled", True))
        # markdown 里老婆图片的显示宽度
        self.qq_md_image_width = self._conf_int("qq_md_image_width", 300, 100, 640)
        # ==================== 图库抓取与审核 ====================
        self.crawl_enabled = bool(self.config.get("crawl_enabled", False))
        self.crawl_interval_hours = self._conf_int("crawl_interval_hours", 24, 1, 720)
        self.crawl_num = self._conf_int("crawl_num", 10, 1, 20)
        self.crawl_tags = self.config.get("crawl_tags") or ""
        self.crawl_keyword = str(self.config.get("crawl_keyword") or "").strip()
        self.crawl_size = str(self.config.get("crawl_size") or "regular").strip()
        raw_proxy = self.config.get("crawl_proxy", "i.pixiv.nl\ni.pixiv.re")
        if isinstance(raw_proxy, str):
            raw_proxy = [x for x in raw_proxy.replace("，", ",").splitlines() for x in x.split(",")]
        self.crawl_proxies = [str(x).strip() for x in (raw_proxy or []) if str(x).strip()]
        self.crawl_proxy = self.crawl_proxies[0] if self.crawl_proxies else ""
        self.crawl_exclude_ai = bool(self.config.get("crawl_exclude_ai", True))
        self.crawl_use_vision = bool(self.config.get("crawl_use_vision", True))
        self.crawl_allow_r18 = bool(self.config.get("crawl_allow_r18", False))
        self.crawl_auto_approve = bool(self.config.get("crawl_auto_approve", False))
        # 视觉模型：provider_id 留空时自动挑一个支持图片输入的模型
        self.vision_provider_id = str(self.config.get("vision_provider_id") or "").strip()
        self.vision_model = str(self.config.get("vision_model") or "").strip()

    def _conf_float(
        self, key: str, default: float, low: float, high: float | None = None
    ) -> float:
        """读取数值型配置并限制在 [low, high] 内，类型不对或不是有效数字时用默认值"""
        value = self.config.get(key, default)
        if isinstance(value, bool):
            # 布尔值不是有效的数字配置，不能让 True 被当成 1
            value = default
        elif not isinstance(value, (int, float)):
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = default
        if value != value:  # NaN
            value = default
        value = max(low, value)
        return value if high is None else min(high, value)

    def _conf_int(
        self, key: str, default: int, low: int, high: int | None = None
    ) -> int:
        """读取整数配置并限制在 [low, high] 内，类型不对时用默认值"""
        value = self._conf_float(key, default, low, high)
        try:
            return int(value)
        except (OverflowError, ValueError):
            return default

    def _conf_choice(self, key: str, choices, default: str) -> str:
        """读取单选配置，取值不在 choices 里时用默认值"""
        value = str(self.config.get(key) or default).strip().lower()
        return value if value in choices else default

    def _resolve_timezone(self) -> ZoneInfo:
        """读取 AstrBot 全局时区配置（WebUI 系统设置 timezone），缺失或无效时回退默认值"""
        tz_name = self.context.get_config().get("timezone")
        if not tz_name:
            return ZoneInfo(DEFAULT_TIMEZONE)
        try:
            return ZoneInfo(str(tz_name))
        except Exception:
            logger.error(
                f"AstrBot 全局时区配置无效: {tz_name!r}，已回退 {DEFAULT_TIMEZONE}"
            )
            return ZoneInfo(DEFAULT_TIMEZONE)

    def _init_commands(self):
        """初始化命令映射表：指令名 -> (处理函数, 允许的参数种类)"""
        table = {
            "老婆帮助": (self.wife_help, ARG_NONE),
            "抽老婆": (self.animewife, ARG_NONE),
            "查老婆": (self.search_wife, ARG_NAME),
            "群老婆": (self.group_wives, ARG_PAGE),
            "老婆图鉴": (self.wife_gallery, ARG_PAGE),
            "群老婆图鉴": (self.group_gallery, ARG_PAGE),
            "老婆排行": (self.wife_rank, ARG_BOARD),
            "牛老婆": (self.ntr_wife, ARG_NAME),
            "复仇": (self.revenge_wife, ARG_NAME),
            "重置牛": (self.reset_ntr, ARG_NAME),
            "切换ntr开关状态": (self.switch_ntr, ARG_NONE),
            "切换NTR开关状态": (self.switch_ntr, ARG_NONE),
            "换老婆": (self.change_wife, ARG_NONE),
            "重置换": (self.reset_change_wife, ARG_NAME),
            "交换老婆": (self.swap_wife, ARG_NAME),
            "同意交换": (self.agree_swap_wife, ARG_NAME),
            "拒绝交换": (self.reject_swap_wife, ARG_NAME),
            "查看交换请求": (self.view_swap_requests, ARG_NONE),
            "清理图鉴": (self.clean_gallery, ARG_CONFIRM),
        }
        self.commands = {cmd: handler for cmd, (handler, _) in table.items()}
        self._arg_kinds = {cmd: kind for cmd, (_, kind) in table.items()}
        # 按命令名长度降序排列，匹配时避免较短的命令意外截胡更长的命令
        self._command_names = sorted(self.commands, key=len, reverse=True)

    def _init_storage(self):
        """初始化数据目录并加载持久化数据"""
        plugin_dir = StarTools.get_data_dir("astrbot_plugin_animewifex")
        self.config_dir = os.path.join(plugin_dir, "config")
        self.img_dir = os.path.join(plugin_dir, "img", "wife")
        # 图鉴与统计档案按群分文件长期保存，与每日数据分开存放
        self.profile_dir = os.path.join(plugin_dir, "profile")
        os.makedirs(self.config_dir, exist_ok=True)
        os.makedirs(self.img_dir, exist_ok=True)
        os.makedirs(self.profile_dir, exist_ok=True)
        # 额外图库目录：配置里填的路径全部并入图片池，这里的 img_dir 永远是主目录
        self.extra_img_dirs = self._resolve_extra_dirs()
        # 图片模式用的老婆缩略图缓存，可以随时整个删除，会按需重新生成
        self.thumbs = ThumbnailStore(os.path.join(plugin_dir, "thumb"))
        # 以「本地文件」方式发送时存放成品卡片的目录，里面的图片过几分钟会自动清理
        self.card_dir = os.path.join(plugin_dir, "card")
        # 新图待审区（爬回来的图先落这里，审核通过才进 img_dir）
        self.gallery = GalleryStore(os.path.join(plugin_dir, "img"))

        self.records_file = os.path.join(self.config_dir, "records.json")
        self.swap_requests_file = os.path.join(self.config_dir, "swap_requests.json")
        self.ntr_status_file = os.path.join(self.config_dir, "ntr_status.json")
        self.wife_list_cache_file = os.path.join(self.config_dir, "wife_list_cache.txt")

        # 群组级状态锁：保护该群的配置、各类次数记录与交换请求
        self.group_locks = {}

        raw = load_json(self.records_file)
        # ntr=牛老婆次数 change=换老婆次数 reset=重置机会次数 swap=交换请求次数
        # revenge=当天可复仇的对象 {被牛者: {"date", "from": {牛走老婆的人: 被牛走的角色键}}}
        self.records = {
            key: sanitize_group_records(raw.get(key), f"records.json[{key}]")
            for key in ("ntr", "change", "reset", "swap", "revenge")
        }
        # 启动阶段尚无并发，清理无需加锁；校验丢弃过非法条目时同样需要落盘
        today = get_today(self.tz)
        changed = any(self.records[key] != raw.get(key, {}) for key in self.records)
        for gid in {gid for recs in self.records.values() for gid in recs}:
            changed |= self._prune_group_records(gid, today)
        if changed:
            self.save_records()
        self.swap_requests = self._load_swap_requests()
        self.ntr_statuses = load_json(self.ntr_status_file)

    # ==================== 并发与持久化 ====================

    def get_group_lock(self, group_id: str) -> asyncio.Lock:
        """获取或创建群组级状态锁"""
        if group_id not in self.group_locks:
            self.group_locks[group_id] = asyncio.Lock()
        return self.group_locks[group_id]

    def save_records(self):
        save_json(self.records_file, self.records)

    def _prune_group_records(self, gid: str, today: str) -> bool:
        """删除某群各类别中日期不是今天的次数记录，群内清空后移除该群条目，返回是否有变动

        处理协程可能在群锁内持有群记录字典的引用跨越 await 点，
        运行期调用必须先持有该群的锁，避免删除群条目后协程写入悬空字典。
        """
        changed = False
        for recs in self.records.values():
            grp = recs.get(gid)
            if grp is None:
                continue
            stale = [uid for uid, rec in grp.items() if rec.get("date") != today]
            for uid in stale:
                del grp[uid]
            if stale or not grp:
                changed = True
            if not grp:
                del recs[gid]
        return changed

    def _load_swap_requests(self) -> dict:
        """加载交换请求，过滤结构非法的条目并清理过期数据"""
        raw = load_json(self.swap_requests_file)
        sanitized = sanitize_group_records(raw, "swap_requests.json")
        today = get_today(self.tz)
        cleaned = {}
        for gid, reqs in sanitized.items():
            valid = {uid: rec for uid, rec in reqs.items() if rec.get("date") == today}
            if valid:
                cleaned[gid] = valid
        if raw != cleaned:
            save_json(self.swap_requests_file, cleaned)
        return cleaned

    def save_swap_requests(self):
        save_json(self.swap_requests_file, self.swap_requests)

    def save_ntr_statuses(self):
        save_json(self.ntr_status_file, self.ntr_statuses)

    def load_group_config(self, group_id: str) -> dict:
        """加载群组配置，旧版列表格式的老婆数据自动迁移为字典，无法识别的条目丢弃

        文件存在但暂时读不出来（被占用等）时抛出 DataUnreadable，由 on_all_messages
        统一回复「稍后再试」：当成空数据继续的话，下一次保存会把全群今天的老婆冲掉。
        内容损坏的文件改名为 .broken 保留。
        """
        path = os.path.join(self.config_dir, f"{group_id}.json")
        try:
            raw = load_json(path, durable=True)
        except OSError as exc:
            raise DataUnreadable(path) from exc
        cfg = {}
        for uid, data in raw.items():
            wife = migrate_wife_data(data)
            if wife is not None:
                cfg[uid] = wife
        return cfg

    def save_group_config(self, group_id: str, cfg: dict):
        save_json(os.path.join(self.config_dir, f"{group_id}.json"), cfg)

    # ==================== 图鉴档案 ====================

    def load_group_profiles(self, group_id: str, strict: bool = False) -> dict:
        """加载群图鉴档案 {用户: 档案}，结构非法的条目记 error 后丢弃

        文件存在但暂时读不出来时：只读场景返回空档案；strict 为 True（写入前的加载）
        则抛出 OSError，避免把空档案保存回去、覆盖掉全群已有的图鉴。
        """
        path = os.path.join(self.profile_dir, f"{group_id}.json")
        try:
            raw = load_json(path, durable=True)
        except OSError:
            if strict:
                raise
            return {}
        profiles = {}
        for uid, rec in raw.items():
            profile = normalize_profile(rec)
            if profile is None:
                logger.error(
                    f"群 {group_id} 用户 {uid} 的图鉴档案不是字典，可能被外部修改，已丢弃"
                )
                continue
            profiles[uid] = profile
        return profiles

    def save_group_profiles(self, group_id: str, profiles: dict):
        path = os.path.join(self.profile_dir, f"{group_id}.json")
        save_json(path, profiles, compact=True)

    @staticmethod
    def _touch_profile(profiles: dict, uid: str, nick) -> dict:
        """取出（没有则新建）用户档案，并顺手更新昵称"""
        profile = profiles.setdefault(uid, {"nick": "", "wives": {}, "stats": {}})
        if nick and isinstance(nick, str):
            profile["nick"] = nick
        return profile

    def _record_profile_events(
        self,
        gid: str,
        today: str,
        unlocks=(),
        stats=(),
        streak=None,
        end_streak=None,
    ) -> dict[str, int]:
        """把解锁与统计写入群图鉴档案（需在群锁内调用）

        unlocks: [(用户, 昵称, 图片标识)]，首次获得的角色记入图鉴
        stats:   [(用户, 昵称, 统计项)]，对应统计项加一
        streak:  (用户, 对象)，用户又牛到了对象一次，连续次数加一（换了对象则从 1 重计）
        end_streak: (用户, 对象)，用户对该对象的连续记录作废
        返回 {本次有新解锁的用户: 解锁后的收集数}。
        档案只是附加记录，读写失败时记日志并返回空结果，不影响抽老婆等主流程。
        """
        try:
            profiles = self.load_group_profiles(gid, strict=True)
            unlocked = {}
            stamp = unlock_stamp(self.tz, today)
            for uid, nick, img in unlocks:
                profile = self._touch_profile(profiles, uid, nick)
                key = wife_key(img)
                if key and key not in profile["wives"]:
                    profile["wives"][key] = stamp
                    unlocked[uid] = len(profile["wives"])
            for uid, nick, stat in stats:
                profile = self._touch_profile(profiles, uid, nick)
                profile["stats"][stat] = profile["stats"].get(stat, 0) + 1
            if streak:
                uid, target = streak
                profile = self._touch_profile(profiles, uid, None)
                profile["streak"] = {
                    "target": target,
                    "count": streak_count(profile, target, today) + 1,
                    "date": today,
                }
            if end_streak:
                uid, target = end_streak
                profile = profiles.get(uid)
                if profile and profile.get("streak", {}).get("target") == target:
                    del profile["streak"]
            self.save_group_profiles(gid, profiles)
            return unlocked
        except Exception:
            logger.error(f"更新群 {gid} 的图鉴档案失败，本次记录已跳过", exc_info=True)
            return {}

    def _clash_note(self, cfg: dict, uid: str, img: str, today: str) -> str | None:
        """撞老婆检测：今天有其他群友拥有同一角色时返回播报文本，否则返回 None"""
        if not self.clash_notice:
            return None
        key = wife_key(img)
        if not key:
            return None
        names = [
            str(wife.get("owner") or "神秘群友")
            for other, wife in cfg.items()
            if other != uid
            and has_today_wife(cfg, other, today)
            and wife_key(wife.get("img")) == key
        ]
        if not names:
            return None
        shown = "、".join(names[:CLASH_MAX_NAMES])
        if len(names) > CLASH_MAX_NAMES:
            shown += f" 等{len(names)}人"
        chara = split_wife_key(key)[0]
        return self._say("clash", 群友=shown, 角色=chara)

    def _new_wife_notes(
        self, gid: str, cfg: dict, uid: str, nick: str, img: str, today: str
    ) -> list[str]:
        """抽到或换到新老婆后的附加处理（需在群锁内调用）

        记入图鉴并检测撞老婆，返回要追加到老婆消息里的提示行。
        """
        notes = []
        unlocked = self._record_profile_events(gid, today, unlocks=[(uid, nick, img)])
        if uid in unlocked:
            notes.append(self._say("new_wife", 收集数=unlocked[uid]))
        clash = self._clash_note(cfg, uid, img, today)
        if clash:
            notes.append(clash)
        return notes

    # ==================== 目标解析 ====================

    def parse_at_target(self, event: AstrMessageEvent) -> str | None:
        """解析消息中的@目标用户

        跳过指向机器人自身的 At 和「@全体成员」，返回第一个有效的目标用户 QQ 号；
        未找到时返回 None。不排除「@全体成员」的话，回复里 @目标 时机器人会跟着 @全体。
        """
        if not event.message_obj or not hasattr(event.message_obj, "message"):
            return None
        self_id = str(event.get_self_id())
        # QQ 官方私聊里适配器塞了一个占位的 At(qq="qq_official") 指向机器人自身，
        # 但 self_id 是 "unknown_selfid" 或真实 openid，两者对不上；这里显式跳过
        # 这个占位符，免得「查老婆」把机器人自己当成目标，结果总是查不到。
        bot_ids = {self_id, "qq_official", "unknown_selfid"}
        for comp in event.message_obj.message:
            if not isinstance(comp, At):
                continue
            qq = str(comp.qq).strip()
            if qq and qq.lower() != "all" and qq not in bot_ids:
                return qq
        return self._raw_mention_target(event, bot_ids)

    @staticmethod
    def _raw_mention_target(event: AstrMessageEvent, bot_ids: set[str]) -> str | None:
        """消息链里没有成员 At 时，从平台原始消息的 mentions 里补出目标

        QQ 官方群消息的 mentions 与正文里的 <qqbot-at-user> 标记并不总是一致：
        标记缺失时适配器拼不出 At 组件，消息链里只剩指向机器人的占位符，
        但 mentions 仍然带着被艾特的人。这里只取平台明确标注「不是机器人」的条目，
        不按正文文字猜，避免把普通文字误当成艾特。
        """
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        mentions = getattr(raw, "mentions", None) or []
        for mention in mentions:
            if getattr(mention, "is_you", False) is True:
                continue
            ids = [
                getattr(mention, attr, None)
                for attr in ("id", "member_openid", "user_openid")
            ]
            for value in ids:
                qq = str(value or "").strip()
                if qq and qq.lower() != "all" and qq not in bot_ids:
                    return qq
        return None

    def _named_people(self, gid: str) -> dict[str, set[str]]:
        """本群「昵称 -> 用户」索引：今日老婆记录的 owner 与图鉴档案里的 nick

        图鉴档案按群长期保存，改名后旧昵称仍可能命中；两处都收录，
        才能让「牛老婆 昵称」在对方今天还没抽老婆时也认得出是谁。
        """
        people: dict[str, set[str]] = {}

        def add(name, uid):
            name = str(name or "").strip()
            if name and uid:
                people.setdefault(name, set()).add(str(uid))

        for uid, wife in self.load_group_config(gid).items():
            add(wife.get("owner"), uid)
        for uid, profile in self.load_group_profiles(gid).items():
            add((profile or {}).get("nick"), uid)
        return people

    def resolve_target(
        self, event: AstrMessageEvent, command: str
    ) -> tuple[str | None, str, str, str]:
        """统一解析命令目标，返回 (用户, 失败原因, 输入的名字, 相近候选)

        原因取值：
          ""        解析成功
          "missing" 既没有 @ 也没有写昵称
          "unknown" 写了昵称，但本群没有人用这个昵称
          "ambiguous" 昵称对应到不止一个人，不替用户猜
        艾特优先于昵称；昵称先精确匹配，再按标点/空格/全半角/简繁/大小写归一匹配，避免把「小雨」认成「雨爲」。
        """
        target = self.parse_at_target(event)
        if target:
            return target, "", "", ""
        raw_name = self._command_arg(event, command).strip()
        # 同时保留原样（含标点）和去掉首尾标点的写法，优先精确匹配
        candidates = list(dict.fromkeys(
            x for x in (raw_name, raw_name.strip(TRAILING_PUNCT)) if x
        ))
        if not candidates:
            return None, "missing", "", ""
        people = self._named_people(self._event_gid(event))
        # 先按原始昵称精确匹配；再按归一化键匹配标点、空格、全半角、简繁、大小写差异
        for candidate in candidates:
            hits = people.get(candidate)
            if hits:
                if len(hits) > 1:
                    return None, "ambiguous", candidate, ""
                return next(iter(hits)), "", candidate, ""
        index: dict[str, set[str]] = {}
        for known, uids in people.items():
            for key in _candidate_keys(known):
                index.setdefault(key, set()).update(uids)
        for candidate in candidates:
            for key in _candidate_keys(candidate):
                hits = index.get(key)
                if not hits:
                    continue
                if len(hits) > 1:
                    return None, "ambiguous", candidate, ""
                return next(iter(hits)), "", candidate, ""
        # 模糊匹配：同群内唯一最接近的用户可直接认定；多个候选接近则不猜
        cand_keys = [k for k in _candidate_keys(raw_name) if k]
        if cand_keys and people:
            scores: dict[str, float] = {}
            for known, uids in people.items():
                best = 0.0
                for known_key in _candidate_keys(known):
                    if not known_key:
                        continue
                    for ckey in cand_keys:
                        best = max(best, _name_similarity(ckey, known_key))
                if best <= 0:
                    continue
                for target_uid in uids:
                    if best > scores.get(target_uid, 0.0):
                        scores[target_uid] = best
            if scores:
                ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
                top_uid, top_score = ranked[0]
                second_score = ranked[1][1] if len(ranked) > 1 else 0.0
                min_len = min(len(k) for k in cand_keys)
                threshold = 0.5 if min_len <= 2 else 0.6
                shown = raw_name.strip(TRAILING_PUNCT) or raw_name
                if top_score >= threshold:
                    if second_score >= threshold and top_score - second_score < 0.1:
                        return None, "ambiguous", shown, ""
                    return top_uid, "", shown, ""
        # 找不到时再给一个相近的名字（简繁差异、少写一个字、只写了开头）
        return None, "unknown", raw_name.strip(TRAILING_PUNCT) or raw_name, self._closest_name(people, raw_name)

    def parse_target(self, event: AstrMessageEvent, command: str) -> str | None:
        """解析命令目标用户：优先取 @ 的人，其次按昵称在本群找人"""
        return self.resolve_target(event, command)[0]

    @staticmethod
    def _closest_name(people: dict[str, set[str]], name: str) -> str:
        """在已知昵称里找一个最像的，用于「你是不是想找某某」

        只在能唯一确定时才给候选：包含关系、简繁异体（連/连）、
        编辑距离 1。多个同样接近的名字时不猜，返回空串。
        """
        if not name:
            return ""
        folded = _name_key(name) or _loose_key(name) or _fold_name(name)
        candidates = set()
        for known in people:
            other = _name_key(known) or _loose_key(known) or _fold_name(known)
            if not other:
                continue
            if other == folded:
                candidates.add(known)
            elif len(folded) >= 2 and (folded in other or other in folded):
                candidates.add(known)
            elif len(folded) >= 2 and _distance(folded, other) <= 1:
                candidates.add(known)
        return candidates.pop() if len(candidates) == 1 else ""

    def _target_problem(self, reason: str, name: str, close: str = "") -> str | None:
        """解析失败时该回哪条提示；没写目标时返回 None，交给各指令自己的文案"""
        if reason == "ambiguous":
            return self._say("target_ambiguous", 名字=name)
        if reason == "unknown":
            if close:
                return self._say("target_suggest", 名字=name, 候选=close)
            return self._say("query_not_found", 名字=name)
        return None

    @staticmethod
    def _clean_text(event: AstrMessageEvent) -> str:
        """消息文字去掉 @ 产生的文本后的内容

        aiocqhttp 会把「@昵称(QQ号)」拼进 message_str，位置跟着 @ 在消息里的位置走；
        去掉之后「@小红 查老婆」和「查老婆 @小红」都能认出指令，其中的数字也不会被当作参数。

        QQ 官方平台这张消息表里始终带着指向机器人自己的 At，message_str 却已经
        去掉了它的标记；此时若按「@昵称(openid)」去替换，一句都匹配不上，
        句首的 At 会挡住整句，指令就变成了闲聊。所以先把句首的 At 摘掉，
        再按 message_str 是否真的含有 At 文本来决定要不要做替换。
        """
        text = event.message_str or ""
        comps = list(getattr(event.message_obj, "message", None) or [])
        while comps and isinstance(comps[0], At):
            # 句首 @ 只可能是在叫机器人，指令本身不受影响
            comps.pop(0)
        for comp in comps:
            if isinstance(comp, At):
                name = getattr(comp, "name", "") or ""
                marker = f"@{name}({comp.qq})"
                if marker in text:
                    text = text.replace(marker, " ")
                    continue
                # QQ 官方平台的 At 没有名称，message_str 里留的是 <@openid> 标记
                qq = str(getattr(comp, "qq", "") or "")
                if qq:
                    text = re.sub(rf"<@!?{re.escape(qq)}>", " ", text)
        return text.strip()

    def _command_arg(self, event: AstrMessageEvent, command: str) -> str:
        """取命令名之后的文字参数（已去掉 @ 产生的文本）"""
        text = self._clean_text(event)
        if text.startswith(command):
            text = text[len(command) :].strip()
        return text

    def _match_command(self, text: str) -> str | None:
        """判断一句话是不是指令，是则返回指令名

        指令必须是整句话：指令名后面只能跟这条指令认得的参数，末尾可以带标点。
        「换老婆次数还剩几次」这类碰巧以指令开头的闲聊不算指令。
        """
        for cmd in self._command_names:
            if not text.startswith(cmd):
                continue
            rest = text[len(cmd) :]
            arg = rest.strip(TRAILING_PUNCT)
            kind = self._arg_kinds[cmd]
            if not arg:
                return cmd
            if kind == ARG_NAME and rest[0].isspace():
                return cmd
            if kind == ARG_PAGE and all(
                PAGE_TOKEN.fullmatch(token) for token in arg.split()
            ):
                return cmd
            if kind == ARG_BOARD and BOARD_ARG.fullmatch(arg):
                return cmd
            if kind == ARG_CONFIRM and arg == CONFIRM_WORD:
                return cmd
        return None

    @staticmethod
    def _plain(result):
        """让结果按原样发送，不交给全局「文本转图像」处理

        开启文本转图像后，超过字数阈值的消息会被整条替换成一张渲染图：
        带图片的消息会丢掉图片，多行列表会被 Markdown 合并成一段。
        """
        use_t2i = getattr(result, "use_t2i", None)
        if callable(use_t2i):
            use_t2i(False)
        return result

    # ==================== 消息处理 ====================

    def _is_private(self, event: AstrMessageEvent) -> bool:
        """这条消息是不是私聊：没有有效群号就是私聊。"""
        raw = getattr(getattr(event, "message_obj", None), "group_id", None)
        return raw in (None, "", 0, "0")

    def _event_gid(self, event: AstrMessageEvent) -> str:
        """命令的数据分区键：群聊用真实群号，私聊按发送者建一个独立分区。

        抽老婆、查老婆、图鉴这类功能只依赖「谁 + 哪天」，本来不需要群环境；
        私聊里没有 group_id，用 private:<发送者> 当键，每个人各存各的，互不影响。
        """
        raw = getattr(getattr(event, "message_obj", None), "group_id", None)
        if raw not in (None, "", 0, "0"):
            return str(raw)
        return f"private:{event.get_sender_id()}"

    def _md_active(self, event: AstrMessageEvent) -> bool:
        """当前会话要不要走 QQ 官方 markdown 图文 + 按钮"""
        return self.qq_md_enabled and supports_markdown(event)

    def _at_label(self, event: AstrMessageEvent, comp: At) -> str:
        """markdown 里没法用 At 组件，换成「@昵称」；昵称优先取消息里的，其次查图鉴档案"""
        qq = str(getattr(comp, "qq", "") or "")
        name = getattr(comp, "name", "") or ""
        if not name and qq:
            try:
                gid = self._event_gid(event)
                name = (self.load_group_profiles(gid).get(qq) or {}).get("nick") or ""
            except Exception:
                name = ""
        return f"@{name or '群友'} "

    async def _md_deliver(self, event: AstrMessageEvent, cmd: str, result) -> bool:
        """把插件产出的消息链改写成 markdown + 按钮发送，成功返回 True

        图片写进正文（先传临时素材），At 换成 @昵称。遇到不认识的组件或上传失败
        就返回 False，让调用方照常交给 AstrBot 发送，功能和以前一样。
        """
        chain = getattr(result, "chain", None)
        if not chain:
            return False

        texts: list[str] = []
        images: list[str] = []
        for comp in chain:
            if isinstance(comp, Plain):
                texts.append(comp.text)
            elif isinstance(comp, Image):
                try:
                    path = await comp.convert_to_file_path()
                except Exception:
                    logger.warning("[老婆MD] 图片取不到本地文件，改走普通发送")
                    return False
                images.append(path)
            elif isinstance(comp, At):
                texts.append(self._at_label(event, comp))
            else:
                return False

        text = "".join(texts).strip()
        title = MD_TITLES.get(cmd, cmd)

        blocks: list[str] = []
        image_ids: list[str] = []
        if images:
            blocks.append(f"### {title}")
        if text:
            blocks.append(text)
        for path in images:
            is_card = path.startswith(self.card_dir)
            width = 640 if is_card else self.qq_md_image_width
            alt = title if is_card else (self._parse_wife_name(path)[0] or title)
            got = await self.md_sender.url_for(event, path)
            if not got:
                await self.md_sender.cleanup(event, image_ids)
                return False
            url, w, h, image_id = got
            if image_id:
                image_ids.append(image_id)
            if w and h:
                width, height = fit_size(w, h, width)
                blocks.append(markdown_image(url, alt, width, height))
            else:
                blocks.append(markdown_image(url, alt, width))

        content = "\n\n".join(blocks)
        if not content:
            return False
        try:
            uid = str(event.get_sender_id() or "")
            nick = event.get_sender_name() or "你"
            mention = f"<@{uid}>" if uid else f"@{nick}"
            if f"<@{uid}>" not in content and f"@{nick}" not in content:
                content = f"{mention}\n\n{content}"
        except Exception:
            pass

        keyboard = build_keyboard(
            MD_BUTTONS.get(cmd) or MD_BUTTONS_DEFAULT,
            callback_prefix="wife",
            wake_prefix=resolve_wake_prefix(self.context, event),
        )
        return await self.md_sender.send(event, content, keyboard, image_ids=image_ids)

    # ==================== 指令分发 ====================

    async def _dispatch(self, event: AstrMessageEvent, cmd: str):
        """执行一条指令并发送结果

        标准指令（CommandFilter）和标点兜底（on_all_messages）都从这里出去，
        两个入口共用同一套 markdown 改写与读数据失败的提示。

        这里不调用 stop_event：它会让管道在下一次 yield 时就退出，
        一条指令里分几条消息发的玩法（牛老婆的通知、交换请求等）会被截断。
        只关掉默认的 LLM 请求，指令已经答过了，不需要大模型再答一遍。
        """
        # 标记这条消息已经由本插件处理，兜底入口据此让路，避免同一句话执行两次
        if event.get_extra("_wife_command_handled"):
            return
        event.set_extra("_wife_command_handled", cmd)
        # 关掉默认的 LLM 请求：指令已经答过了，不需要大模型再答一遍。
        # 注意 should_call_llm(True) 的语义是「禁止默认 LLM 请求」，参数名有点反直觉。
        event.should_call_llm(True)
        try:
            async for res in self.commands[cmd](event):
                if self._md_active(event):
                    try:
                        if await self._md_deliver(event, cmd, res):
                            continue
                    except Exception:
                        # markdown 发送出问题时不能让这次指令没有回应，退回普通发送
                        logger.error("markdown 发送失败，本次改用普通发送", exc_info=True)
                yield res
        except DataUnreadable:
            # 各条指令都是先读数据、再改动和回复，读不出来时什么都还没做；原因已记进日志
            yield event.plain_result(self._say("data_busy"))

    # ==================== 标准指令 ====================
    # 每条指令都注册成 AstrBot 的标准指令（CommandFilter）：
    #   · 群聊里要 @机器人 或带唤醒前缀才会触发，和别的插件一致；
    #   · 控制面板的指令列表、调用统计、免前缀插件都能按指令名认出来；
    #   · 不再是「监听所有群消息 + 自己查字典」的关键词指令。
    # 唯一认不出来的是标点紧贴的写法（「抽老婆！」「老婆图鉴2」），
    # 那些交给文件末尾的 on_all_messages 兜底，不会重复执行。

    @filter.command("老婆帮助")
    async def cmd_wife_help(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "老婆帮助"):
            yield res

    @filter.command("抽老婆")
    async def cmd_animewife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "抽老婆"):
            yield res

    @filter.command("查老婆")
    async def cmd_search_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "查老婆"):
            yield res

    @filter.command("群老婆")
    async def cmd_group_wives(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "群老婆"):
            yield res

    @filter.command("老婆图鉴")
    async def cmd_wife_gallery(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "老婆图鉴"):
            yield res

    @filter.command("群老婆图鉴")
    async def cmd_group_gallery(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "群老婆图鉴"):
            yield res

    @filter.command("老婆排行")
    async def cmd_wife_rank(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "老婆排行"):
            yield res

    @filter.command("牛老婆")
    async def cmd_ntr_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "牛老婆"):
            yield res

    @filter.command("复仇")
    async def cmd_revenge_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "复仇"):
            yield res

    @filter.command("重置牛")
    async def cmd_reset_ntr(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "重置牛"):
            yield res

    @filter.command("切换ntr开关状态", alias={"切换NTR开关状态"})
    async def cmd_switch_ntr(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "切换ntr开关状态"):
            yield res

    @filter.command("换老婆")
    async def cmd_change_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "换老婆"):
            yield res

    @filter.command("重置换")
    async def cmd_reset_change_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "重置换"):
            yield res

    @filter.command("交换老婆")
    async def cmd_swap_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "交换老婆"):
            yield res

    @filter.command("同意交换")
    async def cmd_agree_swap_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "同意交换"):
            yield res

    @filter.command("拒绝交换")
    async def cmd_reject_swap_wife(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "拒绝交换"):
            yield res

    @filter.command("查看交换请求")
    async def cmd_view_swap_requests(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "查看交换请求"):
            yield res

    @filter.command("清理图鉴")
    async def cmd_clean_gallery(self, event: AstrMessageEvent):
        async for res in self._dispatch(event, "清理图鉴"):
            yield res

    # ==================== 标点兜底 ====================

    @filter.event_message_type(
        EventMessageType.GROUP_MESSAGE | EventMessageType.PRIVATE_MESSAGE
    )
    async def on_all_messages(self, event: AstrMessageEvent):
        """标准指令认不出来的写法在这里补一刀（群聊 + 私聊）

        标准指令只认「指令名」和「指令名 + 空格 + 参数」两种写法，
        「抽老婆！」「老婆图鉴2」这类标点或参数紧贴着的写法匹配不上，
        以前能用的现在会掉进闲聊，所以这里补一层。

        注意这里是「兜底」而不是「关键词触发」：
          · 只处理已经被唤醒的消息（@机器人 / 唤醒前缀 / 免前缀插件放行）；
          · 没有被唤醒的普通群消息一律不管，不会再因为一句话里含「抽老婆」就响应；
          · 标准指令能认的写法直接让路，两种写法不会重复执行。
        """
        # AstrBot ≥ 4.30.0 的定时任务、后台工具结果也会走到这里，它们的文字是触发指令而不是群友发言
        if getattr(event, "event_kind", "message") != "message":
            return
        if not event.message_obj:
            return

        # 没被唤醒就不是指令，交给大模型或别的插件
        if not event.is_at_or_wake_command:
            return

        text = self._clean_text(event)
        cmd = self._match_command(text)
        if not cmd:
            return

        # 标准指令会先规范化空白再匹配，这里照着做，避免两边判断不一致导致重复执行
        normalized = re.sub(r"\s+", " ", text)
        if normalized == cmd or normalized.startswith(f"{cmd} "):
            return

        async for res in self._dispatch(event, cmd):
            yield res



    # ==================== 抽老婆与查询 ====================

    async def animewife(self, event: AstrMessageEvent):
        """抽老婆"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        # 图片列表在加锁之前取：需要等网络时，不让本群的其他指令跟着排队
        pool = await self._wife_pool_for_draw()
        notes = []
        async with self.get_group_lock(gid):
            cfg = self.load_group_config(gid)

            if not has_today_wife(cfg, uid, today):
                img = self._pick_wife(pool)
                if img:
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    self.save_group_config(gid, cfg)
                    notes = self._new_wife_notes(gid, cfg, uid, nick, img, today)
            else:
                img = cfg[uid]["img"]

        if not img:
            yield event.plain_result(self._say("fetch_fail"))
            return
        yield self._plain(
            event.chain_result(self._build_wife_message(img, nick, notes))
        )

    async def search_wife(self, event: AstrMessageEvent):
        """查老婆"""
        gid = self._event_gid(event)
        tid, reason, name, close = self.resolve_target(event, "查老婆")
        if not tid:
            problem = self._target_problem(reason, name, close)
            if problem:
                # 写了昵称却没找到、或对应多个人时明确告知，而不是悄悄改查发送者自己
                yield event.plain_result(problem)
                return
            tid = str(event.get_sender_id())
        today = get_today(self.tz)

        cfg = self.load_group_config(gid)

        if not has_today_wife(cfg, tid, today):
            yield event.plain_result(self._say("no_wife"))
            return

        img = cfg[tid]["img"]
        owner = cfg[tid].get("owner") or "神秘群友"
        text = self._say("query", 昵称=owner, **self._wife_values(img))
        yield self._plain(event.chain_result(self._build_chain(text, img)))

    def _read_wife_pool(self) -> tuple[list[str], bool]:
        """读出手上现有的图片标识列表，返回 (列表, 是否该刷新了)；不联网

        本地图库里有图片时只用本地图库，不需要刷新；否则用图片列表的缓存，
        缓存超过有效期或还没有缓存时该刷新了。
        不像图片文件名的条目不会进入图片池，见 is_image_name。
        额外图库目录里的图片以 `外部<序号>/` 为前缀，避免与主图库重名。
        """
        try:
            local_imgs = []
            dirs = self._all_img_dirs()
            for index, base_dir in enumerate(dirs):
                prefix_root = "" if index == 0 else f"外部{index}/"
                for root, _dirs, files in os.walk(base_dir):
                    rel = os.path.relpath(root, base_dir)
                    prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
                    local_imgs.extend(
                        prefix_root + prefix + name
                        for name in files
                        if is_image_name(name)
                    )
            if local_imgs:
                local_imgs.sort()
                return local_imgs, False
        except OSError:
            pass

        cached_lines = []
        cache_expired = True
        if os.path.exists(self.wife_list_cache_file):
            try:
                cache_expired = (
                    time.time() - os.path.getmtime(self.wife_list_cache_file)
                ) >= LIST_CACHE_SECONDS
                with open(self.wife_list_cache_file, "r", encoding="utf-8") as f:
                    cached_lines, _ = parse_image_list(f.read())
            except (OSError, UnicodeDecodeError):
                pass
        return cached_lines, cache_expired or not cached_lines

    async def _load_wife_pool(self, refresh: bool = True) -> list[str]:
        """获取图片标识列表，依次尝试：本地图库 → 有效缓存 → 网络列表 → 过期缓存兜底

        缓存过期时会等网络返回，用于要以最新列表为准的场合（清理图鉴）；不要在群锁里调用。
        refresh 为 False 时不发起网络请求，有缓存就直接用（即使已过期），
        供图鉴统计总数等只读场景使用，避免为显示一个数字等待网络。
        抽老婆用的是 _wife_pool_for_draw。
        """
        lines, stale = self._read_wife_pool()
        if not refresh or not stale:
            return lines
        return await asyncio.shield(self._start_list_refresh()) or lines

    async def _wife_pool_for_draw(self) -> list[str]:
        """抽老婆、换老婆用的图片标识列表：手上有列表就马上用，不等网络

        缓存过期时照样用旧列表，同时在后台刷新，下一次抽老婆就能用上新的；
        图床连不上时也不影响抽老婆。只有一份列表都没有（刚安装）时才等网络返回。
        要在加群锁之前调用，这样等网络的时候不会卡住本群的其他指令。
        """
        lines, stale = self._read_wife_pool()
        if not stale:
            return lines
        if not lines:
            return await asyncio.shield(self._start_list_refresh())
        tried = self._list_tried_at
        if tried is None or time.monotonic() - tried >= LIST_RETRY_SECONDS:
            self._start_list_refresh()
        return lines

    def _start_list_refresh(self) -> asyncio.Task:
        """开始刷新图片列表，返回刷新任务；已经有一个在进行时直接返回它

        任务的结果是新的图片标识列表，没取到时为空列表。等结果的一方用 asyncio.shield
        包住，自己被取消时不会连带取消大家共用的这个任务。
        """
        task = self._list_refresh_task
        if task is None or task.done():
            self._list_tried_at = time.monotonic()
            task = asyncio.create_task(self._refresh_wife_list())
            self._list_refresh_task = task
        return task

    async def _refresh_wife_list(self) -> list[str]:
        """下载图片列表并写进缓存，返回新列表；没取到时返回空列表，缓存保持原样"""
        lines = await self._download_image_list()
        if lines:
            # 缓存写入失败不影响本次结果
            try:
                save_text(self.wife_list_cache_file, "\n".join(lines))
            except OSError:
                pass
        return lines

    async def _download_image_list(self) -> list[str]:
        """从图片列表 URL 取回图片标识列表；取不到或内容不像图片列表时记日志并返回空列表

        地址失效、被接管或中间有网关拦截时，状态码可能照样是 200，内容却是一个网页。
        直接采用的话网页里的每一行都会被当成老婆抽出来，还会让图鉴清理把所有记录判成旧记录。
        """
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self.image_list_url) as resp:
                    if resp.status != 200:
                        logger.warning(f"获取图片列表失败: HTTP {resp.status}")
                        return []
                    text = await resp.text()
        except Exception as exc:
            logger.warning(f"获取图片列表失败: {exc!r}")
            return []
        lines, dropped = parse_image_list(text)
        if dropped > len(lines):
            logger.warning(
                f"图片列表 URL 返回的内容不像图片列表（{len(lines)} 行是图片文件名，"
                f"{dropped} 行不是），本次不采用，请检查「图片列表 URL」"
            )
            return []
        if dropped:
            logger.warning(f"图片列表里有 {dropped} 行不是图片文件名，已忽略")
        return lines

    @staticmethod
    def _pick_wife(pool: list[str], exclude_key: str | None = None) -> str | None:
        """从图片池中随机抽取一张老婆图片，图片池为空时返回 None

        exclude_key: 不想抽到的角色键（换老婆时传当前老婆，避免换来换去还是同一位）；
        图片池里只有这一位时仍然返回她。
        """
        if exclude_key:
            others = [img for img in pool if wife_key(img) != exclude_key]
            pool = others or pool
        return random.choice(pool) if pool else None

    async def _wife_pool_keys(self) -> set[str]:
        """图片池里的全部角色键（同一角色的多张图只算一个），拿不到列表时为空

        只用已有的列表，不发起网络请求：图鉴里显示进度用，不值得为它等网络。
        """
        pool = await self._load_wife_pool(refresh=False)
        return {wife_key(img) for img in pool} - {""}

    def _parse_wife_name(self, img: str) -> tuple[str, str | None]:
        """从图片标识解析出 (角色名, 作品来源)，无来源时来源为 None"""
        return split_wife_key(wife_key(img))

    def _resolve_extra_dirs(self) -> list[str]:
        """把配置里的额外图库路径规范化：展开 ~、去掉空项和不存在/重复的目录"""
        raw = self.config.get("extra_img_dirs")
        if isinstance(raw, str):
            raw = [line for line in raw.splitlines()]
        if not isinstance(raw, list):
            return []
        resolved: list[str] = []
        for entry in raw:
            path = os.path.expanduser(str(entry or "").strip())
            if not path or not os.path.isdir(path):
                if path:
                    logger.warning(f"[老婆图库] 额外路径不存在，已跳过：{path}")
                continue
            path = os.path.abspath(path)
            if path != os.path.abspath(self.img_dir) and path not in resolved:
                resolved.append(path)
        return resolved

    def _all_img_dirs(self) -> list[str]:
        """参与抽老婆的全部本地目录：主图库排在最前"""
        return [self.img_dir, *self.extra_img_dirs]

    def _local_image_path(self, img: str) -> str | None:
        """图片标识对应的本地图库文件路径；不在本地图库里时返回 None

        图片标识来自远程列表，读取前校验路径没有逃逸出图库目录。
        额外图库目录里的图片标识带前缀，如 `外部/<目录序号>/xx.jpg`。
        """
        for base_dir in self._all_img_dirs():
            base = os.path.abspath(base_dir)
            path = os.path.abspath(os.path.join(base, img))
            try:
                inside = os.path.commonpath([base, path]) == base
            except ValueError:
                # Windows 上两个路径不在同一盘符
                continue
            if inside and os.path.isfile(path):
                return path
        return None

    def _build_image_component(self, img: str):
        """根据图片标识构建图片消息组件（本地优先，回退到 URL），失败返回 None"""
        try:
            path = self._local_image_path(img)
            if path:
                return Image.fromFileSystem(path)
            # 文件名里的 #、?、% 等要转义，否则地址会从这些字符处被截断，图片发不出来
            return Image.fromURL(image_url(self.image_base_url, img))
        except Exception:
            return None

    def _build_chain(self, text: str, img: str) -> list:
        """构建「文字 + 图片」消息链，图片组件构建失败时仅保留文字"""
        chain = [Plain(text)]
        img_comp = self._build_image_component(img)
        if img_comp is not None:
            chain.append(img_comp)
        return chain

    def _build_wife_message(self, img: str, nick: str, notes=None) -> list:
        """构建「你今天的老婆是…」消息链，notes 为追加在正文后的提示行"""
        text = self._say("wife", 昵称=nick, **self._wife_values(img))
        if notes:
            text = "\n".join([text, *notes])
        return self._build_chain(text, img)

    def _wife_values(self, img: str) -> dict:
        """文案里和老婆有关的占位符：{角色} {作品}，以及连成一句的 {老婆}"""
        chara, source = self._parse_wife_name(img)
        return {
            "角色": chara,
            "作品": source or "",
            "老婆": f"来自《{source}》的{chara}" if source else chara,
        }

    def _say(self, key: str, **values) -> str:
        """取一条回复文案（配置里改过就用改过的）并填入占位符"""
        return fill_text(self.reply_texts[key], values)

    @staticmethod
    def _sender_role(event: AstrMessageEvent) -> str:
        """发送者在群里的身份：owner / admin / member，取不到返回空串

        两个平台给的字段不一样：
        - aiocqhttp：message_obj.sender.role
        - QQ 官方：raw_message.author.member_role（消息体里就带着，不用再查接口），
          有些版本会放在 raw_data.author 里，也一并兜住。
        """
        message_obj = getattr(event, "message_obj", None)
        raw = getattr(message_obj, "raw_message", None)
        role = getattr(getattr(raw, "author", None), "member_role", "") or ""
        if not role and isinstance(raw, dict):
            role = (raw.get("author") or {}).get("member_role", "") or ""
        if not role:
            raw_data = getattr(raw, "raw_data", None)
            if isinstance(raw_data, dict):
                role = (raw_data.get("author") or {}).get("member_role", "") or ""
        if not role:
            role = getattr(getattr(message_obj, "sender", None), "role", "") or ""
        role = getattr(role, "value", role)
        normalized = str(role or "").strip().lower()
        return normalized if normalized in ("owner", "admin", "member") else ""

    async def _can_manage_group(self, event: AstrMessageEvent) -> bool:
        """能不能操作 NTR 开关、清理图鉴这类群级管理指令

        插件管理员，或者群主 / 群管理员都可以。让群里的管理自己开关，
        不用每次都来找我改配置。aiocqhttp 直接读 sender.role；
        QQ 官方机器人没有这个字段，得去查一次群成员信息。
        """
        uid = str(event.get_sender_id())
        if uid in self.admins:
            return True
        role = self._sender_role(event)
        if role in ("owner", "admin"):
            return True
        if role == "member":
            # 已经明确是普通成员，不用再去查接口
            return False
        return await self._qq_member_role(event, uid) in ("owner", "admin")

    async def _qq_member_role(self, event: AstrMessageEvent, uid: str) -> str:
        """QQ 官方机器人查群成员身份（owner / admin / member）

        走 /v2/groups/{group_openid}/members/{member_openid}，返回里有 member_role。
        这个接口目前是内邀白名单，没开通会报 11253，那就只能当普通成员处理。
        结果按「群 + 成员」缓存：查到的存久一点，查不到的也存一会儿，
        免得每条指令都去撞一次接口。
        """
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        group_openid = str(getattr(raw, "group_openid", "") or "")
        if not group_openid:
            # 不是 QQ 官方群消息，不用查
            return ""

        key = (group_openid, str(uid))
        now = time.monotonic()
        cached = self._role_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

        api = getattr(getattr(event, "bot", None), "api", None)
        http = getattr(api, "_http", None)
        role, ttl = "", ROLE_FAIL_CACHE_SECONDS
        if http is not None:
            try:
                check_session = getattr(http, "check_session", None)
                if check_session is not None:
                    await check_session()
                route = _qq_group_route(
                    "GET",
                    "/v2/groups/{group_openid}/members/{member_openid}",
                    group_openid=quote(group_openid, safe=""),
                    member_openid=quote(str(uid), safe=""),
                )
                route.is_sandbox = bool(getattr(http, "is_sandbox", False))
                resp = await asyncio.wait_for(http.request(route), timeout=ROLE_LOOKUP_TIMEOUT)
                # 返回的 member_openid 不是本人时当作没查到，避免身份错位
                if isinstance(resp, dict) and (
                    not resp.get("member_openid") or str(resp["member_openid"]) == str(uid)
                ):
                    role = str(resp.get("member_role") or "").lower()
                    ttl = ROLE_CACHE_SECONDS
            except Exception as exc:
                logger.debug(f"[老婆] 查群成员身份失败（{uid}）：{exc!r}")

        if len(self._role_cache) > 512:
            self._role_cache.clear()
        self._role_cache[key] = (now + ttl, role)
        return role

    def _say_at(self, key: str, qq: str, **values) -> list:
        """取一条带 {目标} 的文案拼成消息链：{目标} 的位置换成 @qq

        文案被改得不含 {目标} 时只有文字，不 @ 人。
        """
        before, after = split_at(self.reply_texts[key], values)
        if after is None:
            return [Plain(before)]
        chain = [Plain(before)] if before else []
        chain.append(At(qq=qq))
        if after:
            chain.append(Plain(after))
        return chain

    # ==================== 图文切换 ====================

    async def _send_view(
        self,
        event: AstrMessageEvent,
        command: str,
        view: ListView | None,
        empty: str = "",
    ):
        """发出一个列表类回复；view 为 None 表示列表还没有内容，改发 empty 这条提示"""
        if view is None:
            yield event.plain_result(self._say(empty))
            return
        result = await self._view_result(event, command, view)
        if result is not None:
            yield result

    async def _view_result(
        self, event: AstrMessageEvent, command: str, view: ListView
    ):
        """列表类回复的统一出口，返回要发送的结果；图片已经由这里发出时返回 None

        图片模式下把内容渲染成卡片；文字模式、该指令被设为始终发文字、渲染失败，
        或图片没发出去时，返回文字结果。两种结果的内容都来自同一个 view。
        """
        if self.render_mode == "image" and command not in self.render_text_commands:
            data = await self._render_card(view.card)
            if data:
                result = event.chain_result([await self._card_image(data)])
                if self._md_active(event):
                    # QQ 官方：交给 on_all_messages 转成「卡片图 + 按钮」的 markdown
                    return result
                if not self.render_send_fallback:
                    return result
                # 交给 AstrBot 发送的话，发送失败只会记日志，群里什么都收不到；
                # 这里自己发，协议端报错时还能改发文字
                try:
                    await event.send(result)
                    return None
                except Exception:
                    logger.error("图片发送失败，本次改用文字回复", exc_info=True)
        return self._plain(event.plain_result(view.text))

    async def _card_image(self, data: bytes):
        """按配置的发送方式把成品图片包装成图片消息组件"""
        if self.render_send_mode == "file":
            try:
                path = await asyncio.to_thread(store_card, self.card_dir, data)
                return Image.fromFileSystem(path)
            except OSError:
                logger.error("保存卡片图片失败，本次改用 Base64 发送", exc_info=True)
        return Image.fromBytes(data)

    @staticmethod
    def _load_templates() -> dict[str, dict]:
        """可用的卡片模板 {模板名: {"title", "desc"}}；同步读文件，放到线程里调用"""
        templates = list_templates()
        if not templates:
            raise ValueError("模板目录里没有可用的卡片模板")
        return templates

    def _pick_template(self, templates: dict) -> str:
        """按配置选出这次渲染用的模板名；配置的名字不存在时用默认模板"""
        if self.card_template == RANDOM_TEMPLATE:
            # 随机模板池里勾选的参与抽取；没勾选或勾选的都不存在时全部参与
            pool = [name for name in templates if name in self.random_templates]
            return random.choice(pool or list(templates))
        if self.card_template in templates:
            return self.card_template
        return DEFAULT_TEMPLATE if DEFAULT_TEMPLATE in templates else next(iter(templates))

    async def _render_card(self, card: dict) -> bytes | None:
        """用 AstrBot 的文转图服务把卡片渲染成图片，返回检查过的图片内容；失败返回 None"""
        try:
            await self._attach_thumbs(card)
            templates = await asyncio.to_thread(self._load_templates)
            template = await asyncio.to_thread(
                load_card_template, self._pick_template(templates)
            )
            options = render_options(
                self.render_scale, self.render_image_type, self.render_jpeg_quality
            )
            return await asyncio.wait_for(
                self._request_card(template, card, options), self.render_timeout
            )
        except Exception:
            logger.error("图片渲染失败，本次改用文字回复", exc_info=True)
            return None

    async def _request_card(self, template: str, card: dict, options: dict) -> bytes:
        """请求文转图服务出图并取回图片内容；拿到的不是图片时再试一次，仍不行抛出 ValueError

        让服务直接回传图片（而不是先拿地址再去取），少一次请求，
        也不依赖协议端或 AstrBot 之后还能访问到那个地址。
        """
        error = None
        for attempt in range(RENDER_ATTEMPTS):
            if attempt:
                logger.warning(f"文转图服务没有返回有效的图片，重试一次: {error}")
            path = await self.html_render(
                template, card, return_url=False, options=options
            )
            try:
                return await asyncio.to_thread(load_rendered, path)
            except ValueError as exc:
                error = exc
        raise ValueError(f"文转图服务没有返回有效的图片: {error}")

    async def _attach_thumbs(self, card: dict) -> None:
        """给卡片里每一格老婆配上内嵌缩略图 "thumb"；拿不到的留空，由模板显示占位

        每一格带着 "key"（角色键）和 "img"（图片标识）。图鉴里的老婆只记了角色键，
        这里用图片池找回一张图片；群老婆的格子本来就带着今天抽到的那张。
        """
        items = [
            item
            for section in card.get("sections", ())
            if section.get("kind") == "grid"
            for item in section["items"]
        ]
        if not items:
            return
        if any(not item.get("img") for item in items):
            images = await self._wife_images_by_key()
            for item in items:
                item["img"] = item.get("img") or images.get(item.get("key"))
        sources = {}
        for item in items:
            img = item.get("img")
            if img and img not in sources:
                local_path = self._local_image_path(img)
                url = None if local_path else image_url(self.image_base_url, img)
                sources[img] = (local_path, url)
        thumbs = await self.thumbs.load(sources)
        for item in items:
            item.pop("key", None)
            item["thumb"] = thumbs.get(item.pop("img", None), "")

    async def _wife_images_by_key(self) -> dict[str, str]:
        """{角色键: 图片标识}，用图片池把图鉴里的角色对应回一张图片；同一角色取第一张"""
        images = {}
        for img in await self._load_wife_pool(refresh=False):
            images.setdefault(wife_key(img), img)
        return images

    @staticmethod
    def _page_arg(arg: str) -> int:
        """从指令后面的参数里取页码（「2」「第2页」），没写时为 1"""
        for token in arg.strip(TRAILING_PUNCT).split():
            match = PAGE_TOKEN.fullmatch(token)
            if match:
                return int(match.group(1))
        return 1

    # ==================== 帮助、群老婆一览、图鉴与排行 ====================
    # 这几条指令在这里只取数据，文字和卡片的内容都由 views.py 生成

    async def wife_help(self, event: AstrMessageEvent):
        """显示帮助信息"""
        async for res in self._send_view(event, "老婆帮助", help_view()):
            yield res

    async def group_wives(self, event: AstrMessageEvent):
        """群老婆一览：列出今天群里所有人的老婆"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        view = group_wives_view(
            self.load_group_config(gid),
            uid,
            self._page_arg(self._command_arg(event, "群老婆")),
            get_today(self.tz),
            self.group_wives_max,
        )
        async for res in self._send_view(event, "群老婆", view, "group_wives_empty"):
            yield res

    async def wife_gallery(self, event: AstrMessageEvent):
        """老婆图鉴：查看自己或 @用户 已解锁的老婆"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        tid = self.parse_at_target(event) or uid
        profiles = self.load_group_profiles(gid)

        view = None
        if (profiles.get(tid) or {}).get("wives"):
            view = gallery_view(
                profiles,
                tid,
                uid,
                event.get_sender_name(),
                self._page_arg(self._command_arg(event, "老婆图鉴")),
                get_today(self.tz),
                self.gallery_page_size,
                await self._wife_pool_keys(),
            )
        empty = "gallery_empty" if tid == uid else "gallery_empty_other"
        async for res in self._send_view(event, "老婆图鉴", view, empty):
            yield res

    async def group_gallery(self, event: AstrMessageEvent):
        """群老婆图鉴：全群合计的收集进度；带页码时翻看更早解锁的老婆"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        profiles = self.load_group_profiles(gid)

        view = None
        if any(profile["wives"] for profile in profiles.values()):
            view = group_gallery_view(
                profiles,
                uid,
                self._page_arg(self._command_arg(event, "群老婆图鉴")),
                get_today(self.tz),
                self.gallery_page_size,
                await self._wife_pool_keys(),
            )
        async for res in self._send_view(
            event, "群老婆图鉴", view, "group_gallery_empty"
        ):
            yield res

    async def wife_rank(self, event: AstrMessageEvent):
        """老婆排行：图鉴榜、牛王榜、苦主榜；带榜单名时只看该榜"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        view = rank_view(
            self.load_group_profiles(gid),
            uid,
            event.get_sender_name(),
            pick_boards(self._command_arg(event, "老婆排行")),
            self.rank_top_n,
            self.rank_single_top_n,
        )
        async for res in self._send_view(event, "老婆排行", view, "rank_empty"):
            yield res

    # ==================== 牛老婆相关 ====================

    async def ntr_wife(self, event: AstrMessageEvent):
        """牛老婆"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        tid, reason, name, close = self.resolve_target(event, "牛老婆")
        problem = self._target_problem(reason, name, close)

        # 锁内只收集回复、出锁后统一发送，避免持锁等待消息发送
        replies = []
        async with self.get_group_lock(gid):
            grp = self.records["ntr"].setdefault(gid, {})
            rec = grp.get(uid, {"date": today, "count": 0})
            if rec["date"] != today:
                rec = {"date": today, "count": 0}

            cfg = self.load_group_config(gid)
            if not self.ntr_statuses.get(gid, True):
                replies.append(event.plain_result(self._say("ntr_off")))
            elif problem:
                replies.append(event.plain_result(problem))
            elif not tid or tid == uid:
                key = "ntr_no_target" if not tid else "ntr_self"
                replies.append(event.plain_result(self._say(key, 昵称=nick)))
            elif rec["count"] >= self.ntr_max:
                replies.append(
                    event.plain_result(
                        self._say("ntr_limit", 昵称=nick, 上限=self.ntr_max)
                    )
                )
            elif not has_today_wife(cfg, tid, today):
                replies.append(event.plain_result(self._say("ntr_no_wife")))
            else:
                rec["count"] += 1
                grp[uid] = rec
                self.save_records()

                # 连续牛到同一个人时成功率逐次降低，避免盯着一个人牛
                streak = 0
                if self.ntr_streak_penalty > 0:
                    streak = streak_count(
                        self.load_group_profiles(gid).get(uid), tid, today
                    )
                chance = self.ntr_possibility * (1 - self.ntr_streak_penalty) ** streak

                if random.random() < chance:
                    img = cfg[tid]["img"]
                    victim_nick = cfg[tid].get("owner")
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    del cfg[tid]
                    self.save_group_config(gid, cfg)
                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid, tid])
                    # 牛到的老婆记入图鉴，双方的战绩记入排行统计
                    unlocked = self._record_profile_events(
                        gid,
                        today,
                        unlocks=[(uid, nick, img)],
                        stats=[(uid, nick, "ntr_ok"), (tid, victim_nick, "ntr_lost")],
                        streak=(uid, tid),
                    )
                    notes = (
                        [self._say("new_wife", 收集数=unlocked[uid])]
                        if uid in unlocked
                        else []
                    )

                    text = self._say(
                        "ntr_success",
                        昵称=nick,
                        对方=victim_nick or "对方",
                        **self._wife_values(img),
                    )
                    if self.ntr_streak_penalty > 0:
                        text += "\n" + (
                            self._say("streak_more", 连续次数=streak + 1)
                            if streak
                            else self._say("streak_first")
                        )
                    success = [Plain(text)]
                    if self.revenge_multiplier > 0:
                        # 记下这笔账：被牛的人今天可以找回来一次
                        self._add_revenge(gid, tid, uid, wife_key(img), today)
                        success = [
                            Plain(text + "\n"),
                            At(qq=tid),
                            Plain(" " + self._say("ntr_victim", 昵称=nick)),
                        ]
                    replies.append(self._plain(event.chain_result(success)))
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))
                    replies.append(
                        self._plain(
                            event.chain_result(
                                self._build_wife_message(img, nick, notes)
                            )
                        )
                    )
                else:
                    remaining = self.ntr_max - rec["count"]
                    fail = self._say("ntr_fail", 昵称=nick, 剩余次数=remaining)
                    if streak:
                        fail += "\n" + self._say("streak_fail", 连续次数=streak)
                    replies.append(event.plain_result(fail))

        for reply in replies:
            yield reply

    def _add_revenge(self, gid: str, victim: str, robber: str, key: str, today: str):
        """记录一次可复仇的机会并落盘（需在群锁内调用）"""
        grp = self.records["revenge"].setdefault(gid, {})
        rec = grp.get(victim)
        if not rec or rec.get("date") != today or not isinstance(rec.get("from"), dict):
            rec = {"date": today, "from": {}}
        # 先删再加，保证最近一次牛走老婆的人排在最后
        rec["from"].pop(robber, None)
        rec["from"][robber] = key
        grp[victim] = rec
        self.save_records()

    async def revenge_wife(self, event: AstrMessageEvent):
        """复仇：对今天牛走自己老婆的人反击一次，成功率加倍，不消耗牛老婆次数"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)
        picked, reason, name, close = self.resolve_target(event, "复仇")
        problem = self._target_problem(reason, name, close)
        if problem:
            yield event.plain_result(problem)
            return

        replies = []
        async with self.get_group_lock(gid):
            grp = self.records["revenge"].get(gid, {})
            rec = grp.get(uid)
            foes = rec.get("from") if rec and rec.get("date") == today else None
            if not isinstance(foes, dict):
                foes = {}
            # 不 @ 时默认找最近一次牛走老婆的人
            tid = picked or next(reversed(foes), None)
            cfg = self.load_group_config(gid)

            if self.revenge_multiplier <= 0:
                replies.append(event.plain_result(self._say("revenge_off")))
            elif not self.ntr_statuses.get(gid, True):
                replies.append(event.plain_result(self._say("ntr_off")))
            elif not foes:
                replies.append(
                    event.plain_result(self._say("revenge_none", 昵称=nick))
                )
            elif tid not in foes:
                replies.append(
                    event.plain_result(self._say("revenge_wrong_target", 昵称=nick))
                )
            elif not has_today_wife(cfg, tid, today):
                # 对方手里没有老婆时不消耗机会
                replies.append(
                    event.plain_result(self._say("revenge_no_wife", 昵称=nick))
                )
            else:
                # 每笔账只能复仇一次，成败都销账
                stolen_key = foes.pop(tid)
                if not foes:
                    del grp[uid]
                self.save_records()

                chance = min(1.0, self.ntr_possibility * self.revenge_multiplier)
                if random.random() < chance:
                    img = cfg[tid]["img"]
                    foe_nick = cfg[tid].get("owner")
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    del cfg[tid]
                    self.save_group_config(gid, cfg)
                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid, tid])
                    # 复仇成功同样计入牛王榜与苦主榜；对方对自己的连续记录作废
                    unlocked = self._record_profile_events(
                        gid,
                        today,
                        unlocks=[(uid, nick, img)],
                        stats=[
                            (uid, nick, "ntr_ok"),
                            (uid, nick, "revenge_ok"),
                            (tid, foe_nick, "ntr_lost"),
                        ],
                        end_streak=(tid, uid),
                    )
                    notes = (
                        [self._say("new_wife", 收集数=unlocked[uid])]
                        if uid in unlocked
                        else []
                    )
                    outcome = (
                        "老婆夺回来啦"
                        if stolen_key and wife_key(img) == stolen_key
                        else "对方现在的老婆归你了"
                    )
                    replies.append(
                        event.plain_result(
                            self._say("revenge_success", 昵称=nick, 结果=outcome)
                        )
                    )
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))
                    replies.append(
                        self._plain(
                            event.chain_result(
                                self._build_wife_message(img, nick, notes)
                            )
                        )
                    )
                else:
                    replies.append(
                        event.plain_result(self._say("revenge_fail", 昵称=nick))
                    )

        for reply in replies:
            yield reply

    async def switch_ntr(self, event: AstrMessageEvent):
        """切换 NTR 开关（插件管理员或群主 / 群管理员）"""
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()

        if not await self._can_manage_group(event):
            yield event.plain_result(self._say("no_permission", 昵称=nick))
            return

        gid = self._event_gid(event)
        async with self.get_group_lock(gid):
            new_status = not self.ntr_statuses.get(gid, True)
            self.ntr_statuses[gid] = new_status
            self.save_ntr_statuses()

        state = "开启" if new_status else "关闭"
        yield event.plain_result(self._say("ntr_switched", 昵称=nick, 状态=state))

    # ==================== 换老婆相关 ====================

    async def change_wife(self, event: AstrMessageEvent):
        """换老婆"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        # 图片列表在加锁之前取：需要等网络时，不让本群的其他指令跟着排队
        pool = await self._wife_pool_for_draw()
        replies = []
        # 次数检查、自增与更换老婆在同一临界区内完成，避免并发绕过每日上限
        async with self.get_group_lock(gid):
            recs = self.records["change"].setdefault(gid, {})
            rec = recs.get(uid, {"date": "", "count": 0})

            cfg = self.load_group_config(gid)
            if rec["date"] == today and rec["count"] >= self.change_max_per_day:
                replies.append(
                    event.plain_result(
                        self._say(
                            "change_limit", 昵称=nick, 上限=self.change_max_per_day
                        )
                    )
                )
            elif not has_today_wife(cfg, uid, today):
                replies.append(
                    event.plain_result(self._say("change_no_wife", 昵称=nick))
                )
            else:
                # 先抽到新老婆再替换；抽取失败时老婆和次数都保持不动。
                # 不会再抽到现在这位，否则白白消耗一次次数
                img = self._pick_wife(
                    pool, exclude_key=wife_key(cfg[uid].get("img"))
                )
                if not img:
                    replies.append(
                        event.plain_result(self._say("change_fetch_fail"))
                    )
                else:
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    self.save_group_config(gid, cfg)

                    if rec["date"] != today:
                        rec = {"date": today, "count": 1}
                    else:
                        rec["count"] += 1
                    recs[uid] = rec
                    self.save_records()

                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid])
                    notes = self._new_wife_notes(gid, cfg, uid, nick, img, today)
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))
                    replies.append(
                        self._plain(
                            event.chain_result(
                                self._build_wife_message(img, nick, notes)
                            )
                        )
                    )

        for reply in replies:
            yield reply

    # ==================== 重置相关 ====================

    async def _do_reset(
        self, event: AstrMessageEvent, category: str, label: str, short: str, command: str
    ):
        """通用重置逻辑

        category: records 中要被重置的类别键（"ntr" / "change"）
        label:    消息中的完整名称（如 "牛老婆"）
        short:    失败提示中的简称（如 "牛"）
        """
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)
        target, reason, name, close = self.resolve_target(event, command)
        problem = self._target_problem(reason, name, close)
        if problem:
            yield event.plain_result(problem)
            return
        tid = target or uid

        if uid in self.admins:
            async with self.get_group_lock(gid):
                grp = self.records[category].setdefault(gid, {})
                if tid in grp:
                    del grp[tid]
                    self.save_records()
            yield event.chain_result(self._say_at("reset_admin", tid, 功能=label))
            return

        # 限额检查与自增在同一临界区内完成
        replies = []
        failed = False
        async with self.get_group_lock(gid):
            grp_reset = self.records["reset"].setdefault(gid, {})
            rec = grp_reset.get(uid, {"date": today, "count": 0})
            if rec.get("date") != today:
                rec = {"date": today, "count": 0}

            # 要重置的那个人今天已经用掉的次数
            target_rec = self.records[category].get(gid, {}).get(tid) or {}
            used = target_rec.get("count", 0) if target_rec.get("date") == today else 0

            if rec["count"] >= self.reset_max_uses_per_day:
                replies.append(
                    event.plain_result(
                        self._say(
                            "reset_limit", 昵称=nick, 上限=self.reset_max_uses_per_day
                        )
                    )
                )
            elif not used:
                # 没有次数可重置时不消耗机会，也不冒被禁言的风险
                who = "你" if tid == uid else "对方"
                replies.append(
                    event.plain_result(
                        self._say("reset_no_need", 昵称=nick, 对象=who, 功能=label)
                    )
                )
            else:
                rec["count"] += 1
                grp_reset[uid] = rec

                if random.random() < self.reset_success_rate:
                    self.records[category].setdefault(gid, {}).pop(tid, None)
                    replies.append(
                        event.chain_result(
                            self._say_at("reset_success", tid, 功能=label)
                        )
                    )
                else:
                    failed = True

                # 自增与可能的删除合并为一次落盘
                self.save_records()

        if failed:
            # 禁言放在锁外；提示按实际结果说，不把没禁成的说成禁言了
            duration = self.reset_mute_duration
            if duration <= 0:
                key = "reset_fail"
            elif await self._mute(event, gid, uid, duration):
                key = "reset_fail_muted"
            else:
                key = "reset_fail_unmuted"
            replies.append(
                event.plain_result(
                    self._say(key, 昵称=nick, 功能=label, 简称=short, 秒数=duration)
                )
            )

        for reply in replies:
            yield reply

    async def _mute(self, event: AstrMessageEvent, gid: str, uid: str, duration: int) -> bool:
        """禁言群成员，返回是否成功

        aiocqhttp 走 OneBot 的 set_group_ban；QQ 官方机器人走 OpenAPI 的
        restrict_chat_setting（和群管插件同一套接口），机器人是管理员时才生效。
        对方是群主 / 管理员、机器人权限不足时接口会报错，这里只记日志不算成功。
        """
        if supports_markdown(event):
            return await self._mute_qq_official(event, gid, uid, duration)
        try:
            await event.bot.set_group_ban(
                group_id=int(gid), user_id=int(uid), duration=duration
            )
            return True
        except Exception:
            logger.warning(
                f"群 {gid} 禁言 {uid} 失败：机器人可能不是群管理员，或对方是群主 / 管理员",
                exc_info=True,
            )
            return False

    async def _mute_qq_official(
        self, event: AstrMessageEvent, gid: str, uid: str, duration: int
    ) -> bool:
        """QQ 官方机器人的禁言，走 /v2/groups/{group_openid}/restrict_chat_setting

        接口要求用 group_openid / member_openid，事件里本来就是这种 ID，
        不要转成数字。mute_expire_at 是绝对时间（ISO8601，UTC）。
        """
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        group_openid = str(getattr(raw, "group_openid", "") or gid)
        api = getattr(getattr(event, "bot", None), "api", None)
        http = getattr(api, "_http", None)
        if http is None:
            logger.warning(f"群 {gid}：QQ 官方 API 未就绪，跳过禁言")
            return False

        payload: dict[str, Any] = {
            "members": [
                {
                    "op": "add",
                    "member_openid": str(uid),
                    "mute_expire_at": (
                        datetime.now(timezone.utc) + timedelta(seconds=duration)
                    ).isoformat(timespec="seconds"),
                }
            ]
        }
        route = _qq_group_route(
            "POST",
            "/v2/groups/{group_openid}/restrict_chat_setting",
            group_openid=quote(group_openid, safe=""),
        )
        try:
            await http.request(route, json=payload)
            logger.info(f"群 {gid}：已禁言 {uid} {duration} 秒")
            return True
        except Exception as exc:
            logger.warning(
                f"群 {gid} 禁言 {uid} 失败（机器人需为管理员，且不能禁言群主/管理员）：{exc}"
            )
            return False

    async def reset_ntr(self, event: AstrMessageEvent):
        """重置牛老婆次数"""
        async for res in self._do_reset(event, "ntr", "牛老婆", "牛", "重置牛"):
            yield res

    async def reset_change_wife(self, event: AstrMessageEvent):
        """重置换老婆次数"""
        async for res in self._do_reset(event, "change", "换老婆", "换", "重置换"):
            yield res

    # ==================== 交换老婆相关 ====================

    async def swap_wife(self, event: AstrMessageEvent):
        """发起交换老婆请求"""
        gid = self._event_gid(event)
        uid = str(event.get_sender_id())
        tid, reason, name, close = self.resolve_target(event, "交换老婆")
        problem = self._target_problem(reason, name, close)
        if problem:
            yield event.plain_result(problem)
            return
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        # 次数检查、自增与请求记录在同一临界区内完成
        async with self.get_group_lock(gid):
            grp_limit = self.records["swap"].setdefault(gid, {})
            rec_lim = grp_limit.get(uid, {"date": "", "count": 0})
            if rec_lim["date"] != today:
                rec_lim = {"date": today, "count": 0}

            # 已有待处理请求时重复发起视为更换目标：旧请求取消、今天消耗的次数返还，
            # 因此限额按返还后的值校验，保证换目标不被当日上限挡住
            old_req = self.swap_requests.get(gid, {}).get(uid)
            refundable = (
                1
                if old_req and old_req.get("date") == today and rec_lim["count"] > 0
                else 0
            )

            if rec_lim["count"] - refundable >= self.swap_max_per_day:
                replies.append(
                    event.plain_result(
                        self._say("swap_limit", 昵称=nick, 上限=self.swap_max_per_day)
                    )
                )
            elif not tid or tid == uid:
                # 次数未用完，再校验是否@了交换对象（保持原版校验顺序）
                replies.append(
                    event.plain_result(self._say("swap_no_target", 昵称=nick))
                )
            else:
                cfg = self.load_group_config(gid)
                no_wife_who = None
                for x in (uid, tid):
                    if not has_today_wife(cfg, x, today):
                        no_wife_who = nick if x == uid else "对方"
                        break

                if no_wife_who:
                    replies.append(
                        event.plain_result(
                            self._say("swap_no_wife", 对象=no_wife_who)
                        )
                    )
                else:
                    cancel_note = None
                    if old_req is not None:
                        rec_lim["count"] -= refundable
                        cancel_note = self._say(
                            "swap_replaced_refund" if refundable else "swap_replaced"
                        )

                    rec_lim["count"] += 1
                    grp_limit[uid] = rec_lim
                    self.save_records()

                    self.swap_requests.setdefault(gid, {})[uid] = {
                        "target": tid,
                        "date": today,
                    }
                    self.save_swap_requests()

                    if cancel_note:
                        replies.append(event.plain_result(cancel_note))
                    replies.append(
                        event.chain_result(
                            self._say_at("swap_request", tid, 昵称=nick)
                        )
                    )

        for reply in replies:
            yield reply

    async def agree_swap_wife(self, event: AstrMessageEvent):
        """同意交换老婆"""
        gid = self._event_gid(event)
        tid = str(event.get_sender_id())
        uid, reason, name, close = self.resolve_target(event, "同意交换")
        problem = self._target_problem(reason, name, close)
        if problem:
            yield event.plain_result(problem)
            return
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        async with self.get_group_lock(gid):
            grp = self.swap_requests.get(gid, {})
            rec = grp.get(uid)

            if rec and rec.get("date") != today:
                # 跨天后的陈旧请求视为已过期（定时清理在每日零点执行，此处兜底）
                del grp[uid]
                self.save_swap_requests()
                replies.append(event.plain_result(self._say("swap_expired")))
            elif not rec or rec.get("target") != tid:
                replies.append(
                    event.plain_result(self._say("swap_no_request", 昵称=nick))
                )
            else:
                cfg = self.load_group_config(gid)
                # 兜底校验：插件内的老婆变动会同步取消请求，但配置文件被外部修改或损坏时，
                # 请求可能仍指向已不存在的老婆，直接交换会抛 KeyError，这里转为友好失败
                if not has_today_wife(cfg, uid, today) or not has_today_wife(
                    cfg, tid, today
                ):
                    del grp[uid]
                    self.save_swap_requests()
                    replies.append(event.plain_result(self._say("swap_changed")))
                else:
                    # 仅交换图片标识，各自保留昵称与日期
                    cfg[uid]["img"], cfg[tid]["img"] = cfg[tid]["img"], cfg[uid]["img"]
                    self.save_group_config(gid, cfg)

                    del grp[uid]
                    self.save_swap_requests()

                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid, tid])

                    # 换来的老婆各自记入图鉴
                    names = {uid: cfg[uid].get("owner"), tid: nick}
                    unlocked = self._record_profile_events(
                        gid,
                        today,
                        unlocks=[(x, names[x], cfg[x]["img"]) for x in (uid, tid)],
                    )
                    success_msg = self._say("swap_success")
                    if unlocked:
                        shown = "、".join(
                            str(names[x] or "对方") for x in (uid, tid) if x in unlocked
                        )
                        success_msg += "\n" + self._say("swap_unlock", 群友=shown)

                    replies.append(event.plain_result(success_msg))
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))

        for reply in replies:
            yield reply

    async def reject_swap_wife(self, event: AstrMessageEvent):
        """拒绝交换老婆"""
        gid = self._event_gid(event)
        tid = str(event.get_sender_id())
        uid, reason, name, close = self.resolve_target(event, "拒绝交换")
        problem = self._target_problem(reason, name, close)
        if problem:
            yield event.plain_result(problem)
            return
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        async with self.get_group_lock(gid):
            grp = self.swap_requests.get(gid, {})
            rec = grp.get(uid)

            if rec and rec.get("date") != today:
                # 跨天后的陈旧请求视为已过期（定时清理在每日零点执行，此处兜底）
                del grp[uid]
                self.save_swap_requests()
                replies.append(
                    event.plain_result(self._say("swap_expired_reject"))
                )
            elif not rec or rec.get("target") != tid:
                replies.append(
                    event.plain_result(self._say("swap_no_request", 昵称=nick))
                )
            else:
                del grp[uid]
                self.save_swap_requests()
                replies.append(event.chain_result(self._say_at("swap_rejected", uid)))

        for reply in replies:
            yield reply

    async def view_swap_requests(self, event: AstrMessageEvent):
        """查看当前交换请求"""
        gid = self._event_gid(event)
        me = str(event.get_sender_id())
        today = get_today(self.tz)

        grp = {
            uid: rec
            for uid, rec in self.swap_requests.get(gid, {}).items()
            if rec.get("date") == today
        }
        cfg = self.load_group_config(gid)

        my_req = grp.get(me)
        my_target = my_req.get("target") if my_req else None
        sent_targets = [my_target] if my_target else []
        received_from = [uid for uid, rec in grp.items() if rec.get("target") == me]

        if not sent_targets and not received_from:
            yield event.plain_result(self._say("swap_none"))
            return

        parts = []
        for tid in sent_targets:
            name = (cfg.get(tid) or {}).get("owner", "未知用户")
            parts.append(f"→ 你发起给 {name} 的交换请求")

        for uid in received_from:
            name = (cfg.get(uid) or {}).get("owner", "未知用户")
            parts.append(f"→ {name} 发起给你的交换请求")

        text = (
            "当前交换请求如下：\n"
            + "\n".join(parts)
            + '\n请在"同意交换"或"拒绝交换"命令后@发起者进行操作~'
        )
        yield event.plain_result(text)

    def cancel_swap_on_wife_change(self, gid: str, user_ids: list) -> str | None:
        """老婆发生变动时，取消相关的交换请求并返还发起次数（需在群锁内调用）"""
        today = get_today(self.tz)
        grp = self.swap_requests.get(gid, {})
        grp_limit = self.records["swap"].setdefault(gid, {})

        # 只取消今天的活请求；昨日的死请求交给过期机制（兜底提示 + 零点清理），
        # 避免零点后清理前的窗口期把已过期请求误报为"因老婆变动取消"
        to_cancel = [
            req_uid
            for req_uid, req in grp.items()
            if req.get("date") == today
            and (req_uid in user_ids or req.get("target") in user_ids)
        ]

        if not to_cancel:
            return None

        for req_uid in to_cancel:
            rec_lim = grp_limit.get(req_uid, {"date": "", "count": 0})
            if rec_lim.get("date") == today and rec_lim.get("count", 0) > 0:
                rec_lim["count"] = max(0, rec_lim["count"] - 1)
                grp_limit[req_uid] = rec_lim
            del grp[req_uid]

        self.save_swap_requests()
        self.save_records()

        return self._say("swap_cancelled", 数量=len(to_cancel))

    # ==================== 图鉴清理 ====================

    async def clean_gallery(self, event: AstrMessageEvent):
        """清理图鉴（插件管理员或群主 / 群管理员）：处理本群图鉴里对不上图片列表的旧记录

        图床给图片改名或删图之后，图鉴里按旧名字记下的角色会一直留着。
        不带参数只预览要改什么；带「确认」时，只有和最近一次预览完全相同的方案才会执行，
        没预览过、预览已过期或图片列表在这期间变了，都改为再预览一次。执行前备份图鉴文件。
        """
        if not await self._can_manage_group(event):
            yield event.plain_result(
                self._say("no_permission", 昵称=event.get_sender_name())
            )
            return

        gid = self._event_gid(event)
        arg = self._command_arg(event, "清理图鉴").strip(TRAILING_PUNCT)
        confirmed = arg == CONFIRM_WORD
        # 以现在能拿到的图片列表为准；拿不到列表时无从判断，什么都不做
        pool_keys = {wife_key(img) for img in await self._load_wife_pool()} - {""}
        if not pool_keys:
            yield event.plain_result(
                "拿不到图片列表，没法判断哪些是旧记录，请稍后再试~"
            )
            return

        path = os.path.join(self.profile_dir, f"{gid}.json")
        # preview=预览 unseen=要求确认但没有可用的预览 changed=方案和预览时不同 done=已执行
        state = "preview"
        backup = ""
        async with self.get_group_lock(gid):
            try:
                profiles = self.load_group_profiles(gid, strict=True)
                plan = plan_gallery_cleanup(profiles, pool_keys)
                seen = self._cleanup_previews.pop(gid, None)
                if plan["stale"]:
                    scheme = (plan["rename"], plan["remove"])
                    now = time.monotonic()
                    fresh = seen is not None and now - seen[1] <= CLEANUP_CONFIRM_SECONDS
                    if confirmed and fresh and seen[0] == scheme:
                        # 先备份再改；备份或保存失败时图鉴文件保持原样
                        backup = backup_file(path, self.tz)
                        apply_gallery_cleanup(profiles, plan)
                        self.save_group_profiles(gid, profiles)
                        state = "done"
                    else:
                        if confirmed:
                            state = "changed" if fresh else "unseen"
                        self._cleanup_previews[gid] = (scheme, now)
            except Exception:
                logger.error(f"清理群 {gid} 的图鉴失败", exc_info=True)
                plan = None

        if plan is None:
            yield event.plain_result(
                "图鉴清理失败了，图鉴没有被改动，详细原因请看日志~"
            )
            return
        if plan["stale"]:
            # 群里的回复只举几个例子，完整的清单写进日志，方便执行前逐条核对
            logger.info(
                f"群 {gid} 图鉴清理{'已执行' if state == 'done' else '预览'}："
                f"改名 {plan['renamed']} 条 {plan['rename']}"
                f"（其中按角色名认出的：{plan['guessed']}）；"
                f"删除 {plan['removed']} 条 {plan['remove']}"
                + (f"；备份在 {backup}" if backup else "")
            )
        report = self._cleanup_report(
            plan, len(pool_keys), state, f"profile/{os.path.basename(backup)}"
        )
        yield self._plain(event.plain_result(report))

    @staticmethod
    def _cleanup_report(plan: dict, pool_size: int, state: str, backup: str) -> str:
        """图鉴清理的预览或结果；state 的取值见 clean_gallery"""
        if not plan["total"]:
            return "本群还没有图鉴记录，不需要清理~"
        if not plan["stale"]:
            return (
                f"本群图鉴的 {plan['total']} 条记录都能在图片列表里找到，"
                "没有需要清理的旧记录~"
            )

        def examples(keys) -> str:
            names = [
                f"{format_wife(key)} → {format_wife(plan['rename'][key])}"
                if key in plan["rename"]
                else format_wife(key)
                for key in keys
            ]
            shown = "、".join(names[:CLEANUP_EXAMPLES])
            more = len(names) > CLEANUP_EXAMPLES
            return shown + (f" 等 {len(names)} 位角色" if more else "")

        minutes = CLEANUP_CONFIRM_SECONDS // 60
        if state == "done":
            lines = [
                f"【图鉴清理完成】处理了 {plan['stale']} 条旧记录，"
                f"涉及 {plan['users']} 人："
            ]
        else:
            lines = ["【图鉴清理预览】"]
            if state == "unseen":
                lines.append(
                    f"还没有预览过，或者上次预览已经超过 {minutes} 分钟，这次先不执行，请核对："
                )
            elif state == "changed":
                lines.append("要处理的内容和上次预览时不一样了，这次先不执行，请重新核对：")
            lines.append(
                f"图片列表共 {pool_size} 位角色，本群图鉴 {plan['total']} 条记录里"
                f"有 {plan['stale']} 条对不上，涉及 {plan['users']} 人："
            )
        guessed = set(plan["guessed"])
        exact = [key for key in plan["rename"] if key not in guessed]
        if exact:
            count = plan["renamed"] - plan["renamed_guess"]
            lines.append(f"· 写法变了 {count} 条，改成新名字：{examples(exact)}")
        if guessed:
            lines.append(
                f"· 作品改名 {plan['renamed_guess']} 条，按角色名认出，改成新名字"
                f"（请留意是不是同一个角色）：{examples(plan['guessed'])}"
            )
        if plan["remove"]:
            lines.append(
                f"· 删除 {plan['removed']} 条，图片列表里已经没有：{examples(plan['remove'])}"
            )
        if state == "done":
            lines.append(f"清理前的图鉴已备份为数据目录下的 {backup}")
        else:
            if plan["stale"] * 2 > plan["total"]:
                lines.append(
                    "⚠️ 超过一半的记录都对不上，请先确认图片列表地址和本地图库没有配错"
                )
            lines.append(
                f"完整清单见日志。确认无误后在 {minutes} 分钟内发送"
                f"「清理图鉴 {CONFIRM_WORD}」执行，执行前会自动备份图鉴文件"
            )
        return "\n".join(lines)

    # ==================== 定时清理 ====================

    async def _daily_cleanup_loop(self):
        """每天零点清理跨天失效的数据：过期交换请求、历史次数记录，以及用不上的缩略图"""
        while True:
            try:
                # 多等一分钟，避免时钟误差导致在日期变更前执行
                await asyncio.sleep(seconds_until_next_midnight(self.tz) + 60)
                await self._cleanup_expired_swap_requests()
                await self._cleanup_expired_records()
                await self._prune_thumbs()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("定时清理过期数据失败")

    async def _cleanup_expired_swap_requests(self):
        """逐群清理日期不是今天的交换请求"""
        today = get_today(self.tz)
        for gid in list(self.swap_requests.keys()):
            async with self.get_group_lock(gid):
                reqs = self.swap_requests.get(gid, {})
                expired = [uid for uid, rec in reqs.items() if rec.get("date") != today]
                for uid in expired:
                    del reqs[uid]
                if not reqs:
                    self.swap_requests.pop(gid, None)
                if expired:
                    self.save_swap_requests()

    async def _cleanup_expired_records(self):
        """逐群清理历史次数记录（在群锁内执行，避免与处理协程交错）"""
        today = get_today(self.tz)
        changed = False
        for gid in {gid for recs in self.records.values() for gid in recs}:
            async with self.get_group_lock(gid):
                if self._prune_group_records(gid, today):
                    changed = True
        if changed:
            self.save_records()

    async def _prune_thumbs(self):
        """删掉图片列表里已经没有的图片留下的缩略图缓存

        图床改名、删图，或本地图库里的图片被替换之后，旧的缩略图不会再被用到。
        只看已有的列表缓存，不为这件事发网络请求；拿不到列表时不动缓存。
        """
        pool = await self._load_wife_pool(refresh=False)
        if not pool:
            return

        def prune() -> int:
            return self.thumbs.prune(
                {img: self._local_image_path(img) for img in pool}
            )

        removed = await asyncio.to_thread(prune)
        if removed:
            logger.info(f"已清理 {removed} 张不再使用的老婆缩略图")

    async def terminate(self):
        """插件卸载时停止后台任务：每天零点的清理、图片列表刷新、定期抓图"""
        scheduler = getattr(self, "crawl_scheduler", None)
        if scheduler is not None:
            await scheduler.stop()
        for name in ("_daily_cleanup_task", "_list_refresh_task"):
            task = getattr(self, name, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
