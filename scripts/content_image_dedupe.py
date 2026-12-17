#!/usr/bin/env python3
"""
内容配图去重检测 — Content Image Dedupe Check

检测三类重复，防止「同一张图反复出现」和「图文不符」：

1. 博文 cover 重复：两篇文章的 cover.image 指向同一个 URL
2. 社媒配图重复：两条社媒帖子的 image_url 相同
3. 交叉重复：社媒图与博文图内容完全相同（md5 比对实际文件）

为什么需要它
------------
配图重复是肉眼很难发现的问题：文件名带 hash 后缀，URL 各不相同，
但底层可能是同一张图。2026-09 曾出现「博文配图重复伪造」，根因就是
生成管线只保证文件名唯一，不保证图像内容唯一。

用法
----
    python scripts/content_image_dedupe.py            # 报告
    python scripts/content_image_dedupe.py --strict   # 有重复则 exit 1
    python scripts/content_image_dedupe.py --json out.json
"""
import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
POSTS_DIR = BASE_DIR / "content" / "posts"
SOCIAL_INVENTORY = BASE_DIR / "content" / "social" / "inventory.json"
IMG_ROOT = BASE_DIR / "static" / "img"
SOCIAL_IMG_DIR = IMG_ROOT / "china-dest" / "social"

COVER_RE = re.compile(
    r"^cover:\s*\n\s+image:\s*[\"']?([^\"'\n]+)[\"']?", re.MULTILINE
)


def url_to_local(url: str) -> Path:
    """把站点 URL 映射到本地 static 路径。"""
    m = re.match(r"https?://[^/]+(/img/.*)$", url)
    if not m:
        return Path("")
    return BASE_DIR / "static" / m.group(1).lstrip("/")


def file_hash(path: Path) -> str:
    if not path or not path.exists() or not path.is_file():
        return ""
    try:
        return hashlib.md5(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def collect_article_covers() -> dict:
    """{url: [slug...]}，只取 frontmatter 的 cover.image。"""
    covers = defaultdict(list)
    for md in sorted(POSTS_DIR.glob("*.md")):
        try:
            text = md.read_text(encoding="utf-8")
        except OSError:
            continue
        m = COVER_RE.search(text)
        if m:
            covers[m.group(1).strip()].append(md.stem)
    return dict(covers)


def collect_social_images() -> dict:
    """{image_url: [post_id...]}"""
    images = defaultdict(list)
    if not SOCIAL_INVENTORY.exists():
        return {}
    try:
        data = json.loads(SOCIAL_INVENTORY.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    for item in data.get("items", []):
        url = (item.get("image_url") or "").strip()
        if url:
            images[url].append(item.get("id") or "?")
    return dict(images)


def scan() -> dict:
    covers = collect_article_covers()
    social = collect_social_images()

    article_dup = {u: s for u, s in covers.items() if len(s) > 1}
    social_dup = {u: i for u, i in social.items() if len(i) > 1}

    # 内容级：同一 md5 出现在多个 URL
    article_by_hash = defaultdict(list)
    for url in covers:
        h = file_hash(url_to_local(url))
        if h:
            article_by_hash[h].append(url)
    content_dup = {
        h: urls for h, urls in article_by_hash.items() if len(urls) > 1
    }

    # 交叉：社媒图内容与博文图内容相同
    article_hashes = set(article_by_hash)
    cross = []
    for url in social:
        h = file_hash(url_to_local(url))
        if h and h in article_hashes:
            cross.append({"social": url, "article": article_by_hash[h][0]})

    return {
        "articles_total": sum(len(v) for v in covers.values()),
        "articles_unique": len(covers),
        "article_cover_duplicates": article_dup,
        "social_total": sum(len(v) for v in social.values()),
        "social_unique": len(social),
        "social_image_duplicates": social_dup,
        "content_level_duplicates": content_dup,
        "cross_source_duplicates": cross,
        "missing_files": [
            u for u in covers if not url_to_local(u).exists()
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Content image dedupe check")
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 when any duplicate is found")
    ap.add_argument("--json", metavar="PATH", help="write full report")
    args = ap.parse_args()

    report = scan()

    print("=== 内容配图去重检测 ===")
    print(f"博文 cover: {report['articles_total']} 条 / "
          f"{report['articles_unique']} 个唯一 URL")
    print(f"社媒配图: {report['social_total']} 条 / "
          f"{report['social_unique']} 个唯一 URL")

    problems = 0

    dup = report["article_cover_duplicates"]
    if dup:
        problems += len(dup)
        print(f"\n[FAIL] 博文 cover 重复 {len(dup)} 组：")
        for url, slugs in dup.items():
            print(f"  {url.split('/')[-1]}")
            for s in slugs:
                print(f"    - {s}")

    cdup = report["content_level_duplicates"]
    if cdup:
        problems += len(cdup)
        print(f"\n[FAIL] 内容级重复 {len(cdup)} 组（不同 URL 同一张图）：")
        for h, urls in cdup.items():
            print(f"  md5={h[:8]}")
            for u in urls:
                print(f"    - {u.split('/')[-1]}")

    sdup = report["social_image_duplicates"]
    if sdup:
        problems += len(sdup)
        print(f"\n[FAIL] 社媒配图重复 {len(sdup)} 组：")
        for url, ids in sdup.items():
            print(f"  {url.split('/')[-1]} -> {', '.join(ids)}")

    cross = report["cross_source_duplicates"]
    if cross:
        problems += len(cross)
        print(f"\n[FAIL] 社媒图与博文图内容相同 {len(cross)} 组：")
        for c in cross[:10]:
            print(f"  {c['social'].split('/')[-1]} == {c['article'].split('/')[-1]}")

    missing = report["missing_files"]
    if missing:
        problems += len(missing)
        print(f"\n[FAIL] cover 指向的文件不存在 {len(missing)} 个：")
        for u in missing[:10]:
            print(f"  {u}")

    if problems == 0:
        print("\n[PASS] 未发现配图重复")

    if args.json:
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n报告已写入 {args.json}")

    return 1 if (args.strict and problems) else 0


if __name__ == "__main__":
    sys.exit(main())
