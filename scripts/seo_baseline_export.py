#!/usr/bin/env python3
"""把新鲜的 GSC 数据导出成 content_opportunity_engine 需要的 CSV。

为什么需要这个脚本（2026-12-18）
--------------------------------
content_opportunity_engine.py 的评分输入是 reports/seo/ 下四个 CSV，其中三个
（query_performance / page_performance / raw_queries_pages_28d）停在 2026-08-24，
**全仓没有任何生成器**——是四个月前一次性跑完的孤儿产物。于是引擎一直在用
8 月的数据打分，输出的 CONTENT_UPDATE_ROADMAP.md 声称「保险页 790 曝光 0 点击」，
而当日真实数据里最高零点击页只有 20 曝光。基于这种数据做标题优化等于优化幻觉。

本脚本从 reports/real_data/gsc_real_data.json（每日更新，实测 data_date 新鲜）
导出两个 schema 完全匹配的 CSV：
    page_performance.csv   page, clicks, impressions, ctr, position
    query_performance.csv  query, clicks, impressions, ctr, position

raw_queries_pages_28d.csv 需要 query×page 联合维度，现有 GSC 拉取代码只有
单独 ["query"] / ["page"]，拿不到交叉表，故不在此生成——引擎的 GAP 分量
（15/100 分）仍会用到它，已知限制见 README。

安全守卫：GSC 数据超过 MAX_AGE_DAYS 天就拒绝写盘。宁可保留旧文件，也不能把
陈旧数据当成新鲜结果覆盖进去——那正是这次要修的毛病。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GSC_FILE = REPO / "reports" / "real_data" / "gsc_real_data.json"
SEO_DIR = REPO / "reports" / "seo"
MAX_AGE_DAYS = 7


def _age_days(data_date: str) -> int | None:
    try:
        d = datetime.strptime(data_date[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    return (date.today() - d).days


def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def export(dry_run: bool = False) -> dict:
    if not GSC_FILE.exists():
        return {"ok": False, "reason": f"{GSC_FILE.name} 不存在"}
    try:
        data = json.loads(GSC_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"ok": False, "reason": f"读取失败: {e}"}

    data_date = str(data.get("data_date") or "")
    age = _age_days(data_date)
    if age is None:
        return {"ok": False, "reason": f"data_date 无法解析: {data_date!r}"}
    if age > MAX_AGE_DAYS:
        # fail-closed：不写盘，让调用方看到真实原因，而不是悄悄覆盖成"看起来新鲜"
        return {"ok": False, "reason": f"GSC 数据已 {age} 天（阈值 {MAX_AGE_DAYS}），拒绝导出"}

    pages = data.get("top_pages") or []
    queries = data.get("top_queries") or []
    if not pages and not queries:
        return {"ok": False, "reason": "gsc_real_data.json 无 top_pages / top_queries"}

    page_rows = [[r.get("page", ""), int(r.get("clicks") or 0), int(r.get("impressions") or 0),
                  round(float(r.get("ctr") or 0), 6), round(float(r.get("position") or 0), 4)]
                 for r in pages]
    query_rows = [[r.get("query", ""), int(r.get("clicks") or 0), int(r.get("impressions") or 0),
                   round(float(r.get("ctr") or 0), 6), round(float(r.get("position") or 0), 4)]
                  for r in queries]

    if not dry_run:
        _write_csv(SEO_DIR / "page_performance.csv",
                   ["page", "clicks", "impressions", "ctr", "position"], page_rows)
        _write_csv(SEO_DIR / "query_performance.csv",
                   ["query", "clicks", "impressions", "ctr", "position"], query_rows)

    return {
        "ok": True,
        "data_date": data_date,
        "age_days": age,
        "pages": len(page_rows),
        "queries": len(query_rows),
        "dry_run": dry_run,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="从新鲜 GSC 数据导出 opportunity engine 的输入 CSV")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    r = export(dry_run=args.dry_run)
    if not r.get("ok"):
        print(f"❌ 未导出: {r.get('reason')}")
        return 1
    print(f"✅ 导出完成（GSC 数据日 {r['data_date']}，{r['age_days']} 天前）")
    print(f"   page_performance.csv : {r['pages']} 行")
    print(f"   query_performance.csv: {r['queries']} 行")
    if r.get("dry_run"):
        print("   [dry-run] 未写盘")
    return 0


if __name__ == "__main__":
    sys.exit(main())
