# -*- coding: utf-8 -*-
"""
report_advice.py - 报表自动运营建议生成器
基于各报表真实数据 + 精准规则，自动产出可执行运营建议（无需人工配置）
规则口径：实事求是，问题→动作，每条一行
"""
import sys
import json
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8")

# 各报表周期 → 数据字段别名（data.get 多别名兜底）
SCOPE_FIELDS = {
    "daily": {
        # daily 用 7 日滚动口径（D-7..D-1）：单日样本常只有 1-15 会话，跳出率天天 >80% 属噪声。
        # 流量总览表的单日值仍原样展示，这里只改告警判定的取数口径。
        "users": ["visitors"], "bounce": ["bounce_rate_7d", "bounce_rate"],
        "duration": ["avg_session_duration_7d", "avg_duration", "avg_session_duration"],
        "bounce_sessions": ["sessions_7d", "sessions"],
        "gsc": ["gsc_impressions"], "tp_clicks": ["tp_clicks"], "tp_orders": ["tp_bookings"],
        "revenue": ["tp_revenue"], "email": ["ml_total_subscribers", "total_subscribers"],
        "new_content": ["new_posts"], "total_content": ["total_posts"],
        "channels": ["top_channels"], "trend": ["users_trend"],
    },
    "weekly": {
        "users": ["week_users"], "bounce": ["week_bounce"], "duration": ["week_avg_duration"],
        "bounce_sessions": ["sessions", "week_users"],
        "gsc": ["gsc_impressions"], "tp_clicks": ["tp_clicks"], "tp_orders": ["tp_bookings"],
        "revenue": ["week_revenue", "tp_revenue"], "email": ["total_subscribers", "ml_total_subscribers"],
        "new_content": ["weekly_new_posts", "new_posts"], "total_content": ["total_posts"],
        "channels": ["top_channels"], "trend": ["users_trend"],
    },
    "monthly": {
        "users": ["month_users"], "bounce": ["month_bounce"], "duration": ["month_avg_duration"],
        "bounce_sessions": ["sessions", "month_users"],
        "gsc": ["gsc_impressions"], "tp_clicks": ["tp_clicks"], "tp_orders": ["tp_bookings"],
        "revenue": ["month_revenue", "tp_revenue"], "email": ["total_subscribers", "ml_total_subscribers"],
        "new_content": ["monthly_new_posts", "new_posts"], "total_content": ["total_posts"],
        "channels": ["top_channels"], "trend": ["users_trend"],
    },
    "quarterly": {
        "users": ["quarter_users"], "bounce": ["quarter_bounce"], "duration": ["quarter_avg_duration"],
        "bounce_sessions": ["sessions", "quarter_users"],
        "gsc": ["gsc_impressions"], "tp_clicks": ["tp_clicks"], "tp_orders": ["tp_bookings"],
        "revenue": ["quarter_revenue", "tp_revenue"], "email": ["ml_total_subscribers", "total_subscribers"],
        "new_content": ["quarter_new_posts", "new_posts"], "total_content": ["total_posts"],
        "channels": ["top_channels"], "trend": ["users_change"],
    },
    "yearly": {
        "users": ["year_users"], "bounce": ["year_bounce"], "duration": ["year_avg_duration"],
        "bounce_sessions": ["sessions", "year_users"],
        "gsc": ["gsc_impressions"], "tp_clicks": ["tp_clicks"], "tp_orders": ["tp_bookings"],
        "revenue": ["year_revenue", "tp_revenue"], "email": ["ml_total_subscribers", "total_subscribers"],
        "new_content": ["year_new_posts", "new_posts"], "total_content": ["total_posts"],
        "channels": ["top_channels"], "trend": ["users_change"],
    },
}


def _get(data: dict, keys) -> float:
    """取第一个非 None 数值"""
    for k in keys:
        v = data.get(k)
        if v not in (None, "", "N/A", "未接入"):
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return 0.0


# 渠道精确匹配（避免 Organic Social 被误判为自然搜索）
_CHANNEL_MATCH = {
    "organic": lambda n: n.lower().startswith("organic search"),
    "social": lambda n: n.lower().startswith("organic social") or n.lower() in ("social",),
}


