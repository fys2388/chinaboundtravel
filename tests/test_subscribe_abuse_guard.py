#!/usr/bin/env python3
"""订阅接口防刷 + 搜索页 noindex + 搜索 KR 口径 的回归测试。

背景（2026-12-25）
------------------
三个独立问题，都是「数据看起来正常、实际不可信」：

1) /api/subscribe 无任何防护
   2026-12-16 起订阅量异常增长（8 天 18→55 人），而日报的真实访客只有
   3-13 人/天。12-24 当天 6 个订阅 vs 3 个真实访客 = 200% 转化率。
   根因：接口只校验邮箱格式，机器人可直接 POST 无限写 MailerLite，
   而订阅数还是 OKR 指标 —— 等于 KR 可以被外部刷满。

2) /search/ 被 Google 索引
   content/search.md 写的是 `robotsdisallow: true`，但 head.html 只认
   `robotsNoIndex` / `robots: noindex`，这个键从未被任何模板读取。
   GA4 实测 12-24 有 1 个真实会话从 Google 落到 /search/（4 次页浏览）。

3) 搜索 KR 用曝光
   曝光长期 100% 达标（7 天 2,364 次）但 CTR 只有 0.13%、organic search
   每天 1-2 个会话。指标衡量的是「Google 见过页面」，不是「有人要来」，
   无法驱动任何行动，只会在日报上制造假达标。
"""
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SUBSCRIBE = REPO / "functions" / "api" / "subscribe.js"
FORMS = [
    REPO / "layouts" / "partials" / "email-subscribe.html",
    REPO / "layouts" / "shortcodes" / "lead-magnet-cta.html",
]
HEAD = REPO / "layouts" / "partials" / "head.html"
SEARCH_MD = REPO / "content" / "search.md"


def _read(p):
    return p.read_text(encoding="utf-8")


class TestSubscribeAbuseGuard:
    """六道闸门：缺任何一道，机器人就能批量写库。"""

    def test_origin_enforced_server_side(self):
        """Origin/Referer 必须在服务端校验。

        CORS 响应头只是浏览器侧的礼貌约定，curl/fetch 直接 POST 完全无视它。
        """
        src = _read(SUBSCRIBE)
        assert "function isAllowedHost" in src
        assert "Forbidden origin" in src
        assert re.search(r"isAllowedHost\(hostOf\(reqOrigin\)\)", src), (
            "未在入口处调用 isAllowedHost 校验来源")

    def test_json_content_type_required(self):
        """只收 application/json —— 表单式/纯文本提交多为脚本。"""
        src = _read(SUBSCRIBE)
        assert "Unsupported content type" in src
        assert "ctype.includes('application/json')" in src

    def test_honeypot_gate_present(self):
        """蜜罐命中必须早于任何写库动作。

        注意要匹配 `await addMailerLiteSubscriber(` 这个调用点，而不是
        函数名本身 —— 函数定义在文件靠前处，用纯函数名会误判顺序。
        """
        src = _read(SUBSCRIBE)
        assert "body.hp" in src, "服务端未读取蜜罐字段"
        hp_pos = src.find("body.hp")
        ml_pos = src.find("await addMailerLiteSubscriber(")
        assert ml_pos > 0, "找不到写 MailerLite 的调用点"
        assert hp_pos < ml_pos, "蜜罐检查在写 MailerLite 之后，等于没防"

    def test_rate_limit_present(self):
        src = _read(SUBSCRIBE)
        assert "RATE_MAX" in src and "RATE_WINDOW_MS" in src
        assert "Too many requests" in src
        assert "CF-Connecting-IP" in src

    def test_turnstile_verification_present(self):
        """Turnstile 校验必须存在，且未配 secret 时优雅跳过。"""
        src = _read(SUBSCRIBE)
        assert "function verifyTurnstile" in src
        assert "challenges.cloudflare.com/turnstile/v0/siteverify" in src
        assert "TURNSTILE_SECRET" in src
        assert "Verification failed" in src

    def test_fake_domain_blocklist(self):
        """example.com 等保留域不可能有真实用户订阅。"""
        src = _read(SUBSCRIBE)
        assert "FAKE_DOMAIN_RE" in src
        assert "Disposable email not allowed" in src


