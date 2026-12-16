#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
social_reports.py - ChinaBound 社媒日报 / 周报板块生成
======================================================

复用 scripts/social_content_agent.py 的 summarize_daily / summarize_weekly
计算社媒数据，并渲染为飞书卡片富文本 block，供现有日报/周报脚本引用或独立运行。

提供两个渲染接口（返回飞书 card block 列表）：
  social_daily_block(summary)   -> [{"tag":"div",...}, ...]
  social_weekly_block(summary)  -> [{"tag":"div",...}, ...]

以及一个便捷函数 social_daily_summary() / social_weekly_summary()
直接从资产库读取并返回结构化数据 + 飞书文本。

接入现有日报（feishu_daily_report.py）示例：
    from scripts.social_reports import social_daily_block, social_daily_summary
    s = social_daily_summary()
    if s["total_published"] or True:
        card["elements"].extend(social_daily_block(s))

用法：
  python scripts/social_reports.py daily [--date YYYY-MM-DD] [--print-block]
  python scripts/social_reports.py weekly [--end YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
BLOG_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from social_content_agent import (  # noqa: E402
    INVENTORY_FILE,
    PLATFORMS,
    load_inventory,
    summarize_daily,
    summarize_weekly,
)

# 平台中文名
PLATFORM_CN = {"ig": "Instagram", "pinterest": "Pinterest",
               "x": "X/Twitter", "fb": "Facebook"}
TYPE_CN = {"knowledge": "知识", "tip": "避坑/技巧", "story": "故事",
           "visual": "视觉", "conversion": "转化"}
ANALYTICS_DIR = BLOG_ROOT / "data" / "social"
REAL_SOCIAL_DATA = BLOG_ROOT / "reports" / "real_data" / "social_real_data.json"
PLATFORM_ALIASES = {
    "ig": "ig",
    "instagram": "ig",
    "fb": "fb",
    "facebook": "fb",
    "x": "x",
    "twitter": "x",
    "pinterest": "pinterest",
}


def _fmt(n) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "0"


def _ctr(imp, clk) -> str:
    imp = int(imp or 0)
    clk = int(clk or 0)
    if imp <= 0:
        return "-"
    return f"{clk / imp * 100:.2f}%"


# ============================================================
# 结构化摘要
# ============================================================


def _date_prefix(value) -> str:
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(value or ""))
    if not match:
        return ""
    year, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _metric_value(post: dict, name: str) -> int:
    stats = post.get("stats") if isinstance(post.get("stats"), dict) else {}
    metrics = post.get("metrics") if isinstance(post.get("metrics"), dict) else {}
    value = post.get(name, stats.get(name, metrics.get(name, 0)))
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _load_analytics_snapshot():
    candidates = sorted(
        ANALYTICS_DIR.glob("analytics_*.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    candidates.append(REAL_SOCIAL_DATA)
    for path in candidates:
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        status = str(payload.get("status", "")).lower()
        if status not in {"ok", "success"}:
            continue
        count = payload.get("metrics_available_count")
        impression_count = payload.get("impression_metric_count")
        if count is None and isinstance(payload.get("posts"), list):
            flags = [
                post.get("metrics_available")
                for post in payload["posts"]
                if isinstance(post, dict)
            ]
            count = sum(1 for flag in flags if flag is True) if flags else 0
            impression_flags = [
                post.get("has_impression_metric")
                for post in payload["posts"]
                if isinstance(post, dict)
            ]
            if any(flag is not None for flag in impression_flags):
                impression_count = sum(
                    1 for flag in impression_flags if flag is True
                )
        if int(count or 0) <= 0 or int(impression_count or 0) <= 0:
            continue
        return payload
    return None


def _augment_with_analytics(summary: dict, target_date: date) -> dict:
    snapshot = _load_analytics_snapshot()
    if not snapshot:
        summary["analytics_status"] = "unavailable"
        summary["analytics_source"] = "unavailable"
        summary["analytics_reason"] = (
            "No Buffer analytics snapshot with verified metric fields"
        )
        summary["analytics_post_count"] = 0
        return summary

    for platform in PLATFORMS:
        summary["by_platform"][platform]["impressions"] = 0
        summary["by_platform"][platform]["clicks"] = 0
        summary["by_platform"][platform]["uv"] = 0

    matched_posts = 0
    target = target_date.isoformat()
    for post in snapshot.get("posts", []):
        if not isinstance(post, dict):
            continue
        published_at = (
            post.get("created_at")
            or post.get("published_at")
            or post.get("sentAt")
            or post.get("dueAt")
        )
        if _date_prefix(published_at) != target:
            continue
        platform = PLATFORM_ALIASES.get(
            str(post.get("platform", "")).lower()
        )
        if platform not in summary["by_platform"]:
            continue
        summary["by_platform"][platform]["impressions"] += _metric_value(
            post, "impressions"
        )
        summary["by_platform"][platform]["clicks"] += _metric_value(post, "clicks")
        matched_posts += 1

    summary["total_impressions"] = sum(
        item["impressions"] for item in summary["by_platform"].values()
    )
    summary["total_clicks"] = sum(
        item["clicks"] for item in summary["by_platform"].values()
    )
    summary["total_uv"] = sum(
        item["uv"] for item in summary["by_platform"].values()
    )
    summary["analytics_status"] = "ok"
    summary["analytics_source"] = (
        snapshot.get("data_source") or snapshot.get("source") or "buffer_api"
    )
    summary["analytics_reason"] = ""
    summary["analytics_post_count"] = matched_posts
    return summary


def social_daily_summary(d: date = None) -> dict:
    data = load_inventory()
    target_date = d or date.today() - timedelta(days=1)
    return _augment_with_analytics(summarize_daily(data, target_date), target_date)


def social_weekly_summary(end: date = None) -> dict:
    data = load_inventory()
    return summarize_weekly(data, end)


_SAMPLE_ID = re.compile(r"^post_\d+$")


def _is_seed_record(record: dict) -> bool:
    """识别种子/示例数据（非真实运营数据）。

    2026-08-31 的提交 33e07a45b 首次写入 social_performance_history.json 时，
    为"填补空数据"预置了 50 条示例记录：post_id 形如 post_001..post_050，
    hook 字面为 "Sample caption for tip post on instagram"。它们占了全文件
    97.6% 的曝光（21,411 / 21,937），若混入报表会把"种子数据"读成"运营成绩"。

    判定用两个独立特征（任一命中即排除），避免误伤真实 Buffer 记录：
    - post_id 完全匹配 post_<数字>（Buffer 的 post_id 是 24 位十六进制）
    - hook 含 "sample"（真实记录为真实文案）
    """
    hook = str((record.get("content") or {}).get("hook") or "")
    return "sample" in hook.lower() or bool(_SAMPLE_ID.match(str(record.get("post_id") or "")))


def _load_history() -> list:
    """读取 reports/social/social_performance_history.json，剔除种子数据。

    这是唯一含社媒指标的来源，但**同时混有种子数据**：全文件 1088 条中，
    50 条是 2026-08-31 预置的示例记录（见 _is_seed_record），带 21,411 次曝光；
    真实记录 1038 条（2026-08-26 起）只有 526 次曝光、2 次点击、0 互动。
    content/social/inventory.json 的 28 条"已发布"记录 metrics 全为 0，只能
    反映生产队列，不能当效果数据用。

    返回时把种子条数挂在调用方可见的位置由调用方决定是否展示。
    """
    path = BLOG_ROOT / "reports" / "social" / "social_performance_history.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        records = payload.get("records", []) or []
    except (OSError, ValueError):
        return [], 0
    real = [r for r in records if not _is_seed_record(r)]
    return real, len(records) - len(real)


def social_period_summary(days: int, end: date = None) -> dict:
    """任意窗口（周/月/季/年）的社媒汇总。

    数据源（2026-12-16 修正）：以 social_performance_history.json 为主。
    原实现只读 inventory.json，而 inventory 的 28 条"已发布"记录 metrics 全为 0，
    导致报表长期显示"曝光 0 / 点击 0"，而 history 里躺着 21,937 曝光 / 781 点击 /
    976 点赞 / 72 评论 / 24 转发无人使用。两份数据 post_id 零交集（inventory 用
    内部 id，history 用 Buffer post_id），无法按 id 关联，因此以 history 为时间
    序列主源，inventory 仅用于"待发布队列"计数。

    指标字段保留全部互动维度：impressions / clicks / likes / comments / shares /
    engagement。缺失时如实返回 0，由渲染层标注断流，不做估算。
    """
    end = end or date.today()
    start = end - timedelta(days=max(int(days), 1) - 1)
    lo, hi = start.isoformat(), end.isoformat()

    all_records, seed_count = _load_history()
    records = [
        r for r in all_records
        if lo <= (r.get("date") or "")[:10] <= hi
    ]

    METRICS = ("impressions", "clicks", "likes", "comments", "shares", "engagement", "uv")
    blank = {k: 0 for k in METRICS}

    by_platform = {}
    by_type = {}
    for r in records:
        m = r.get("metrics") or {}
        plat = r.get("platform") or "unknown"
        typ = (r.get("content") or {}).get("content_type") or "post"

        bp = by_platform.setdefault(plat, {"published": 0, **blank})
        bp["published"] += 1
        for k in METRICS:
            bp[k] += int(m.get(k, 0) or 0)

        bt = by_type.setdefault(typ, {"count": 0, **blank})
        bt["count"] += 1
        for k in METRICS:
            bt[k] += int(m.get(k, 0) or 0)

    scored = []
    for r in records:
        m = r.get("metrics") or {}
        likes = int(m.get("likes", 0) or 0)
        comments = int(m.get("comments", 0) or 0)
        shares = int(m.get("shares", 0) or 0)
        scored.append({
            "id": r.get("post_id"),
            "source_article": (r.get("content") or {}).get("content_id") or r.get("post_id"),
            "platform": r.get("platform"),
            "type": (r.get("content") or {}).get("content_type") or "post",
            "date": (r.get("date") or "")[:10],
            "text": str(r.get("text") or "")[:80],
            "impressions": int(m.get("impressions", 0) or 0),
            "clicks": int(m.get("clicks", 0) or 0),
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "engagement": int(m.get("engagement", 0) or 0),
            "score": int(m.get("impressions", 0) or 0) + int(m.get("clicks", 0) or 0) * 3
                     + (likes + comments + shares) * 2,
        })
    scored.sort(key=lambda x: x["score"], reverse=True)

    totals = {k: sum(v.get(k, 0) for v in by_platform.values()) for k in METRICS}
    totals["published"] = len(records)

    advice = []
    for t, bt in sorted(by_type.items(), key=lambda x: -x[1]["impressions"]):
        ctr = (bt["clicks"] / bt["impressions"] * 100) if bt["impressions"] else 0
        eng = bt["likes"] + bt["comments"] + bt["shares"]
        advice.append(
            f"{t}: {bt['count']}条, 曝光{bt['impressions']}, CTR {ctr:.1f}%, 互动{eng}"
        )

    # 指标断流检测：有发布但窗口内全部指标为 0，说明 analytics 未回流
    has_metrics = any(totals[k] for k in METRICS)

    return {
        "period_start": lo,
        "period_end": hi,
        "period_days": int(days),
        # 兼容 summarize_weekly 的键名，报表渲染可直接复用
        "week_start": lo,
        "week_end": hi,
        "total_published": len(records),
        "total_impressions": totals["impressions"],
        "total_clicks": totals["clicks"],
        "total_likes": totals["likes"],
        "total_comments": totals["comments"],
        "total_shares": totals["shares"],
        "total_engagement": totals["engagement"],
        "metrics_available": has_metrics,
        # 全文件里被剔除的种子数据条数（不随窗口变化，供报表脚注说明口径）
        "seed_excluded": seed_count,
        "by_platform": by_platform,
        "by_type": by_type,
        "top5": scored[:5],
        "bottom5": scored[-5:] if len(scored) > 5 else scored,
        "type_advice": advice,
        "next_week_suggestion": (
            "基于曝光/CTR 表现，优先复用高表现 type+platform 组合，减少低表现题材频次。"
            if has_metrics else
            "本周期曝光/点击/互动全为 0：analytics 通道未回流，先修采集再谈内容优化。"
        ),
    }


# ============================================================
# 飞书卡片 block 渲染
# ============================================================


def _cell(value, limit: int = 36) -> str:
    """把任意文本压成单个 Markdown 表格单元格。

    帖子正文常含换行（如 '⚠️ SAFETY ADVISORY\\n\\nURGENT: ...'）和竖线，
    直接塞进 | 分隔的表格会把整张表撑坏、后续列全部错位。这里统一折叠空白、
    转义竖线并截断。
    """
    text = " ".join(str(value or "").split())
    text = text.replace("|", "\\|")
    return text[:limit] if text else "-"


def social_period_section_md(summary: dict, empty_msg: str = "⚪ 本周期无社媒发布数据（资产库为空或不可用）") -> str:
    """周期报表（周/月/季/年）通用的社媒板块 Markdown。

    渲染逻辑单一事实源：feishu_weekly_report / feishu_monthly_report /
    feishu_quarterly_report / feishu_yearly_report 都调用本函数，避免四份报表
    各写一套、后续改口径时漏改某一份。

    指标覆盖曝光/点击/点赞/评论/转发/互动六个维度，并单列平台明细——只看总量
    无法判断是哪个平台在产出。指标全为 0 时明确标注"断流"，不把采集故障写成
    "内容没效果"（两者修复路径完全不同）。
    """
    if not summary or not summary.get("total_published"):
        return "---\n## 📱 社媒运营\n" + empty_msg

    by_platform = summary.get("by_platform") or {}

    def _n(key: str) -> int:
        return int(summary.get(key, 0) or 0)

    imp, clk = _n("total_impressions"), _n("total_clicks")
    lk, cm, sh = _n("total_likes"), _n("total_comments"), _n("total_shares")
    eng_total = lk + cm + sh
    published = int(summary.get("total_published", 0) or 0)

    # 互动率 = 互动数 / 曝光；无曝光时不可算
    eng_rate = f"{eng_total / imp * 100:.2f}%" if imp else "-"
    ctr = f"{clk / imp * 100:.2f}%" if imp else "-"

    metrics_available = summary.get("metrics_available")
    if metrics_available is None:
        metrics_available = bool(imp or clk or eng_total)
    flow_note = "" if metrics_available else (
        "\n⚠️ **指标断流**：本周期有发布但曝光/点击/互动全为 0，"
        "是 analytics 采集未回流（非内容无效果）。修复采集后本表自动生效。"
    )

    # 平台明细：只列有发布的平台，按曝光降序
    plat_rows = []
    for name, d in sorted(
        ((k, v) for k, v in by_platform.items() if v.get("published")),
        key=lambda kv: -int(kv[1].get("impressions", 0) or 0),
    ):
        p_eng = (int(d.get("likes", 0) or 0) + int(d.get("comments", 0) or 0)
                 + int(d.get("shares", 0) or 0))
        plat_rows.append(
            f"| {name} | {d.get('published', 0)} | {d.get('impressions', 0)} | "
            f"{d.get('clicks', 0)} | {d.get('likes', 0)} | {d.get('comments', 0)} | "
            f"{d.get('shares', 0)} | {p_eng} |"
        )
    plat_table = ("| 平台 | 发布 | 曝光 | 点击 | 赞 | 评 | 转 | 互动 |\n"
                  "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
                  + "\n".join(plat_rows)) if plat_rows else "⚪ 无平台数据"

    type_lines = "\n".join(f"- {t}" for t in (summary.get("type_advice") or [])) or "- （无类型分布数据）"

    top5 = summary.get("top5") or []
    top5_has = any(
        (int(p.get("impressions", 0) or 0) + int(p.get("clicks", 0) or 0)
         + int(p.get("likes", 0) or 0) + int(p.get("comments", 0) or 0)
         + int(p.get("shares", 0) or 0)) > 0 for p in top5
    )
    if top5_has:
        top5_table = (
            "| 平台 | 日期 | 帖子 | 曝光 | 点击 | 赞 | 评 | 转 |\n"
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
            + "\n".join(
                f"| {p.get('platform', '?')} | {p.get('date', '-')} | "
                f"{_cell(p.get('text') or p.get('source_article'))} | "
                f"{p.get('impressions', 0)} | {p.get('clicks', 0)} | "
                f"{p.get('likes', 0)} | {p.get('comments', 0)} | {p.get('shares', 0)} |"
                for p in top5
            )
        )
    else:
        top5_table = "⚪ Top 帖子暂无分析数据（各指标全为 0，见上方断流提示）"

    start = summary.get("period_start") or summary.get("week_start") or "?"
    end = summary.get("period_end") or summary.get("week_end") or "?"

    seed = int(summary.get("seed_excluded", 0) or 0)
    caliber_note = (
        f"\n📐 **口径**：已剔除 {seed} 条种子/示例数据（2026-08-31 预置，"
        f"hook 为 \"Sample caption...\"）。下表仅统计真实发布记录。"
    ) if seed else ""

    return f"""---
## 📱 社媒运营（{start} ~ {end}）
| 指标 | 本周期数据 |
| :--- | :--- |
| 发布条数 | {published} 条 |
| 曝光 | {imp} |
| 点击 | {clk}（CTR {ctr}） |
| 👍 点赞 | {lk} |
| 💬 评论 | {cm} |
| 🔁 转发 | {sh} |
| 互动合计 | {eng_total}（互动率 {eng_rate}） |
{flow_note}{caliber_note}

### 📊 平台明细
{plat_table}

### 📈 内容类型表现
{type_lines}

### 🏆 Top 帖子
{top5_table}

💡 **下周期建议**: {summary.get('next_week_suggestion') or '-'}"""


def social_daily_block(summary: dict) -> list:
    """日报社媒数据板块：昨日发布数、各平台曝光/点击、引流 UV。"""
    bp = summary["by_platform"]
    lines = [f"📣 **社媒数据**｜{summary['date']}",
             f"昨日发布：**{summary['total_published']}** 条 | 总曝光 **{_fmt(summary['total_impressions'])}** | "
             f"点击 **{_fmt(summary['total_clicks'])}** | 引流UV **{_fmt(summary['total_uv'])}**"]
    for p in PLATFORMS:
        d = bp.get(p, {})
        lines.append(f"· {PLATFORM_CN[p]}: 发布 {d['published']} | "
                     f"曝光 {_fmt(d['impressions'])} | 点击 {_fmt(d['clicks'])} | UV {_fmt(d['uv'])}")
    if summary.get("analytics_status") != "ok":
        lines.append("· 分析数据不可用：当前曝光/点击不是可验证的真实值")
    return [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}]


def social_weekly_block(summary: dict) -> list:
    """周报社媒增长复盘：总量、分平台、Top5/Bottom5、类型对比、下周建议。"""
    blocks = []
    bp = summary["by_platform"]
    lines = [f"📈 **社媒增长复盘**｜{summary['week_start']} ~ {summary['week_end']}",
             f"本周发布 **{summary['total_published']}** 条"]
    plat_lines = [f"· {PLATFORM_CN[p]}: {bp[p]['published']}条, 曝光{_fmt(bp[p]['impressions'])}, "
                  f"点击{_fmt(bp[p]['clicks'])}, UV{_fmt(bp[p]['uv'])}" for p in PLATFORMS]
    lines += plat_lines
    blocks.append({"tag": "div", "text": {"tag": "lark_md",
                                          "content": "\n".join(lines)}})

    # Top5 / Bottom5
    if summary.get("top5"):
        top_lines = ["**高表现 Top5**"]
        for i, t in enumerate(summary["top5"], 1):
            top_lines.append(f"{i}. {t['source_article'][:40]} ({PLATFORM_CN[t['platform']]}/{TYPE_CN.get(t['type'], t['type'])}) "
                             f"曝光{_fmt(t['impressions'])}/点击{_fmt(t['clicks'])}")
        blocks.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(top_lines)}})
    if summary.get("bottom5"):
        bot_lines = ["**低表现 Bottom5**"]
        for i, t in enumerate(summary["bottom5"], 1):
            bot_lines.append(f"{i}. {t['source_article'][:40]} "
                             f"曝光{_fmt(t['impressions'])}/点击{_fmt(t['clicks'])}")
        blocks.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(bot_lines)}})

    # 类型对比
    if summary.get("by_type"):
        type_lines = ["**内容类型效果对比**"]
        for t, bt in sorted(summary["by_type"].items(), key=lambda x: -x[1]["impressions"]):
            type_lines.append(f"· {TYPE_CN.get(t, t)}: {bt['count']}条, "
                              f"曝光{_fmt(bt['impressions'])}, CTR {_ctr(bt['impressions'], bt['clicks'])}")
        blocks.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(type_lines)}})

    # 下周优化建议
    adv_lines = ["**下周优化建议**"]
    for a in (summary.get("type_advice") or []):
        adv_lines.append(f"· {a}")
    adv_lines.append(f"· {summary.get('next_week_suggestion', '')}")
    blocks.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(adv_lines)}})
    return blocks