def _channel_users(data: dict, kind: str) -> tuple:
    """返回指定渠道的用户数与渠道合计（kind: organic/social）"""
    chans = data.get("top_channels", []) or data.get("channels", []) or []
    total = 0
    hit = 0
    matcher = _CHANNEL_MATCH.get(kind)
    for c in chans:
        name = str(c.get("channel", ""))
        u = float(c.get("users", 0) or 0)
        total += u
        if matcher and matcher(name):
            hit += u
    return hit, total


def _channel_engaged(data: dict, kind: str) -> tuple:
    """返回指定渠道的有效会话数与渠道有效合计（2026-12-23 新增）。

    为什么需要：activeUsers 含爬虫。12-22 的运营建议写「自然搜索仅 4/51 人
    （8%）」，分子分母都被污染——真实有互动的自然搜索只有 1 个会话，
    而 51 里 41 个是零互动会话。用被污染的数字下「搜索基本盘未起量」的结论，
    结论方向对但幅度全错。
    engagedSessions 是 GA4 直接测量的有互动会话数，用它算占比才反映真实读者结构。

    任一渠道缺 engaged 字段（老快照/本地回退）时返回 (0, 0)，调用方回退旧口径。
    """
    chans = data.get("top_channels", []) or data.get("channels", []) or []
    total = 0
    hit = 0
    matcher = _CHANNEL_MATCH.get(kind)
    for c in chans:
        if "engaged" not in c:
            return 0, 0
        e = float(c.get("engaged", 0) or 0)
        total += e
        if matcher and matcher(str(c.get("channel", ""))):
            hit += e
    return hit, total


