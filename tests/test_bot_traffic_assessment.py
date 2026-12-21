#!/usr/bin/env python3
"""bot_traffic_assessment 回归测试。

背景（2026-12-19）
------------------
12-18 日报报「日访问用户 32 人 / 目标 30 / 100% ✅」，实际 GA4 里 36 个会话
只有 10 个 engagedSessions。aocr.org 一家送来 9 个会话：0 秒时长、0 互动、
每会话恰好 1 页，且分散在 9 个不同页面（2026-09-01 至 12-18 期间仅出现这一天）。

当时 `_assess_bot_traffic` 有 7 个特征，一条都没命中：

  1. 100% 无外部来源        —— 有 Referral/Organic，不命中
  2. 全跳出零阅读           —— bounce 72.2% / eng 27.8%，不命中
  3. 1:1:1                  —— 32≠36≠52，不命中
  4. 地区离散 ≥3 国各 1 人  —— 只有 Ecuador/Malaysia 两个，不命中
  5. 同国聚集 ≥45%          —— US 14/32 = 43.75%，差 1.25%
  6. 时长异常 ≥3×           —— 35s vs 44s，不命中
  7. 直连 ≥90% + 多页       —— Direct 43.75%，不命中

于是爬虫被当成真实增长写进日报，OKR 假达标。本次新增特征 8（零互动引荐域名）
与特征 9（互动率地板）补上这个缺口。

这些用例锁住两点：aocr.org 这类必须被抓到，而干净流量不能被误判。
"""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

feishu_daily_report = pytest.importorskip("feishu_daily_report")
Reporter = feishu_daily_report.FeishuDailyReporter


@pytest.fixture
def reporter():
    # _assess_bot_traffic 是纯函数式方法，不碰网络，无需完整初始化
    return Reporter.__new__(Reporter)


# 12-18 的真实维度快照
CH_1218 = [
    {"channel": "Direct", "users": 14, "sessions": 15},
    {"channel": "Referral", "users": 9, "sessions": 9},
    {"channel": "Organic Search", "users": 4, "sessions": 7},
    {"channel": "Organic Social", "users": 4, "sessions": 4},
    {"channel": "Unassigned", "users": 1, "sessions": 1},
]
CO_1218 = [
    {"country": "United States", "users": 14},
    {"country": "China", "users": 9},
    {"country": "Singapore", "users": 6},
    {"country": "Ecuador", "users": 1},
    {"country": "Malaysia", "users": 1},
]
CRAWLER_1218 = [{"source": "aocr.org", "sessions": 9, "users": 9}]


def test_aocr_crawler_is_detected(reporter):
    """12-18 实际数据必须判为 suspect，且特征 8 要指出 aocr.org。"""
    a = reporter._assess_bot_traffic(
        CH_1218, CO_1218, 32, 36, 52, 72.2, 27.8,
        avg_duration=35, avg_duration_7d=44,
        crawler_referrers=CRAWLER_1218,
        engaged_sessions=10,          # round(27.8% * 36)
    )
    assert a["suspect"] is True
    joined = " ".join(a["reasons"])
    assert "aocr.org" in joined, a["reasons"]
    # 特征 9：10/36 = 28% < 30% 地板
    assert "28%" in joined, a["reasons"]


def test_no_crawler_does_not_false_positive(reporter):
    """没有爬虫来源时，仅低互动率不足以判机器流量。

    小站点的互动率天然偏低，单靠特征 9 就把日报标红会制造另一种噪音。
    阈值仍是「命中 >=2 个特征」。
    """
    a = reporter._assess_bot_traffic(
        CH_1218, CO_1218, 32, 36, 52, 72.2, 27.8,
        avg_duration=35, avg_duration_7d=44,
        crawler_referrers=[],
        engaged_sessions=10,
    )
    assert a["suspect"] is False
    assert len(a["reasons"]) == 1     # 只剩互动率地板
    assert "aocr.org" not in " ".join(a["reasons"])


