#!/usr/bin/env python3
"""运营建议与 OKR 口径一致性测试。

背景（2026-12-23）
------------------
12-22 日报出现两处口径打架：

1) OKR 速览表写「日访问用户 51人 / 100% ✅」，同一份日报的待办列表写
   「当前 10人 / 目标 30人（33%）」。根因是 12-21 只把 build_okr_progress
   换成有效口径，而表由 build_okr_section 渲染、它直接吃原始 data。
2) 运营建议写「自然搜索仅 4/51 人（8%）」，分子分母都含爬虫——真实有互动的
   自然搜索只有 1 个会话，51 里 41 个是零互动会话。

这些用例锁住：两处都必须用有效口径，且老数据（无 engaged 字段）要能安全回退。
"""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

report_advice = pytest.importorskip("report_advice")


def _base_data(channels):
    return {
        "visitors": 51, "sessions": 52, "engaged_visitors": 10,
        "bounce_rate": 80.8, "avg_session_duration": 4,
        "top_channels": channels,
        "gsc_avg_position": 11.5,
        "tp_clicks": 9, "tp_orders": 0, "revenue": 0,
        "email_total": 47, "email_new": 5,
        "new_posts": 0, "total_posts": 67,
    }


CH_ENGAGED = [
    {"channel": "Direct", "users": 36, "sessions": 36, "engaged": 0},
    {"channel": "Organic Social", "users": 10, "sessions": 11, "engaged": 9},
    {"channel": "Organic Search", "users": 4, "sessions": 4, "engaged": 1},
    {"channel": "Unassigned", "users": 2, "sessions": 2, "engaged": 0},
]


def _organic_title(advice):
    for a in advice:
        if "自然搜索" in a["title"]:
            return a["title"]
    return ""


def test_organic_ratio_uses_engaged_basis():
    """有 engaged 字段时，占比按有效会话算（1/10=10%），不是 4/51=8%。"""
    t = _organic_title(report_advice.generate_advice(_base_data(CH_ENGAGED), "daily"))
    assert "1/10" in t, t
    assert "有效会话" in t, t
    assert "51" not in t, t


def test_organic_ratio_falls_back_without_engaged():
    """老快照没有 engaged 字段时回退旧口径，不能崩也不能算 0。"""
    legacy = [{k: v for k, v in c.items() if k != "engaged"} for c in CH_ENGAGED]
    t = _organic_title(report_advice.generate_advice(_base_data(legacy), "daily"))
    assert "4/51" in t, t
    assert "人" in t, t


def test_organic_zero_engaged_does_not_crash():
    """全部 engaged=0 时不能出现除零，也不该误报「本期无流量」。"""
    flat = [
        {"channel": "Direct", "users": 36, "sessions": 36, "engaged": 0},
        {"channel": "Organic Search", "users": 4, "sessions": 4, "engaged": 0},
    ]
    advice = report_advice.generate_advice(_base_data(flat), "daily")
    titles = " ".join(a["title"] for a in advice)
    assert "本期无流量" not in titles, titles
def test_okr_section_respects_engaged_visitors_override():
    """OKR 速览表必须吃 data["visitors"]，才能与待办列表同口径。

    12-22 的 bug：表用原始 51 人（100% ✅），待办用有效 10 人（33% 🟠），
    同一份日报两个结论。根因是 12-21 只改了 build_okr_progress，而表由
    build_okr_section 渲染——它内部会再调一次 build_okr_progress(data)。
    所以修法不是改 okr_utils，而是调用方必须把已修正的口径传进去。
    """
    okr_utils = pytest.importorskip("okr_utils")
    data = _base_data(CH_ENGAGED)
    raw = okr_utils.build_okr_section(data, "daily")
    if not raw:
        pytest.skip("config/okr.json 未配置或无可折算 KR")

    fixed = dict(data)
    fixed["visitors"] = data["engaged_visitors"]
    fixed_sec = okr_utils.build_okr_section(fixed, "daily")

    assert "51人" in raw, "前提失效：原始口径应显示 51 人"
    assert "51人" not in fixed_sec, "覆盖 visitors 后不应再出现 51 人"
    assert "10人" in fixed_sec, fixed_sec[:400]


def test_high_traffic_zero_affiliate_uses_engaged_basis():
    """「高流量但联盟零点击」必须用有效访客判定，不能用含爬虫的原始 visitors。

    12-29 实测：visitors=37（含 31 个零互动爬虫）但 engaged_visitors=6，
    按 users>=10 判出的「高流量」不成立——真实读者只有 6 个，
    拿 37 人下「联盟入口不可见」的结论会误导去改 CTA 位置。
    """
    data = dict(_base_data(CH_ENGAGED))
    data["engaged_visitors"] = 6
    data["tp_clicks"] = 0
    data["tp_orders"] = 0
    advice = report_advice.generate_advice(data, "daily")
    titles = " ".join(a["title"] for a in advice)
    assert "高流量但联盟零点击" not in titles, titles


def test_high_traffic_zero_affiliate_fires_when_engaged_sufficient():
    """有效访客 >= 10 且联盟零点击时，建议应照常出现。"""
    data = dict(_base_data(CH_ENGAGED))
    data["engaged_visitors"] = 12
    data["tp_clicks"] = 0
    data["tp_orders"] = 0
    advice = report_advice.generate_advice(data, "daily")
    titles = " ".join(a["title"] for a in advice)
    assert "高流量但联盟零点击" in titles, titles


def test_high_traffic_zero_affiliate_falls_back_when_no_engaged_field():
    """老数据无 engaged_visitors 字段时回退原始 users（规则不丢）。"""
    data = dict(_base_data(CH_ENGAGED))
    data.pop("engaged_visitors", None)
    data["tp_clicks"] = 0
    data["tp_orders"] = 0
    advice = report_advice.generate_advice(data, "daily")
    titles = " ".join(a["title"] for a in advice)
    assert "高流量但联盟零点击" in titles, titles