def generate_advice(data: dict, scope: str) -> list:
    """生成精准运营建议列表：[{icon, title, detail}]"""
    f = SCOPE_FIELDS.get(scope, SCOPE_FIELDS["daily"])
    users = _get(data, f["users"])
    bounce = _get(data, f["bounce"])
    duration = _get(data, f["duration"])
    gsc = _get(data, f["gsc"])
    tp_clicks = _get(data, f["tp_clicks"])
    tp_orders = _get(data, f["tp_orders"])
    revenue = _get(data, f["revenue"])
    email = _get(data, f["email"])
    new_content = _get(data, f["new_content"])
    total_content = _get(data, f["total_content"])
    period = {"daily": "今日", "weekly": "本周", "monthly": "本月",
              "quarterly": "本季", "yearly": "本年"}[scope]

    advice = []

    # 1) 自然搜索占比（核心瓶颈）
    # 排名感知：平均排名在 20 名外时，「改标题」是最小杠杆干预——标题优化
    # 最好移动 1-3 个位置，从 34 名进到 Page 1 需要的是排名手段，不是措辞。
    # 不区分会把排名问题包装成标题问题，诱导无谓的标题改写。
    # gsc_avg_position 缺失时不猜测，回退原口径（不误报）。
    _avg_pos = data.get("gsc_avg_position")
    try:
        _avg_pos = float(_avg_pos) if _avg_pos not in (None, "", "NULL", "NOT_AVAILABLE") else None
    except (TypeError, ValueError):
        _avg_pos = None
    rank_blocked = _avg_pos is not None and _avg_pos >= 20
    organic, total = _channel_users(data, "organic")
    # 优先有效会话口径（见 _channel_engaged 注释）；拿不到就回退旧口径。
    _e_org, _e_tot = _channel_engaged(data, "organic")
    if _e_tot > 0:
        _num, _den, _unit = _e_org, _e_tot, "有效会话"
    else:
        _num, _den, _unit = organic, users, "人"
    if _den > 0:
        ratio = _num / _den * 100
        if ratio < 10:
            advice.append({"icon": "🟠", "title": f"自然搜索仅 {_num:g}/{_den:g} {_unit}（{ratio:.0f}%）",
                           "detail": "搜索基本盘未起量：已收录页排名靠后，优先补内链与内容密度、持续提交新页 sitemap，观察排名波动（不自动改标题）"})
        elif ratio < 30:
            if rank_blocked:
                advice.append({"icon": "🟡", "title": f"自然搜索 {_num:g}/{_den:g} {_unit}（{ratio:.0f}%，平均排名 {_avg_pos:g}）",
                               "detail": "瓶颈是排名而非标题：平均排名在 20 名外，改标题最多移动 1-3 位，"
                                         "无法进入 Page 1。优先修 canonical 冲突、补内链到已有排名的页、"
                                         "并核实 Top 查询与该页事实是否对齐"})
            else:
                advice.append({"icon": "🟡", "title": f"自然搜索 {_num:g}/{_den:g} {_unit}（{ratio:.0f}%）",
                               "detail": "搜索开始起量，继续补收录与内链，在标题第一行加入明确关键词（城市/主题+年份）"})
    elif _den == 0:
        advice.append({"icon": "🟠", "title": "本期无流量",
                       "detail": "检查社媒自动发布是否正常（Buffer/Feishu），并确认站点 200"})

    # 2) 社媒流量质量
    social, _ = _channel_users(data, "social")
    if users > 0 and social / max(users, 1) > 0.5 and bounce > 70:
        advice.append({"icon": "🟡", "title": f"社媒引流 {social:g}/{users:g} 人但跳出 {bounce:.0f}%",
                       "detail": "落地页承接差：帖子标题/首图需与页面首屏对齐，文首加目录+核心结论，文末加订阅CTA"})

    # 3) 跳出率/时长
    # daily：用 7 日滚动口径 + 最低会话门槛（30 会话），避免 1-15 访客的单日噪声天天告警；
    # 其余周期本身已是聚合窗口，沿用原口径（users >= 5）。
    # 机器流量联动：当 bot_traffic_assessment 判定 suspect，跳出率/时长是被爬虫"全跳出+
    # 秒退"灌出来的，不代表真人体验。此时若照常给"优化首屏/强化钩子"，会误导去改一个
    # 不存在的真人体验问题。改为明确标注"含机器流量、暂不可信"，等干净数据再评估。
    _bot = data.get("bot_traffic_assessment") or {}
    _bot_suspect = bool(_bot.get("suspect"))
    sample = _get(data, f["bounce_sessions"]) if scope == "daily" else users
    min_sample = 30 if scope == "daily" else 5
    window = "（7日滚动）" if scope == "daily" else ""
    if sample >= min_sample and bounce > 80:
        if _bot_suspect:
            advice.append({"icon": "🟡", "title": f"跳出率{window} {bounce:.0f}% 偏高",
                           "detail": "⚠️ 含机器流量（爬虫全跳出灌高），暂不可信、勿据此优化首屏——等干净数据再评估真人体验"})
        else:
            advice.append({"icon": "🟡", "title": f"跳出率{window} {bounce:.0f}% 偏高",
                           "detail": "首屏未抓住用户：检查页面加载速度、首屏内容与访客预期匹配度"})
    if sample >= min_sample and duration > 0 and duration < 30:
        if _bot_suspect:
            advice.append({"icon": "🟡", "title": f"平均时长{window} {duration:.0f} 秒",
                           "detail": "⚠️ 含机器流量（爬虫秒退压低），暂不可信、勿据此改内容——等干净数据再评估阅读深度"})
        else:
            advice.append({"icon": "🟡", "title": f"平均时长{window} {duration:.0f} 秒",
                           "detail": "内容未形成阅读：强化文章开头钩子与图文节奏，优先优化高流量页"})

    # 4) 变现
    # 「高流量」用有效访客口径（engaged_visitors），不用原始 users。
    # 为什么：原始 visitors 含爬虫。12-29 原始 37 人但有效仅 6 人，按 users>=10
    # 判出的「高流量但联盟零点击」在这天不成立——真实读者只有 6 个，
    # 拿 37 个（含 31 个零互动爬虫）下「联盟入口不可见」的结论会误导去改 CTA。
    # 老数据无 engaged_visitors 字段时回退 users（不丢规则）。
    _aff_users = data.get("engaged_visitors")
    try:
        _aff_users = float(_aff_users) if _aff_users not in (None, "", "NULL") else users
    except (TypeError, ValueError):
        _aff_users = users
    if tp_clicks > 0 and tp_orders == 0:
        # CTA 破零建议：动态读 experiments.json（REV001 RUNNING 冻结 / REV002 RETIRED 不冻结）
        # + CTA 自动调整队列（11-16 人工解冻，已入队 3 slot 待 CI 执行）。REV002 已 RETIRED，
        # 不再列进「冻结范围」（旧文案硬编码 REV001/REV002 会误导：REV002 是终态）。
        frozen = []
        try:
            _exp = json.loads((Path("static/experiments.json")).read_text(encoding="utf-8"))
            for _ex in _exp.get("experiments", []):
                if _ex.get("status") == "RUNNING":
                    frozen.append(_ex.get("id", "?"))
        except Exception:
            frozen = ["REV001"]
        cta_queued = False
        try:
            _q = json.loads((Path("config/affiliate_cta_adjust_queue.json")).read_text(encoding="utf-8"))
            cta_queued = len(_q.get("cta_adjust", [])) > 0
        except Exception:
            cta_queued = False
        _frozen_str = "、".join(frozen) if frozen else "无在跑实验"
        if cta_queued:
            detail = (f"链路已被触达：CTA 破零已解冻并入队 affiliate_cta_adjust_queue.json"
                      f"（{len(_q.get('cta_adjust', []))} 个 CTA slot，pending_review），"
                      f"由 CI 社媒密钥执行；仅 {_frozen_str} 实验页保持冻结（REV002 已 RETIRED 不在范围），"
                      f"禁新增 partner/UTM/tracking")
        else:
            detail = (f"链路已被触达：确认点击来自哪个联盟位；CTA 位置变更属 {_frozen_str} 在跑实验冻结范围"
                      f"（REV002 已 RETIRED 不在冻结范围），需人工复核后评估")
        advice.append({"icon": "🟡", "title": f"联盟 {tp_clicks:.0f} 次点击 / 0 转化",
                       "detail": detail})
    elif tp_clicks == 0 and _aff_users >= 10:
        advice.append({"icon": "🟠", "title": "高流量但联盟零点击",
                       "detail": "联盟入口不可见：在高流量页评估 CTA 位置是否可见（需人工复核）"})

    # 5) 订阅
    if email == 0:
        advice.append({"icon": "🟠", "title": "邮件订阅为 0",
                       "detail": "上线 Lead Magnet（7天中国行程模板）并在文章中部/底部放订阅框"})

    # 6) 内容
    if new_content > 0:
        advice.append({"icon": "🟢", "title": f"{period}新增 {new_content:g} 篇",
                       "detail": "内容产出正常，保持节奏；优先放大已验证流量题材（144小时过境免签等）"})
    if total_content > 0 and total_content < 50:
        advice.append({"icon": "🟡", "title": f"站点文章 {total_content:g} 篇",
                       "detail": "内容基数偏低：核实去重/归档流程是否误删，目标季度新增 ≥20 篇"})

    # 7) GSC 曝光为 0。GSC 有 2-3 天延迟，「昨日 = 0」通常是数据未到而非真无曝光。
    # 若 28 天缓存窗口里有曝光，说明搜索基本盘存在，此条必须标为数据延迟而非业务信号——
    # 否则会把数据延迟当成业务结论，诱导无谓的内容/内链调整。
    if gsc == 0:
        _snap28 = (data.get("reporting_snapshot") or {}).get("gsc_impressions_28d")
        try:
            _snap28 = float(_snap28) if _snap28 not in (None, "", "NULL", "NOT_AVAILABLE") else 0
        except (TypeError, ValueError):
            _snap28 = 0
        if _snap28 > 0:
            advice.append({"icon": "⚪", "title": "昨日搜索曝光数据未到（GSC 有 2-3 天延迟）",
                           "detail": f"28 天窗口有 {_snap28:,.0f} 次曝光，说明搜索基本盘存在；"
                                     "昨日为 0 属数据延迟，不作业务结论，勿据此调整内容或内链策略"})
        else:
            advice.append({"icon": "🟠", "title": "今日无搜索曝光（新站正常波动）",
                           "detail": "核心页已收录但排名未起量：优先补内链与内容密度，持续提交新页 sitemap（不自动改标题）"})

    # 8) 趋势回落
    trend = str(data.get(f["trend"][0], "")) if f["trend"] else ""
    if "📉" in trend:
        advice.append({"icon": "🟠", "title": f"{period}流量环比回落（{trend}）",
                       "detail": "排查渠道衰减：社媒发布频次、Direct 是否含自测水分"})

    # 去重 + 限制 6 条，优先级 icon 排序
    seen, out = set(), []
    order = {"🔴": 0, "🟡": 1, "🟠": 2, "🟢": 3}
    for a in advice:
        key = a["title"]
        if key not in seen:
            seen.add(key)
            out.append(a)
    out.sort(key=lambda x: order.get(x["icon"], 9))
    return out[:6]


def advice_section(data: dict, scope: str) -> str:
    """生成 markdown 板块（无建议时返回空）"""
    items = generate_advice(data, scope)
    if not items:
        return ""
    lines = "\n".join([f"- {a['icon']} **{a['title']}**：{a['detail']}" for a in items])
    return f"---\n## 📌 运营建议（自动生成）\n{lines}"
