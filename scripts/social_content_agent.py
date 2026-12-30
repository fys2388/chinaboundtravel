#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
social_content_agent.py - ChinaBound 社媒增长引擎核心 Agent
=================================================================

目标：把站内存量文章转化为可持续发布的社媒内容（内容资产库 → AI 拆解生成
→ 双账户分发 → 数据回流），不依赖新文章也能每日更新。

四大模块：
  1. Inventory   : content/social/inventory.json 内容资产库（JSON 底层）
  2. Generator   : 拆解 Top-N 高价值文章，每篇生成 5 条（5 种 type）素材，
                   平台适配 + 品牌校验（brand_identity_audit，最多 3 轮重写）
  3. Distributor : 打通双 Buffer Worker（Account-A 非 Pin / Account-B Pin），
                   支持自动 / 半自动发布，发布结果回写 metrics
  4. Feedback    : 日报社媒板块 / 周报社媒增长复盘 / 数据沉淀到资产库

设计原则：
  - 复用 scripts/social_backfill.py 的解析、UTM、品牌校验、Worker 调用逻辑
  - 复用 scripts/logger.py、scripts/error_handler.py、飞书推送、错误降级
  - 图片生成 / LLM 文案增强均为「预留接口」：配置了对应 key 才调用，
    否则降级到确定性模板生成（保证离线可复现、测试全绿）

用法（CLI）：
  python scripts/social_content_agent.py build-inventory            # 批量生成素材入库
  python scripts/social_content_agent.py list --platform ig         # 列出素材
  python scripts/social_content_agent.py plan --date 2026-08-20     # 生成排期
  python scripts/social_content_agent.py publish --auto             # 自动发布
  python scripts/social_content_agent.py publish --manual           # 半自动（人工确认）
  python scripts/social_content_agent.py backfill-metrics --file X.json  # 数据回流
  python scripts/social_content_agent.py report daily|weekly        # 社媒日报/周报
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

sys.stdout.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
BLOG_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

try:
    from dotenv import load_dotenv
    load_dotenv(BLOG_ROOT / ".env")
except Exception:
    pass

import requests  # noqa: E402
# P0: Social media image validation + optimization
try:
    from social_image_validator import validate_image
    from social_image_optimizer import optimize_image
    IMAGE_VALIDATOR_AVAILABLE = True
    IMAGE_OPTIMIZER_AVAILABLE = True
except ImportError:
    IMAGE_VALIDATOR_AVAILABLE = False
    IMAGE_OPTIMIZER_AVAILABLE = False


from brand_identity_audit import scan_text  # noqa: E402
from logger import setup_logger, log_section, log_task  # noqa: E402
from error_handler import ErrorHandler  # noqa: E402

# 复用 social_backfill 的解析与工具函数（避免重复实现）
from social_backfill import (  # noqa: E402
    ACCOUNT_A_URL,
    ACCOUNT_B_URL,
    SITE_DOMAIN,
    _extract_cover,
    build_utm,
    discover_articles,
    parse_article,
    load_ga4_pageviews,
    truncate,
)

# P1-OPS-04: 文案清理兜底（shortcode 剥离、描述去标题前缀、发布前校验）
from social_text_utils import first_meaningful_desc, strip_shortcodes, validate_social_copy  # noqa: E402

# P1-AI-OPS-02: Social Learning闭环 - 加载学习策略（最佳时间/Hook/CTA）
try:
    from social_strategy_loader import SocialStrategyLoader
    _strategy_loader = SocialStrategyLoader()
    _strategy_available = True
except Exception as _e:
    _strategy_loader = None
    _strategy_available = False

logger = setup_logger("social_agent", level="INFO", log_file="social_content_agent.log")

if _strategy_available:
    logger.info("Social Strategy Loader 已加载，版本: %s", _strategy_loader.get_strategy_version())
else:
    logger.warning("Social Strategy Loader 未加载，使用默认策略")

# ============================================================
# 路径 / 配置
# ============================================================

INVENTORY_DIR = BLOG_ROOT / "content" / "social"
INVENTORY_FILE = INVENTORY_DIR / "inventory.json"
REPORTS_DIR = BLOG_ROOT / "reports"
SOCIAL_REPORTS_DIR = BLOG_ROOT / "reports" / "social"
SOCIAL_IMG_OUTPUT_DIR = str(BLOG_ROOT / "static" / "img" / "china-dest" / "social")
MANIFEST_MAIN = BLOG_ROOT / "manifest.json"

SCHEMA_VERSION = 1
TYPES = ("knowledge", "tip", "story", "visual", "conversion")
PLATFORMS = ("ig", "pinterest", "x", "fb")

# 短链接服务配置（Cloudflare Worker + KV）
SHORT_LINK_WORKER_URL = os.environ.get("SHORT_LINK_WORKER_URL", "https://buffer-worker.chinaboundtravel.com")
SHORT_LINK_API_KEY = os.environ.get("SHORT_LINK_API_KEY", "")
SHORT_LINK_ENABLED = bool(SHORT_LINK_API_KEY and SHORT_LINK_WORKER_URL)

# P1-AI-OPS-02: Social Learning闭环 - 策略指导函数
def get_strategy_guidance(platform: str) -> dict:
    """获取特定平台的策略指导（基于Social Learning闭环学习结果）"""
    if not _strategy_available or _strategy_loader is None:
        return {}
    try:
        platform_map = {"ig": "instagram", "pinterest": "pinterest", "x": "x", "fb": "facebook"}
        actual_platform = platform_map.get(platform, platform)
        return _strategy_loader.generate_content_guidance(actual_platform)
    except Exception as e:
        logger.warning("获取策略指导失败: %s", e)
        return {}


def get_best_publish_times(platform: str) -> list:
    """获取特定平台的最佳发布时间"""
    if not _strategy_available or _strategy_loader is None:
        return []
    try:
        platform_map = {"ig": "instagram", "pinterest": "pinterest", "x": "x", "fb": "facebook"}
        actual_platform = platform_map.get(platform, platform)
        return _strategy_loader.get_best_times(actual_platform)
    except Exception as e:
        logger.warning("获取最佳发布时间失败: %s", e)
        return []


# 平台专属 CTA 模板（替换策略文件中零碎关键词，避免 🤯 {keyword} 乱码注入）
_PLATFORM_CTAS = {
    "ig":        {"cta_suffix": "👉 link in bio"},
    "pinterest": {"cta_suffix": "📌 Save for later"},
    "fb":        {"cta_suffix": "👇 Drop a comment below"},
    "x":         {},  # X 跳过 CTA 注入，字符数限制严格
}

# Hook 生成：2026-12-17 重写。
# 旧实现把关键词塞进 "Research-backed facts about X" / "Essential X tips" 这类句式，
# 四个平台输出几乎一样，读起来就是填空。现在改为按内容类型从 description 取
# 不同句子，同一篇文章的多个帖子不会说同一句话。
_CTYPE_SENTENCE_INDEX = {
    "knowledge": 0,
    "tip": 1,
    "story": 2,
    "visual": 3,
    "conversion": 4,
}


def _sentences(text: str) -> list:
    """把 description 切成句子，过滤太短/太长的碎片。"""
    if not text:
        return []
    parts = re.split(r"(?<=[.!?])\s+", text)
    return [p.strip() for p in parts if 20 < len(p.strip()) < 300]


def _build_platform_hook(article: dict, platform: str, ctype: str) -> str:
    """用文章的具体内容生成 Hook，而不是把关键词填进固定句式。

    按 ctype 取 description 的不同句子；句子不够时退回最后一句或标题。
    平台只做包装差异：Pinterest 用标题做搜索词，X 要短，visual 用标题。
    """
    sents = _sentences(article.get("description", ""))
    title = truncate((article.get("title") or "").strip(), 90)
    idx = _CTYPE_SENTENCE_INDEX.get(ctype, 0)
    if idx < len(sents):
        piece = sents[idx]
    elif sents:
        piece = sents[-1]
    else:
        piece = ""
    piece = piece or truncate(title, 80) or "China travel"

    if platform == "pinterest":
        if title and title[:20].lower() != piece[:20].lower():
            return f"{title} — {piece}"
        return piece
    if platform == "x":
        return truncate(piece, 100)
    if ctype == "visual":
        return truncate(title, 90) or piece
    return truncate(piece, 155)


def apply_strategy_to_caption(caption: str, platform: str, content_type: str) -> str:
    """将学习策略应用到文案生成：仅追加 CTA，不注入破碎 hook。

    修复说明：原实现以 🔥 {keyword} 格式硬塞策略文件中的零碎词（如 'linkedin'、'what'），
    导致所有 Instagram/Pinterest 文案以乱码开头。新逻辑：
    1. 移除 🔥 hook 注入（hook 已在 _render_caption 中由确定性模板生成）
    2. 仅追加平台专属 CTA 后缀（来自 _PLATFORM_CTAS）
    3. CTA 去重：若已存在则跳过
    """
    # Hook 已由确定性模板生成，不再从策略文件注入
    cta_cfg = _PLATFORM_CTAS.get(platform, {})
    cta_suffix = cta_cfg.get("cta_suffix", "")
    if not cta_suffix:
        return caption
    if cta_suffix not in caption:
        caption = caption.rstrip() + "\n\n" + cta_suffix
    return caption


# 每日排期：美东黄金时段（目标受众：美国/欧洲计划赴华游客）
# 活跃窗口：早8点通勤 / 午12点休息 / 晚5点下班 / 晚9点睡前浏览
# UTC = ET + 4（EDT夏令时）/ UTC = ET + 5（EST冬令时）
# 脚本统一按 EDT（UTC-4）计算，冬令时手动减1小时
US_EAST_OFFSET = 4  # EDT

DEFAULT_TOP_N = 20        # 首批拆解 Top20 篇
ITEMS_PER_ARTICLE = 5     # 每篇 5 条（覆盖 5 种 type）
REWRITE_ATTEMPTS = 3      # 品牌校验失败自动重写轮数
COOLDOWN_DAYS = 7         # 同篇 7 天内不重复发布
REUSE_COOLDOWN_DAYS = 7    # 已发布素材 7 天后复活重新排期（存量循环：无新文章也每天有内容发）