# ============================================================
# CLI
# ============================================================


def _dump(path: Path, payload: dict) -> Path:
    out = BLOG_ROOT / path
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="社媒日报/周报板块生成")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("daily", help="社媒日报")
    p.add_argument("--date", help="YYYY-MM-DD（默认昨日）")
    p.add_argument("--print-block", action="store_true", help="打印飞书卡片 block JSON")
    p.set_defaults(which="daily")

    p = sub.add_parser("weekly", help="社媒周报")
    p.add_argument("--end", help="YYYY-MM-DD（默认今天）")
    p.add_argument("--print-block", action="store_true", help="打印飞书卡片 block JSON")
    p.set_defaults(which="weekly")

    args = ap.parse_args(argv)

    if args.which == "daily":
        d = date.fromisoformat(args.date) if args.date else date.today() - timedelta(days=1)
        summary = social_daily_summary(d)
        path = _dump(f"reports/social/social_daily_{d.isoformat()}.json", summary)
        blocks = social_daily_block(summary)
    else:
        end = date.fromisoformat(args.end) if args.end else date.today()
        summary = social_weekly_summary(end)
        path = _dump(f"reports/social/social_weekly_{end.isoformat()}.json", summary)
        blocks = social_weekly_block(summary)

    print(f"已写入: {path}")
    if args.print_block:
        print(json.dumps(blocks, ensure_ascii=False, indent=2))
    else:
        # 纯文本预览
        for b in blocks:
            print(b["text"]["content"])
            print("-" * 40)
    return 0


if __name__ == "__main__":
    sys.exit(main())
