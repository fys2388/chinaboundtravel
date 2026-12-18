#!/usr/bin/env python3
"""内链缺口检测与修复（internal_link_gap）。

背景（2026-12-18）
------------------
站点排名卡在 21 名，原计划靠「加内链」推动，但实测发现三个低排名页的入链
总数分别是 57 / 55 / 45 条，看起来已经饱和。进一步拆解才看到真正的问题：
**这些链接绝大多数在页尾 "Related Reading" 模板块里**，Google 对模板尾部
链接块的权重折算很低，真正算数的是正文内的上下文链接。

    chinese-food-delivery   pos13.6  正文 6 条 / 尾部 60 条  （正文 9%）
    china-high-speed-rail   pos21.1  正文 29 条 / 尾部 41 条 （正文 41%）
    144-hour-visa           pos35.9  正文 45 条 / 尾部 35 条 （正文 56%）
    free-itinerary          pos10.7  正文 1 条 / 尾部 0 条   （仅 1 条）

所以「内链缺口」不等于「没有链接」，而是「正文上下文链接不足」。本模块只做
这一件事：在**主题相关**的页面正文里补一条自然的内链，且幂等、可审计。

不做什么
--------
- 不动 title/meta（GROWTH05-CTR-001 退役后政策页 title 冻结）
- 不动正文已有段落，只在 Related Reading 之前插入独立段落
- 不碰 frozen 列表里的页面（政策页表述有准确性风险）
- 不重复插入（幂等），同一源页对同一目标只补一次
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
POSTS_DIR = BASE_DIR / "content" / "posts"
CONTENT_DIR = BASE_DIR / "content"
GSC_FILE = BASE_DIR / "reports" / "real_data" / "gsc_real_data.json"
SITE = "https://www.chinaboundtravel.com"

# 正文链接判定：Related Reading 之前的都算正文
RELATED_RE = re.compile(r"^##\s*Related", re.M | re.I)
LINK_RE = re.compile(r"\]\(([^)]+)\)")

# 政策/合规敏感页：改内容有表述风险，内链优化一律跳过
FROZEN_SLUGS = ("144-hour-visa-free-transit-guide",)

# 正文链接 < 该阈值且曝光 >= MIN_IMPRESSIONS 才算缺口
MIN_BODY_LINKS = 8          # 全站正文入链目标
MAX_INSERT_PER_RUN = 5      # 单轮为单目标最多补的源页数
MIN_IMPRESSIONS = 100


def _front_matter(text: str) -> str:
    m = re.match(r"^(\+\+\+|---)\n(.*?)\n\1", text, re.S)
    return m.group(2) if m else ""


def _fm_value(fm: str, key: str) -> str:
    m = re.search(r"^" + re.escape(key) + r"\s*[=:]\s*(.+)$", fm, re.M)
    if not m:
        return ""
    return m.group(1).strip().strip('"\'')


def _fm_list(fm: str, key: str) -> List[str]:
    """取数组/列表字段，三种写法都要认。

    站内 front matter 混用了多种格式，只认其中一种会静默返回空列表，
    导致「分类匹配」整条链路失效（2026-12-18 实测：目标页 categories 与 tags
    都解析成空，find_sources 找不到任何源页）：
        TOML         categories = ["a", "b"]
        YAML 内联     categories: ["a", "b"]
        YAML 块状     categories:\n  - a\n  - b
    """
    k = re.escape(key)
    # 1) TOML 数组 / 2) YAML 内联数组（两者都是 key [=:] [ ... ]）
    m = re.search(r"^" + k + r"\s*[=:]\s*\[(.*?)\]", fm, re.S | re.M)
    if m:
        return [x.strip().strip('"\'') for x in re.findall(r'"([^"]+)"|\'([^\']+)\'', m.group(1))
                for x in x if x]
    # 3) YAML 块状列表
    m = re.search(r"^" + k + r":\s*\n((?:\s+-\s*\S+\s*\n)+)", fm, re.M)
    if m:
        return [x.strip().strip('"\'') for x in re.findall(r"-\s*(\S+)", m.group(1)) if x.strip()]
    # 4) 单个字符串
    v = _fm_value(fm, key)
    return [v.strip('"\'')] if v else []


def _slug(text: str, fallback: str) -> str:
    fm = _front_matter(text)
    s = _fm_value(fm, "slug")
    if s:
        return s.rstrip("/")
    return re.sub(r"^\d{4}-\d{2}-\d{2}-", "", fallback)


def body_links(text: str) -> List[str]:
    """正文内（Related Reading 之前）的内部链接目标。"""
    m = RELATED_RE.search(text)
    body = text[: m.start()] if m else text
    return [u for u in LINK_RE.findall(body) if "/posts/" in u or u.startswith("/")]


def load_posts() -> Dict[str, dict]:
    """slug -> {path, text, title, categories, tags}"""
    out = {}
    for p in sorted(list(POSTS_DIR.glob("*.md")) + list(CONTENT_DIR.glob("*.md"))):
        try:
            t = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        fm = _front_matter(t)
        slug = _slug(t, p.stem)
        out[slug] = {
            "path": p,
            "text": t,
            "title": _fm_value(fm, "title"),
            "categories": _fm_list(fm, "categories") or _fm_list(fm, "category"),
            "tags": _fm_list(fm, "tags"),
        }
    return out


def load_gsc_pages() -> Dict[str, dict]:
    """slug -> {impressions, position, clicks}"""
    try:
        d = json.loads(GSC_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for r in d.get("top_pages") or []:
        page = str(r.get("page") or "")
        m = re.search(r"/posts/([^/?#]+)/?$", page) or re.search(r"/([^/?#]+)/?$", page)
        if not m:
            continue
        out[m.group(1)] = {
            "impressions": int(r.get("impressions") or 0),
            "position": float(r.get("position") or 0),
            "clicks": int(r.get("clicks") or 0),
        }
    return out


def inbound_body_map(posts: Dict[str, dict]) -> Dict[str, List[str]]:
    """slug -> 在正文里链到它的源页 slug 列表。

    2026-12-18 两处纠正：
    1) 最初版本把「目标页自己的出链数」当缺口指标，那是错的——入链（别人链我）
       才影响排名。第一版据此误判，两轮往 12 个文件塞了重复链接，已回退。
    2) 匹配不能只认 /posts/{slug}/：content/ 根目录的页面（free-itinerary）真实
       URL 没有 /posts/ 前缀，只按前缀匹配会把这些入链全漏掉，导致缺口永远补不满。
       改为先用每页的 canonicalURL 建 path -> slug 索引，再匹配。
    """
    path_to_slug: Dict[str, str] = {}
    for slug, info in posts.items():
        path_to_slug[post_url(info, slug).rstrip("/")] = slug
        path_to_slug[f"/posts/{slug}"] = slug

    rev: Dict[str, List[str]] = {}
    for slug, info in posts.items():
        for u in body_links(info["text"]):
            key = u.split("?")[0].split("#")[0].rstrip("/")
            tgt = path_to_slug.get(key)
            if not tgt:
                m = re.search(r"/([^/?#]+)$", key)
                tgt = m.group(1) if m else None
            if tgt and tgt != slug:
                rev.setdefault(tgt, []).append(slug)
    return rev


def detect_gaps() -> List[dict]:
    """返回正文入链不足、且值得优化的页面。

    判据：GSC 曝光 >= MIN_IMPRESSIONS 且 全站正文入链 < MIN_BODY_LINKS。
    排除两类噪音：本来没流量的页（补了也没人看）、入链已充足的页
    （再堆只是过度优化，Google 会打折）。
    """
    posts = load_posts()
    gsc = load_gsc_pages()
    inbound = inbound_body_map(posts)
    gaps = []
    for slug, info in posts.items():
        if slug in FROZEN_SLUGS:
            continue
        stat = gsc.get(slug)
        if not stat or stat["impressions"] < MIN_IMPRESSIONS:
            continue
        srcs = inbound.get(slug, [])
        if len(srcs) >= MIN_BODY_LINKS:
            continue
        gaps.append({
            "slug": slug,
            "title": info["title"],
            "inbound": len(srcs),
            "body_links": len(srcs),
            "impressions": stat["impressions"],
            "position": stat["position"],
            "categories": info["categories"],
            "tags": info["tags"],
            "description": _fm_value(_front_matter(info["text"]), "description"),
            "url": post_url(info, slug),
        })
    gaps.sort(key=lambda g: (-g["impressions"], g["inbound"]))
    return gaps


def find_sources(target: dict, posts: Dict[str, dict], limit: int = 3) -> List[str]:
    """挑主题相关、且尚未链向目标的源页。

    相关性优先看 categories 交集（同栏目 = 主题最近），其次 tags 交集。
    源页自身要有一定体量（正文 >= 800 词），避免往薄页塞链接。
    """
    tgt = target["slug"]
    tcats = {c.lower() for c in target["categories"]}
    ttabs = {t.lower() for t in target["tags"]}

    # 分类稀有度加权：cities(23 篇) / travel(10 篇) 这类泛分类几乎等于「任何页」，
    # 拿它当相关性依据会挑出 hangzhou 茶文化 -> 外卖指南 这种弱关联。按出现
    # 频次反比加权，food/payment/visa 这类 5-9 篇的垂直分类才算真信号。
    freq: Dict[str, int] = {}
    for info in posts.values():
        for c in {x.lower() for x in info["categories"]}:
            freq[c] = freq.get(c, 0) + 1
    n_posts = max(1, len(posts))

    def _cat_weight(cat: str) -> float:
        f = freq.get(cat, 1)
        return 0.0 if f / n_posts > 0.30 else 1.0 / f

    scored = []
    for slug, info in posts.items():
        if slug == tgt or slug in FROZEN_SLUGS:
            continue
        text = info["text"]
        if len(text.split()) < 800:
            continue
        # 幂等只看正文：页尾 Related Reading 里已有该链接不算数——那正是
        # 本模块要解决的问题（模板尾部链接权重低，需要在正文补一条上下文链接）。
        # 正文若已有则跳过，避免同页重复插入。
        if any(tgt in u for u in body_links(text)):
            continue
        c_score = sum(_cat_weight(c) for c in tcats & {c.lower() for c in info["categories"]})
        t_overlap = len(ttabs & {t.lower() for t in info["tags"]})
        # 泛分类被压到 0，必须靠 tag 重叠兜底；两者皆空则视为不相关
        if c_score == 0 and t_overlap == 0:
            continue
        scored.append((round(c_score * 10) + t_overlap * 2, slug))
    scored.sort(reverse=True)
    return [s for _, s in scored[:limit]]


def _short_desc(desc: str, limit: int = 120) -> str:
    """把 front matter description 压成一句可读的引导语。

    优先在第一个冒号/句号处断开（那是编辑写的摘要主旨），否则按词边界截断，
    保证插入句读起来是「这条链接讲什么」，而不是半截话。
    """
    d = " ".join((desc or "").split())
    if not d:
        return ""
    for sep in (": ", ". "):
        i = d.find(sep)
        if 40 <= i <= limit:
            return d[:i].rstrip(" :.")
    if len(d) <= limit:
        return d.rstrip(".")
    cut = d[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.") + "…"


def post_url(info: dict, slug: str) -> str:
    """取页面真实 URL。

    2026-12-18：不能一律拼 /posts/{slug}/——content/ 根目录下的页面（如
    free-itinerary）URL 没有 /posts/ 前缀，硬拼会生成 8 条 404 内链。
    以 front matter 的 canonicalURL 为准，缺失时才回退到 /posts/{slug}/。
    """
    fm = _front_matter(info.get("text") or "")
    canon = _fm_value(fm, "canonicalURL")
    m = re.search(r"https?://[^/]+(/.*)$", canon) if canon else None
    if m:
        path = m.group(1)
        return path if path.endswith("/") else path + "/"
    return f"/posts/{slug}/"


def build_sentence(target: dict) -> str:
    """生成插入正文的引导句。

    2026-12-18 取舍说明：原打算用「If you want to..., our [X] covers...」这类
    上下文句，但自动生成的衔接语和上一段内容并无真实关系，读起来像硬塞。改成
    显式的 **Related:** 指引 + 目标页自己的 description，语义诚实（就是在说
    「这条链接讲这个」），且描述来自编辑原文而非机器编造。
    """
    url = target.get("url") or f"/posts/{target['slug']}/"
    title = (target.get("title") or target["slug"]).replace("&", "and").rstrip(".")
    short = _short_desc(target.get("description") or "")
    tail = f" — {short}" if short else ""
    return f"**Related:** [{title}]({url}){tail}"


def insert_link(source_path: Path, target: dict, dry_run: bool = False) -> Optional[str]:
    """在源页正文末尾（Related Reading 之前）插入一条上下文内链。

    返回插入的句子；已存在或无法定位时返回 None。只在正文段落层面追加，
    不改写任何已有句子——这样即使模板措辞不完美，也不会破坏原文逻辑。
    """
    text = source_path.read_text(encoding="utf-8")
    slug = target["slug"]
    # 幂等只看正文：页尾 Related Reading 里已有该链接正是要补正文的理由。
    # 2026-12-18：这里原用全文正则，导致 55 个候选源页全被拒（它们页尾都有链），
    # 与 find_sources 的判定不一致，修复后两边统一为 body_links。
    if any(slug in u for u in body_links(text)):
        return None

    sentence = build_sentence(target)

    m = RELATED_RE.search(text)
    if m:
        head, tail = text[: m.start()], text[m.start():]
        # 插在 Related Reading 之前，空一行隔开
        new = head.rstrip() + "\n\n" + sentence + "\n\n" + tail
    else:
        new = text.rstrip() + "\n\n" + sentence + "\n"

    if not dry_run:
        source_path.write_text(new, encoding="utf-8")
    return sentence


def fix_gaps(dry_run: bool = False) -> List[dict]:
    """对每个缺口补内链，单轮尽量收敛到阈值。

    每轮为单个目标最多补 MAX_INSERT_PER_RUN 条，避免一次改动过大；
    补完后该目标入链达到 MIN_BODY_LINKS 就从下一轮的 detect_gaps 里消失。
    """
    posts = load_posts()
    results = []
    for gap in detect_gaps():
        need = max(0, MIN_BODY_LINKS - gap["inbound"])
        if need == 0:
            continue
        sources = find_sources(gap, posts, limit=min(need, MAX_INSERT_PER_RUN))
        inserted = []
        for slug in sources:
            info = posts.get(slug)
            if not info:
                continue
            try:
                sent = insert_link(info["path"], gap, dry_run=dry_run)
            except OSError as e:
                results.append({**gap, "sources": sources, "error": str(e)})
                break
            if sent:
                inserted.append({"source": slug, "sentence": sent})
        results.append({**gap, "need": need, "sources": sources, "inserted": inserted})
    return results


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="内链缺口检测与修复")
    ap.add_argument("--detect", action="store_true", help="只检测，不改文件")
    ap.add_argument("--fix", action="store_true", help="执行修复")
    ap.add_argument("--dry-run", action="store_true", help="演练，不写盘")
    args = ap.parse_args()

    if args.detect:
        gaps = detect_gaps()
        print(f"内链缺口 {len(gaps)} 个：")
        for g in gaps:
            print(f"  {g['slug'][:50]:52} 正文入链{g['inbound']:>2}条 "
                  f"曝光{g['impressions']:>4} 排名{g['position']:>5}")
        return 0

    if args.fix:
        out = fix_gaps(dry_run=args.dry_run)
        n = sum(len(r.get("inserted") or []) for r in out)
        for r in out:
            print(f"\n{r['slug']} (正文入链 {r['inbound']} -> 目标 {MIN_BODY_LINKS}, "
                  f"曝光 {r['impressions']})")
            if not r.get("sources"):
                print("  无合适源页（主题不相关或已有链接）")
            for it in r.get("inserted") or []:
                print(f"  + {it['source']}")
                print(f"    {it['sentence'][:100]}")
        print(f"\n{'[dry-run] ' if args.dry_run else ''}共插入 {n} 条内链")
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