# P2-SOCIAL-01: 单平台每日发布上限 + 智能时间分布
MAX_PER_PLATFORM_PER_DAY = 5  # 每个平台每天最多5条
DAILY_SOCIAL_LIMIT = 5     # 每日社媒发布总量上限
# 各平台时间错开，避免同一时间集中发布。时间为美东（ET），脚本自动转UTC。
PLATFORM_DAILY_SLOTS = {
    "ig":        [(8, 0),  (12, 0),  (17, 0),  (20, 0),  (21, 0)],
    "fb":        [(8, 30), (12, 30), (17, 30), (20, 30), (21, 30)],
    "x":         [(9, 0),  (13, 0),  (18, 0),  (20, 0),  (22, 0)],
    "pinterest": [(8, 0),  (12, 0),  (18, 0),  (21, 0),  (22, 0)],
}
# 对应UTC时间（EDT=ET-4）：
# ig:     UTC 12:00, 16:00, 21:00, 00:00, 01:00
# fb:     UTC 12:30, 16:30, 21:30, 00:30, 01:30
# x:      UTC 13:00, 17:00, 22:00, 00:00, 02:00
# pint:   UTC 12:00, 16:00, 22:00, 01:00, 02:00

VALID_STATUS = ("待审核", "已排期", "已发布")
VALUE_TYPES = ("knowledge", "tip", "story")   # 80% 价值型
CONVERSION_TYPES = ("conversion",)            # 20% 转化型

# 账户路由：非 Pin(ig/x/fb) -> Account-A；Pin -> Account-B
def account_url(platform: str) -> str:
    return ACCOUNT_A_URL if platform != "pinterest" else ACCOUNT_B_URL

# ============================================================
# Inventory 读写
# ============================================================


def empty_inventory() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "items": [],
    }


def load_inventory(path: Path = INVENTORY_FILE) -> dict:
    if not path.exists():
        return empty_inventory()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "items" not in data:
            return empty_inventory()
        return data
    except (OSError, json.JSONDecodeError):
        return empty_inventory()


def save_inventory(data: dict, path: Path = INVENTORY_FILE) -> Path:
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    data["schema_version"] = SCHEMA_VERSION
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def next_item_id(data: dict) -> str:
    n = len(data.get("items", [])) + 1
    return f"soc-{n:06d}"