def test_healthy_traffic_clean(reporter):
    """正常流量：高互动、多来源、多国家、时长正常 -> 无任何特征。"""
    ch = [
        {"channel": "Organic Search", "users": 12, "sessions": 14},
        {"channel": "Direct", "users": 6, "sessions": 6},
        {"channel": "Organic Social", "users": 4, "sessions": 4},
    ]
    co = [
        {"country": "United States", "users": 9},
        {"country": "United Kingdom", "users": 5},
        {"country": "Germany", "users": 4},
        {"country": "Canada", "users": 2},
        {"country": "Australia", "users": 2},
    ]
    a = reporter._assess_bot_traffic(
        ch, co, 22, 24, 61, 42.0, 71.0,
        avg_duration=132, avg_duration_7d=118,
        crawler_referrers=[],
        engaged_sessions=17,
    )
    assert a["suspect"] is False
    assert a["reasons"] == []


def test_crawler_threshold_requires_three_sessions(reporter):
    """会话 <3 的零互动来源不判爬虫——样本太小，可能是真实用户点开就走。"""
    small = [{"source": "example.com", "sessions": 2, "users": 2}]
    a = reporter._assess_bot_traffic(
        CH_1218, CO_1218, 32, 36, 52, 72.2, 60.0,
        avg_duration=35, avg_duration_7d=44,
        crawler_referrers=small,
        engaged_sessions=22,
    )
    assert "example.com" not in " ".join(a["reasons"])


def test_direct_is_never_treated_as_crawler(reporter):
    """direct/(not set) 不参与剔除判定。

    _fetch_ga4 里已把它们过滤掉，这里锁住「即使传进来也不该被当成可剔除来源」
    的语义——direct 无法归因，误删会伤到真实访客。
    """
    for bad in ({"source": "(direct)", "sessions": 9, "users": 9},
                {"source": "(not set)", "sessions": 9, "users": 9},
                {"source": "", "sessions": 9, "users": 9}):
        a = reporter._assess_bot_traffic(
            CH_1218, CO_1218, 32, 36, 52, 72.2, 60.0,
            avg_duration=35, avg_duration_7d=44,
            crawler_referrers=[bad],
            engaged_sessions=22,
        )
        assert a["suspect"] is False, bad


# 12-20 的真实维度快照：噪音 76% 走 Direct，无 referrer 可归因
CH_1220 = [
    {"channel": "Direct", "users": 16, "sessions": 16},
    {"channel": "Organic Social", "users": 3, "sessions": 3},
    {"channel": "Unassigned", "users": 2, "sessions": 2},
    {"channel": "Organic Search", "users": 1, "sessions": 1},
]
CO_1220 = [
    {"country": "Singapore", "users": 7},
    {"country": "United States", "users": 3},
    {"country": "China", "users": 2},
    {"country": "Colombia", "users": 2},
    {"country": "Argentina", "users": 1},
]


def test_direct_heavy_zero_engagement_is_detected(reporter):
    """12-20 形态：Direct 16/21 + 互动率 19%。

    特征 8 抓不到它——Direct 没有 referrer 可归因，而我当初特意把 direct
    排除在剔除之外以免误伤真实访客。结果 76% 的噪音全走这条盲道。
    特征 10（直连占比 × 互动率）就是补这个洞。
    """
    a = reporter._assess_bot_traffic(
        CH_1220, CO_1220, 21, 21, 23, 81.0, 19.0,
        avg_duration=13, avg_duration_7d=44,
        crawler_referrers=[],           # 没有任何可归因的爬虫域名
        engaged_sessions=4,             # round(19% * 21)
    )
    assert a["suspect"] is True
    joined = " ".join(a["reasons"])
    assert "76%" in joined, a["reasons"]       # 特征 10
    assert "19%" in joined, a["reasons"]       # 特征 9


def test_direct_heavy_but_engaged_is_not_flagged(reporter):
    """直连占比高但互动正常，不算机器流量。

    直连本身不是罪证——老访客收藏、App 内跳转、邮件客户端都可能无 referrer。
    只有「直连高 + 互动低」这个组合才可疑。
    """
    a = reporter._assess_bot_traffic(
        CH_1220, CO_1220, 21, 21, 60, 35.0, 72.0,
        avg_duration=150, avg_duration_7d=140,
        crawler_referrers=[],
        engaged_sessions=15,
    )
    assert a["suspect"] is False
    assert a["reasons"] == []