class TestSubscribeFrontendHoneypot:
    def test_both_forms_have_hidden_hp_field(self):
        for p in FORMS:
            src = _read(p)
            assert 'name="hp"' in src, f"{p.name} 缺少蜜罐字段"
            # 必须真正对用户不可见（移出视口 + 不进 tab 序 + 对读屏隐藏）
            line = [l for l in src.splitlines() if 'name="hp"' in l][0]
            assert "left:-9999px" in line, f"{p.name} 蜜罐未移出视口，真人会看到"
            assert 'tabindex="-1"' in line, f"{p.name} 蜜罐会打断 Tab 顺序"
            assert 'aria-hidden="true"' in line, f"{p.name} 蜜罐会被读屏念出来"

    def test_both_forms_submit_hp(self):
        for p in FORMS:
            src = _read(p)
            assert "hp: (form.querySelector(" in src, (
                f"{p.name} 未把蜜罐值随请求提交，服务端闸门形同虚设")


class TestSearchPageNoIndex:
    @staticmethod
    def _front_matter_keys(path):
        """取 front matter 里的顶层键名（跳过 # 注释行）。"""
        text = _read(path)
        m = re.match(r"^---\n(.*?)\n---", text, re.S)
        assert m, f"{path.name} 没有 front matter"
        keys = []
        for line in m.group(1).splitlines():
            if line.startswith("#") or not line.strip():
                continue
            km = re.match(r"^([A-Za-z_][\w-]*)\s*:", line)
            if km:
                keys.append(km.group(1))
        return keys

    def test_search_uses_supported_param(self):
        """必须用 head.html 认识的键，否则又是一次死参数。

        只看 front matter 的键名，不看注释 —— 文件里的修复说明会提到
        旧的 `robotsdisallow`，那是文档不是配置。
        """
        keys = self._front_matter_keys(SEARCH_MD)
        assert "robotsNoIndex" in keys, f"search.md 未设置 robotsNoIndex（实际键: {keys}）"
        assert "robotsdisallow" not in keys, (
            "search.md 仍在用 robotsdisallow —— 模板不认这个键，等于没设")

    def test_head_supports_robots_noindex(self):
        src = _read(HEAD)
        assert ".Params.robotsNoIndex" in src
        # 防止有人把文档注释删掉后又踩同一个坑
        assert "robotsNoIndex: true" in src, "head.html 缺少参数名说明注释"

    def test_only_supported_params_used_in_content(self):
        """全站内容不得出现模板不认的 robots 键。"""
        bad = []
        for p in (REPO / "content").rglob("*.md"):
            for i, line in enumerate(_read(p).splitlines(), 1):
                if re.match(r"^robotsdisallow\s*:", line):
                    bad.append(f"{p.relative_to(REPO)}:{i}")
        assert not bad, f"发现死参数 robotsdisallow: {bad}"


class TestSearchKrIsClicks:
    """搜索 KR 必须是点击，不是曝光。"""

    @staticmethod
    def _cfg():
        return json.loads(_read(REPO / "config" / "okr.json"))

    def test_q4_and_annual_use_clicks(self):
        cfg = self._cfg()
        q4 = [q for q in cfg["quarters"] if q["q"] == 4][0]
        for label, krs in (("Q4", q4["krs"]), ("annual", cfg["annual"]["krs"])):
            gsc = [k for k in krs if k["id"] == "gsc"][0]
            assert gsc["source"] == "gsc_clicks", f"{label} 搜索 KR 仍用曝光"
            assert gsc["name"] == "月搜索点击", label
            assert gsc["target"] > 0

    def test_okr_utils_registers_gsc_clicks(self):
        src = _read(REPO / "scripts" / "okr_utils.py")
        assert '"gsc_clicks": ["gsc_clicks"]' in src, (
            "KR_ALIASES 未注册 gsc_clicks，KR 会永远显示不可用")
        assert '"gsc_clicks": 7' in src, (
            "未把 gsc_clicks 登记为 7 天窗口型，日目标会被窗口跨度撑大")

    def test_clicks_kr_renders_and_is_not_fake_green(self):
        """真实数据下必须能算出来，且低 CTR 时不得标 ✅。"""
        okr_utils = pytest.importorskip("okr_utils")
        data = {
            "visitors": 16, "engaged_visitors": 3, "new_posts": 0,
            "total_posts": 67, "gsc_impressions": 2364, "gsc_clicks": 3,
            "tp_revenue": 0, "ml_total_subscribers": 55, "ml_new_subscribers": 6,
        }
        rows = okr_utils.build_okr_progress(data, "daily")
        gsc = [r for r in rows if "搜索" in r["name"]]
        assert gsc, "找不到搜索 KR 行"
        r = gsc[0]
        assert r.get("available"), "gsc_clicks 未接通，KR 不可用"
        assert r["icon"] != "✅", "点击量远低于目标却标 ✅ —— 假达标回来了"