def item_signature(item: dict) -> str:
    """同篇同平台同类型的去重签名。"""
    raw = "|".join([
        item.get("source_article", ""),
        item.get("platform", ""),
        item.get("type", ""),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def existing_signatures(data: dict) -> set:
    return {it.get("_sig") for it in data.get("items", []) if it.get("_sig")}

# ============================================================
# 平台适配文案生成（确定性模板 + 可选 LLM 增强）
# ============================================================


def _article_keywords(article: dict) -> list:
    """从文章标题/描述提取主题关键词，用于生成文章相关的 hook。"""
    hay = f"{article.get('title','')} {article.get('description','')}".lower()
    kws = []
    for kw in ["visa","144-hour","panda","hotpot","tea","great wall","terracotta",
               "west lake","guilin","zhangjiajie","high-speed","subway","food","packing",
               "bargain","remote","photography","alipay","wechat","insurance","itinerary",
               "language","transport","etiquette","shanghai","beijing","xian","chengdu",
               "yunnan","accommodation","safety","internet","payment","train"]:
        if kw in hay:
            kws.append(kw)
    return kws[:3]


def _article_hook(article: dict, ctype: str) -> str:
    """基于文章内容生成 hook（P1修复：替代按类型硬编码的无关通用句）。"""
    title = article.get("title", "China Travel").strip()
    kws = _article_keywords(article)
    kw_str = kws[0].replace("-", " ").title() if kws else "China travel"
    if ctype == "conversion":
        return f"Everything you need to know about {kw_str} — in one practical guide."
    if ctype == "visual":
        return f"Visual guide to {kw_str}: what to see and capture."
    if ctype == "story":
        return f"What travelers discover about {kw_str} — practical lessons from the ground."
    if ctype == "tip":
        return f"Essential {kw_str} tips most first-time visitors miss."
    return f"Research-backed facts about {kw_str} every traveler should know."


def _type_hook(article: dict, ctype: str, platform: str = "") -> str:
    """基于文章标题 / 题材 / 平台的 hook 开头（2.0 Editorial Voice）。
    P1修复：增加平台差异化前缀，避免四平台同句重复。"""
    base = _article_hook(article, ctype)
    # 平台差异化前缀（X 极短不加前缀，其余平台加风格化引导）
    prefixes = {
        "ig": "",
        "pinterest": "",
        "fb": "💡 ",
        "x": "",
    }
    return prefixes.get(platform, "") + base


def _type_points(article: dict, ctype: str) -> list:
    """按类型从标题/描述/heading 提炼要点。"""
    points = []
    desc = article.get("description") or ""
    # knowledge / tip 用 heading 提炼价值点
    if ctype in ("knowledge", "tip"):
        for h in (article.get("headings") or [])[:3]:
            points.append(h.strip() if h and h.strip() else truncate(h, 70))
    # conversion 用标题/描述关键词
    if ctype == "conversion":
        points.append(truncate(article.get("title") or "", 100))
    # story / visual 用描述（P1-OPS-04: 去标题前缀 + 句子边界，防泄漏/重复/残句）
    # P1修复：first_meaningful_desc 已做句子边界截断，不再额外硬truncate避免残句
    if ctype in ("story", "visual") and desc:
        points.append(first_meaningful_desc(desc, article.get("title", ""), 90))
    return points


def _platform_style(platform: str) -> dict:
    """不同平台的文案长度与风格约束。"""
    return {
        "ig":        {"max_caption": 2000, "hashtags": ["#ChinaTravel", "#VisitChina", "#ChinaTrip"]},
        "pinterest": {"max_caption": 1200, "hashtags": ["chinatravel", "chinatrip", "chinatips"]},
        "x":         {"max_caption": 280,  "hashtags": ["#ChinaTravel"]},
        "fb":        {"max_caption": 1500, "hashtags": ["#ChinaTravel"]},
    }[platform]


def _keyword_dense(article: dict) -> str:
    """Pinterest 关键词密集描述（攻略实用型）。"""
    kw = []
    for tag in ["visa", "payment", "train", "packing", "food", "photo",
                "safety", "etiquette", "insurance", "internet"]:
        if tag in (article.get("title", "") + " " + (article.get("description") or "")).lower():
            kw.append(tag)
    # P1-OPS-04: 描述去标题前缀 + 句子边界，避免泄漏与重复
    dense = first_meaningful_desc(article.get("description") or "", article.get("title", ""), 200)
    if kw:
        dense += f" | Keywords: {', '.join(sorted(set(kw)))}"
    return dense


def _render_caption(article: dict, ctype: str, platform: str, utm_url: str) -> str:
    """按平台 + 类型渲染确定性文案。"""
    style = _platform_style(platform)
    hook = _type_hook(article, ctype, platform)
    points = _type_points(article, ctype)
    title = truncate(article.get("title") or "", 90)

    lines = []
    if platform == "pinterest":
        # 长文案 + 关键词密集，偏攻略实用型
        # 使用平台专属Hook模板（替代🔥keyword注入）
        pin_hook = _build_platform_hook(article, "pinterest", ctype)
        lines.append(pin_hook)
        dense = _keyword_dense(article)
        if dense:
            lines.append("")
            lines.append(dense)
        lines.append("")
        lines.append("📌 Save this for your China trip planning.")
        lines.append("")
        lines.append(f"Full guide: {utm_url}")
    elif platform == "ig":
        # 短文案 + 情绪价值，偏视觉种草
        # 使用平台专属Hook模板替代🔥keyword注入
        ig_hook = _build_platform_hook(article, "ig", ctype)
        lines.append(ig_hook)
        if points:
            lines.append("")
            for p in points:
                lines.append(f"· {p}")
        lines.append("")
        lines.append(f"Read the full guide: {utm_url}")
        lines.append("")
        lines.append(" ".join(style["hashtags"]))
    elif platform == "x":
        # 极短文案，观点型 / 避坑型
        # 使用平台专属Hook模板（x无🔥前缀，保持简洁）
        x_hook = _build_platform_hook(article, "x", ctype)
        core = x_hook
        if points:
            core += f" {points[0]}"
        url_part = f" → {utm_url}"
        hashtag = f" {style['hashtags'][0]}"
        reserve = len(url_part) + len(hashtag)
        core = truncate(core, max(1, style["max_caption"] - reserve))
        core = f"{core}{url_part}{hashtag}"
        lines.append(core)
    else:  # fb
        # 中等长度，互动引导型
        fb_hook = _build_platform_hook(article, "fb", ctype)
        lines.append(fb_hook)
        if points:
            lines.append("")
            for p in points:
                lines.append(f"• {p}")
        lines.append("")
        lines.append("What's your biggest China travel question? Drop it below. 👇")
        lines.append("")
        lines.append(f"Full guide: {utm_url}")
    caption = "\n".join(lines)
    # CTA 后缀注入（Hook 已由确定性模板 _build_platform_hook 生成，不再从策略文件注入）
    if platform != "x":
        caption = apply_strategy_to_caption(caption, platform, ctype)
    return caption


def _strip_flagged(text: str, flagged: list) -> str:
    for phrase in flagged or []:
        text = re.sub(re.escape(phrase), "", text, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", text).strip()


def validate_copy(text: str):
    res = scan_text(text)
    ok = not res.get("forbidden") and not res.get("fictional")
    return ok, res


def generate_short_url(long_url: str) -> str:
    """调用 Cloudflare Worker 创建短链接，失败回退到长链接。"""
    if not SHORT_LINK_ENABLED:
        return long_url
    try:
        import urllib.request
        import json
        payload = json.dumps({"url": long_url}).encode("utf-8")
        req = urllib.request.Request(
            f"{SHORT_LINK_WORKER_URL}/api/shorten",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": SHORT_LINK_API_KEY,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            short_url = result.get("short_url", "")
            if short_url:
                logger.info("短链接生成: %s -> %s", long_url[:60], short_url)
                return short_url
    except Exception as e:
        logger.warning("短链接生成失败，回退长链接: %s", e)
    return long_url


def generate_one(article: dict, ctype: str, platform: str, campaign: str) -> dict:
    """生成单条合规文案（品牌校验，最多 3 轮重写）。"""
    utm_url = build_utm(article["url"], platform, campaign)
    # 使用短链接（社媒分享更美观，保留 UTM 参数用于追踪）
    utm_url = generate_short_url(utm_url)
    last_res = None
    final_text = None
    for attempt in range(1, REWRITE_ATTEMPTS + 1):
        if attempt == 1:
            text = _render_caption(article, ctype, platform, utm_url)
        else:
            flagged = ((last_res.get("forbidden") or []) +
                       (last_res.get("fictional") or []))
            safe = dict(article)
            safe["title"] = truncate(re.sub(r"[^A-Za-z0-9 ]", " ", article.get("title", "")), 60).strip() or "China Travel Guide"
            safe["description"] = truncate(article.get("description") or "", 100)
            safe["headings"] = []
            text = _strip_flagged(_render_caption(safe, ctype, platform, utm_url), flagged)
        ok, res = validate_copy(text)
        if ok:
            final_text = text
            break
        last_res = res
    if final_text is None:
        final_text = _render_caption(article, ctype, platform, utm_url)
        ok = False
    else:
        ok = True
    return {
        "text": final_text,
        "ok": ok,
        "issues": (last_res.get("forbidden") or []) + (last_res.get("fictional") or []) if not ok else [],
    }


# 主题关键词 → 场景描述（让每篇文章的配图提示词唯一、主题匹配）
_IMAGE_SCENE_KEYWORDS = [
    ("visa", "Chinese visa passport and travel documents"),
    ("240-hour", "modern Chinese airport and Beijing skyline, visa-free transit"),
    ("panda", "giant panda in Chengdu bamboo forest"),
    ("hotpot", "Sichuan hotpot bubbling with chili oil, fresh ingredients"),
    ("tea", "Chinese tea ceremony, porcelain teaware, green tea"),
    ("great wall", "Great Wall of China winding over green mountains"),
    ("terracotta", "Terracotta Warriors army in Xian museum"),
    ("west lake", "Hangzhou West Lake with pagoda at sunrise"),
    ("guilin", "Guilin karst mountains and Li River in mist"),
    ("zhangjiajie", "Zhangjiajie sandstone pillars in clouds"),
    ("high-speed", "Chinese high-speed train in a modern station"),
    ("subway", "modern Chinese metro station"),
    ("food", "Chinese street food: dumplings, noodles, night market"),
    ("packing", "packed travel suitcase with China travel essentials"),
    ("bargain", "colorful Chinese shopping street market"),
    ("remote", "laptop on a cafe table with a Chinese city view"),
    ("photography", "camera on a tripod overlooking a Chinese landscape"),
    ("alipay", "smartphone showing mobile payment at a shop"),
    ("wechat", "smartphone QR-code payment at a street vendor"),
    ("insurance", "travel insurance documents and luggage"),
    ("itinerary", "China travel map with landmarks and compass"),
    ("language", "Chinese calligraphy and a phrasebook"),
    ("transport", "Chinese train ticket and platform"),
    ("etiquette", "traditional Chinese architecture with red lanterns"),
    ("shanghai", "Shanghai Bund skyline at night"),
    ("beijing", "Forbidden City and Beijing landmarks"),
    ("xian", "Xian city wall and drum tower"),
    ("chengdu", "Chengdu teahouse street scene"),
    ("yunnan", "Yunnan rice terraces and ancient towns"),
    ("accommodation", "cozy Chinese boutique hotel room"),
]

def _image_scene(article: dict) -> str:
    """按文章标题/slug 命中主题关键词，返回差异化场景描述。"""
    hay = f"{(article.get('title') or '').lower()} {(article.get('slug') or '').lower()}"
    for kw, scene in _IMAGE_SCENE_KEYWORDS:
        if kw in hay:
            return scene
    return "iconic China travel scene, landmarks and culture"

# 光线与构图变体：避免所有配图都是同一种「明亮自然光 + 完美构图」的 AI 感。
_LIGHT_VARIANTS = [
    "soft morning light with gentle shadows",
    "late afternoon sun, warm long shadows",
    "overcast diffused light, muted natural colors",
    "blue hour, cool ambient light",
    "harsh midday sun, strong contrast",
    "window light falling across the subject",
]

_FRAMING_VARIANTS = [
    "wide establishing shot",
    "tight detail shot",
    "low angle looking up",
    "layered depth with foreground interest",
    "symmetrical centred composition",
    "candid off-centre framing",
]


def _pick(variants: list, seed: str) -> str:
    """按稳定 seed 选变体，同一输入每次结果一致。"""
    h = hashlib.md5(seed.encode("utf-8")).digest()[0]
    return variants[h % len(variants)]


def build_image_prompt(article: dict, ctype: str, platform: str) -> str:
    """配图提示词：场景 × 平台比例 × 内容类型 × 光线 × 构图。

    2026-12-17 重写：去掉 "Ultra-detailed / 8k resolution / award-winning magazine
    quality" 这类词。它们会把每一张图推向同一种「完美 AI 旅游图」质感，正是
    肉眼能看出 AI 味的来源。改成 documentary 纪实风格 + 可变化的光线和构图。
    """
    title = article.get("title") or "China travel"
    desc = (article.get("description") or "").strip()
    scene = _image_scene(article)
    seed = f"{title}|{platform}|{ctype}"
    light = _pick(_LIGHT_VARIANTS, seed + "|light")
    framing = _pick(_FRAMING_VARIANTS, seed + "|frame")
    ratio_map = {
        "ig": "vertical 4:5 frame",
        "pinterest": "vertical 2:3 frame",
        "x": "wide 16:9 frame",
        "fb": "wide 16:9 frame",
    }
    desc_extra = f" Showing: {desc[:120]}." if desc else ""
    return (
        f"{scene}. {ratio_map.get(platform, 'natural frame')}, {framing}, {light}."
        f"{desc_extra} Documentary travel photography, natural colour, real texture, "
        f"unposed. No text, no watermark, no people, no faces."
    )


# 通用负面提示词：排除人物、抽象风格、卡通等不符合预期的元素
NEGATIVE_PROMPT = (
    "person, people, face, portrait, human, figure, crowd, man, woman, child, "
    "close-up face, selfie, group photo, tourists, traveler, backpacker, human being, "
    "night market, food stall, red lantern, lantern, cinematic, moody, dark, "
    "atmospheric, dramatic lighting, illustration, painting, digital art, concept art, "
    "AI art, stylized, artistic, blurry, distorted, deformed, watermark, text"
)


# ============================================================
# LLM / 图片增强（预留接口）
# ============================================================


def llm_enhance(article: dict, ctype: str, platform: str, base_text: str) -> str:
    """LLM 文案增强 — 使用统一 llm_analyzer（SenseNova/DeepSeek）。

    仅当 LLM 可用时调用；不可用或失败时返回 base_text（确定性降级）。
    """
    # 尝试使用统一 LLM 分析器
    try:
        from llm_analyzer import get_llm_analyzer
        llm = get_llm_analyzer()
        if llm.available:
            prompt = (
                f"Rewrite this social caption for platform '{platform}' (type '{ctype}') "
                "in the ChinaBound 2.0 editorial voice. IMPORTANT: never use first-person "
                "personal travel experience ('I stayed', 'I visited', 'my wife', etc.). "
                "Keep UTM link untouched. Return only the caption.\n\n"
                f"Article title: {article.get('title')}\n"
                f"Base caption:\n{base_text}"
            )
            result = llm.chat(
                prompt,
                system_prompt="你是社媒文案专家。严禁使用第一人称个人经历。保留UTM链接。只返回文案，不要解释。",
                max_tokens=400,
                temperature=0.7,
            )
            if result and result.get("content"):
                return result["content"].strip() or base_text
    except Exception as e:
        logger.debug("LLM analyzer unavailable: %s", e)

    # 降级: 依次尝试 SenseNova → DeepSeek → Doubao 直连方式
    if not os.environ.get("SOCIAL_LLM_ENABLED", ""):
        return base_text
    if os.environ.get("SENSENOVA_API_KEY"):
        key = os.environ["SENSENOVA_API_KEY"]
        endpoint = "https://token.sensenova.cn/v1/chat/completions"
        model = os.environ.get("SENSENOVA_MODEL", "sensenova-6.8-flash-lite")
    elif os.environ.get("DEEPSEEK_API_KEY"):
        key = os.environ["DEEPSEEK_API_KEY"]
        endpoint = os.environ.get("DEEPSEEK_ENDPOINT",
                                   "https://api.deepseek.com/chat/completions")
        model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    elif os.environ.get("DOUBAO_ARK_API_KEY"):
        key = os.environ["DOUBAO_ARK_API_KEY"]
        endpoint = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
        model = "doubao-seed-character-251128"
    else:
        return base_text
    try:
        prompt = (
            f"Rewrite this social caption for platform '{platform}' (type '{ctype}') "
            "in the ChinaBound 2.0 editorial voice. IMPORTANT: never use first-person "
            "personal travel experience ('I stayed', 'I visited', 'my wife', etc.). "
            "Keep UTM link untouched. Return only the caption.\n\n"
            f"Article title: {article.get('title')}\n"
            f"Base caption:\n{base_text}"
        )
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.7, "max_tokens": 400},
            timeout=60,
        )
        resp.raise_for_status()
        out = resp.json()["choices"][0]["message"]["content"].strip()
        return out or base_text
    except Exception as e:  # 错误降级
        logger.warning("LLM enhance failed, fallback to template: %s", e)
        return base_text


def _site_img_url(rel_path: str) -> str:
    """static 下相对路径 -> 站点绝对 URL（满足 worker 白名单 chinaboundtravel.com/img/china-dest/）。"""
    rel = str(rel_path).replace("\\", "/")
    marker = "/static/"
    if marker in rel:
        rel = rel.split(marker, 1)[1]
    elif rel.startswith("static/"):
        rel = rel[len("static/"):]
    return f"https://www.{SITE_DOMAIN}/{rel}"


def _gen_via_agnes(prompt: str, out_path: Path) -> bool:
    """首选：Agnes AI 文生图（需 AGNES_API_KEY 配置，免费）。"""
    key = os.environ.get("AGNES_API_KEY", "")
    if not key:
        return False
    try:
        resp = requests.post(
            "https://apihub.agnes-ai.com/v1/images/generations",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "model": "agnes-image-2.5-flash",
                "prompt": prompt,
                "size": "1024x1024",
            },
            timeout=120,
        )
        resp.raise_for_status()
        url = (resp.json().get("data") or [{}])[0].get("url", "")
        if not url:
            return False
        img = requests.get(url, timeout=120)
        img.raise_for_status()
        out_path.write_bytes(img.content)
        return out_path.stat().st_size > 1000
    except Exception as e:
        logger.warning("Agnes 文生图失败（降级 Ark Seedream）: %s", str(e)[:120])
        return False


def _gen_via_ark(prompt: str, out_path: Path) -> bool:
    """次选：豆包 Ark Seedrec 文生图（需 ARK_IMAGE_MODEL 配置且账号已开通该模型）。"""
    key = os.environ.get("DOUBAO_ARK_API_KEY", "")
    model = os.environ.get("ARK_IMAGE_MODEL", "")
    if not key or not model:
        return False
    try:
        resp = requests.post(
            "https://ark.cn-beijing.volces.com/api/v3/images/generations",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "prompt": prompt,
                "negative_prompt": NEGATIVE_PROMPT,
                "size": "1024x1024",
                "response_format": "url",
            },
            timeout=90,
        )
        resp.raise_for_status()
        url = (resp.json().get("data") or [{}])[0].get("url", "")
        if not url:
            return False
        img = requests.get(url, timeout=90)
        img.raise_for_status()
        out_path.write_bytes(img.content)
        return out_path.stat().st_size > 1000
    except Exception as e:
        logger.warning("Ark 文生图失败（无可用后端）: %s", str(e)[:120])
        return False


