"""V6-2: redirect chain audit.

Ensures the Cloudflare _redirects file has:
  - zero redirect chains (301 -> 301 -> 200)
  - zero loops
  - finals that are not themselves redirect sources
"""
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from check_redirect_chains import audit, find_chains, load_rules


def test_no_redirect_chains():
    rules = load_rules(REPO_ROOT / "static" / "_redirects")
    assert find_chains(rules) == []


def test_no_loops():
    result = audit(path=REPO_ROOT / "static" / "_redirects", verbose=False)
    assert not [p for p in result["problems"] if p[0] == "loop"]


def test_finals_are_not_redirect_sources():
    rules = load_rules(REPO_ROOT / "static" / "_redirects")
    codes = {"301", "302", "303", "307", "308"}
    src_map = {src for src, _, code in rules if "*" not in src and code.rstrip("!") in codes}
    chains = find_chains(rules)
    assert chains == []
    for src, tgt, code in rules:
        if "*" in src or code.rstrip("!") not in codes:
            continue
        assert tgt not in src_map, "redirect target is itself a redirect source: %s -> %s" % (src, tgt)


# Cloudflare Pages 实测只应用 _redirects 的前 101 条有效规则，第 102 条起静默丢弃。
# 证据：2026-12-23 逐条实测线上 108 条规则，#101 返回 301、#102 起全部 404；
# 清过 Cloudflare 缓存仍如此，且这些路径在 public/ 下无同名文件（排除静态资源遮蔽）。
# 后果：排在 102-108 位的 6 条旧 slug 301 长期不生效，23 条已发布社媒帖子的
# 引流链接点进去 404。故加此护栏，超出即失败。
CLOUDFLARE_STATIC_RULE_LIMIT = 101


def test_rule_count_within_cloudflare_limit():
    rules = load_rules(REPO_ROOT / "static" / "_redirects")
    assert len(rules) <= CLOUDFLARE_STATIC_RULE_LIMIT, (
        "_redirects 有 %d 条有效规则，超过 Cloudflare 生效上限 %d。"
        "第 %d 条起会被静默丢弃（线上返回 404，且不会有任何报错）。"
        "新增路径请改用 static/<slug>/index.html 跳转页承接，"
        "或先删掉低价值旧规则再腾位。"
        % (len(rules), CLOUDFLARE_STATIC_RULE_LIMIT, CLOUDFLARE_STATIC_RULE_LIMIT + 1)
    )


def test_static_redirect_stub_pages_are_consistent():
    """static/<slug>/index.html 跳转页：canonical 与 meta refresh 必须指向同一 URL。

    这些页面用于承接 _redirects 配额之外的旧路径（见文件顶部注释）。
    若两者不一致，搜索引擎与浏览器会走向不同目标，等于隐形断链。
    """
    import re

    stub_root = REPO_ROOT / "static"
    refresh_re = re.compile(r'content="0;\s*url=([^"]+)"', re.IGNORECASE)
    canonical_re = re.compile(r'rel="canonical"\s+href="([^"]+)"', re.IGNORECASE)

    checked = 0
    for page in stub_root.glob("*/index.html"):
        html = page.read_text(encoding="utf-8", errors="replace")
        if "http-equiv=\"refresh\"" not in html.replace("'", '"'):
            continue
        refresh = refresh_re.search(html)
        canonical = canonical_re.search(html)
        rel = page.relative_to(REPO_ROOT)
        assert refresh, "%s 含 meta refresh 但解析不出目标 URL" % rel
        assert canonical, "%s 缺 <link rel=canonical>" % rel
        assert refresh.group(1) == canonical.group(1), (
            "%s 的 canonical(%s) 与 meta refresh 目标(%s) 不一致"
            % (rel, canonical.group(1), refresh.group(1))
        )
        # 目标可以是站内相对路径（如既有的 /cities/）或站内绝对 URL，
        # 但不能指到站外域名，否则等于把社媒流量送给别人。
        target = refresh.group(1)
        assert target.startswith("/") or target.startswith("https://www.chinaboundtravel.com/"), (
            "%s 的跳转目标既不是站内路径也不是站内绝对 URL：%s" % (rel, target)
        )
        checked += 1

    assert checked > 0, "未找到任何 static 跳转页，测试可能失效"