def generate_image(item: dict, path: Path) -> str:
    """真实文生图：为单条帖子生成独立配图并本地托管到 static/img/china-dest/ai-generated/。

    后端链：Agnes AI（首选，需 AGNES_API_KEY）→ Ark Seedream（次选，需 ARK_IMAGE_MODEL）
    → 空串（调用方回退文章封面）。
    返回站点绝对 URL；未生成返回 ""（调用方回退文章封面）。需 IMAGE_GEN_ENABLED=1。
    文件名含 slug/platform/type/prompt 摘要 → 同文同平台同类型也互不重复。
    输出到 ai-generated/ 而非 social/，避免 AI 生成图进入 news_social_poster 的随机封面池。
    """
    if not os.environ.get("IMAGE_GEN_ENABLED", ""):
        return ""
    prompt = (item.get("image_prompt") or "").strip()
    if not prompt:
        prompt = build_image_prompt(
            {"title": item.get("source_title", ""), "slug": item.get("source_article", ""),
             "description": item.get("source_description", "")},
            item.get("type", "knowledge"), item.get("platform", "ig"))
    slug = re.sub(r"[^a-z0-9]+", "-", str(item.get("source_article") or "post").lower()).strip("-")[:40]
    digest = hashlib.sha1(f"{slug}|{item.get('platform')}|{item.get('type')}|{prompt}".encode("utf-8")).hexdigest()[:8]
    # AI 生成图输出到独立目录，避免进入 news_social_poster 的随机图片池（static/img/china-dest/social/）。
    # 仍位于 buffer-worker 允许的 /img/china-dest/ 路径下。
    out_dir = BLOG_ROOT / "static" / "img" / "china-dest" / "ai-generated"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{slug}-{item.get('platform')}-{item.get('type')}-{digest}.jpg"
    if out_path.exists() and out_path.stat().st_size > 1000:
        return _site_img_url(str(out_path))
    if not (_gen_via_agnes(prompt, out_path)
            or _gen_via_ark(prompt, out_path)):
        try:
            out_path.unlink()
        except Exception:
            pass
        return ""
    return _site_img_url(str(out_path))


# ============================================================
# 选文（Top-N 高价值）
# ============================================================


def select_top_articles(n: int) -> list:
    """按 GA4 历史流量 + front matter 信号选 Top-N。复用 social_backfill 逻辑。"""
    articles = discover_articles()
    ga4_views = load_ga4_pageviews()
    processed = set()
    # 复用 social_backfill 的评分（但排除最近已分发）
    from social_backfill import recently_distributed
    candidates = [a for a in articles
                  if (a.get("cover") or a.get("image")) and not recently_distributed(a)]
    if not candidates:
        candidates = [a for a in articles if a.get("cover") or a.get("image")]
    ranked = sorted(
        candidates,
        key=lambda a: (min(ga4_views.get(a["slug"], 0), 50)
                       + (25 if a["slug"] in {
                            "144-hour-visa-free-transit-guide",
                            "china-bargaining-and-shopping-guide",
                            "chinese-tea-culture-where-to-experience-authentic-teahouses",
                            "chinas-food-through-the-ages-guide",
                            "china-packing-list-2026-what-to-bring-and-what-to-leave-at-home",
                            "china-photography-guide-capturing-the-wonders-of-the-middle-kingdom",
                       } else 0)),
        reverse=True,
    )
    return ranked[:n]

# ============================================================
# 批量生成 → 资产库
# ============================================================


def _generate_for_articles(data: dict, articles: list, sigs: set) -> list:
    """为给定文章列表生成素材并追加到 data（共用生成逻辑）。返回新增素材列表。"""
    campaign = f"cbt_social_{date.today().strftime('%Y%m%d')}"
    created = []
    platform_cycle = ["ig", "pinterest", "x", "fb"]
    for ai, article in enumerate(articles):
        for ti, ctype in enumerate(TYPES):
            platform = platform_cycle[(ai + ti) % len(platform_cycle)]
            gen = generate_one(article, ctype, platform, campaign)
            text = gen["text"]
            # LLM 增强（可选）
            text = llm_enhance(article, ctype, platform, text)
            ok, res = validate_copy(text)
            if not ok:
                text = gen["text"]
                ok = gen["ok"]
                res_issues = gen["issues"]
            else:
                res_issues = []
            item = {
                "id": next_item_id(data),
                "source_article": article["slug"],
                "source_title": article["title"],
                "platform": platform,
                "type": ctype,
                "caption": text,
                "image_prompt": build_image_prompt(article, ctype, platform),
                # 复用文章 front matter 的实景封面（绝对 URL），供 worker 发布时校验通过；
                # generate_image 为预留接口，未启用时也以此兜底。
                "image_url": article.get("cover") or article.get("image", "") or "",
                "utm_params": {
                    "utm_source": platform,
                    "utm_medium": "social",
                    "utm_campaign": campaign,
                },
                "status": "待审核",
                "publish_date": "",
                "metrics": {"impressions": 0, "clicks": 0, "engagements": 0,
                            "uv": 0, "platform": platform},
            }
            # 真实文生图：IMAGE_GEN_ENABLED=1 时为该帖子生成独立配图（否则回退文章封面）
            try:
                _gen_url = generate_image(item, None)
            except Exception as _e:
                logger.warning("generate_image 异常 %s: %s", item.get("id", "?"), _e)
                _gen_url = ""
            if _gen_url:
                item["image_url"] = _gen_url
                item["image_generated"] = True

            item["_sig"] = item_signature(item)
            # 跳过已存在签名（幂等）
            if item["_sig"] in sigs:
                continue
            data["items"].append(item)
            sigs.add(item["_sig"])
            created.append(item)
    return created


def build_inventory(top_n: int = DEFAULT_TOP_N, force: bool = False,
                    inventory_path: Path = INVENTORY_FILE) -> dict:
    """拆解 Top-N 文章，每篇生成 5 条（5 种 type）素材入库。

    平台分配：为保证 4 平台都覆盖且每篇 5 种 type 齐备，对每篇内部按
    type 顺序轮换平台，使整批整体均衡（约各占 25%）。

    增量模式（默认）：资产库已有内容时，自动补充「未入库的新文章」素材，
    已入库文章不重复生成；--force 则全量重建。
    """
    log_section(logger, "构建社媒内容资产库 build-inventory")
    data = load_inventory(inventory_path)
    sigs = existing_signatures(data)

    if force or not data.get("items"):
        # 全量重建：覆盖所有入选文章
        articles = select_top_articles(top_n)
        logger.info("全量重建，选文 Top-%d: %s", len(articles),
                    ", ".join(a["slug"] for a in articles))
        created = _generate_for_articles(data, articles, sigs)
        save_inventory(data, inventory_path)
        logger.info("新增 %d 条素材，资产库共 %d 条", len(created), len(data["items"]))
        return data

    # 增量模式：只补充未入库的新文章
    existing_articles = {i.get("source_article") for i in data.get("items", [])}
    articles = select_top_articles(max(top_n * 2, 30))
    new_articles = [a for a in articles if a["slug"] not in existing_articles]
    if not new_articles:
        logger.info("资产库已有 %d 条，无新文章需要入库（%d 篇已覆盖）",
                    len(sigs), len(existing_articles))
        return data

    logger.info("增量补充 %d 篇新文章素材: %s", len(new_articles),
                ", ".join(a["slug"] for a in new_articles))
    created = _generate_for_articles(data, new_articles, sigs)
    save_inventory(data, inventory_path)
    logger.info("增量新增 %d 条素材，资产库共 %d 条", len(created), len(data["items"]))
    return data

# ============================================================
# 查询 / 筛选
# ============================================================


def filter_items(data: dict, platform: str = None, ctype: str = None,
                  status: str = None, source_article: str = None) -> list:
    items = data.get("items", [])
    if platform:
        items = [i for i in items if i.get("platform") == platform]
    if ctype:
        items = [i for i in items if i.get("type") == ctype]
    if status:
        items = [i for i in items if i.get("status") == status]
    if source_article:
        items = [i for i in items if i.get("source_article") == source_article]
    return items

# ============================================================
# 排期策略
# ============================================================


def schedule_slots_for_day(d: date) -> list:
    """美东黄金时段 08:00 / 18:00 / 22:00 -> UTC 时间戳（EDT -4）。"""
    slots_et = [8, 18, 22]
    out = []
    for et_hour in slots_et:
        utc_hour = (et_hour + US_EAST_OFFSET) % 24
        utc_date = d + timedelta(days=1) if (et_hour + US_EAST_OFFSET) >= 24 else d
        out.append(f"{utc_date.isoformat()}T{utc_hour:02d}:00:00+00:00")
    return out


def get_platform_slot_utc(d: date, platform: str, slot_index: int) -> str:
    """获取指定平台、指定序号的发布时间（UTC 时间戳）。

    P2-SOCIAL-01: 按平台智能分布到3个活跃窗口，各平台时间错开。
    """
    slots = PLATFORM_DAILY_SLOTS.get(platform, PLATFORM_DAILY_SLOTS["ig"])
    et_hour, et_minute = slots[min(slot_index, len(slots) - 1)]
    utc_hour = (et_hour + US_EAST_OFFSET) % 24
    utc_date = d + timedelta(days=1) if (et_hour + US_EAST_OFFSET) >= 24 else d
    return f"{utc_date.isoformat()}T{utc_hour:02d}:{et_minute:02d}:00+00:00"


def build_schedule(data: dict, start_date: date = None) -> list:
    """从待审核素材生成每日 3 条排期（80% 价值 + 20% 转化，同篇 7 天不重复）。

    由于 7 天去重限制，同一篇文章在窗口内最多贡献 1 条。为满足
    80% 价值 / 20% 转化，先为每篇文章预选「指定类型」：约 20% 的文章
    贡献转化型（conversion），其余贡献价值型（knowledge/tip/story），
    再按文章铺排，每天 3 条（美东 08/18/22）。

    返回按日期分组排期项：{date, slots:[{item_id, platform, type, utc}]}
    """
    pending = filter_items(data, status="待审核")
    by_article: dict[str, list] = {}
    for it in pending:
        by_article.setdefault(it["source_article"], []).append(it)

    # ---- 智能选材：按已验证的真实指标给文章打分 ----
    # 数据闭环的价值在于"用表现决定下一轮发什么"。此前这里只是字母序
    # sorted(by_article)，回流回来的 metrics 从未参与选材（数据回流做了
    # 但决策不用）。这里按文章聚合其「已发布」素材的真实表现，表现好的
    # 文章优先获得下一轮排期；没有指标（全 0 / 无发布）的文章保持字母序兜底。
    # 注意：by_article 只含待审核素材（metrics 恒为 0），所以必须从全量
    # data["items"] 里按 source_article 聚合已发布素材的指标。
    _published = [i for i in data.get("items", []) if i.get("status") == "已发布"]

    def _article_score(art: str) -> float:
        imp = clk = eng = 0
        for i in _published:
            if i.get("source_article") != art:
                continue
            m = i.get("metrics") or {}
            imp += int(m.get("impressions", 0) or 0)
            clk += int(m.get("clicks", 0) or 0)
            eng += int(m.get("engagements", 0) or 0)
        return imp + clk * 20 + eng * 5

    articles = sorted(by_article, key=lambda a: (-_article_score(a), a))
    total = len(articles)
    # 约 20% 文章贡献转化型：每 CONV_EVERY 篇选 1 篇转化。
    # 注意：conversion 素材只存在于部分文章；若按排序位置硬选（idx % CONV_EVERY），
    # 命中位置可能恰好无 conversion 素材，导致整体 0% 转化（2026-08-30 线上 80/20 断裂）。
    # 改为从「有 conversion 待审核素材的文章」池中每 CONV_EVERY 篇取 1 篇，保证比例稳定。
    CONV_EVERY = 5
    conv_articles = [a for a in articles
                     if any(i["type"] in CONVERSION_TYPES for i in by_article[a])]
    conv_pool = set(conv_articles[::CONV_EVERY])
    chosen: list[dict] = []
    for idx, art in enumerate(articles):
        items = by_article[art]
        want_conv = art in conv_pool
        conv_candidates = [i for i in items if i["type"] in CONVERSION_TYPES]
        value_candidates = [i for i in items if i["type"] in VALUE_TYPES]
        if want_conv and conv_candidates:
            chosen.append(conv_candidates[0])
        elif value_candidates:
            chosen.append(value_candidates[0])
        elif items:
            chosen.append(items[0])

    cursor = start_date or date.today()
    schedule = []
    day_items = {"date": cursor.isoformat(), "slots": []}
    per_day_by_platform: dict[str, int] = {}  # P2-SOCIAL-01: 按平台计数
    seen_article_last: dict[str, date] = {}
    for item in chosen:
        article = item["source_article"]
        platform = item["platform"]
        # 同篇 7 天不重复（每篇已预选 1 条，此项为防御性检查）
        if article in seen_article_last and \
           (cursor - seen_article_last[article]).days < COOLDOWN_DAYS:
            if day_items["slots"]:
                schedule.append(day_items)
            cursor = cursor + timedelta(days=1)
            per_day_by_platform: dict[str, int] = {}  # P2-SOCIAL-01: 按平台计数
            day_items = {"date": cursor.isoformat(), "slots": []}
        # P2-SOCIAL-01: 按平台智能分布到活跃窗口
        platform_count = per_day_by_platform.get(platform, 0)
        # 每日总量上限（与 manifest daily_social_publish_limit 统一），达到后顺延到次日
        if len(day_items["slots"]) >= DAILY_SOCIAL_LIMIT:
            schedule.append(day_items)
            cursor = cursor + timedelta(days=1)
            per_day_by_platform = {}
            day_items = {"date": cursor.isoformat(), "slots": []}
            platform_count = 0
        # 检查该平台当天是否已达上限
        elif platform_count >= MAX_PER_PLATFORM_PER_DAY:
            if day_items["slots"]:
                schedule.append(day_items)
            cursor = cursor + timedelta(days=1)
            per_day_by_platform: dict[str, int] = {}
            day_items = {"date": cursor.isoformat(), "slots": []}
            platform_count = 0
        utc_time = get_platform_slot_utc(cursor, platform, platform_count)
        slot_et = PLATFORM_DAILY_SLOTS.get(platform, PLATFORM_DAILY_SLOTS["ig"])[platform_count]
        day_items["slots"].append({
            "item_id": item["id"],
            "platform": platform,
            "type": item["type"],
            "utc": utc_time,
            "slot_et": f"{slot_et[0]:02d}:{slot_et[1]:02d}",
        })
        seen_article_last[article] = cursor
        per_day_by_platform[platform] = platform_count + 1
    if day_items["slots"]:
        schedule.append(day_items)
    return schedule


# ============================================================
# P1-GROWTH-29 社媒增长试点：Pinterest 2/天 + Instagram 1/天
# ============================================================

# 试点阶段仅启用 Pinterest + Instagram（禁止 FB / X 自动化）
PILOT_PLATFORMS = ("pinterest", "ig")
# 美东黄金时段 20:00-22:00；Pinterest 2 条，Instagram 1 条
PILOT_ET_SLOTS = {
    "pinterest": [(20, 0), (21, 0)],   # 2 条：20:00 / 21:00 ET
    "ig": [(20, 30)],                  # 1 条：20:30 ET
}


def _content_id_map() -> dict:
    """slug -> content_id（从文章 frontmatter 提取，确定性映射）。"""
    mapping = {}
    posts_dir = BLOG_ROOT / "content" / "posts"
    for p in sorted(posts_dir.glob("*.md")):
        text = p.read_text(encoding="utf-8", errors="replace")
        fm_match = re.search(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
        if not fm_match:
            continue
        fm = fm_match.group(1)
        cid = re.search(r'^content_id\s*[=:]\s*["\']?([^"\'\n]+)', fm, re.MULTILINE)
        slug = re.search(r'^slug\s*[=:]\s*["\']?([^"\'\n]+)', fm, re.MULTILINE)
        key = (slug.group(1).strip().strip('"').strip("'") if slug else p.stem)
        if cid:
            mapping[key] = cid.group(1).strip().strip('"').strip("'")
    return mapping


def build_pilot_schedule(data: dict, start_date: date = None,
                         days: int = 7) -> list[dict]:
    """Pinterest 2/天 + Instagram 1/天，7 天同篇不重复，返回按天排期。

    每条排期项包含 P1-GROWTH-29 统一字段：
      social_content_id / content_id / platform / content_type /
      source_article / scheduled_at_utc / scheduled_at_et / utm / status
    """
    start_date = start_date or date.today() + timedelta(days=1)
    content_ids = _content_id_map()
    pool = {
        "pinterest": sorted(
            (i for i in data["items"]
             if i.get("platform") == "pinterest" and i.get("status") != "已发布"),
            key=lambda i: i["id"]),
        "ig": sorted(
            (i for i in data["items"]
             if i.get("platform") == "ig" and i.get("status") != "已发布"),
            key=lambda i: i["id"]),
    }
    last_used: dict[str, dict[str, date]] = {}
    schedule = []
    for day_offset in range(days):
        d = start_date + timedelta(days=day_offset)
        day = {"date": d.isoformat(), "slots": []}
        used_articles_today: set[str] = set()
        for platform, et_times in PILOT_ET_SLOTS.items():
            for idx, (et_hour, et_min) in enumerate(et_times):
                candidate = None
                for item in pool[platform]:
                    art = item["source_article"]
                    if art in used_articles_today:
                        continue
                    last = last_used.get(art, {}).get(platform)
                    if last and (d - last).days < COOLDOWN_DAYS:
                        continue
                    candidate = item
                    break
                if candidate is None:
                    continue  # 库存不足时当天少发一条，宁缺毋滥
                art = candidate["source_article"]
                used_articles_today.add(art)
                last_used.setdefault(art, {})[platform] = d
                utc_total = et_hour * 60 + et_min + US_EAST_OFFSET * 60
                utc_date = d + timedelta(days=1) if utc_total >= 24 * 60 else d
                utc_hour, utc_min = divmod(utc_total % (24 * 60), 60)
                utc = f"{utc_date.isoformat()}T{utc_hour:02d}:{utc_min:02d}:00+00:00"
                utm = dict(candidate.get("utm_params", {}))
                utm["utm_content"] = f"pilot_{platform}_{idx + 1}"
                day["slots"].append({
                    "social_content_id": candidate["id"],
                    "content_id": content_ids.get(art, "NOT_FOUND"),
                    "platform": platform,
                    "content_type": candidate.get("type", ""),
                    "source_article": art,
                    "source_title": candidate.get("source_title", ""),
                    "url": candidate.get("url", ""),
                    "caption": candidate.get("caption", ""),
                    "scheduled_at_utc": utc,
                    "scheduled_at_et": f"{et_hour:02d}:{et_min:02d} America/New_York",
                    "utm": utm,
                    "status": "PENDING_APPROVAL",
                })
        if day["slots"]:
            schedule.append(day)
    return schedule


def _cmd_plan_pilot(args) -> int:
    data = load_inventory()
    start = _parse_date(args.start)
    sched = build_pilot_schedule(data, start_date=start, days=args.days)
    csv_path = SOCIAL_REPORTS_DIR / "P1_GROWTH_29_SOCIAL_PILOT_SCHEDULE.csv"
    json_path = SOCIAL_REPORTS_DIR / "P1_GROWTH_29_SOCIAL_PILOT_SCHEDULE.json"
    SOCIAL_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    import csv as _csv
    fields = ["social_content_id", "content_id", "platform", "content_type",
              "source_article", "source_title", "scheduled_at_utc",
              "scheduled_at_et", "utm", "status"]
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = _csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for day in sched:
            for slot in day["slots"]:
                row = {k: slot.get(k, "") for k in fields}
                row["utm"] = urlencode(slot.get("utm", {}))
                w.writerow(row)
    json_path.write_text(json.dumps(
        {"schedule": sched, "generated_at": datetime.now().isoformat(timespec="seconds")},
        ensure_ascii=False, indent=2), encoding="utf-8")
    total = sum(len(d["slots"]) for d in sched)
    print(f"试点排期已生成: {csv_path}（{total} 条，{len(sched)} 天，"
          f"Pinterest 2/天 + Instagram 1/天，状态=PENDING_APPROVAL）")
    return 0

# ============================================================
# 分发（双 Buffer Worker）
# ============================================================


_CTA_NO_LINK_RE = re.compile(
    r"((?:Read more|Full article|Full breakdown|Your ultimate guide is here|Full guide|Save this guide|click here)\s*[:：]?\s*)$",
    re.IGNORECASE,
)


def _fix_cta_link(text: str, url: str) -> str:
    """裸 CTA 占位符后自动补文章链接（发布前自愈，避免 EMPTY_CTA_LINK 拦截）。"""
    if not url:
        return text
    m = _CTA_NO_LINK_RE.search(text or "")
    if m:
        return text[:m.start()] + m.group(1).rstrip() + " " + url
    return text


def publish_item(item: dict, endpoint: str, dry_run: bool = True) -> dict:
    """向 Buffer Worker 发布单条素材。"""
    caption = re.sub(r"\s*\|\s*Keywords:\s*[^\n]*", "", item.get("caption") or "")
    item = {**item, "caption": caption}
    post_url = _extract_post_url(item)
    # P1-OPS-04: 发布前 lint —— 有致命问题（shortcode/空链接/人设/标题重复等）一律拒绝发布
    problems = validate_social_copy(
        caption, title=item.get("source_title", ""), url=post_url,
    )
    if problems:
        # 自愈：裸 CTA 占位符后无链接 → 自动补文章链接后复验
        if any("EMPTY_CTA_LINK" in p for p in problems):
            _fixed = _fix_cta_link(caption, post_url)
            if _fixed and _fixed != caption:
                caption = _fixed
                item = {**item, "caption": caption}
                problems = validate_social_copy(
                    caption, title=item.get("source_title", ""), url=post_url,
                )
        if problems:
            return {"success": False, "dry_run": dry_run,
                    "error": "LINT_FAILED: " + "; ".join(problems), "lint": problems}
    # Buffer API 不支持 .webp 格式，自动转换为 .jpg（网站同时保留两种格式）
    cover_url = item.get("image_url", "") or ""
    if cover_url and cover_url.lower().endswith(".webp"):
        cover_url = cover_url[:-5] + ".jpg"
    payload = {
        "title": item.get("source_title", ""),
        "desc": item["caption"],
        "cover": cover_url,
        "url": post_url,  # 必须传给 worker，否则链接会被剥离或回退首页
        "custom_text": item["caption"],
        # 身份映射：item_id 作为 content_id 传给 worker，worker 据此建立
        # dedupKey / track 记录（见 buffer-worker/dedup.mjs buildDedupKey）。
        # 历史上这里是空字符串，导致（1）去重不生效（2）Buffer 帖子无法映射回
        # inventory item_id，指标无法回填（见 backfill_metrics）。
        "content_id": item.get("id", ""),
        "content_variant": f"{item['platform']}_{item['type']}",
        "source_workflow": "social_content_agent",
        # 2026-08-28 修复：显式声明目标平台，防止 worker 广播到所有渠道
        "platforms": [item["platform"]],
    }
    if dry_run:
        return {"success": True, "dry_run": True, "endpoint": endpoint,
                "detail": "dry-run 未发送"}
    try:
        resp = requests.post(endpoint, json=payload, timeout=90)
        resp.raise_for_status()
        data = resp.json()
        platforms = (data.get("platforms") or {}).get("success", [])
        # worker 返回的 details 里带 postId（Buffer post id），用于回写 inventory
        # 的 buffer_post_id —— 这是 metrics 回填的身份映射键。历史上只取了
        # platforms（平台名列表），postId 被丢弃，导致指标无法按帖回填。
        _details = (data.get("platforms") or {}).get("details", []) or []
        _post_ids = [
            d.get("postId") for d in _details
            if isinstance(d, dict) and d.get("postId")
        ]
        # worker 单日限流时返回 202 + queued:true（稿件已入重试队列，次日自动发布），
        # 视为成功交接而非失败，避免限流日被误报为发布失败。
        # worker 内容去重命中时返回 200 + success:false + error:'Duplicate content'，
        # 属预期跳过（内容已发布过），同样视为成功交接，避免重复内容把整个 run 标红。
        dup = ("Duplicate content" in str(data.get("error") or "")
               or "Duplicate content" in str(data.get("message") or ""))
        ok = bool(data.get("success")) or bool(data.get("queued")) or dup
        return {"success": ok, "queued": bool(data.get("queued")), "skipped": dup,
                "endpoint": endpoint, "platforms": platforms,
                "post_ids": _post_ids,
                "error": "" if ok else (data.get("message") or data.get("error", ""))}
    except requests.exceptions.Timeout:
        return {"success": False, "endpoint": endpoint, "error": "Timeout after 90s"}
    except requests.exceptions.HTTPError as e:
        # 保留响应体，便于定位 Buffer/Worker 的 400/500 具体原因
        _body = ""
        try:
            _body = (e.response.text or "")[:300]
        except Exception:
            pass
        return {"success": False, "endpoint": endpoint,
                "error": f"HTTP {e.response.status_code}: {_body}"}
    except Exception as e:
        return {"success": False, "endpoint": endpoint, "error": str(e)}


def _extract_post_url(item: dict) -> str:
    """从 caption 提取文章链接，交给 Buffer Worker 作为 postUrl。"""
    caption = item.get("caption") or ""
    m = re.search(r"https?://[^\s]+", caption)
    return m.group(0) if m else ""


def _ensure_cover_url(item: dict) -> str:
    """发布前自愈：为 image_url 为空的素材从文章 front matter 回填封面绝对 URL。

    worker 对 cover 有强校验（白名单域名 + /img/china-dest/ 路径），
    inventory 中历史条目 image_url 可能为空，直接复用 _extract_cover 提取。
    """
    slug = str(item.get("source_article") or "")
    if not slug:
        return ""
    posts_dir = BLOG_ROOT / "content" / "posts"
    if not posts_dir.is_dir():
        return ""
    for md in posts_dir.glob("*.md"):
        if md.stem == slug:
            try:
                return parse_article(md).get("cover") or ""
            except Exception:
                return ""
    return ""


def _image_live(url: str) -> bool:
    """HEAD 检查图片 URL 是否已上线（HTTP 200）。任何异常视为未上线（宁可推迟不可发失效图）。"""
    if not url:
        return True
    try:
        return requests.head(url, timeout=15, allow_redirects=True).status_code == 200
    except Exception:
        return False


def distribute_items(items: list, dry_run: bool = True,
                     inventory_path: Path = INVENTORY_FILE) -> list:
    """发布指定素材（自动/半自动共用），发布成功回写 status=已发布 + publish_date。"""
    data = load_inventory(inventory_path)
    by_id = {it["id"]: it for it in data["items"]}
    results = []
    for item in items:
        endpoint = account_url(item["platform"])
        # 发布前自愈：image_url 为空时从文章 front matter 回填封面（worker 封面必填校验）
        _cover = (item.get("image_url") or "").strip()
        if not _cover:
            _cover = _ensure_cover_url(item)
            if _cover:
                item["image_url"] = _cover
        # 发布前 URL 存活检查：文生图需先经静态资源 push 触发 Cloudflare Pages 部署上线；
        # 未上线则本轮跳过（保留待审核，下一轮自动补发），避免 worker 发布失效图。
        if _cover and not dry_run and not _image_live(_cover):
            logger.warning("配图未上线，本轮跳过发布 [%s]: %s", item.get("id", "?"), _cover)
            results.append({"item_id": item["id"], "platform": item["platform"],
                            "type": item["type"], "source_article": item["source_article"],
                            "success": True, "deferred": True, "error": "image_not_live_yet"})
            continue
        # P0: 发布前图片质量验证（宽高比/分辨率/AI图域）
        _img_issues = []
        if IMAGE_VALIDATOR_AVAILABLE and item.get("image_url"):
            _ivr = validate_image(item["image_url"], item["platform"])
            if not _ivr["passed"]:
                _img_issues = _ivr["issues"]
                logger.warning("图片验证未通过 %s [%s]: %s",
                    item.get("id","?"), item["platform"], "; ".join(_img_issues))
                # 非阻断：记录问题并继续发布（P1 后切换为严格阻断+自动优化）
                item["image_validation"] = {"passed": False, "issues": _img_issues}
            else:
                item["image_validation"] = {"passed": True, "issues": []}
        # P1: 图片自动优化 — 验证发现宽高比/分辨率问题时，自动裁剪为平台适配版本
        _optimized = False
        if IMAGE_OPTIMIZER_AVAILABLE and item.get("image_url") and _img_issues:
            _fixable = any(("wrong_aspect_ratio" in i or "low_resolution" in i) for i in _img_issues)
            if _fixable:
                try:
                    import os as _os
                    _os.makedirs(SOCIAL_IMG_OUTPUT_DIR, exist_ok=True)
                    _opt = optimize_image(item["image_url"], item["platform"], SOCIAL_IMG_OUTPUT_DIR)
                    if _opt.get("success") and _opt.get("output_path"):
                        _out_path = _opt["output_path"]
                        # 转换本地路径为网站URL: static/img/china-dest/social/xxx.jpg -> /img/china-dest/social/xxx.jpg
                        _rel = _out_path.replace(str(BLOG_ROOT / "static"), "").replace("\\", "/")
                        _opt_url = f"https://www.{SITE_DOMAIN}{_rel}"
                        logger.info("图片自动优化 %s [%s]: %dx%d -> %s",
                            item.get("id","?"), item["platform"], _opt["width"], _opt["height"], _opt_url)
                        item["image_url"] = _opt_url
                        item["image_optimized"] = True
                        _optimized = True
                        _img_issues = [i for i in _img_issues if "wrong_aspect_ratio" not in i and "low_resolution" not in i]
                except Exception as _e:
                    logger.warning("图片自动优化失败 %s: %s", item.get("id","?"), _e)

        res = publish_item(item, endpoint, dry_run=dry_run)
        if not dry_run and res.get("success"):
            rec = by_id.get(item["id"])
            if rec:
                rec["status"] = "已发布"
                rec["publish_date"] = date.today().isoformat()
                # 身份映射：把 worker 返回的 Buffer post id 存进 inventory，
                # 供 backfill_metrics 按 buffer_post_id 回填逐帖指标。
                _pids = res.get("post_ids") or []
                if _pids:
                    rec["buffer_post_id"] = _pids[0]
                    if len(_pids) > 1:
                        rec["buffer_post_ids"] = _pids
        results.append({"item_id": item["id"], "platform": item["platform"],
                        "type": item["type"], "source_article": item["source_article"],
                        "image_issues": _img_issues,
                        **res})
        if not dry_run:
            time.sleep(2)
    if not dry_run:
        save_inventory(data, inventory_path)
    return results

# ============================================================
# 数据回流
# ============================================================


def backfill_metrics(metrics_file: Path,
                     inventory_path: Path = INVENTORY_FILE) -> int:
    """把外部指标 JSON 回填到资产库 metrics 字段。

    metrics_file 支持两种格式：
      1. 精简格式：{"items": [{"item_id": "...", "impressions": N, ...}]}
      2. Buffer 快照格式：{"posts": [{"id": "<buffer post id>", "impressions": N, ...}]}
         —— 按 inventory 的 buffer_post_id 匹配（身份映射建立后可用）。

    返回更新条数。
    """
    if not metrics_file.exists():
        logger.warning("指标文件不存在: %s", metrics_file)
        return 0
    try:
        mdata = json.loads(metrics_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.error("解析指标文件失败: %s", e)
        return 0
    data = load_inventory(inventory_path)
    by_id = {it["id"]: it for it in data["items"]}
    by_post_id = {
        it.get("buffer_post_id"): it for it in data["items"]
        if it.get("buffer_post_id")
    }

    rows = list(mdata.get("items", []) or [])
    for post in mdata.get("posts", []) or []:
        if not isinstance(post, dict) or not post.get("id"):
            continue
        rows.append({
            "item_id": None,
            "buffer_post_id": post.get("id"),
            "impressions": post.get("impressions", 0),
            "clicks": post.get("clicks", 0),
            "likes": post.get("likes", 0),
            "comments": post.get("comments", 0),
            "shares": post.get("shares", 0),
            "engagement_rate": post.get("engagement_rate", 0),
        })

    updated = 0
    unmatched = 0
    for row in rows:
        rec = by_id.get(row.get("item_id"))
        if rec is None and row.get("buffer_post_id"):
            rec = by_post_id.get(row.get("buffer_post_id"))
        if not rec:
            unmatched += 1
            continue
        metrics = rec.setdefault("metrics", {})
        for k in ("impressions", "clicks", "engagements", "uv"):
            if k in row:
                metrics[k] = int(row.get(k, 0) or 0)
        for k in ("likes", "comments", "shares"):
            if k in row:
                metrics[k] = int(row.get(k, 0) or 0)
        if "engagement_rate" in row:
            metrics["engagement_rate"] = row.get("engagement_rate") or 0
        metrics["source"] = (
            mdata.get("data_source")
            or mdata.get("source")
            or f"metrics_file:{metrics_file.name}"
        )
        metrics["analytics_verified"] = True
        updated += 1
    if updated:
        save_inventory(data, inventory_path)
    logger.info("数据回流完成，更新 %d 条", updated)
    return updated

# ============================================================
# 日报 / 周报数据
# ============================================================


def summarize_daily(data: dict, d: date = None) -> dict:
    """日报社媒数据板块：昨日发布数、各平台曝光/点击、引流 UV。"""
    d = d or date.today() - timedelta(days=1)
    ds = d.isoformat()
    published = [i for i in data["items"]
                 if i.get("status") == "已发布" and i.get("publish_date") == ds]
    by_platform = {}
    for p in PLATFORMS:
        by_platform[p] = {"published": 0, "impressions": 0, "clicks": 0, "uv": 0}
    for i in published:
        p = i.get("platform")
        m = i.get("metrics", {})
        by_platform[p]["published"] += 1
        by_platform[p]["impressions"] += m.get("impressions", 0)
        by_platform[p]["clicks"] += m.get("clicks", 0)
        by_platform[p]["uv"] += m.get("uv", 0)
    measured = [
        item
        for item in published
        if item.get("metrics", {}).get("source")
        or item.get("metrics", {}).get("analytics_verified")
    ]
    analytics_status = (
        "ok"
        if published and len(measured) == len(published)
        else "unavailable"
    )
    return {
        "date": ds,
        "total_published": len(published),
        "total_impressions": sum(x["impressions"] for x in by_platform.values()),
        "total_clicks": sum(x["clicks"] for x in by_platform.values()),
        "total_uv": sum(x["uv"] for x in by_platform.values()),
        "by_platform": by_platform,
        "analytics_status": analytics_status,
        "analytics_source": "inventory_metrics" if analytics_status == "ok" else "unavailable",
        "analytics_reason": (
            ""
            if analytics_status == "ok"
            else "Published items do not have verified analytics metrics"
        ),
    }


def summarize_weekly(data: dict, end: date = None) -> dict:
    """周报社媒增长复盘：总量、分平台、Top5/Bottom5、类型对比、下周建议。"""
    end = end or date.today()
    start = end - timedelta(days=6)
    published = [i for i in data["items"]
                 if i.get("status") == "已发布"
                 and start.isoformat() <= i.get("publish_date", "") <= end.isoformat()]
    by_platform = {p: {"published": 0, "impressions": 0, "clicks": 0, "uv": 0}
                   for p in PLATFORMS}
    by_type = {}
    for i in published:
        p, t = i.get("platform"), i.get("type")
        m = i.get("metrics", {})
        by_platform[p]["published"] += 1
        by_platform[p]["impressions"] += m.get("impressions", 0)
        by_platform[p]["clicks"] += m.get("clicks", 0)
        by_platform[p]["uv"] += m.get("uv", 0)
        bt = by_type.setdefault(t, {"count": 0, "impressions": 0, "clicks": 0})
        bt["count"] += 1
        bt["impressions"] += m.get("impressions", 0)
        bt["clicks"] += m.get("clicks", 0)
    # 表现分 = impressions 主 + clicks 加权
    scored = []
    for i in published:
        m = i.get("metrics", {})
        score = m.get("impressions", 0) + m.get("clicks", 0) * 3
        scored.append({"id": i["id"], "source_article": i["source_article"],
                       "platform": i["platform"], "type": i["type"], "score": score,
                       **m})
    scored.sort(key=lambda x: x["score"], reverse=True)
    top5 = scored[:5]
    bottom5 = scored[-5:] if len(scored) > 5 else scored
    advice = []
    for t, bt in sorted(by_type.items(), key=lambda x: -x[1]["impressions"]):
        ctr = (bt["clicks"] / bt["impressions"] * 100) if bt["impressions"] else 0
        advice.append(f"{t}: {bt['count']}条, 曝光{bt['impressions']}, CTR {ctr:.1f}%")
    return {
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "total_published": len(published),
        "by_platform": by_platform,
        "by_type": by_type,
        "top5": top5,
        "bottom5": bottom5,
        "type_advice": advice,
        "next_week_suggestion": "基于曝光/CTR 表现，优先复用高表现 type+platform 组合，减少低表现题材频次。",
    }


def build_report(which: str, data: dict = None, out: Path = None) -> dict:
    data = data or load_inventory()
    SOCIAL_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    if which == "daily":
        payload = summarize_daily(data)
        name = f"social_daily_{payload['date']}.json"
    else:
        payload = summarize_weekly(data)
        name = f"social_weekly_{payload['week_end']}.json"
    out = out or SOCIAL_REPORTS_DIR / name
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("社媒%s报告已写入 %s", which, out)
    return payload

# ============================================================
# 飞书通知（复用错误降级）
# ============================================================


def send_feishu(title: str, content: str) -> bool:
    webhook = os.environ.get("FEISHU_WEBHOOK_URL", "")
    if not webhook:
        logger.info("未配置 FEISHU_WEBHOOK_URL，跳过飞书推送")
        return False
    try:
        resp = requests.post(webhook, json={
            "msg_type": "text",
            "content": {"text": f"{title}\n{content}"},
        }, timeout=15)
        resp.raise_for_status()
        return True
    except Exception as e:
        logger.warning("飞书推送失败: %s", e)
        return False

# ============================================================
# CLI
# ============================================================


def _cmd_build(args) -> int:
    data = build_inventory(top_n=args.top_n, force=args.force)
    items = data["items"]
    print(f"\n资产库: {INVENTORY_FILE}")
    print(f"总素材: {len(items)} 条")
    by_status = {}
    by_platform = {}
    for i in items:
        by_status[i["status"]] = by_status.get(i["status"], 0) + 1
        by_platform[i["platform"]] = by_platform.get(i["platform"], 0) + 1
    print(f"状态: {by_status}")
    print(f"平台: {by_platform}")
    return 0


def _cmd_list(args) -> int:
    data = load_inventory()
    items = filter_items(data, platform=args.platform, ctype=args.type,
                         status=args.status, source_article=args.article)
    print(f"筛选到 {len(items)} 条:")
    for i in items[:args.limit]:
        print(f"  [{i['id']}] {i['platform']:9s} {i['type']:10s} {i['status']:4s} "
              f"{i['source_article'][:50]}")
    return 0


def _parse_date(arg: str):
    """解析 CLI 日期参数：支持 today / yesterday / 明天 / 具体 YYYY-MM-DD。"""
    if not arg:
        return None
    s = str(arg).strip().lower()
    today = date.today()
    if s in ("today", "今天", "今日"):
        return today
    if s in ("yesterday", "昨天"):
        return today - timedelta(days=1)
    if s in ("tomorrow", "明天"):
        return today + timedelta(days=1)
    return date.fromisoformat(arg)


def recycle_expired_items(data: dict, cooldown_days: int = REUSE_COOLDOWN_DAYS) -> int:
    """素材轮换复活：已发布超过冷却期的素材重新生成文案，回到待审核池。

    网站不会每天新增文章，但社媒每天需要发布内容。
    存量素材发布满一轮后，超过冷却期的自动复活（重新生成 caption 避免内容重复），
    保证"待审核"池始终有素材可排期，实现存量循环发布。
    """
    today = date.today()
    recycled = 0
    items = data.get("items", [])
    for it in items:
        if it.get("status") != "已发布":
            continue
        pub = it.get("publish_date") or ""
        try:
            pub_dt = date.fromisoformat(pub)
        except Exception:
            continue
        if (today - pub_dt).days < cooldown_days:
            continue
        # 重新生成文案（模板生成，不依赖 LLM）
        article = {
            "slug": it.get("source_article", ""),
            "title": it.get("source_title", ""),
            "url": f"https://www.{SITE_DOMAIN}/{it.get('source_article', '')}/",
            "description": "",
            "cover": it.get("image_url", ""),
        }
        campaign = f"cbt_social_{today.strftime('%Y%m%d')}"
        try:
            gen = generate_one(article, it.get("type", "knowledge"),
                               it.get("platform", "x"), campaign)
            text = gen["text"]
            text = llm_enhance(article, it.get("type", "knowledge"),
                               it.get("platform", "x"), text)
            ok, res = validate_copy(text)
            if not ok:
                text = gen["text"]
        except Exception as _e:
            logger.warning("素材复活重生成失败 %s: %s", it.get("id", "?"), _e)
            continue
        # 发布前自愈：裸 CTA 占位符补链接（避免复活素材被 LINT 拦截）
        _post_url = f"https://www.{SITE_DOMAIN}/{it.get('source_article', '')}/"
        _fixed_txt = _fix_cta_link(text, _post_url)
        if _fixed_txt and _fixed_txt != text:
            text = _fixed_txt
        it["caption"] = text
        it["status"] = "待审核"
        it["publish_date"] = ""
        it["recycled_at"] = today.isoformat()
        it["recycle_count"] = it.get("recycle_count", 0) + 1
        recycled += 1
    if recycled:
        save_inventory(data)

    # === 兜底：待审核池枯竭时强制复活最近已发布素材（防止静默 0 发布）===
    MIN_PENDING_ITEMS = 12
    pending_now = sum(1 for x in items if x.get("status") == "待审核")
    if pending_now < MIN_PENDING_ITEMS:
        published = [x for x in items if x.get("status") == "已发布"]
        published.sort(key=lambda x: x.get("publish_date", ""), reverse=True)
        emergency_need = MIN_PENDING_ITEMS - pending_now
        emergency_count = 0
        for it in published:
            if emergency_count >= emergency_need:
                break
            it["status"] = "待审核"
            it["publish_date"] = ""
            it["recycled_at"] = today.isoformat()
            it["recycle_count"] = it.get("recycle_count", 0) + 1
            recycled += 1
            emergency_count += 1
        if emergency_count:
            logger.warning("🚨 待审核池枯竭（%d<%d），紧急复活 %d 条最近已发布素材（兜底机制）",
                           pending_now, MIN_PENDING_ITEMS, emergency_count)
            save_inventory(data)

    return recycled


def _cmd_plan(args) -> int:
    data = load_inventory()
    # 先复活过期素材，保证待审核池不空（存量循环）
    recycled = recycle_expired_items(data)
    if recycled:
        logger.info("素材轮换复活 %d 条（已发布超 %d 天，重新生成文案回到待审核池）",
                    recycled, REUSE_COOLDOWN_DAYS)
    start = _parse_date(args.date)
    sched = build_schedule(data, start_date=start)
    out = SOCIAL_REPORTS_DIR / f"social_schedule_{date.today().isoformat()}.json"
    SOCIAL_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"schedule": sched, "generated_at": datetime.now().isoformat()},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    total = sum(len(d["slots"]) for d in sched)
    print(f"排期计划已生成: {out}（{total} 条，{len(sched)} 天）")
    for d in sched[:7]:
        print(f"  {d['date']}: " + ", ".join(s["item_id"] for s in d["slots"]))
    if total == 0:
        logger.error("🚨 排期生成 0 条！待审核池可能枯竭，触发告警（9/4-9/5 断更根因）")
        print("::error::排期生成 0 条，待审核池枯竭，请检查 inventory 状态")
        return 1
    return 0


def _cmd_gen_images(args) -> int:
    """为资产库素材批量生成独立配图（真实文生图）。幂等：已生成且未 --force 的跳过。"""
    data = load_inventory()
    items = data["items"]
    targets = []
    for it in items:
        if it.get("image_generated") and not args.force:
            continue
        if it.get("image_url") and it.get("status") == "已发布" and not args.force:
            # 已发布素材默认不重写（避免改已上线配图），--force 可强制
            continue
        targets.append(it)
    if args.limit and args.limit > 0:
        targets = targets[: args.limit]
    ok = 0
    for it in targets:
        try:
            _gen_url = generate_image(it, None)
        except Exception as _e:
            logger.warning("generate_image 异常 %s: %s", it.get("id", "?"), _e)
            _gen_url = ""
        if _gen_url:
            it["image_url"] = _gen_url
            it["image_generated"] = True
            it.pop("image_optimized", None)
            ok += 1
            print(f"  OK [{it['id']}] {it['platform']} {it['type']} -> {_gen_url}")
        else:
            print(f"  SKIP [{it['id']}] {it['platform']} 生成失败，保留原封面")
        time.sleep(1)
    save_inventory(data)
    print(f"\n[SUMMARY] 生成独立配图 {ok}/{len(targets)} 条")
    return 0


def _cmd_publish(args) -> int:
    data = load_inventory()
    target_date = None
    if args.date:
        target_date = _parse_date(args.date)
        sched = build_schedule(data, start_date=target_date)
        target = [s for s in sched if s["date"] == target_date.isoformat()]
        ids = [sl["item_id"] for d in target for sl in d["slots"]]
        items = [i for i in data["items"] if i["id"] in ids]
    elif args.item_ids:
        ids = [x.strip() for x in args.item_ids.split(",")]
        items = [i for i in data["items"] if i["id"] in ids]
    else:
        items = filter_items(data, status="待审核")[:3]

    if not items:
        day = target_date.isoformat() if target_date else date.today().isoformat()
        logger.error("🚨 %s 无待发布素材（0 发布），触发告警（9/4-9/5 断更根因）", day)
        print(f"::error::{day} 无待发布素材（0 发布），今日排期为空或素材未审核")
        print(f"[INFO] {day} 无待发布素材（今日无排期或素材未审核），跳过发布")
        return 1

    dry_run = not args.auto and not args.confirm
    if not dry_run and not args.auto:
        print("\n半自动模式：以下素材待发布，确认后逐个发送。")
        for i, it in enumerate(items, 1):
            print(f"  [{i}] {it['platform']:9s} {it['type']:10s} {it['source_article'][:45]}")
        ans = input("确认发布以上 %d 条? [y/N] " % len(items)).strip().lower()
        if ans not in ("y", "yes"):
            print("已取消")
            return 1

    results = distribute_items(items, dry_run=dry_run)
    for r in results:
        mark = "✅" if r.get("success") else "❌"
        detail = (r.get("platforms")
                  or ("skipped: duplicate" if r.get("skipped") else r.get("error") or "queued"))
        print(f"  {mark} {r['item_id']} {r['platform']} -> {detail}")
    ok = sum(1 for r in results if r.get("success"))
    print(f"[SUMMARY] {ok}/{len(results)} 成功")
    return 0 if ok == len(results) else 1


def _cmd_backfill(args) -> int:
    updated = backfill_metrics(Path(args.file))
    print(f"已更新 {updated} 条素材的 metrics")
    return 0


def _cmd_report(args) -> int:
    payload = build_report(args.which)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ChinaBound 社媒增长引擎")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("build-inventory", help="批量生成素材入库")
    p.add_argument("--top-n", type=int, default=DEFAULT_TOP_N)
    p.add_argument("--force", action="store_true", help="重新生成（覆盖已有签名）")
    p.set_defaults(func=_cmd_build)

    p = sub.add_parser("list", help="列出素材")
    p.add_argument("--platform", choices=PLATFORMS)
    p.add_argument("--type", dest="type", choices=TYPES)
    p.add_argument("--status")
    p.add_argument("--article")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=_cmd_list)

    p = sub.add_parser("plan", help="生成排期")
    p.add_argument("--date")
    p.set_defaults(func=_cmd_plan)

    p = sub.add_parser("gen-images", help="为资产库素材批量生成独立配图（真实文生图）")
    p.add_argument("--limit", type=int, default=0, help="最多生成 N 条（0=全部）")
    p.add_argument("--force", action="store_true", help="强制重生成（含已生成/已发布）")
    p.set_defaults(func=_cmd_gen_images)

    p = sub.add_parser("plan-pilot", help="P1-GROWTH-29 社媒试点排期（Pinterest 2/天 + IG 1/天）")
    p.add_argument("--start", default=None, help="开始日期 YYYY-MM-DD（默认明天）")
    p.add_argument("--days", type=int, default=7, help="试点天数 7-14（默认 7，库存限制）")
    p.set_defaults(func=_cmd_plan_pilot)

    p = sub.add_parser("publish", help="发布（自动/半自动）")
    p.add_argument("--auto", action="store_true", help="自动模式")
    p.add_argument("--confirm", action="store_true", help="半自动模式（免交互，直接发布待审核）")
    p.add_argument("--date")
    p.add_argument("--item-ids")
    p.set_defaults(func=_cmd_publish)

    p = sub.add_parser("backfill-metrics", help="数据回流")
    p.add_argument("--file", required=True)
    p.set_defaults(func=_cmd_backfill)

    p = sub.add_parser("report", help="社媒日报/周报")
    p.add_argument("which", choices=["daily", "weekly"])
    p.set_defaults(func=_cmd_report)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
