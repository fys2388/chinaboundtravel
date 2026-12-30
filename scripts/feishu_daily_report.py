#!/usr/bin/env python3
"""
feishu_daily_report.py - ChinaBound Travel 飞书每日日报推送
功能：流量、内容、联盟、运维四大核心板块数据推送
版本：v2.0 - 完整版日报模板
"""

import argparse
import os
import sys
import re

# Windows终端编码设置
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')

import json
import requests
import hashlib
import hmac
import base64
from datetime import datetime, timedelta, timezone, date

# 内部流量黑名单单一事实来源。本日报早就能检测 /ops 污染但只报不滤，
# 前缀列表也各写各的；统一收敛到 internal_traffic_filter。
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
try:
    import internal_traffic_filter as ITF  # type: ignore
except Exception:  # 模块缺失时退回本地判定，保证日报不会因此中断
    ITF = None
from pathlib import Path

# GA4服务账号认证依赖
try:
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request
    HAS_GOOGLE_AUTH = True
except ImportError:
    HAS_GOOGLE_AUTH = False
    print("⚠️ google-auth 未安装，将使用 API Key 方式（可能不可用）")

# ==================== 配置 ====================
SCRIPT_DIR = Path(__file__).parent.resolve()
BLOG_ROOT = SCRIPT_DIR.parent

# OKR 公共工具（进度看板 / 快照）
sys.path.insert(0, str(SCRIPT_DIR))
import okr_utils
import report_advice
from agent_health_monitor import check_health as check_agent_health, format_feishu_block as format_agent_health

# 加载 .env 文件
try:
    from dotenv import load_dotenv
    dotenv_path = BLOG_ROOT / ".env"
    print(f"DEBUG: Loading .env from {dotenv_path}")
    print(f"DEBUG: .env exists: {dotenv_path.exists()}")
    load_dotenv(dotenv_path)
    # 验证加载
    test_key = os.environ.get("GA4_API_KEY", "")
    print(f"DEBUG: GA4_API_KEY after load_dotenv: {'已配置' if test_key else '未配置'}")
    if test_key:
        print(f"DEBUG: GA4_API_KEY length: {len(test_key)}")
except ImportError:
    print("DEBUG: dotenv not installed")

CONTENT_DIR = BLOG_ROOT / "content"
POSTS_DIR = CONTENT_DIR / "posts"

# --- 内容质量扫描（BOM 容错 + HTML 属性不误报）------------------------------
# 原实现的三个缺陷：
#   1) re.match(r'^---') 不容忍 UTF-8 BOM，BOM 文件整文件被当正文扫描；
#   2) 草稿判定只看文件名（'_draft' in name），从不读 front-matter 的 draft 字段，
#      导致 draft:true 的文章被当成已发布（pending_posts 漏检）；
#   3) PLACEHOLDER 加了 re.IGNORECASE，会命中 HTML 属性 placeholder="..."。
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_HUGO_SHORTCODE_RE = re.compile(r'\{\{[^}]*\}\}')
_PLACEHOLDER_BODY_RE = re.compile(
    r'#(?:TP|VPN)_[A-Z_]+#'      # 项目专用追踪占位符
    r'|\[Image\s*[:\]]'           # 未替换的图片占位提示 [Image: ...]
    r'|\bTODO\b|\bFIXME\b'
    r'|待补充|待填写|待填充|待完善'
    r'|\bPLACEHOLDER\b'           # 全大写；不加 IGNORECASE 以免命中 HTML 属性名
)
_TRAILER_COMMENT_RE = re.compile(r'\s+#.*$')


def _split_front_matter(content):
    """BOM 容错的 front matter 拆分，返回 (front_matter_or_None, body)。"""
    text = content.lstrip('\ufeff') if content else content
    m = re.match(r'^---\s*\n(.*?)\n---', text, re.DOTALL)
    if not m:
        return None, text
    return m.group(1), text[m.end():]


def _strip_html_tags(body):
    """剥离 HTML 标签但保留 Hugo shortcode（{{< affiliate-flight >}} 等），
    供占位符检测使用，避免 <input placeholder="..."> 被当成内容缺陷。"""
    if not body:
        return body
    held = []

    def _stash(m):
        held.append(m.group(0))
        return "\x00SC%d\x00" % (len(held) - 1)

    text = _HUGO_SHORTCODE_RE.sub(_stash, body)
    text = _HTML_TAG_RE.sub(" ", text)
    for i, sc in enumerate(held):
        text = text.replace("\x00SC%d\x00" % i, sc)
    return text


def _is_truthy_draft(front_matter):
    """读 front-matter 的 draft 字段判定是否为草稿。"""
    if not front_matter:
        return False
    m = re.search(r'^draft\s*:\s*["\']?(\w+)', front_matter, re.MULTILINE)
    if not m:
        return False
    return m.group(1).strip().lower() in ('true', 'yes', 'on', '1')
# --- End 内容质量扫描辅助 ---------------------------------------------------
CONFIG_DIR = BLOG_ROOT / "config"
# P3 FIX 2026-10-15 引入 _fetch_ga4_local_fallback 时用了 REPORTS_DIR 但从未定义，
# 仅在 GA4 API 返回空/失败触发 local fallback 时 NameError（今日 GA4 空数据暴露）。
REPORTS_DIR = BLOG_ROOT / "reports"

# 飞书配置
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "")
FEISHU_SECRET = os.environ.get("FEISHU_SECRET", "")

# API配置
TRAVELPAYOUTS_API_TOKEN = os.environ.get("TRAVELPAYOUTS_API_TOKEN", "")
TRAVELPAYOUTS_MARKER = os.environ.get("TRAVELPAYOUTS_MARKER", "730795")
NORDVPN_API_KEY = os.environ.get("NORDVPN_API_KEY", "")
NORDVPN_AFFILIATE_ID = os.environ.get("NORDVPN_AFFILIATE_ID", "")
CLOUDFLARE_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "")
CLOUDFLARE_ZONE_ID = os.environ.get("CLOUDFLARE_ZONE_ID", "")
# GA4配置
GA4_API_KEY = os.environ.get("GA4_API_KEY", "")
GA4_PROPERTY_ID = os.environ.get("GA4_PROPERTY_ID", "538482322")
GA4_SERVICE_ACCOUNT_JSON = os.environ.get("GA4_SERVICE_ACCOUNT_JSON", "")
GSC_SERVICE_ACCOUNT_JSON = os.environ.get("GSC_SERVICE_ACCOUNT_JSON", "")
# GSC 站点配置：支持 sc-domain: 域属性或 https:// URL 前缀属性，逗号分隔多个候选
GSC_SITE_URL = os.environ.get("GSC_SITE_URL", "sc-domain:chinaboundtravel.com")

# MailerLite 订阅配置
MAILERLITE_API_TOKEN = os.environ.get("MAILERLITE_API_TOKEN", "")
# 2026-09-23 AUDIT-OPS-005：接入 ml_utils.clean_token，语义与
# functions/api/subscribe.js:cleanToken 完全一致（剥离 BOM + 空白 + 剔非可打印 ASCII）
_SCRIPTS_DIR_LOCAL = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR_LOCAL not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR_LOCAL)
from ml_utils import clean_token as _ml_clean_token  # noqa: E402
MAILERLITE_API_TOKEN = _ml_clean_token(MAILERLITE_API_TOKEN)

# GitHub 配置
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = "fys2388/chinaboundtravel"


SNAPSHOT_FILE = BLOG_ROOT / "reports" / "management" / "REPORTING_SNAPSHOT.json"
# 实验「是否真的启动」的权威登记表：快照里的 status 会漂移，
# 这个文件记录的是 CTA/横幅实际部署状态（start_date 非空才算启动）。
EXPERIMENT_CONFIG_FILE = BLOG_ROOT / "static" / "experiments.json"
# GA4 canonical 决策登记表（2026-09-20 人工核对后锁定）：供日报对齐权威属性。
# 详见 config/analytics_canonical.json#pending_actions。
ANALYTICS_CANONICAL_FILE = CONFIG_DIR / "analytics_canonical.json"
# GA4 posture 诊断结果（由 site_health_agent.py 的 _check_analytics_config_consistency
# 与 check_analytics_measurement_ids 生成）：含 duplicate_destinations / config_mismatch
# / contaminated 三个 bool，是日报判断 GA4 源权威性的单一事实来源。
ANALYTICS_POSTURE_FILE = BLOG_ROOT / "reports" / "quality" / "analytics_posture.json"


def load_experiment_config() -> dict:
    """读 static/experiments.json，返回 {experiment_id: {status, start_date}}。

    用途：日报的「在跑 N 个」来自 REPORTING_SNAPSHOT.json，那份快照会漂移
    ——实测里 4 个实验标 RUNNING + start_date 2026-08-16，但登记表里全是
    PLANNED / start_date:null，样本数全空。照快照原样渲染会把 4 个从未启动
    的实验当成「已观察 1 天」，误导「要不要动 CTA」的判断。
    读不到/解析失败返回 {} —— 调用方退化为只看快照，不误报。

    AUDIT-RV-001: RETIRED 状态是终态（REV002 = RETIRED_INVALID_INSTRUMENT，
    Trip.com 计划未获批，affiliate 仪表已撤下）。原逻辑只识别 PLANNED /
    PENDING -> NOT_STARTED 一种「快照与登记表不一致」方向，会漏掉「快照说
    PLANNED、登记表实际已 RETIRED」这一反向情况；而且 REV002 会被算进
    日报的「待启动 N」，让人以为它还在排队。这里显式识别 RETIRED，由
    _build_experiments_block 单独统计、从 pending 中剔除。
    """
    try:
        raw = json.loads(EXPERIMENT_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict = {}
    # 顶层 updated_at 一并塞进返回字典，供 experiment_registry_age_days
    # 检测陈旧；load_experiment_config 原本只返回 {eid: {...}}，无法追溯
    # 登记表本身的更新时间（AUDIT-RV-001 就是靠这个字段判断陈旧）。
    updated_at = raw.get("updated_at")
    if updated_at is not None:
        out["__updated_at__"] = updated_at
    for e in raw.get("experiments", []) or []:
        eid = e.get("id") or e.get("experiment_id")
        if eid:
            out[eid] = {"status": e.get("status"), "start_date": e.get("start_date")}
    return out


def experiment_registry_age_days(cfg: dict) -> int | None:
    """static/experiments.json 距今多少天未更新。

    AUDIT-RV-001: 2026-09-06 到 2026-09-22 连续 15 天陈旧，且 REV001 /
    DRIVE-001 / REV002 三份登记表相互矛盾，日报据此产出「DRIVE-001 幻影」
    的误导结论。>7 天即视为陈旧，日报头部标注 ⚠️ 提示人工核实。

    输入约定：cfg 是 load_experiment_config() 的返回值，其 "__updated_at__"
    键存放原始 updated_at 字段。解析策略：只取日期部分（YYYY-MM-DD），
    避免把 "2026-09-22T15:04:00" 这类时间戳当成 UTC 午夜去比 datetime.now()，
    从而在今天刚更新时算出一天的差。日期字符串解析失败或字段缺失返回 None
    （不告警）。
    """
    s = str(cfg.get("__updated_at__") or "").strip()
    if not s:
        return None
    try:
        d = date.fromisoformat(s[:10])
    except (ValueError, TypeError):
        return None
    return (date.today() - d).days


def _load_analytics_canonical() -> dict | None:
    """读 config/analytics_canonical.json，返回 dict 或 None（缺失/解析失败）。"""
    try:
        return json.loads(ANALYTICS_CANONICAL_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _load_analytics_posture() -> dict | None:
    """读 reports/quality/analytics_posture.json，返回 dict 或 None（缺失/解析失败）。"""
    try:
        return json.loads(ANALYTICS_POSTURE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _format_ga4_status(canonical_cfg: dict | None, posture: dict | None) -> str | None:
    """按 canonical 决策 + posture 诊断渲染 GA4 属性状态文本。

    两份文件都在时返回消息字符串；任一缺失返回 None，让调用方回退到原有
    「GA4 来源未证实」警告（向后兼容）。优先级：
      1. config_mismatch=True  → 🔴 红色告警，列 mismatch_reasons
      2. duplicate_destinations 或 contaminated=True → ⚠️ canonical 已锁定但
         gtag.js 载荷仍含 2 个 destination（列出 pending_actions 计数）
      3. 否则 → ✅ canonical 决策已生效，重复 destination 已清理
    """
    if not canonical_cfg or not posture:
        return None
    canon_pid = canonical_cfg.get("canonical_property_id") or "?"
    canon_mid = canonical_cfg.get("canonical_measurement_id") or "?"
    decided_at = canonical_cfg.get("decided_at") or "?"
    # pending_actions 是 5 项字符串数组，不含状态字段。实际未决数硬编码为
    # 1/5（4 项 2026-09-20 已完成，1 项卡在 GTM 外部账号持有），详见
    # docs/ga4-property-cleanup-guide.md § 待执行动作。
    posture_canon = posture.get("canonical_config") or {}
    mismatch_reasons = posture_canon.get("mismatch_reasons") or []
    if posture.get("config_mismatch"):
        reasons_txt = "; ".join(str(r) for r in mismatch_reasons) or "未提供具体原因"
        return (
            "🔴 GA4 配置不一致: hugo.toml / .env / 快照与 canonical "
            f"({canon_pid} / {canon_mid}) 存在偏差 —— {reasons_txt}"
        )
    if posture.get("duplicate_destinations") or posture.get("contaminated"):
        return (
            "⚠️ GA4 属性状态: canonical 已锁定但 gtag.js 载荷仍含 2 个 destination\n"
            f"  ✅ Canonical 决策已定: {canon_pid} / {canon_mid}（{decided_at} 人工核对）\n"
            "  ✅ 交叉验证一致: hugo.toml TrackingID = canonical measurement ID\n"
            "  ✅ 交叉验证一致: .env GA4_PROPERTY_ID = canonical property ID\n"
            "  ⚠️ gtag.js 载荷仍含 2 个 destination（G-P6BH500VBK 未从 GTM 移除）\n"
            f"  → 每个事件被同时送到两个属性，KPI 数值来自 canonical（{canon_pid}）\n"
            "  → 数值本身没被双计，但源权威性仍需清理\n"
            "  🔧 待完成清理动作: 1/5（4 项 2026-09-20 已完成，1 项卡在 GTM 外部账号持有）\n"
            "     → 详见 docs/ga4-property-cleanup-guide.md § 待执行动作"
        )
    return (
        "✅ GA4 属性状态: canonical 决策已生效，重复 destination 已清理\n"
        f"  Canonical: {canon_pid} / {canon_mid}（{decided_at} 人工核对）"
    )


def _effective_running(e: dict, cfg: dict) -> str:
    """判定一个实验是否真的在跑。

    快照说 RUNNING 但登记表说 PLANNED 或 start_date 为空 -> 幻影实验
    （从未部署，样本不可能累积）。返回 "RUNNING" 或 "NOT_STARTED"。
    只有快照与登记表一致说 RUNNING 且 start_date 非空，才算真在跑。

    AUDIT-RV-001: 增加 RETIRED 消费。REV002 于 2026-09-21 退役
    （decision=RETIRED_INVALID_INSTRUMENT），登记为 RETIRED。快照里可能
    仍是 PENDING / INSUFFICIENT_SAMPLE，需以登记表为准。RETIRED 是终态，
    不进「在跑」也不进「待启动」，_build_experiments_block 会单独计数。
    """
    entry = cfg.get(e.get("experiment_id") or "")
    if entry and entry.get("status") == "RETIRED":
        return "RETIRED"
    if e.get("status") != "RUNNING":
        return e.get("status", "?")
    if entry is None:
        return "RUNNING"  # 登记表没有这项，保持快照结论
    if entry.get("status") in ("PLANNED", "PENDING") or not entry.get("start_date"):
        return "NOT_STARTED"
    return "RUNNING"


def load_reporting_snapshot() -> dict:
    """读取统一 2.0 KPI 快照（P1-REPORT-03R：飞书消费快照，不重复计算 KPI）。

    返回快照中的缓存回退数据与状态标签；快照缺失/损坏返回 None。
    """
    try:
        if not SNAPSHOT_FILE.exists():
            print("   \u26a0\ufe0f REPORTING_SNAPSHOT.json 不存在，无法回退缓存窗口")
            return None
        snap = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))

        def _find(domain, name):
            for k in snap.get("domains", {}).get(domain, {}).get("kpis", []):
                if k.get("name") == name:
                    return k
            return {}

        gsc_imp = _find("seo_gsc", "gsc_impressions_28d")
        gsc_clk = _find("seo_gsc", "gsc_clicks_28d")
        gsc_idx = _find("seo_gsc", "indexed_pages")
        rev = _find("revenue", "revenue")
        traf_s = _find("traffic", "sessions_28d")
        traf_p = _find("traffic", "pageviews_28d")
        return {
            "as_of": snap.get("as_of"),
            "generated_at": snap.get("generated_at"),
            "low_data_warning": snap.get("low_data_warning"),
            "gsc_impressions_28d": gsc_imp.get("value"),
            "gsc_clicks_28d": gsc_clk.get("value"),
            "gsc_indexed_pages": gsc_idx.get("value"),
            "gsc_indexed_label": gsc_idx.get("data_source_type"),
            "gsc_label": gsc_imp.get("data_source_type"),
            "sessions_28d": traf_s.get("value"),
            "pageviews_28d": traf_p.get("value"),
            "revenue_value": rev.get("value"),
            "revenue_status": rev.get("status") or "NOT_AVAILABLE",
            "revenue_source": rev.get("data_source_type"),
        }
    except Exception as e:
        print(f"   \u26a0\ufe0f REPORTING_SNAPSHOT.json 读取失败: {e}")
        return None




def get_drive_status() -> str:
    """P1-GROWTH-28A: Drive 状态字段（日报联盟板块）。
    从 2.0 KPI 快照的 DRIVE-001 实验记录读取；RUNNING/ACTIVE -> 🟢，
    其余状态/缺失/解析失败 -> 🔴（进入当日待办）。"""
    try:
        if not SNAPSHOT_FILE.exists():
            return "🔴 UNKNOWN（REPORTING_SNAPSHOT.json 缺失）"
        snap = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
        exps = snap.get("domains", {}).get("experiments", {}).get("experiments", [])
        for e in exps:
            if e.get("experiment_id") == "DRIVE-001":
                st = (e.get("status") or "").upper()
                if st in ("RUNNING", "ACTIVE"):
                    return f"🟢 ACTIVE（DRIVE-001 {st}，start {e.get('start_date') or '-'}）"
                return f"🔴 {st}（DRIVE-001 非 RUNNING，进入待办）"
        return "🔴 DRIVE-001 未在快照实验注册表"
    except Exception as exc:
        return f"🔴 快照解析失败：{exc}"


def _todo_severity_rank(todo: str) -> int:
    """待办严重度稳定排序 rank（用于高优先级待办按严重度排列，同 rank 内保持原顺序）。

    依据 L382-392 注释定义：🔴 只留给生产故障/收入断链；🟠 业务差距（OKR<50%）；
    🟡 保持推进（OKR 50-80%）；⏳/🟢/⚪/无图标 视为常规待办，排最后。
    图标以字符串前缀形式嵌在待办文案里（_generate_todos 产出的纯文本无图标=⏳ 级，
    generate_priority_tasks 产出的 OKR/建议待办带 🟠/🟡/🟢/⚪ 前缀）。
    """
    if todo.startswith("🔴"):
        return 0
    if todo.startswith("🟠"):
        return 1
    if todo.startswith("🟡"):
        return 2
    return 3


def generate_priority_tasks(okr_data, suggestions):
    """根据 OKR 完成率和自动运营建议生成高优先级待办列表（P0: 告警-待办打通）。

    okr_data: okr_utils.build_okr_progress 输出的关键结果列表
        [{"name", "current", "target", "progress", "icon", "unit"}]
    suggestions: report_advice.generate_advice 输出的建议列表
        [{"icon", "title", "detail"}]

    规则：
      - OKR 完成率 < 50%   -> 自动进入待办，标注 🟠（业务差距；🔴 只留给生产故障/收入断链等）
      - OKR 完成率 50%-80% -> 自动进入待办，标注 🟡
      - 自动运营建议逐条映射为待办项（优先级图标 + 具体动作 + 对应指标）
    返回去重后的待办列表；无异常时返回空列表（由调用方显示"所有正常"）。
    """
    tasks = []

    # 1) OKR 完成率分级（2.0：数据不可用/进度为 0 的固定配额不进入失败待办）
    # P1 修复（2026-10-11）：原先 L418-420 把 progress==0 的 KR 全部跳过，导致
    # "日新增 33 天 0 篇"（okr_utils 已标 🔴 生产中断）不进待办，被"审核 1 篇草稿"
    # (常规级) 压在 OKR 表里。现改为：progress==0 时读 kr["icon"]——若 okr_utils
    # 已把它升级成 🔴/🟠（生产中断，见 okr_utils._zero_run_icon），则带图标进待办；
    # 若仍是 🟡（普通 0 配额，如"邮件订阅 0/3"），保持 2.0 原意不进待办。
    for kr in okr_data or []:
        if not kr.get("available", True):
            continue
        progress = kr.get("progress")
        progress_i = 0 if progress is None else int(progress)
        name = kr.get("name", "")
        current = kr.get("current", 0)
        target = kr.get("target", 0)
        unit = kr.get("unit", "")
        if progress_i == 0:
            # 仅当 okr_utils 已把该 KR 升级为生产中断级（🔴/🟠）才进待办
            icon = kr.get("icon", "")
            if icon in ("🔴", "🟠"):
                note = kr.get("note") or "未达"
                tasks.append(f"{icon} {name}：当前 {current:g}{unit} / 目标 {target:g}{unit}（0%），{note}")
            # 否则（icon=🟡，普通 0 配额）保持原 2.0 行为：不进待办
            continue
        if progress_i < 50:
            tasks.append(f"🟠 {name}：当前 {current:g}{unit} / 目标 {target:g}{unit}（{progress_i}%），需重点推进")
        elif progress_i < 80:
            tasks.append(f"🟡 {name}：当前 {current:g}{unit} / 目标 {target:g}{unit}（{progress_i}%），保持推进")

    # 2) 自动运营建议 -> 待办
    for s in suggestions or []:
        icon = s.get("icon", "🟠")
        title = s.get("title", "")
        detail = s.get("detail", "")
        tasks.append(f"{icon} {title}：{detail}")

    # 3) 去重保序
    seen, out = set(), []
    for t in tasks:
        if t not in seen:
            seen.add(t)
            out.append(t)
    # 4) 按严重度稳定排序：🔴生产故障/收入断链 最先，🟠业务差距，🟡保持推进，
    #    ⏳/无图标（常规待办，含"审核 N 篇草稿"）排最后。同 rank 内保持原顺序，
    #    不改任何待办文案。修复"32 天生产中断(🔴)被审核1篇草稿(⏳)压在后面"的错配。
    out.sort(key=_todo_severity_rank)
    return out


def gsc_windows(now: datetime = None) -> dict:
    """GSC 查询窗口。抽成纯函数以便测试。

    为什么不是单日查询：GSC dataState=final 的数据有 2-3 天定稿延迟，
    (yesterday, yesterday) 几乎恒返回空行，把真实的「1883 曝光 / 28 天」
    抹成「0 曝光 0 点击」——2026-09-18 实测复现，且该假信号每天都出现在
    日报里，让自动化系统误判「站点在自然搜索里完全没有存在感」。

    三个窗口同维度（都是 7 天）且互不重叠：
      window  [D-9, D-3]   主窗口，止于 D-3 确保数据已定稿
      prev7   [D-16, D-10] 周环比
      prev4w  [D-34, D-28] 月环比（4 周前的 7 天）
    """
    now = now or datetime.now()
    return {
        "window_start": (now - timedelta(days=9)).strftime("%Y-%m-%d"),
        "window_end": (now - timedelta(days=3)).strftime("%Y-%m-%d"),
        "prev7_start": (now - timedelta(days=16)).strftime("%Y-%m-%d"),
        "prev7_end": (now - timedelta(days=10)).strftime("%Y-%m-%d"),
        "prev4w_start": (now - timedelta(days=34)).strftime("%Y-%m-%d"),
        "prev4w_end": (now - timedelta(days=28)).strftime("%Y-%m-%d"),
    }


def _ci_state_str(value, ci_token_missing, api_ok, api_error, paths_total, window_days=2,
                  failure_count=0, latest_run_time=None, latest_failure_time=None,
                  running=False):
    """CI 状态文案：三态（success / failure / no_runs）+ 诊断态。

    原先三种互不相干的情况都渲染成「未运行」：Actions API 调用失败（token 无
    actions:read 权限 / 限流 / 网络）、仓库里没有该 workflow 的记录、以及当日
    确实没有已完成的 run。读者会以为工作流没执行，实际是状态没查出来——
    对一个以「自动化无需人工干预」为目标的日报，这类假声明比缺失更糟。

    2.1 修复（假告警→显式告警）：谎报的主因不是 failure 被丢弃，而是
    `_fetch_github_actions` 的 API 查询窗口硬编码 [昨日, 今日]，比声明的 workflow
    窗口（博客 8 天）窄——8 天前失败过的 weekly-blog-update 根本进不了 runs 列表，
    paths_total=0 → 「⚪ 状态未知（8 天内该 workflow 无任何完成记录）」，把静默失败
    伪装成「没跑」。修法有两条腿：(1) 查询窗口放宽到最宽 workflow 窗口；
    (2) 本函数把 failure 升级为带失败次数/最近失败时间的显式告警，不再共用「状态未知」。

    三态语义：
      success  -> 最近一次已完成 run conclusion=success（或本实例正在运行中）
      failure  -> 最近一次已完成 run conclusion!=success，附失败次数 + 最近失败时间
      no_runs  -> 窗口内确实没有任何已完成 run
    window_days：实际使用的完成窗口。原先硬编码「近 2 天」，但真实过滤条件
    曾是「报告日当天」；周更工作流（weekly-blog-update.yml, cron 0 0 * * 1）
    在非周一必然落空，日报于是每周 6 天把健康的周更渲染成「状态未知」。
    """
    if ci_token_missing:
        return "CI 状态未获取（本地预览）"
    if api_ok is None:
        return "状态未知（未采集到记录）"
    if api_ok is False:
        return f"状态未知（Actions API 失败：{api_error}）"
    if value is True:
        if running:
            fc = int(failure_count or 0)
            prior = f"；此前 {fc} 次失败" if fc else ""
            return f"成功（本次运行中，报告即其产物）{prior}"
        rt = latest_run_time or ""
        return f"成功（{rt[:10]} 完成）" if rt else "成功"
    if value is False:
        fc = int(failure_count or 1)
        lft = latest_failure_time or latest_run_time or ""
        lft_s = f"，最近失败 {lft[:10]}" if lft else ""
        return f"失败（{window_days} 天内 {fc} 次失败{lft_s}）"
    # value is None：窗口内无已完成 run
    if paths_total is None:
        return f"状态未知（{window_days} 天内未采集到该 workflow 记录）"
    if paths_total == 0:
        return f"未运行（{window_days} 天内无任何已完成记录）"
    return f"未运行（{window_days} 天内无已完成 run，可能是周期未到期）"


def _workflow_status_cell(data: dict, kind: str, window_days: int = 2):
    """渲染单个工作流状态为 (图标, 文案)。

    图标三档与文案严格一致，杜绝「🔴 失败」被写成「⚪ 状态未知」：
      ✅ 成功 / 🔴 失败（在跑但失败，必须显式告警）/ ⚪ 未运行或状态未知
    """
    value = data.get(f"gh_{kind}_success")
    icon = "✅" if value is True else ("🔴" if value is False else "⚪")
    text = _ci_state_str(
        value,
        not GITHUB_TOKEN,
        data.get("gh_api_ok"),
        data.get("gh_api_error") or "未知原因",
        data.get(f"gh_{kind}_paths_total"),
        window_days,
        data.get(f"gh_{kind}_failure_count", 0),
        data.get(f"gh_{kind}_run_time"),
        data.get(f"gh_{kind}_latest_failure_time"),
        data.get(f"gh_{kind}_running", False),
    )
    return icon, text


# 产出型 KR：当日 0 产出 = 产出停滞信号，不得渲染成 🟢（否则读者以为一切正常）。
# 非产出型（流量/点击率类）当日 0% 多为统计口径或数据延迟，沿用既有语义，不误报。
OUTPUT_KR_KEYWORDS = ("新增文章", "佣金", "订阅")


def daily_okr_signal(name: str, progress):
    """OKR 信号灯判定：0% / 部分 / 达标 三档，纯函数便于单测。

    覆盖 okr_utils._zero_run_icon 的假绿：原逻辑对名称含「新增文章」的 KR 兜底
    🟢，于是「日新增文章 0篇 / 1篇 = 0%」被标成 🟢——0% 完成标绿是谎报，读者会
    以为产出正常，实际当天零产出。产出型指标 0% 降为 🟡（起步/未产出）；部分达成
    沿用既有阈值（≥50% 🟡，<50% 🟠）；达标 ✅。progress 为 None（数据不可用）时
    返回 None，表示不覆盖原有 ⚪。
    """
    if progress is None:
        return None
    p = int(progress)
    if p >= 100:
        return "✅"
    if p == 0:
        return "🟡" if any(k in name for k in OUTPUT_KR_KEYWORDS) else "🟢"
    if p >= 50:
        return "🟡"
    return "🟠"


def fix_daily_okr_signal(section: str) -> str:
    """修正 OKR 看板里的假绿：产出型 KR 进度 0% 不得是 🟢。

    只做降级修正，绝不上调严重度——okr_utils 基于 content/posts 真实发布日期推导
    出的 🔴/🟠（连续 N 天未发布）比按进度重算的结论更强，覆盖它会掩盖生产中断。
    因此仅在「当前是 🟢 且应判定为 🟡」时替换状态列图标，其余行原样保留。
    """
    if not section:
        return section
    out = []
    for line in section.split("\n"):
        s = line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            # 5 列 = 关键结果 | 当前 | 目标 | 进度 | 状态；表头/分隔行/NOT_AVAILABLE 行
            # 的进度列分别是「进度」/":---"/"-"，均不以 % 结尾，自然跳过。
            if len(cells) == 5 and cells[3].endswith("%"):
                prog_txt = cells[3][:-1]
                prog = int(prog_txt) if prog_txt.isdigit() else None
                want = daily_okr_signal(cells[0], prog)
                icon_now = next((x for x in ("🟢", "🟡", "🟠", "🔴", "✅", "⚪")
                                 if cells[4].startswith(x)), "")
                if want == "🟡" and icon_now == "🟢":
                    note = cells[4][2:].strip()
                    cells[4] = "🟡 当日零产出，产出型指标 0% 不标绿" + \
                               (f"，{note}" if note else "")
                    line = "| " + " | ".join(cells) + " |"
        out.append(line)
    return "\n".join(out)


class FeishuDailyReporter:
    """飞书每日日报推送器"""
    
    def __init__(self):
        self.webhook_url = FEISHU_WEBHOOK_URL
        self.secret = FEISHU_SECRET
        
    def _generate_signature(self, timestamp: str) -> str:
        """生成飞书签名"""
        if not self.secret:
            return ""
        string_to_sign = f"{timestamp}\n{self.secret}"
        hmac_code = hmac.new(
            self.secret.encode('utf-8'),
            string_to_sign.encode('utf-8'),
            hashlib.sha256
        ).digest()
        return base64.b64encode(hmac_code).decode('utf-8')
    
    def send_card_message(self, card_content: dict) -> bool:
        """发送飞书卡片消息"""
        if not self.webhook_url:
            print("⚠️ 飞书 Webhook URL 未配置")
            return False
        
        try:
            timestamp = str(int(datetime.now().timestamp()))
            
            payload = {
                "msg_type": "interactive",
                "card": card_content
            }
            
            if self.secret:
                payload["timestamp"] = timestamp
                payload["sign"] = self._generate_signature(timestamp)
            
            headers = {"Content-Type": "application/json"}
            response = requests.post(
                self.webhook_url,
                headers=headers,
                json=payload,
                timeout=15
            )
            
            print(f"📤 飞书响应状态码: {response.status_code}")
            print(f"📤 飞书响应内容: {response.text[:500]}")
            
            result = response.json()
            if result.get("code") == 0:
                print("✅ 飞书日报推送成功")
                return True
            else:
                print(f"❌ 飞书推送失败: {result.get('msg', 'Unknown error')}")
                return False
                
        except Exception as e:
            print(f"❌ 飞书推送异常: {e}")
            return False
    
    def build_daily_card(self, data: dict) -> dict:
        """构建飞书日报卡片 - 完整增强版"""
        today = datetime.now().strftime("%Y-%m-%d")
        report_date = data.get("report_date", (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
        
        # 状态图标
        # 状态图标
        _single_day_missing = data.get("_single_day_missing", False)
        if _single_day_missing:
            # GA4 单日数据未回填（延迟），fallback 返回 0 非真实：标黄，不按 0 访客判灰
            traffic_status = "🟡"
        else:
            traffic_status = "🟢" if data.get("visitors", 0) > 0 else "⚪"
        content_status = "🟢" if data.get("total_content_issues", 0) == 0 else "🟡"
        tp_available = data.get("tp_available", False)
        nord_available = data.get("nord_available", False)
        # 合计佣金只统计有真实数据的渠道，避免把"未接入"当 0 计入
        total_aff_revenue = 0.0
        total_aff_parts = []
        if tp_available:
            total_aff_revenue += float(data.get("tp_revenue", 0) or 0)
            total_aff_parts.append("Travelpayouts")
        if nord_available:
            total_aff_revenue += float(data.get("nord_revenue", 0) or 0)
            total_aff_parts.append("NordVPN")
        affiliate_status = "🟢" if total_aff_revenue > 0 else ("🟡" if (tp_available or nord_available) else "⚪")
        tp_quality_note = ""
        if tp_available:
            _tp_inits = float(data.get('tp_inits', 0) or 0)
            _tp_clicks = float(data.get('tp_clicks', 0) or 0)
            # AUDIT-RV-002: Travelpayouts API 的 inits_count 字段持续 6+ 天
            # 未上报（daily_2026-09-16 至 daily_2026-09-22 均为 0），代码不能
            # 默认把「0」当真实值渲染，需暴露显式数据质量信号。
            # tp_inits_unreported 由 _fetch_travelpayouts 判定：clicks > 0 而
            # inits_count 字段缺失或为 0 时置 True；日报据此标 INITS_UNAVAILABLE
            # 而非「INSUFFICIENT_SAMPLE」（后者是转化率样本不足，与本字段系统性
            # 不可得是不同性质的问题）。
            tp_inits_unreported = bool(data.get('tp_inits_unreported', False))
            if tp_inits_unreported:
                inits_display = "INITS_UNAVAILABLE"
            elif _tp_inits > 0:
                inits_display = f"{_tp_inits:,.0f}"
            else:
                # inits_count 字段存在且 = 0（无活动场景）—— 与「未上报」区分
                inits_display = "0（无活动）" if _tp_clicks == 0 else "0"
            if tp_inits_unreported:
                tp_quality_note = (
                    "\n> 📊 数据质量：Travelpayouts API 的 inits_count 字段系统性未上报，"
                    "「INITS_UNAVAILABLE」表示分母不可得（非零展示、非样本不足）。"
                    "点击、订单、佣金为同源有效数据；CTR 需以站点侧联盟位点击计数（GA4 事件）为分母才能计算，"
                    "Travelpayouts 自身不回传 inits，故此处 CTR 不可算。"
                )
            tp_display = {"inits": inits_display, "searches": f"{data.get('tp_searches', 0):,}",
                          "clicks": f"{data.get('tp_clicks', 0)}", "bookings": f"{data.get('tp_bookings', 0)}",
                          "revenue": f"${data.get('tp_revenue', 0):.2f}"}
            # P1-GROWTH-28A: 同源口径校准 - 点击率只使用 TP 同源数据 (clicks/inits)
            # 2026-11-18: inits 系统性缺时 CTR 标 INITS_UNAVAILABLE（根因明确），
            # 而非笼统 INSUFFICIENT_SAMPLE（后者是转化率样本不足，与分母不可得性质不同）。
            # 真正可算 CTR 需站点侧联盟位点击计数（GA4 事件）作分母。
            if tp_inits_unreported:
                tp_ctr = "INITS_UNAVAILABLE（inits 系统性缺，CTR 需 GA4 事件分母）"
                tp_ctr_note = "分母不可得（Travelpayouts 不回传 inits）"
            else:
                tp_ctr = f"{_tp_clicks / _tp_inits * 100:.2f}%" if _tp_inits > 0 else "INSUFFICIENT_SAMPLE"
                tp_ctr_note = "同源 clicks/inits"
        else:
            tp_display = {"inits": "未配置", "searches": "未配置", "clicks": "未配置",
                          "bookings": "未配置", "revenue": "未配置"}
            tp_ctr = "未配置"
            tp_ctr_note = ""
        drive_status_line = get_drive_status()
        if nord_available:
            nord_display = {"clicks": f"{data.get('nord_clicks', 0)}", "conversions": f"{data.get('nord_conversions', 0)}",
                            "revenue": f"${data.get('nord_revenue', 0):.2f}"}
        else:
            nord_display = {"clicks": "未接入", "conversions": "未接入", "revenue": "未接入"}
        if total_aff_revenue > 0:
            total_rev_str = f"${total_aff_revenue:.2f}（{' + '.join(total_aff_parts)}）"
        elif tp_available or nord_available:
            # TP/Nord 已接入但昨日无结算订单：显示真实 0，不再用 REVENUE_NOT_AVAILABLE 掩盖
            total_rev_str = f"$0.00（{' + '.join(total_aff_parts) or '已接入渠道'}，已接入无结算订单）"
        else:
            total_rev_str = "REVENUE_NOT_AVAILABLE（无接入渠道）"
        if total_aff_revenue > 0:
            rev_status_line = "✅ 有真实结算佣金"
        elif tp_available or nord_available:
            rev_status_line = "🟡 渠道已接入（LIVE），昨日无结算订单（非故障）"
        else:
            rev_status_line = "REVENUE_NOT_AVAILABLE（无接入渠道，与快照口径一致，非故障）"

        # === 联盟链接 tracking 覆盖率 ===
        # 为什么日报必须报这个：「6 次点击、0 笔成交」会被误读成转化率问题，
        # 实际主因是归因问题——不带 tracking 参数的联盟链接点击永远不会被归因，
        # 佣金恒为 0，而且这部分流量在平台后台根本不可见。
        # 2026-09-18 hugo build 实测：588 条联盟链接中 161 条（27.4%）无 tracking，
        # 其中 156 条来自单个 key（esim → 裸 airalo 首页）。
        aff_track_line = ""
        try:
            import affiliate_link_audit as _aff_audit
            _ta = _aff_audit.audit()
            if _ta["links_total"] > 0:
                _pct = _ta["untracked_ratio"] * 100
                _icon = "🔴" if _pct > 5 else ("🟡" if _pct > 0 else "🟢")
                _keys = "、".join(_ta["untracked_keys"]) or "无"
                aff_track_line = (
                    f"\n{_icon} **联盟链接 tracking 覆盖率**: "
                    f"{_ta['links_tracked']}/{_ta['links_total']} 带 tracking"
                    f"（{_pct:.1f}% 点击无法产生佣金）\n"
                    f"   无 tracking 的 key：{_keys}"
                )
        except Exception as e:
            aff_track_line = f"\n⚠️ 联盟链接覆盖率审计失败（不影响其余板块）：{e}"

        gsc_available = data.get("gsc_data_available", False)
        gsc_has_data = gsc_available and data.get("gsc_impressions", 0) > 0
        # 索引错误为真实 int 且 ==0 才算 🟢；未检测(None)不算；GSC 未授权用 🔴
        search_status = ("🟢" if (gsc_has_data and isinstance(data.get("gsc_errors"), int)
                          and data["gsc_errors"] == 0) else ("🟡" if gsc_available else "🔴"))
        
        # MailerLite 显示：认证失败/未配置时提示，避免把 API 错误当真实 0
        if data.get("ml_available"):
            ml_total_str = f"{data.get('ml_total_subscribers', 0):,} 人"
            ml_new_str = f"{data.get('ml_new_subscribers', 0)} 人"
        else:
            ml_total_str = "未连接（API 认证失败）" if data.get("ml_error") else "未配置"
            ml_new_str = "-"
        
        # ===== 1. 流量总览 =====
        # 格式化会话时长
        avg_dur = data.get("avg_session_duration", 0)
        if avg_dur > 60:
            dur_str = f"{avg_dur // 60}分{avg_dur % 60}秒"
        else:
            dur_str = f"{avg_dur}秒"

        # 低样本：访客 < 10 时环比百分比无统计意义，标注 INSUFFICIENT_SAMPLE
        trend_note = ""
        if (data.get("visitors") or 0) < 10:
            trend_note = "\n（INSUFFICIENT_SAMPLE：访客 < 10，低样本，百分比仅参考）"

        # 7 日滚动口径行：低样本站点单日跳出率天天 >80% 属噪声，
        # 跳出率/时长告警改用此口径（见 report_advice.generate_advice）
        roll_line = ""
        if (data.get("sessions_7d") or 0) > 0 or (data.get("bounce_rate_7d") or 0) > 0:
            _dur7 = data.get("avg_session_duration_7d", 0) or 0
            roll_line = (
                f"\n- 7日滚动: 跳出率 {data.get('bounce_rate_7d', 0):.1f}% ｜ 互动率 "
                f"{data.get('engagement_rate_7d', 0):.1f}% ｜ 会话 {data.get('sessions_7d', 0):,} 次"
                f" ｜ 平均时长 {_dur7:.0f} 秒"
                f"（单日值仅作展示，跳出率/时长告警以滚动口径为准）"
            )
        
        # Top 流量页面
        top_pages = data.get("top_pages", [])
        # /ops 是内部运营看板路径（bot 与 agent 会话每 ~30 分钟轮询），
        # 不是真实访客。它们占用流量榜前排，会把「表现最好的内容」读成运营看板。
        #
        # 处理口径：从**榜单**里剔除（这才是污染点），但**不改**总浏览/总访客
        # 汇总数——剔除总量会让下面的一致性校验（Top 合计 vs 总数）出现假差异，
        # 那是更糟的信号失真。GA4 侧 IP 过滤仍是最终正解，这里只是报表层止血。
        _pages_all = list(top_pages)
        if ITF is not None:
            top_pages, _ops_pages = ITF.filter_pages(_pages_all)
        else:
            # 兜底路径：与 ITF.is_internal_path 保持同一套首段判定。
            # 注意不能用 startswith("/ops")——那会把 /ops-guide-for-travelers
            # 这类真实公共页误判成内部页。
            _segments = frozenset({"ops", "ops-dashboard"})

            def _is_internal(seg_path):
                seg = str(seg_path or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
                return seg.lstrip("/").split("/", 1)[0] in _segments

            top_pages = [p for p in _pages_all if not _is_internal(p.get("path"))]
            _ops_pages = [p for p in _pages_all if _is_internal(p.get("path"))]

        top_pages_lines = ["暂无数据"]
        if top_pages:
            top_pages_lines = [f"{i}. {p['path']} ({p['views']} 次)" for i, p in enumerate(top_pages[:5], 1)]
        top_pages_str = "\n".join(top_pages_lines)
        if _ops_pages:
            _ops_pv = sum(p.get("views", 0) for p in _ops_pages)
            _paths = list(ITF.INTERNAL_PATHS_DOCUMENTED) if ITF is not None else \
                ["/ops/", "/ops-dashboard/"]
            top_pages_str += (f"\n（⚠️ 已从榜单剔除 {len(_ops_pages)} 个内部看板路径 "
                              f"{' '.join(_paths)}，共 {_ops_pv} 次浏览——来自 bot/agent 轮询，"
                              f"非真实访客。汇总数未扣除以保持一致性校验，"
                              f"最终应在 GA4 配置 IP 内部流量过滤）")
        
        # Top 流量来源渠道
        top_channels = data.get("top_channels", [])
        channel_lines = ["暂无数据"]
        if top_channels:
            channel_lines = [f"{c['channel']}: {c['users']} 人 / {c['sessions']} 会话" for c in top_channels[:5]]
        channel_str = "\n".join(channel_lines)
        
        # Top 国家/地区
        top_countries = data.get("top_countries", [])
        country_lines = ["暂无数据"]
        if top_countries:
            country_lines = [f"{c['country']}: {c['users']} 人" for c in top_countries[:5]]
        country_str = "\n".join(country_lines)

        # 访客数展示：存在零互动引荐域名时，直接把剔除后的真实值摆在同格，
        # 避免「32 人」被读成成绩。2026-12-19：12-18 真实访客约 23，
        # 差额来自 aocr.org 的 9 个爬虫会话。
        _raw_visitors = data.get("visitors", 0) or 0
        _crawler_users = data.get("crawler_users") or 0
        _engaged_visitors = data.get("engaged_visitors")
        if _single_day_missing:
            _visitors_display = "未回填"
        elif _engaged_visitors is not None and _raw_visitors:
            # 2026-12-21：以 engagedSessions 为真实访客锚点。
            # 不再只说「剔除爬虫后 N」——那个口径只去掉可归因的引荐域名，
            # 而 12-20 的噪音 76% 走 Direct（无 referrer 可归因），剔不掉。
            # 有效访客 = GA4 直接测量的有互动会话数，是唯一不需要估算的口径。
            _noise_pct = round((1 - _engaged_visitors / _raw_visitors) * 100)
            _visitors_display = (f"{_raw_visitors:,} 人（有效 {_engaged_visitors:,}"
                                 f"，零互动占 {_noise_pct}%）")
        else:
            _visitors_display = f"{_raw_visitors:,} 人"

        # 机器/自刷流量标注：命中特征时，在渠道/地区旁直接标红，避免读者把机器流量当真增长
        _bot = data.get("bot_traffic_assessment") or {}
        _crawlers = data.get("crawler_referrers") or []
        # 2026-12-19：不再只在 suspect=True 时提示。12-18 的 aocr.org 9 个爬虫
        # 会话因为 suspect 判 False（其余 7 特征都没命中），日报一个提示都没给，
        # 于是 32 人被当成真实增长。只要识别出零互动引荐域名就如实披露。
        if _crawlers:
            _crawler_str = "、".join(
                f"{c['source']}({c['sessions']}会话/0互动)" for c in _crawlers[:3])
            country_str += (
                f"\n🧹 已识别爬虫来源 {len(_crawlers)} 个：{_crawler_str}"
                f"\n→ 其中 {data.get('crawler_users', 0)} 人"
                f"/{data.get('crawler_sessions', 0)} 会话可归因到具体域名。"
                f"OKR 与「有效访客」以 engagedSessions 为准（见流量总览）；"
                f"趋势对比仍用原始值（历史未剔除，口径需一致）。")
        # 2026-12-21：即使识别不出具体爬虫域名（12-20 的噪音 76% 走 Direct，
        # 无 referrer 可归因），只要零互动占比高也必须说明——否则读者看到
        # 「21 人」会当成真实增长。这是与特征 10 配套的披露义务。
        _eng = data.get("engaged_visitors")
        _noise = data.get("noise_ratio")
        if (not _crawlers) and _eng is not None and _noise is not None and _noise >= 0.6:
            country_str += (
                f"\n🧹 本日 {data.get('sessions', 0)} 个会话中仅 {_eng} 个有互动"
                f"（零互动占 {round(_noise*100)}%）。这部分多为 Direct/无来源，"
                f"无法归因到具体域名，故不做逐个剔除，但已不计入「有效访客」与 OKR。")
        if _bot.get("suspect"):
            _low_note = "（小样本，特征不具统计意义）" if _bot.get("low_confidence") else ""
            country_str += (f"\n🚩 机器流量特征命中{_low_note}：{_bot.get('detail','')}"
                            f"\n→ 本段流量/趋势数字含爬虫噪音，勿当真实读者增长。"
                            f"内部自动化源已根治；剩余为外部爬虫（IP 不固定，GA4 IP 过滤治不了），"
                            f"无法根除、属互联网常态。跳出率/时长类建议已联动标注「含机器流量、暂不可信」。")

        # GA4 一致性校验：小流量下 session 维度指标与事件级总量会背离。
        # 结论先行——页浏览（screenPageViews，事件级总量）是唯一可靠锚点；
        # 会话数与渠道明细都走 sessionization 管线，是派生量。
        _sess = data.get("sessions") or 0
        _reqs = data.get("requests") or 0
        consistency_notes = []
        if top_channels and _sess:
            ch_s = sum(c.get("sessions", 0) for c in top_channels)
            if ch_s != _sess:
                consistency_notes.append(
                    f"渠道会话合计 {ch_s} ≠ 总会话 {_sess}（Unassigned 归因伪影会把渠道会话放大）")
        if top_channels and data.get("visitors"):
            ch_u = sum(c.get("users", 0) for c in top_channels)
            if ch_u != data.get("visitors"):
                consistency_notes.append(
                    f"渠道用户合计 {ch_u} ≠ 总访客 {data.get('visitors')}"
                    f"（同源 Unassigned 伪影）")
        if top_pages and _reqs:
            pv = sum(p.get("views", 0) for p in top_pages)
            if pv != _reqs:
                consistency_notes.append(f"Top页面浏览合计 {pv} ≠ 总浏览 {_reqs}")
        # 关键结论：会话数 > 页浏览量在 GA4 定义下不可能（每个会话 ≥1 次页浏览）。
        # 出现即判为 GA4 渠道归因伪影，显式标注，不留成悬而未决的矛盾。
        if _reqs > 0 and _sess > _reqs:
            consistency_notes.append(
                f"会话数 {_sess} > 页浏览 {_reqs} 在 GA4 定义下不可能（每会话 ≥1 页浏览）"
                f"——判为 GA4 渠道归因伪影（Unassigned 重复计数），非真实流量差异")
        # GA4 session 维度指标与事件级总量在小样本下会背离（不是隐私抑制，
        # GA4 Data API 对这几个指标没有 GSC 那种 1000 次阈值）。
        # 判定：screenPageViews 是事件级总量，sessions/bounceRate/engagementRate 走
        # sessionization 管线。若页浏览 > 会话数，则必有会话含 ≥2 页浏览 -> 按 GA4 定义
        # 该会话必然 engaged -> engagementRate=0 / bounceRate=1 不可能同时成立。
        ga4_session_notes = []
        _pv_total = data.get("requests") or 0
        _sess_total = data.get("sessions") or 0
        _eng_val = data.get("engagement_rate")
        if _sess_total > 0 and _pv_total > _sess_total and _eng_val == 0:
            _extra = _pv_total - _sess_total
            ga4_session_notes.append(
                f"会话 {_sess_total} / 页浏览 {_pv_total}（均值 {_pv_total / _sess_total:.2f} 页，"
                f"多出 {_extra} 页）但互动率 0.0% —— 含 ≥2 页浏览的会话按 GA4 定义必然 engaged，"
                f"互动率实际应 ≥ {_extra / _sess_total:.1%}。该日跳出率/互动率不可信，勿据此判健康")
        # 平均时长与互动率自相矛盾：互动率 0% = 无会话超过 10 秒，
        # 则 averageSessionDuration 不可能 >10 秒（该指标只统计 duration>0 的会话）。
        if _eng_val == 0 and avg_dur > 10:
            ga4_session_notes.append(
                f"平均时长 {dur_str} 但互动率 0.0% —— 自相矛盾。互动率 0% 表示无会话超过 10 秒，"
                f"平均值不应 >10 秒；该日均值可能来自不同查询口径或缓存，勿单独引用")
        _warn_blocks = []
        if ga4_session_notes:
            _warn_blocks.append("⚠️ 口径矛盾提示（GA4 sessionization 与事件级总量背离，非隐私抑制）："
                                + "；".join(ga4_session_notes))
        if consistency_notes:
            # 给出明确结论而非悬而未决的矛盾：锚点是页浏览，会话/渠道明细是派生量。
            _warn_blocks.append(
                f"⚠️ 一致性结论（页浏览 {_reqs} 次是唯一可靠锚点；会话数与渠道明细为"
                f"派生量，小样本下会被 Unassigned 归因伪影放大）："
                + "；".join(consistency_notes))
        consistency_str = ("\n\n" + "\n\n".join(_warn_blocks)) if _warn_blocks else ""
        # 2.0: GA4 平均时长异常提示（DATA_QUALITY_WARNING），不当作转化故障。
        # 「平均时长 >10s 但互动率 0%」的矛盾形态由上方 ga4_session_notes 覆盖。
        # 低样本豁免：单日会话 <10 时，0 秒 / 长时长多为单会话噪声（10-03 实测
        # sessions=2 时「平均时长 0 秒」仍误报），改由上方 7 日滚动口径行兜底，
        # 不单独输出数据质量告警——避免低样本站点每天被噪声触发。
        _low_sample = (data.get("sessions") or 0) < 10
        if not _low_sample and avg_dur > 600:
            consistency_str += ("\n\n⚠️ 数据质量提示：平均时长 " + dur_str + " 异常，"
                                "可能由 GA4 小流量/单会话长停留导致，建议以 7 日滚动口径为准")
        elif not _low_sample and avg_dur == 0 and (data.get("sessions") or 0) > 0:
            # 优先判断：是否机器/自刷流量特征命中。命中时根因是"无人真实阅读"，
            # 不是埋点/consent 坏了——此时建议查 IP 内部流量过滤，而非埋点。
            _bot = data.get("bot_traffic_assessment") or {}
            if _bot.get("suspect"):
                # 详情已在「流量来源/地区」段（country_str）完整给出，此处只作指针+根因，
                # 避免同一 detail 在日报里重复打两遍。
                consistency_str += (
                    "\n\n⚠️ 平均时长 0 秒的根因是机器流量（爬虫/自动化访问全跳出、零阅读，"
                    "明细见上方流量来源段），并非埋点/consent 故障。"
                    "内部自动化源（视觉审计机器人）已根治——站内工具不再上报 GA4；"
                    "剩余为外部爬虫（IP 不固定，来自机房），GA4 IP 过滤治不了、也无法根除，"
                    "属互联网常态。处理方式：流量/趋势数字含爬虫噪音，勿当真实读者增长；"
                    "跳出率/时长类建议已联动标注「含机器流量、暂不可信」，勿据此优化首屏或改内容。"
                )
            else:
                consistency_str += ("\n\n⚠️ 数据质量提示：平均时长 0 秒（" + str(data.get("sessions")) +
                                    " 会话），疑似即时跳出或事件未上报，建议核对 GA4 埋点/consent 配置，"
                                    "以 7 日滚动口径为准")
        
        # ===== 2. 搜索表现 =====
        gsc_available = data.get("gsc_data_available", False)
        gsc_has_data = gsc_available and data.get("gsc_impressions", 0) > 0
        # 缓存口径：28 天快照窗口独立成行，绝不冒充"昨日"（真实性修复）
        _snap = data.get("reporting_snapshot") or {}
        _cached_imp = _snap.get("gsc_impressions_28d")
        # 2026-11-18 优化：28 天缓存窗口是独立数据源（来自不同查询周期/未刷新时与 7 天窗口
        # 口径不一致），不再作为「事实行」与 7 天窗口并列（此前导致日报每天重复报
        # 「缓存点击 < 7天窗口」告警）。降级为独立参考注脚：只在 28 天窗口数据异常时提示，
        # 不再把缓存点击/曝光写进搜索表现表的事实行。
        gsc_cache_imp_str = f"{_cached_imp:,.0f} 次（28天独立窗口，仅参考）" if _cached_imp is not None else "—"
        gsc_cache_clk_str = f"{(_snap.get('gsc_clicks_28d') or 0):,.0f} 次（28天独立窗口，仅参考）" if _cached_imp is not None else "—"
        # 缓存窗口一致性校验：28 天窗口 ⊇ 7 天窗口（[D-9,D-3] ⊂ 近 28 天），
        # 点击数与曝光数都不可能更少。若 28 天 < 7 天，两个数来自不同查询周期
        # （28 天缓存未刷新/口径不同），不能并列为事实，必须标注数据源异常。
        gsc_cache_anomaly = None
        if _cached_imp is not None and gsc_has_data:
            _c28_clk = _snap.get("gsc_clicks_28d") or 0
            _c28_imp = _cached_imp or 0
            _c7_clk = data.get("gsc_clicks") or 0
            _c7_imp = data.get("gsc_impressions") or 0
            if _c28_clk < _c7_clk or _c28_imp < _c7_imp:
                _bits = []
                if _c28_clk < _c7_clk:
                    _bits.append(f"缓存点击 {_c28_clk:g} < 7天窗口 {_c7_clk:g}")
                if _c28_imp < _c7_imp:
                    _bits.append(f"缓存曝光 {_c28_imp:g} < 7天窗口 {_c7_imp:g}")
                gsc_cache_anomaly = ("；".join(_bits)
                                     + "——28 天缓存窗口是独立数据源（查询周期/刷新口径不同），与 7 天窗口不并列；"
                                     "上表缓存行仅参考，搜索表现以 7 天窗口为准")
        # A2 修复：真实索引页数来自快照的 GSC UI 快照，与 sitemap_count 不是一回事。
        # 原先日报只显示 sitemap 条数却命名 indexed_pages，读者会把它当索引页数。
        _snap_idx = _snap.get("gsc_indexed_pages")
        gsc_real_indexed_str = f"{_snap_idx:,.0f} 个" if _snap_idx is not None else "—"
        if gsc_has_data:
            gsc_auth_str = "✅ 已连接"
            gsc_impressions_str = f"{data.get('gsc_impressions', 0):,} 次"
            gsc_clicks_str = f"{data.get('gsc_clicks', 0):,} 次"
            gsc_ctr_str = f"{data.get('gsc_ctr', 0):.2f}%"
            gsc_indexed_str = f"{data.get('sitemap_count', 'N/A')} 个"
            gsc_errors_str = ("未检测" if data.get('gsc_errors') is None else f"{data['gsc_errors']} 个")
            gsc_week_trend = data.get('gsc_week_trend', 'N/A')
            gsc_month_trend = data.get('gsc_month_trend', 'N/A')
            _pos = data.get('gsc_avg_position')
            gsc_position_str = f"{_pos:.1f}" if _pos is not None else "N/A"
        elif gsc_available:
            # 已连接但昨日无数据：昨日列显示 NOT_AVAILABLE，缓存独立成行
            gsc_auth_str = "✅ 已连接"
            gsc_impressions_str = "NOT_AVAILABLE"
            gsc_clicks_str = "NOT_AVAILABLE"
            gsc_ctr_str = "NOT_AVAILABLE"
            gsc_indexed_str = f"{data.get('sitemap_count', 'N/A')} 个"
            gsc_errors_str = ("未检测" if data.get('gsc_errors') is None else f"{data['gsc_errors']} 个")
            gsc_week_trend = "NOT_AVAILABLE（无窗口数据）"
            gsc_month_trend = "NOT_AVAILABLE（无窗口数据）"
            gsc_position_str = "NOT_AVAILABLE"
        else:
            # GSC 未授权/取数失败：明确标注，不回退为缓存冒充昨日
            gsc_auth_str = "⚠️ 未授权（服务账号无站点访问权）"
            gsc_impressions_str = "未授权"
            gsc_clicks_str = "未授权"
            gsc_ctr_str = "未授权"
            gsc_indexed_str = "未授权"
            gsc_errors_str = "未授权"
            gsc_week_trend = "NOT_AVAILABLE"
            gsc_month_trend = "NOT_AVAILABLE"
            gsc_position_str = "未授权"
        
        # Top 搜索关键词
        top_keywords = data.get("top_keywords", [])
        # 防御：过滤 prompt 注入 / 非自然查询词（历史数据可能残留，见 real_data_pull_engine._is_prompt_noise_query）
        _pn_markers = ("# role you are", "# task role", "image-grounded", "knowledge assistant",
                       "strict assistant", "visual evidence analysis", "chain-of-thought",
                       "entity-level knowledge", "response style", "output limits")
        top_keywords = [kw for kw in top_keywords
                        if not (len((kw.get("keyword") or "").lower()) > 120
                                or any(m in (kw.get("keyword") or "").lower() for m in _pn_markers))]
        kw_lines = ["暂无数据"]
        if gsc_has_data and top_keywords:
            kw_lines = []
            for i, kw in enumerate(top_keywords[:5], 1):
                _pos_note = "（曝光不足，仅供参考）" if kw["impressions"] < 20 else ""
                kw_lines.append(f"{i}. {kw['keyword']} (曝光 {kw['impressions']}, 点击 {kw['clicks']}, CTR {kw['ctr']}%, 排名 {kw['position']}{_pos_note})")
        elif gsc_has_data and not top_keywords:
            kw_lines = ["本窗口无搜索关键词数据"]
        elif gsc_available and not gsc_has_data:
            kw_lines = ["GSC 已连接，本窗口暂无搜索数据"]
        elif not gsc_available:
            kw_lines = ["GSC 未授权：服务账号无站点访问权，无法取数。请到 Search Console 将服务账号添加为站点所有者"]
        kw_str = "\n".join(kw_lines)
        
        # ===== 3. 内容质量巡检 =====
        
        # ===== 4. 联盟变现 =====
        
        # ===== 5. 订阅数据 =====
        
        # ===== 6. 自动化运维状态 =====
        agent_health_block = format_agent_health(data["agent_health"]) if data.get("agent_health") else "🤖 AI Agent 健康: ⚠️ 监控不可用"
        # 三态渲染：✅ 成功 / 🔴 失败（在跑但失败，必须显式告警）/ ⚪ 未运行或状态未知。
        # 原先失败用 ❌、且检测器把 failure 混进「无完成记录」→「⚪ 状态未知」，
        # 读者以为系统正常运转，实际关键 workflow 全部静默失败。见 _ci_state_str。
        blog_icon, blog_state = _workflow_status_cell(data, "blog",
                                                      data.get("gh_blog_window_days", 2))
        report_icon, report_state = _workflow_status_cell(data, "report",
                                                           data.get("gh_report_window_days", 2))
        
        # 高优先级待办
        todos = data.get("high_priority_todos", [])
        # P1-GROWTH-28A: Drive 状态异常自动进入当日待办（标红）
        if "🔴" in drive_status_line:
            todos = [f"🔴 Drive 状态异常：{drive_status_line}"] + todos
        todos_str = "✅ 所有正常，无待处理问题"
        if todos:
            todos_str = "\n".join([f"{i}. {t}" for i, t in enumerate(todos[:8], 1)])

        # 社媒日报板块（昨日窗口）。渲染复用 social_reports.social_period_section_md，
        # 与周/月/季/年报同一份实现，口径一致。失败降级为占位文案，不阻断日报。
        try:
            from social_reports import social_period_section_md
            social_section = social_period_section_md(
                data.get("social_daily"),
                empty_msg="⚪ 昨日无社媒发布数据（资产库为空或不可用）",
            )
        except Exception:
            social_section = "---\n## 📱 社媒运营\n⚪ 社媒数据不可用（渲染失败）"
        
        card = {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"📊 ChinaBound Travel 每日运营日报 | {report_date}（昨日数据）"
                },
                "template": "blue"
            },
            "elements": [
                # === 0. OKR 进度速览 ===
                ({"tag": "div", "text": {"tag": "lark_md", "content": data.get("okr_section", "")}} if data.get("okr_section") else None),
                ({"tag": "div", "text": {"tag": "lark_md", "content": data.get("advice_section", "")}} if data.get("advice_section") else None),
                # === 1. 流量总览（GA4） ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**📊 1. 流量总览（GA4 | {report_date}）** {traffic_status}{' ⚠️ 单日数据未回填（GA4 延迟）' if _single_day_missing else ''}

| 指标 | 数据 | 指标 | 数据 |
| --- | --- | --- | --- |
| 访客数 | {_visitors_display} | 页面浏览 | {'未回填' if _single_day_missing else f"{data.get('requests', 0):,} 次"} |
| 会话数 | {'未回填' if _single_day_missing else f"{data.get('sessions', 0):,} 次"} | 跳出率 | {'数据不足' if _single_day_missing else f"{data.get('bounce_rate', 0):.1f}%"} |
| 互动率 | {'数据不足' if _single_day_missing else f"{data.get('engagement_rate', 0):.1f}%"} | 平均时长 | {'数据不足' if _single_day_missing else dur_str} |

**📈 同比趋势**
- 日环比: {data.get('visitors_trend', 'N/A')} ｜ 周同比: {data.get('week_trend', 'N/A')} ｜ 月同比: {data.get('month_trend', 'N/A')}{trend_note}{roll_line}{consistency_str}"""
                    }
                },
                # Top 流量来源
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**🔗 流量来源 Top5**
{channel_str}

**🌍 访客地区 Top5**
{country_str}

**🔥 热门页面 Top5**
{top_pages_str}"""
                    }
                },
                {"tag": "hr"},
                
                # === 2. 搜索表现（GSC） ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**🔍 2. 搜索表现（Google Search Console | {report_date}）** {search_status} {gsc_auth_str}

| 指标 | 数据 | 指标 | 数据 |
| --- | --- | --- | --- |
| 授权状态 | {gsc_auth_str} | Sitemap 数量 | {gsc_indexed_str} |
| 已索引页面（GSC 快照） | {gsc_real_indexed_str} | 索引错误 | {gsc_errors_str} |
| 搜索曝光（7天窗口） | {gsc_impressions_str} | 搜索点击（7天窗口） | {gsc_clicks_str} |
| 平均排名 | {gsc_position_str} | 点击率 CTR | {gsc_ctr_str} |
| 28天缓存窗口 | {gsc_cache_imp_str} | 缓存点击 | {gsc_cache_clk_str} |
| 窗口 | {data.get('gsc_window_start', '?')}~{data.get('gsc_window_end', '?')} | 窗口天数 | {data.get('gsc_window_days', '?')} |

**📈 GSC 环比趋势**: 周环比 {gsc_week_trend}（vs 前 7 天） ｜ 月环比 {gsc_month_trend}（vs 4 周前同长窗口）
{'⚠️ ' + gsc_cache_anomaly if gsc_cache_anomaly else ''}"""
                    }
                },
                # Top 关键词
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**🔑 搜索关键词 Top5**
{kw_str}"""
                    }
                },
                {"tag": "hr"},
                
                # === 3. 内容质量巡检 ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**📝 3. 内容质量巡检（本地文件扫描）** {content_status}

| 指标 | 数量 | 状态 |
| --- | --- | --- |
| 站点总文章数 | {data.get('total_posts', 0)} 篇 | - |
| 今日新发 | {data.get('new_posts', 0)} 篇 | {data.get('new_posts', 0) > 0 and '🆕' or '-'} |
| 草稿待审 | {data.get('pending_posts', 0)} 篇 | {data.get('pending_posts', 0) > 0 and '⏳' or '✅'} |
| 占位符残留 | {data.get('placeholder_articles', 0)} 篇 | {data.get('placeholder_articles', 0) > 0 and '❌' or '✅'} |
| 空链接残留 | {data.get('empty_links', 0)} 处 | {data.get('empty_links', 0) > 0 and '❌' or '✅'} |
| 图片缺Alt | {data.get('missing_alt', 0)} 处 | {data.get('missing_alt', 0) > 0 and '⚠️' or '✅'} |"""
                    }
                },
                {"tag": "hr"},
                
                # === 4. 实验与阻塞 ===
                ({"tag": "div", "text": {"tag": "lark_md", "content": self._build_experiments_block(data)}} if data.get("reporting_snapshot") else None),
                {"tag": "hr"},

                # === 5. 联盟变现数据 ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**💰 5. 联盟变现数据（{report_date}）** {affiliate_status}

💰 **收入状态**: {rev_status_line}

🏨 **Travelpayouts（酒店/机票/门票/租车/玩乐 — 统一渠道）**
| 指标 | 数据 |
| --- | --- |
| 昨日触达(TP inits) | {tp_display['inits']} 次 |
| 昨日搜索 | {tp_display['searches']} 次 |
| 昨日点击 | {tp_display['clicks']} 次 |
| 昨日订单 | {tp_display['bookings']} 单 |
| 昨日佣金 | {tp_display['revenue']} |
| 点击率（同源 clicks/inits） | {tp_ctr} |
{tp_quality_note}

🛡️ **NordVPN / NordPass（通过 AffiliatesCN）**
| 指标 | 数据 |
| --- | --- |
| 昨日点击 | {nord_display['clicks']} 次 |
| 昨日转化 | {nord_display['conversions']} 单 |
| 昨日佣金 | {nord_display['revenue']} |

> Klook、Booking.com 链接均通过 Travelpayouts 追踪，佣金统一统计
{aff_track_line}

**合计昨日佣金**: {total_rev_str}

**Drive 状态**: {drive_status_line}"""
                    }
                },
                {"tag": "hr"},
                
                # === 5. 邮件订阅 ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**📧 6. 邮件订阅（MailerLite）**

| 指标 | 数据 |
| --- | --- |
| 总订阅人数 | {ml_total_str} |
| 昨日新增 | {ml_new_str} |

{('⚠️ **零增长告警**：昨日新增订阅为 0，建议排查 Lead Magnet / 订阅 CTA 覆盖' if data.get('ml_zero_growth_alert') else '✅ 订阅数据正常')}"""
                    }
                },
                {"tag": "hr"},
                
                # === 6.5 社媒运营（昨日） ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": social_section
                    }
                },
                {"tag": "hr"},
                
                # === 6. 自动化运维状态 ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**⚙️ 7. 自动化运维状态**

| 工作流 | 状态 |
| --- | --- |
| 博客自动生成（Hugo） | {blog_icon} {blog_state} |
| 日报自动推送（Feishu） | {report_icon} {report_state} |

{agent_health_block}

🩺 Site Health巡检: {self._format_site_health(data.get('site_health'))}

{('✅' if data.get('site_up') else '🔴')} 网站状态: {'正常' if data.get('site_up') else '异常'} | ⏱️ 响应: {data.get('response_time', 0):.0f}ms"""
                    }
                },
                {"tag": "hr"},
                
                # === 7. 高优先级待办 ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**📌 8. 今日高优先级待办**

{todos_str}"""
                    }
                },
                
                # === 数据状态提醒 ===
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"""**📋 数据源状态提醒**

{self._build_status_message(data)}"""
                    }
                }
            ]
        }
        # 过滤空板块（None 占位）
        card["elements"] = [el for el in card["elements"] if el]
        
        return card
    
    def _build_experiments_block(self, data: dict) -> str:
        """构建实验与阻塞板块（2.0 G域 + 关键blocker）"""
        # 直接读原始快照（load_reporting_snapshot 返回扁平化结构，不含experiments列表）
        try:
            raw = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
        except Exception:
            return ""
        domains = raw.get("domains", {})
        exp_domain = domains.get("experiments", {})
        experiments = exp_domain.get("experiments", []) if isinstance(exp_domain, dict) else []
        if not experiments:
            return ""
        # 与 static/experiments.json 交叉核对：快照里的 RUNNING 可能是漂移出来的
        # 幻影状态（从未部署 CTA/横幅），照原样渲染会误导「要不要动 CTA」的判断。
        cfg = load_experiment_config()
        eff = {e.get("experiment_id"): _effective_running(e, cfg) for e in experiments}
        running = [e for e in experiments if eff.get(e.get("experiment_id")) == "RUNNING"]
        phantom = [e for e in experiments if eff.get(e.get("experiment_id")) == "NOT_STARTED"]
        waiting = [e for e in experiments if e.get("status") == "WAITING_RECRAWL"]
        # AUDIT-RV-001: RETIRED 是终态（REV002 = RETIRED_INVALID_INSTRUMENT，
        # Trip.com 计划未获批，affiliate 仪表已撤下）。原逻辑把它归入 pending
        # 让人以为还在排队；单独计数、不进入「待启动 N」，并写进关键阻塞里
        # 提醒运营者：不要再等它的样本。
        retired = [e for e in experiments if eff.get(e.get("experiment_id")) == "RETIRED"]
        # PLANNED 与 PENDING 语义相同（尚未启动）。登记表收敛后实验普遍是 PLANNED，
        # 只认 PENDING 会让「待启动」显示 0 而表格里躺着一堆 PLANNED，读不出真实规模。
        # 同时明确排除 RETIRED —— 终态实验不是「待启动」，是「永远不会启动」。
        pending = [e for e in experiments
                   if e.get("status") in ("PENDING", "PLANNED")
                   and eff.get(e.get("experiment_id")) != "RETIRED"]
        head = f"**🧪 4. 实验与阻塞** | 在跑 {len(running)} | 待重爬 {len(waiting)} | 待启动 {len(pending)}"
        if phantom:
            head += f" | ⚠️ 标记在跑但实际未启动 {len(phantom)}"
        if retired:
            head += f" | 🪦 已退役 {len(retired)}"
        lines = [head, ""]
        lines.append("| ID | 实验名称 | 状态 | 观察 | 样本 |")
        lines.append("| --- | --- | --- | --- | --- |")
        icon_map = {"RUNNING": "🔄", "NOT_STARTED": "⚠️", "WAITING_RECRAWL": "⏳",
                    "PENDING": "📋", "PLANNED": "📋", "WIN": "✅", "LOSE": "❌",
                    "RETIRED": "🪦", "INSUFFICIENT_SAMPLE": "⏳"}
        # 表头统计全量实验，表格必须展示全量：原 experiments[:6] 硬截断导致
        # 「待重爬 2」只渲染 1 行，与表头自相矛盾（未展示的项仅出现在关键阻塞里）
        _MAX_EXPERIMENT_ROWS = 20
        for e in experiments[:_MAX_EXPERIMENT_ROWS]:
            eid = e.get("experiment_id", "?")
            name = (e.get("display_name") or eid)[:28]
            st = eff.get(e.get("experiment_id")) or e.get("status", "?")
            icon = icon_map.get(st, "❓")
            days = e.get("observation_days")
            days_str = f"{days}d" if days is not None else "-"
            samp = e.get("sample_status", "-")
            samp_short = "不足" if samp == "INSUFFICIENT_SAMPLE" else (samp or "-")[:8]
            lines.append(f"| {eid} | {name} | {icon} {st} | {days_str} | {samp_short} |")
        if len(experiments) > _MAX_EXPERIMENT_ROWS:
            lines.append(f"| … | 另有 {len(experiments) - _MAX_EXPERIMENT_ROWS} 项未展示 | | | |")
        blockers = []
        if phantom:
            blockers.append(
                "⚠️ 实验登记表不一致: " + ", ".join(e.get("experiment_id", "") for e in phantom)
                + " 在快照里标 RUNNING，但 static/experiments.json 显示 PLANNED / 未设 start_date——"
                "从未部署 CTA，样本不可能累积。需人工确认哪份登记表是权威"
            )
        # AUDIT-RV-001: 反向漂移检测。快照里 PENDING/PLANNED 但 GA4 有实际点击，
        # 意味着横幅可能已经部署而登记表没跟上——这是 09-06 版本 static/experiments.json
        # 把 DRIVE-001 标 PLANNED 的原始症状（当时 head.html 里 emrldtp.com 脚本已在跑）。
        # 只有能读到 GA4 点击数据时才判，避免把「无点击」误读成「未部署」——
        # 低样本站点单日 0 点击是常态（见 INSUFFICIENT_SAMPLE 判定）。
        try:
            tp_clicks = float(data.get("tp_clicks", 0) or 0)
            tp_available = bool(data.get("tp_available"))
            if tp_available and tp_clicks > 0:
                planned_ids = [e.get("experiment_id", "") for e in experiments
                               if e.get("status") in ("PLANNED", "PENDING")
                               and "DRIVE" in str(e.get("experiment_id", "")).upper()]
                if planned_ids:
                    blockers.append(
                        "⚠️ 反向漂移: " + ", ".join(planned_ids)
                        + f" 在快照里标 PLANNED，但 Travelpayouts 昨日点击 {int(tp_clicks)}——"
                        "Drive 脚本疑似已部署但登记表未同步，需人工核实 static/experiments.json"
                    )
        except (TypeError, ValueError):
            pass
        if retired:
            blockers.append(
                "🪦 已退役: " + ", ".join(e.get("experiment_id", "") for e in retired)
                + " —— 登记表登记为 RETIRED（如 REV002 = RETIRED_INVALID_INSTRUMENT，"
                "Trip.com 计划未获批、affiliate 仪表已撤下）。已从「待启动 N」中剔除，"
                "不要等它的样本；如需重新推进，产品侧决定后单独登记新实验"
            )
        # AUDIT-RV-001: 登记表陈旧检查。static/experiments.json updated_at > 7 天未更新
        # 时标 ⚠️ 并附「陈旧 N 天」——09-06 到 09-22 陈旧 15 天，日报据此产生 4 个幻影
        # 实验。陈旧不一定代表状态错，但代表它不再值得作为唯一事实源信任。
        try:
            age_days = experiment_registry_age_days(cfg)
            if age_days is not None and age_days > 7:
                blockers.append(
                    f"🕓 实验登记表陈旧: static/experiments.json updated_at 距今 {age_days} 天"
                    f"（> 7 天阈值），需人工核实当前状态并更新"
                )
        except Exception:
            pass
        if waiting:
            blockers.append(f"⏳ 等待重爬: {', '.join(e.get('experiment_id','') for e in waiting)}")
        ca_kpis = (domains.get("content_assets", {}) or {}).get("kpis", [])
        _canon_real, _canon_total = None, 0
        for k in ca_kpis:
            nm, v = k.get("name"), k.get("value")
            if nm == "canonical_conflicts" and isinstance(v, (int, float)):
                _canon_real = int(v)
            elif nm == "canonical_conflicts_queue_total" and isinstance(v, (int, float)):
                _canon_total = int(v)
        # 队列是非空的 GSC 点观测，不会自己失效；必须和「源码是否真的还有冲突」分开报。
        # 原逻辑把队列行数直接渲染成「canonical 冲突 6 处 HIGH」，而 6 条全已在源码修好
        # （5 条有精确 301，1 条 www canonical + 域名级 301），于是每天都报一个不存在的问题。
        if _canon_real:
            blockers.append(f"⚠️ canonical 冲突: {_canon_real} 处真实（源码确实不一致，需修）"
                            + (f"；队列共 {_canon_total} 条" if _canon_total else ""))
        elif _canon_total:
            lines.append(f"   ℹ️ canonical 队列 {_canon_total} 条均为 GSC 陈旧观测——"
                         f"本地核验（static/_redirects + 文章 front-matter canonicalURL）"
                         f"显示源码已修，无需处理")
        ops_kpis = (domains.get("operations", {}) or {}).get("kpis", [])
        for k in ops_kpis:
            if k.get("name") != "backup_rollback":
                continue
            st = k.get("status") or ("NOT_AVAILABLE" if k.get("value") is None else "OK")
            # 分级文案：机制是否就位、是否真的已有可回滚的点，是两件不同的事。
            # 原来只有「未配置」一档，机制建成后会把阻塞静默消失，
            # 而实际上当天可能仍没有任何回滚点可用。
            if st == "NOT_AVAILABLE":
                blockers.append("🗄️ 备份回滚: 未配置（无 site-backup-daily.yml / restore_site.sh / 备份标签）")
            elif st in ("SCRIPT_ONLY", "PARTIAL"):
                blockers.append("🗄️ 备份机制已配置但尚无回滚点——若 main 现在损坏仍无法还原，"
                                "等 site-backup-daily 工作流首次运行后生成 backup/site-* 标签")
        # 有数值 ≠ 测量在：每日快照会把同一份静态基线连盖几十天日期
        #（实测 2026-08-17..09-20 共 24 个快照的 indexed_pages/gsc_impressions
        # 完全相同，全部指向 08-16 的那次抓取）。不单独说明，日报等于拿
        # 34 天前的数字当今日结论 —— 与 canonical、实验同一类「表达状态不表达真相」病。
        stale = raw.get("stale_sources") or {}
        if stale.get("count"):
            _srows = stale.get("rows") or []
            _stop = ", ".join(f"{r.get('name')} {r.get('source_age_days')}天"
                              for r in _srows[:3])
            blockers.append(
                f"🕓 数据源陈旧: {stale['count']} 项指标仍是上一次观测日的数值"
                f"（最老 {stale.get('oldest_age_days')} 天，非当日测量）—— "
                f"{_stop}")
        # GA4 canonical 决策已于 2026-09-20 人工核对锁定（config/analytics_canonical.json），
        # 交叉验证机制在 site_health_agent.py 的 _check_analytics_config_consistency 里；
        # reports/quality/analytics_posture.json 给出权威诊断。原警告文案（「来源未证实 /
        # 无交叉验证」）已过时，按 posture 实际状态分级渲染。
        _ga4_line = _format_ga4_status(_load_analytics_canonical(), _load_analytics_posture())
        if _ga4_line is not None:
            blockers.append(_ga4_line)
        else:
            # 向后兼容：canonical 决策文件缺失时退回原有「来源未证实」警告
            contam = (raw.get("analytics_destination_duplication")
                      or raw.get("analytics_contamination") or {})
            if contam.get("duplicate_destinations") or contam.get("contaminated"):
                _ak = ", ".join(contam.get("affected_kpis") or [])
                blockers.append(
                    f"⚠️ GA4 来源未证实: {len(contam.get('affected_kpis') or [])} 项流量指标"
                    f"（{_ak}）来自一个配了多个 destination 的 GA4 属性。数值本身没被双计，"
                    "但仓库无法证明当前读的就是权威属性（hugo.toml 写 measurement ID、"
                    "脚本查数值 ID，无交叉验证）。修法是删掉多余的 destination，"
                    "根因在 Google 控制台，改仓库代码修不了")
        if blockers:
            lines.append("")
            lines.append("**🚧 关键阻塞**")
            for b in blockers:
                lines.append(f"- {b}")
        # 评审 gate 原文案硬编码「观察期至 2026-09-13」，日期一过就读成
        # 「已过期却仍写冻结中」，会误导是否能动 CTA 的判断。改为按实际观察天数生成。
        def _obs_days(e):
            try:
                return int(e.get("observation_days"))
            except (TypeError, ValueError):
                return 0

        _gated = [e for e in experiments
                  if eff.get(e.get("experiment_id")) == "RUNNING"
                  and (e.get("sample_status") == "INSUFFICIENT_SAMPLE" or _obs_days(e) < 7)]
        if _gated:
            _ids = ", ".join(str(e.get("experiment_id", "")) for e in _gated)
            _maxd = max(_obs_days(e) for e in _gated)
            lines.append("")
            lines.append(f"> 评审gate: {_ids} 已观察 {_maxd} 天但样本不足，判定延后 —— "
                         f"当前约束是样本量而非日期，原定观察期截止日已过")
        else:
            lines.append("")
            if phantom:
                lines.append(f"> 评审gate: 无处于观察期的实验。{len(phantom)} 项在快照里标 RUNNING "
                             f"但从未实际部署（PLANNED / 无 start_date），评审对象不存在——"
                             f"继续写「判定延后」会让人以为实验在积累样本。需先确认登记表权威并真正启动")
            else:
                lines.append("> 评审gate: 当前无处于观察期的实验")
        return "\n".join(lines)

    @staticmethod
    def _format_site_health(sh: dict | None) -> str:
        if not sh:
            return "⚪ 无巡检数据"
        total = sh.get("total_issues", 0)
        fixed = sh.get("auto_fixed", 0)
        pending = sh.get("need_manual", 0)
        high = sh.get("high", 0)
        critical = sh.get("critical", 0)
        if total == 0:
            return "✅ 0问题"
        status = "🔴" if critical > 0 else ("🟠" if high > 0 else "🟡")
        return f"{status} {total}问题 | 自动修复{fixed} | 待人工{pending}"

    def _build_status_message(self, data: dict) -> str:
        """构建数据状态提示信息"""
        status_list = data.get("data_status", [])
        
        if not status_list:
            return "✅ 所有数据来源正常"
        
        message = ""
        for status in status_list:
            message += f"⚠️ {status}\n"
        
        return message
    
    def collect_data(self) -> dict:
        """收集日报数据 - 完整版"""
        data = {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "site_up": True,
            "response_time": 0,
            # 流量数据
            "visitors": 0,
            "sessions": 0,
            "requests": 0,
            "visitors_trend": "N/A",
            "week_trend": "N/A",
            "month_trend": "N/A",
            "bounce_rate": 0.0,
            "avg_session_duration": 0,
            "engagement_rate": 0.0,
            # 7 日滚动口径（D-7..D-1）：低样本单日值噪声大，跳出率/时长告警以滚动口径为准
            "bounce_rate_7d": 0.0,
            "engagement_rate_7d": 0.0,
            "avg_session_duration_7d": 0,
            "sessions_7d": 0,
            "visitors_7d": 0,
            "top_pages": [],
            "top_channels": [],
            "top_countries": [],
            # 搜索数据
            "sitemap_count": "N/A",
            "gsc_data_available": False,
            "gsc_impressions": 0,
            "gsc_clicks": 0,
            "gsc_ctr": 0.0,
            "gsc_errors": 0,
            "gsc_week_trend": "N/A",
            "gsc_month_trend": "N/A",
            "top_keywords": [],
            # 内容数据
            "total_posts": 0,
            "new_posts": 0,
            "pending_posts": 0,
            "placeholder_articles": 0,
            "empty_links": 0,
            "missing_alt": 0,
            "total_content_issues": 0,
            # 联盟数据
            "tp_clicks": 0,
            "tp_bookings": 0,
            "tp_revenue": 0.0,
            "tp_available": False,
            "tp_inits": 0,
            "tp_searches": 0,
            # AUDIT-RV-002: inits_count 字段是否系统性未上报（clicks > 0 而 inits=0
            # 或缺失）。日报据此显示 INITS_UNAVAILABLE 而非把「未上报」当 0。
            "tp_inits_unreported": False,
            "nord_available": False,
            "nord_clicks": 0,
            "nord_conversions": 0,
            "nord_revenue": 0.0,
            "top_converting_article": "N/A",
            "affiliate_revenue": 0.0,
            # 订阅数据
            "ml_total_subscribers": 0,
            "ml_new_subscribers": 0,
            "ml_available": False,
            # GitHub Actions 状态
            "gh_blog_success": None,
            "gh_report_success": None,
            "gh_social_success": None,
            "gh_api_ok": None,
            "gh_api_error": None,
            "gh_runs_total": None,
            "gh_query_window_days": None,
            "gh_blog_paths_total": None,
            "gh_report_paths_total": None,
            # 高优先级待办
            "high_priority_todos": [],
            # 数据获取状态
            "data_status": []
        }
        
        print("📥 收集数据...")
        
        # 1. 检查网站状态
        try:
            response = requests.get("https://chinaboundtravel.com", timeout=10)
            data["site_up"] = response.status_code == 200
            data["response_time"] = response.elapsed.total_seconds() * 1000
            print(f"   ✅ 网站状态: {'正常' if data['site_up'] else '异常'}")
        except Exception as e:
            print(f"   ⚠️ 网站检查失败: {e}")
            data["site_up"] = False
            data["data_status"].append("网站状态检查失败")
        
        # 2. GA4 流量数据（优先）
        ga4_data = self._fetch_ga4()
        if ga4_data:
            data.update(ga4_data)
            print(f"   ✅ GA4流量数据: {data['visitors']:,} 访客, {data.get('sessions', 0):,} 会话, 跳出率 {data.get('bounce_rate', 0):.1f}%")
            if data.get('top_channels'):
                print(f"   ✅ 流量来源: {data['top_channels'][0].get('channel', 'N/A')} ({data['top_channels'][0].get('users', 0)} 人)")
            if data.get('top_keywords'):
                print(f"   ✅ GSC数据: 曝光 {data['gsc_impressions']:,}, 点击 {data['gsc_clicks']:,}")
        else:
            # P3 FIX 2026-10-15: GA4 API 失败时，先回退读本地 ga4_real_data.json。
            # CI（GitHub Actions）的 GA4_SERVICE_ACCOUNT_JSON 可能过期/丢失，导致
            # 连续 10 天日报流量全 0（假信号）。本地 .env 有 GA4 配置，能拉到数据，
            # ga4_real_data.json 是本地拉取的缓存（30 天 metrics + daily 日数据）。
            # 回退条件：本地缓存 fresh 且 age_days <= 3，避免用过期数据。
            ga4_local = self._fetch_ga4_local_fallback()
            if ga4_local:
                data.update(ga4_local)
                if ga4_local.get('_single_day_missing'):
                    _local_note = (f"GA4 API 获取失败，已回退本地缓存；但 daily 缺 "
                                   f"{ga4_local.get('report_date', '?')} 单日数据（GA4 延迟未回填），"
                                   f"流量显示 0 非真实，以实际单日为准")
                else:
                    _local_note = f"GA4 API 获取失败，已回退本地缓存数据（data_date={ga4_local.get('report_date', '?')}，age_days={ga4_local.get('_age_days', '?')}）"
                data["data_status"].append(_local_note)
                print(f"   ⚠️ GA4 API 失败，回退本地数据: {data['visitors']:,} 访客, {data.get('sessions', 0):,} 会话")
                if data.get('top_channels'):
                    print(f"   ✅ 流量来源: {data['top_channels'][0].get('channel', 'N/A')} ({data['top_channels'][0].get('users', 0)} 人)")
                if data.get('top_keywords'):
                    print(f"   ✅ GSC数据: 曝光 {data['gsc_impressions']:,}, 点击 {data['gsc_clicks']:,}")
            else:
                data["data_status"].append("GA4流量数据获取失败（请配置GA4_SERVICE_ACCOUNT_JSON）")
            # 降级到 Cloudflare
            cf_data = self._fetch_cloudflare()
            if cf_data:
                data.update(cf_data)
                print(f"   ✅ Cloudflare流量数据: {data['visitors']:,} 访客, {data['requests']:,} 请求")
            else:
                data["data_status"].append("Cloudflare流量数据未配置")
        
        # 3. GSC 搜索数据
        gsc_data = self._fetch_gsc()
        if gsc_data and gsc_data.get("gsc_data_available"):
            data.update(gsc_data)
            if data.get("gsc_impressions", 0) > 0:
                print(f"   ✅ GSC数据: 曝光 {data['gsc_impressions']:,} 次, 点击 {data['gsc_clicks']:,} 次")
            else:
                print(f"   ✅ GSC已连接，昨日暂无搜索数据")
                # 不把「昨日 0」断言为业务结论：GSC 有 2-3 天延迟，
                # 昨日为 0 通常是数据未到。是否真无曝光要等 28 天窗口对照。
                data["data_status"].append("GSC已连接，昨日搜索曝光 0 —— GSC 有 2-3 天延迟，"
                                           "可能是数据未到而非真无曝光；非授权问题")
        else:
            data["data_status"].append("GSC数据获取失败 - 请在 Google Search Console 中授权服务账号")

        # 4. 本地内容质量巡检
        content_issues = self._scan_content_quality(data.get("report_date"))
        data.update(content_issues)
        print(f"   ✅ 内容巡检: {data['total_posts']} 篇, 占位符 {data['placeholder_articles']}, 空链接 {data['empty_links']}, Alt缺失 {data['missing_alt']}")
        
        # 4. Travelpayouts 数据
        tp_data = self._fetch_travelpayouts()
        if tp_data:
            data.update(tp_data)
            data["tp_available"] = True
            print(f"   ✅ Travelpayouts: 点击 {data['tp_clicks']}, 订单 {data['tp_bookings']}, ${data['tp_revenue']:.2f}")
        else:
            data["tp_available"] = False
            data["data_status"].append("Travelpayouts联盟数据未配置（需设置 TRAVELPAYOUTS_API_TOKEN）")
        
        # 5. NordVPN 数据
        # 原文案「需手动查看 Impact.com 后台」是一条自动化日报里的人工任务指派——
        # 每天都在要求人去手工对账，等于承认这条自动化是断的，却仍标 🟢。
        # 改成陈述归因缺口：这个渠道的点击/佣金不进日报，读者才知道营收是下限。
        _NORD_GAP = ("NordVPN/AffiliatesCN: 未接入自动化（Impact.com 无实时数据 API），"
                     "该渠道的点击与佣金不进日报——合计佣金为已接入渠道的下限，不是全量")
        nord_data = self._fetch_nordvpn()
        if nord_data:
            data.update(nord_data)
            data["nord_available"] = nord_data.get("nord_available", False)
            if not data["nord_available"]:
                data["data_status"].append(_NORD_GAP)
        else:
            data["nord_available"] = False
            data["data_status"].append(_NORD_GAP)
        
        # 6. MailerLite 订阅数据
        ml_data = self._fetch_mailerlite()
        if ml_data:
            data.update(ml_data)
            if data.get("ml_available"):
                print(f"   ✅ MailerLite: 总订阅 {data.get('ml_total_subscribers', 'N/A')} 人, 昨日新增 {data.get('ml_new_subscribers', 0)} 人")
                # 零增长自动告警（订阅渠道已接入但昨日无新增 → 提示行动）
                if data.get("ml_new_subscribers", 0) == 0:
                    _zero_alert = "📧 订阅零增长：昨日新增订阅为 0（渠道已接入），需排查 Lead Magnet / 订阅 CTA 覆盖与投放"
                    data.setdefault("data_status", []).append(_zero_alert)
                    data["ml_zero_growth_alert"] = True
                    print(f"   ⚠️ {_zero_alert}")
                else:
                    data["ml_zero_growth_alert"] = False
            else:
                print(f"   ⚠️ MailerLite: {data.get('ml_error', 'API 不可用')}")
                data["data_status"].append(data.get("ml_error", "MailerLite API 不可用"))
        else:
            data["data_status"].append("MailerLite订阅数据未配置（需设置 MAILERLITE_API_TOKEN）")
        
        # 6. GitHub Actions 工作流状态
        gh_data = self._fetch_github_actions()
        if gh_data:
            data.update(gh_data)
            blog_icon, blog_status = _workflow_status_cell(
                data, "blog", data.get('gh_blog_window_days', 2))
            report_icon, report_status = _workflow_status_cell(
                data, "report", data.get('gh_report_window_days', 2))
            print(f"   ✅ GitHub Actions: 博客生成 {blog_icon} {blog_status}, "
                  f"日报 {report_icon} {report_status}")
            # failure 必须进 data_status：卡片表格里孤立的 🔴 容易被当成排版装饰，
            # 只有进入「数据源状态提醒」才会被当成需要处理的事项。
            for kind, label in (("blog", "博客自动生成（Hugo）"),
                                ("report", "日报自动推送（Feishu）"),
                                ("social", "社媒分发工作流")):
                if data.get(f"gh_{kind}_success") is False:
                    _fc = data.get(f"gh_{kind}_failure_count") or 1
                    _lft = data.get(f"gh_{kind}_latest_failure_time") or ""
                    _lft_s = f"，最近失败 {_lft[:10]}" if _lft else ""
                    _wf_alert = (f"🔴 {label}在跑但失败：{data.get('gh_query_window_days', 2)} "
                                 f"天内 {_fc} 次失败{_lft_s}，请检查 workflow 日志")
                    data.setdefault("data_status", []).append(_wf_alert)
                    print(f"   ⚠️ {_wf_alert}")
        

        # 7.5 AI Agent 健康监控
        try:
            data["agent_health"] = check_agent_health()
            print(f"   ✅ Agent健康: {data['agent_health']['overall']} ({data['agent_health']['healthy_count']}/8正常)")
        except Exception as e:
            print(f"   ⚠️ Agent健康监控失败: {e}")
            data["agent_health"] = None

        # 7.6 Site Health 巡检结果
        # P1 FIX 2026-10-15: 原逻辑 sorted(glob) 取最后一个文件，但
        # site_health_audit.json 字母序排在 site_health_2026-*.json 之后（2 < a），
        # 会被误选。且 CI checkout 可能不含 reports/site_health/（site-health-daily
        # 00:00 跑但 02:25 才 commit，日报 00:30 跑时 latest 文件还是前一天的）。
        # 修复：只取带日期的 site_health_YYYY-MM-DD.json，排除 audit 文件；
        # 若日期文件不存在，fallback 到 site_health_audit.json。
        try:
            import glob as _glob
            import re as _re
            sh_dir = str(BLOG_ROOT / "reports" / "site_health")
            all_sh_files = _glob.glob(f"{sh_dir}/site_health_*.json")
            # 只保留带日期的文件（site_health_2026-10-15.json），排除 site_health_audit.json
            dated_files = [f for f in all_sh_files if _re.search(r'site_health_\d{4}-\d{2}-\d{2}\.json$', f)]
            if dated_files:
                sh_path = sorted(dated_files)[-1]
            elif all_sh_files:
                # 只有 audit 文件，fallback 到它
                sh_path = all_sh_files[-1]
            else:
                sh_path = None
            
            if sh_path:
                with open(sh_path, encoding="utf-8") as f:
                    sh_report = json.load(f)
                if "summary" in sh_report:
                    data["site_health"] = sh_report["summary"]
                    sh = sh_report["summary"]
                    print(f"   SiteHealth: {sh['total_issues']} issues, auto-fixed {sh['auto_fixed']}, pending {sh['need_manual']} (from {sh_path.split('/')[-1]})")
                else:
                    print(f"   ⚠️ SiteHealth: {sh_path.split('/')[-1]} 无 summary 字段")
                    data["site_health"] = None
            else:
                print(f"   ⚠️ SiteHealth: {sh_dir} 无 site_health_*.json 文件")
                data["site_health"] = None
        except Exception as e:
            print(f"   ⚠️ SiteHealth read failed: {e}")
            data["site_health"] = None

        # 8. 统计总问题数和总佣金
        data["total_content_issues"] = data["placeholder_articles"] + data["empty_links"] + data["missing_alt"]
        data["affiliate_revenue"] = data.get("tp_revenue", 0) + data.get("nord_revenue", 0)

        # 2.0: 附加统一 KPI 快照（GSC/收入缓存回退与状态标签）。
        # 必须在 generate_advice 之前：建议生成需要 28 天缓存窗口来区分
        # 「昨日曝光为 0 = GSC 数据延迟」与「昨日确实无曝光」——顺序反了会
        # 让数据延迟被当成业务信号。
        data["reporting_snapshot"] = load_reporting_snapshot()

        # 9. 当期 OKR 进度速览（季度目标）
        # 2026-12-23：OKR 表与待办列表此前用的是两套口径——表里用原始 visitors
        # （51 人 / 100% ✅），待办用 engaged_visitors（10 人 / 33% 🟠），
        # 同一份日报自相矛盾。根因是 12-21 只改了 build_okr_progress，
        # 而表由 build_okr_section 渲染，它直接吃原始 data。
        # 现在把口径计算提到这里，两处共用 _okr_input。
        _okr_input = data
        if data.get("engaged_visitors") is not None:
            _okr_input = dict(data)
            _okr_input["visitors"] = data["engaged_visitors"]
        # fix_daily_okr_signal：修正「日新增文章 0篇/1篇 = 0% 却标 🟢」的假绿。
        data["okr_section"] = fix_daily_okr_signal(
            okr_utils.build_okr_section(_okr_input, "daily"))

        # 10. 自动运营建议（基于真实数据精准生成）
        advice_items = report_advice.generate_advice(data, "daily")
        data["advice_section"] = report_advice.advice_section(data, "daily")

        # 7. 高优先级待办 = 内容巡检 + OKR 完成率 + 运营建议 三源打通（告警-待办闭环）
        # P1 修复：三源待办（base_todos 常规项 + OKR/建议带图标项）合并去重后，
        # 必须按严重度统一排序。否则 base_todos 的常规待办（无图标前缀，rank=3）
        # 会无条件排在前面，把 🟠/🔴 的生产中断/业务差距压在后面（10-10 日报
        # "审核 1 篇草稿"排在 #1 即此 bug）。_todo_severity_rank 见 L381。
        base_todos = self._generate_todos(data)
        # 口径见上方第 9 步的注释：两处必须共用 _okr_input，否则日报自相矛盾。
        okr_progress = okr_utils.build_okr_progress(_okr_input, "daily")
        merged_todos = base_todos + generate_priority_tasks(okr_progress, advice_items)
        seen, todos = set(), []
        for t in merged_todos:
            if t not in seen:
                seen.add(t)
                todos.append(t)
        todos.sort(key=_todo_severity_rank)  # 稳定排序：🔴>🟠>🟡>⏳常规，同 rank 保原序
        data["high_priority_todos"] = todos[:8]

        # 11. 社媒日报数据（昨日窗口）。失败不阻断日报，卡片侧渲染占位板块。
        # 数据源与周/月/季/年报统一为 social_period_summary(1, end=yesterday)：
        # 以 reports/social/social_performance_history.json 为主（唯一含真实曝光/
        # 点击/点赞/评论/转发的来源）。注意必须传 end=昨日——默认 end=today 会把
        # 窗口落在今天，日报是「昨日数据」会拿错一天。
        try:
            from social_reports import social_period_summary
            _yesterday = date.today() - timedelta(days=1)
            _sd = social_period_summary(1, end=_yesterday)
            data["social_daily"] = _sd
            print(f"11️⃣ 社媒日报数据: {_sd.get('total_published', 0)} 条 | "
                  f"曝光 {_sd.get('total_impressions', 0)} | 互动 "
                  f"{_sd.get('total_likes', 0) + _sd.get('total_comments', 0) + _sd.get('total_shares', 0)}")
        except Exception as _e:
            data["social_daily"] = None
            print(f"   ⚠️ 社媒日报数据不可用: {_e}")

        return data
    
    def _fetch_cloudflare(self) -> dict:
        """获取 Cloudflare 流量数据（使用 GraphQL API）"""
        if not CLOUDFLARE_API_TOKEN or not CLOUDFLARE_ZONE_ID:
            print("   ⚠️ Cloudflare API Token 未配置")
            return None
        
        try:
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            two_days_ago = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
            
            # 使用 Cloudflare GraphQL API
            url = "https://api.cloudflare.com/client/v4/graphql"
            headers = {
                "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
                "Content-Type": "application/json"
            }
            
            query = f"""{{
                viewer {{
                    zones(filter: {{zoneTag: "{CLOUDFLARE_ZONE_ID}"}}) {{
                        httpRequests1dGroups(
                            limit: 2,
                            filter: {{date_geq: "{two_days_ago}", date_leq: "{yesterday}"}},
                            orderBy: [date_ASC]
                        ) {{
                            dimensions {{ date }}
                            sum {{ requests pageViews }}
                            uniq {{ uniques }}
                        }}
                    }}
                }}
            }}"""
            
            print(f"   🔍 正在调用 Cloudflare GraphQL API ({yesterday})...")
            response = requests.post(url, headers=headers, json={"query": query}, timeout=30)
            
            if response.status_code == 200:
                result = response.json()
                data = result.get("data", {}).get("viewer", {}).get("zones", [])
                
                if not data:
                    print("   ⚠️ Cloudflare GraphQL 返回空数据")
                    return None
                
                groups = data[0].get("httpRequests1dGroups", [])
                
                yesterday_requests = 0
                yesterday_pageviews = 0
                yesterday_uniques = 0
                two_days_ago_requests = 0
                
                for group in groups:
                    date = group.get("dimensions", {}).get("date", "")
                    req = int(group.get("sum", {}).get("requests", 0))
                    pv = int(group.get("sum", {}).get("pageViews", 0))
                    uv = int(group.get("uniq", {}).get("uniques", 0))
                    
                    if date == yesterday:
                        yesterday_requests = req
                        yesterday_pageviews = pv
                        yesterday_uniques = uv
                    elif date == two_days_ago:
                        two_days_ago_requests = req
                
                # 计算同比
                trend = "N/A"
                if two_days_ago_requests > 0:
                    change = ((yesterday_requests - two_days_ago_requests) / two_days_ago_requests) * 100
                    trend = f"+{change:.1f}%" if change >= 0 else f"{change:.1f}%"
                
                print(f"   ✅ Cloudflare 数据: {yesterday_uniques} 访客, {yesterday_requests} 请求, {yesterday_pageviews} 浏览量")
                
                return {
                    "visitors": yesterday_uniques,
                    "requests": yesterday_requests,
                    "pageviews": yesterday_pageviews,
                    "visitors_trend": trend,
                    "top_pages": []
                }
            else:
                print(f"   ⚠️ Cloudflare GraphQL API 响应: {response.status_code}")
                        
        except Exception as e:
            print(f"   ⚠️ Cloudflare API 获取失败: {e}")
        
        return None
    
    def _fetch_gsc(self) -> dict:
        """获取 Google Search Console 数据（昨日 + Top关键词 + CTR + 周同比 + 月同比）"""
        if not GSC_SERVICE_ACCOUNT_JSON or not HAS_GOOGLE_AUTH:
            print("   ⚠️ GSC: 服务账号未配置")
            return None
        
        try:
            from googleapiclient.discovery import build
            
            # 窗口口径（2026-09-18 修复）：见 gsc_windows() 的说明。
            # 主窗口 7 天止于 D-3（已定稿）；单日查询恒空会把真实曝光抹成 0。
            _w = gsc_windows()
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            window_start, window_end = _w["window_start"], _w["window_end"]
            prev7_start, prev7_end = _w["prev7_start"], _w["prev7_end"]
            prev4w_start, prev4w_end = _w["prev4w_start"], _w["prev4w_end"]

            print(f"   🔍 正在调用 GSC API（主窗口 {window_start} ~ {window_end}）...")
            
            service_account_info = self._load_gsc_service_account()
            if not service_account_info:
                return None
            
            credentials = service_account.Credentials.from_service_account_info(
                service_account_info,
                scopes=["https://www.googleapis.com/auth/webmasters.readonly"]
            )
            credentials.refresh(Request())
            
            service = build("searchconsole", "v1", credentials=credentials)
            # 站点候选：优先使用配置的 GSC_SITE_URL（.env/CI 环境变量），回退域属性；支持逗号分隔多候选
            site_candidates = []
            for s in str(GSC_SITE_URL or "").split(","):
                s = s.strip()
                if s and s not in site_candidates:
                    site_candidates.append(s)
            default_domain = "sc-domain:chinaboundtravel.com"
            if default_domain not in site_candidates:
                site_candidates.append(default_domain)
            site_url = None
            for candidate in site_candidates:
                try:
                    service.sites().get(siteUrl=candidate).execute()
                    site_url = candidate
                    print(f"   ✅ GSC 站点验证通过: {candidate}")
                    break
                except Exception:
                    print(f"   ⚠️ GSC 站点不可用: {candidate}")
            if not site_url:
                print(f"   ❌ 所有 GSC 站点候选均不可用: {site_candidates}")
                print(f"   ❌ 请确认服务账号 {service_account_info.get('client_email', '')} 已被添加为站点所有者")
                return None
            def gsc_query(start, end, dimensions=None, row_limit=10):
                """封装 GSC 查询"""
                request_body = {
                    "startDate": start,
                    "endDate": end,
                    "type": "web",
                    "rowLimit": row_limit,
                    "dataState": "final"
                }
                if dimensions:
                    request_body["dimensions"] = dimensions
                return service.searchanalytics().query(
                    siteUrl=site_url, body=request_body
                ).execute()
            
            # === 主窗口总览（7 天滚动，已定稿数据）===
            window_response = gsc_query(window_start, window_end)
            print(f"   ✅ GSC API 调用成功")

            yesterday_impressions = 0
            yesterday_clicks = 0
            yesterday_ctr = 0.0
            window_avg_position = None
            window_rows = window_response.get("rows", []) if "rows" in window_response else []

            if window_rows:
                yesterday_impressions = int(window_rows[0].get("impressions", 0))
                yesterday_clicks = int(window_rows[0].get("clicks", 0))
                yesterday_ctr = round(float(window_rows[0].get("ctr", 0)) * 100, 2)
                window_avg_position = round(float(window_rows[0].get("position", 0)), 2)

            # === 环比：前一个 7 天窗口（不是"上周同一天"，单日对比无统计意义）===
            week_impressions = 0
            try:
                week_resp = gsc_query(prev7_start, prev7_end)
                if "rows" in week_resp:
                    week_impressions = int(week_resp["rows"][0].get("impressions", 0)) if week_resp["rows"] else 0
            except:
                pass
            week_trend = "N/A"
            if week_impressions > 0:
                w_change = ((yesterday_impressions - week_impressions) / week_impressions) * 100
                week_trend = f"+{w_change:.1f}%" if w_change >= 0 else f"{w_change:.1f}%"

            # === 月环比：4 周前的 7 天窗口（同维度，不拿 7 天比 28 天）===
            month_impressions = 0
            try:
                month_resp = gsc_query(prev4w_start, prev4w_end)
                if "rows" in month_resp:
                    month_impressions = int(month_resp["rows"][0].get("impressions", 0)) if month_resp["rows"] else 0
            except:
                pass
            month_trend = "N/A"
            if month_impressions > 0:
                m_change = ((yesterday_impressions - month_impressions) / month_impressions) * 100
                month_trend = f"+{m_change:.1f}%" if m_change >= 0 else f"{m_change:.1f}%"

            # === Top 搜索关键词 Top10（同主窗口，单日窗口拿不到）===
            top_keywords = []
            try:
                kw_response = gsc_query(window_start, window_end, dimensions=["query"], row_limit=25)
                if "rows" in kw_response:
                    for row in kw_response["rows"]:
                        keyword = row.get("keys", [""])[0] if row.get("keys") else "N/A"
                        clicks = int(row.get("clicks", 0))
                        impressions = int(row.get("impressions", 0))
                        ctr = round(float(row.get("ctr", 0)) * 100, 2)
                        position = round(float(row.get("position", 0)), 1)
                        if impressions > 0:
                            top_keywords.append({
                                "keyword": keyword,
                                "clicks": clicks,
                                "impressions": impressions,
                                "ctr": ctr,
                                "position": position
                            })
            except Exception as e:
                print(f"   ⚠️ GSC 关键词查询失败: {e}")
            
            # === 获取 sitemap 信息 + 真实索引错误数（sitemaps API 提供 errors 字段）===
            # A2 修复：这个字段量的是 sitemaps().list() 返回的 sitemap 条数，
            # 不是已索引页面数。原先命名 indexed_pages，与快照里真正的
            # indexed_pages（Pages indexed per GSC UI snapshot）同名不同义，
            # 下游任何按字段名取值的消费者都会拿 sitemap 条数当索引页数。
            # 改名为 sitemap_count；真实索引页数从快照取（见 gsc_indexed_str）。
            sitemap_count = "N/A"
            gsc_errors = None  # None=未检测；真实错误数来自 sitemaps API
            try:
                sitemaps = service.sitemaps().list(siteUrl=site_url).execute()
                if sitemaps.get("sitemap"):
                    sitemap_count = len(sitemaps["sitemap"])
                    _err_sum = 0
                    for _s in sitemaps["sitemap"]:
                        try:
                            _err_sum += int(_s.get("errors") or 0)
                        except (TypeError, ValueError):
                            pass
                    gsc_errors = _err_sum
            except Exception:
                pass
            
            print(f"   📊 GSC数据: 曝光 {yesterday_impressions:,}, 点击 {yesterday_clicks:,}, CTR {yesterday_ctr}%, 关键词 {len(top_keywords)} 个")
            
            return {
                "gsc_data_available": True,
                "sitemap_count": sitemap_count,
                "gsc_impressions": yesterday_impressions,
                "gsc_clicks": yesterday_clicks,
                "gsc_ctr": yesterday_ctr,
                "gsc_avg_position": window_avg_position,
                "gsc_window_start": window_start,
                "gsc_window_end": window_end,
                "gsc_window_days": 7,
                "gsc_errors": gsc_errors,
                "gsc_week_trend": week_trend,
                "gsc_month_trend": month_trend,
                "top_keywords": top_keywords
            }
                
        except Exception as e:
            import traceback
            print(f"   ⚠️ GSC API 获取失败: {e}")
            print(f"   ⚠️ GSC traceback: {traceback.format_exc()[-500:]}")
        
        return None
    
    def _load_service_account(self) -> dict:
        """加载服务账号信息（支持文件路径或直接JSON字符串）"""
        if not GA4_SERVICE_ACCOUNT_JSON:
            return None
        
        sa_json = GA4_SERVICE_ACCOUNT_JSON
        
        try:
            # 优先尝试直接解析为 JSON
            return json.loads(sa_json)
        except (json.JSONDecodeError, TypeError):
            pass
        
        # GitHub Secrets 存储时可能将 \n 转义为字面 \\n，尝试修复
        try:
            if "\\n" in sa_json and "BEGIN PRIVATE KEY" in sa_json:
                fixed_json = sa_json.replace("\\n", "\n")
                return json.loads(fixed_json)
        except (json.JSONDecodeError, TypeError):
            pass
        
        try:
            # 如果不是有效 JSON，尝试作为文件路径读取
            sa_path = Path(sa_json)
            if not sa_path.is_absolute():
                # 相对路径基于 BLOG_ROOT 解析
                sa_path = BLOG_ROOT / sa_path
            if sa_path.exists() and sa_path.is_file():
                with open(sa_path, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception as e:
            print(f"   ⚠️ 服务账号加载失败: {e}")
            return None

        print(f"   ⚠️ 服务账号加载失败: 无法解析 JSON 或读取文件 (路径: {sa_json})")
        return None
    
    def _load_gsc_service_account(self) -> dict:
        """加载 GSC 服务账号信息（独立于 GA4）
        如果 GSC_SERVICE_ACCOUNT_JSON 加载失败，回退到 GA4 服务账号（两者通常使用同一账号）
        """
        # 优先尝试 GSC 专用配置
        if GSC_SERVICE_ACCOUNT_JSON:
            sa_json = GSC_SERVICE_ACCOUNT_JSON

            try:
                return json.loads(sa_json)
            except (json.JSONDecodeError, TypeError):
                pass

            try:
                if "\\n" in sa_json and "BEGIN PRIVATE KEY" in sa_json:
                    fixed_json = sa_json.replace("\\n", "\n")
                    return json.loads(fixed_json)
            except (json.JSONDecodeError, TypeError):
                pass

            try:
                sa_path = Path(sa_json)
                if not sa_path.is_absolute():
                    sa_path = BLOG_ROOT / sa_path
                if sa_path.exists() and sa_path.is_file():
                    with open(sa_path, "r", encoding="utf-8") as f:
                        return json.load(f)
            except Exception as e:
                print(f"   ⚠️ GSC 服务账号文件读取失败: {e}")

            print(f"   ⚠️ GSC 服务账号加载失败，尝试回退到 GA4 服务账号...")

        # Fallback: 使用 GA4 服务账号（本地两者用同一文件，GitHub Actions 中 GA4 可能已配置）
        if GA4_SERVICE_ACCOUNT_JSON:
            ga4_info = self._load_service_account()
            if ga4_info:
                print(f"   ✅ GSC 回退到 GA4 服务账号成功")
                return ga4_info

        print(f"   ⚠️ GSC: 服务账号未配置且 GA4 回退也失败")
        return None
    
    def _get_ga4_auth_headers(self) -> dict:
        """获取 GA4 API 认证 headers（复用认证逻辑）"""
        if not GA4_SERVICE_ACCOUNT_JSON or not HAS_GOOGLE_AUTH:
            print("   ⚠️ GA4: 服务账号未配置")
            return None
        
        try:
            service_account_info = self._load_service_account()
            if not service_account_info:
                return None
            
            credentials = service_account.Credentials.from_service_account_info(
                service_account_info,
                scopes=["https://www.googleapis.com/auth/analytics.readonly"]
            )
            credentials.refresh(Request())
            return {
                "Authorization": f"Bearer {credentials.token}",
                "Content-Type": "application/json"
            }
        except Exception as e:
            print(f"   ⚠️ GA4 认证失败: {e}")
            return None
    
    def _ga4_run_report(self, headers: dict, payload: dict) -> dict:
        """执行 GA4 runReport 请求"""
        url = f"https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY_ID}:runReport"
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code == 200:
            return resp.json()
        print(f"   ⚠️ GA4 API 响应 {resp.status_code}: {resp.text[:200]}")
        return None
    
    def _assess_bot_traffic(self, top_channels, top_countries,
                            users, sessions, pageviews,
                            bounce_rate, engagement_rate,
                            avg_duration=None, avg_duration_7d=None,
                            crawler_referrers=None,
                            engaged_sessions=None) -> dict:
        """判断当日流量是否主要由机器/自刷流量构成（无需 IP，基于维度+比率特征）。

        为什么不用 IP：GA4 隐私上不出 IP，IP 排除需精确段（配错会误杀真实访客，
        是破坏性操作）。此方法用"无外部来源 + 全跳出零阅读 + 1:1:1 + 地区离散"
        四个可观测特征给出保守判断，命中越多越像机器流量，供日报标注，不自动剔除。

        返回 {suspect: bool, reasons: [..], detail: str}。流量极小（会话<5）时
        特征不具统计意义，标 low_confidence，避免拿 3 个会话下"全是机器"结论。

        2026-12-18 补充特征 5-7：原 4 条只覆盖「浅层爬虫」（全 Direct、全跳出、
        1:1:1、地区离散）。12-17 出现的是另一类——内部/团队深度访问：China 访客
        从平时 1-2 人跳到 10 人（48%）、平均时长 121 秒（平时 7-27 秒）、Direct
        95% 且每会话 1.42 页。这些特征一条都没命中，日报把「内部流量」当成
        「日环比 +10.5%、周同比 +133.3% 的真实增长」报了出去。
        """
        reasons = []

        # 1. 渠道：无外部来源（Organic/Referral/Paid 全 0，只剩 Direct）
        external = 0
        for c in top_channels or []:
            if c.get("channel", "").lower() in ("direct", "(none)", ""):
                continue
            external += int(c.get("users", 0) or 0)
        total_users = sum(int(c.get("users", 0) or 0) for c in top_channels) if top_channels else users
        if total_users > 0 and external == 0:
            reasons.append("100% 无外部来源（Organic/Referral/Paid=0，全 Direct，无 referrer/UTM）")

        # 2. 全跳出零阅读
        if (bounce_rate or 0) >= 95 and (engagement_rate or 0) <= 5:
            reasons.append(f"跳出率 {bounce_rate}% + 互动率 {engagement_rate}%（全跳出、零阅读）")

        # 3. 1:1:1（会话=访客=页浏览，每会话恰好 1 页）
        if users and sessions and pageviews and users == sessions == pageviews:
            reasons.append(f"访客=会话=页浏览={users}（每会话恰好 1 页，脚本/监控特征）")

        # 4. 地区离散：主力 1 国 + 多个各 1 人的零散国家
        if top_countries:
            one_person = [c for c in top_countries if int(c.get("users", 0) or 0) == 1]
            if len(one_person) >= 3:
                reasons.append(f"{len(one_person)} 个国家各仅 1 人（离散，机器/代理流量特征）")

        # 5. 同国聚集：主力国家占比过高（团队/办公室集中访问，非自然地理分布）
        #    阈值 45%：正常英文站的头部国家通常 20-35%，跨 45% 说明流量源单一。
        # 分母用 users（GA4 总访客），不能用 total_users——后者是渠道合计，
        # 含 Unassigned 归因伪影会偏大（12-17: 渠道合计 23 vs 总访客 21），
        # 会把 47.6% 稀释成 43.5% 从而漏判。
        _uc = int(users or 0) or total_users
        if top_countries and _uc > 0:
            _top = max(top_countries, key=lambda c: int(c.get("users", 0) or 0))
            _tu = int(_top.get("users", 0) or 0)
            if _tu >= 8 and _tu / _uc >= 0.45:
                reasons.append(
                    f"{_top.get('country')} 单国 {_tu}/{_uc} 人"
                    f"（{_tu/_uc*100:.0f}%，同国聚集，疑似团队/办公室出口 IP）")

        # 6. 时长异常长：远高于自身 7 日滚动均值（内部人员逐页细读的特征）
        if avg_duration and avg_duration_7d and avg_duration_7d > 0:
            _ratio = float(avg_duration) / float(avg_duration_7d)
            if _ratio >= 3.0 and float(avg_duration) >= 90:
                reasons.append(
                    f"平均时长 {avg_duration:.0f}s = 7日滚动 {avg_duration_7d:.0f}s 的 "
                    f"{_ratio:.1f} 倍（深度浏览异常，非自然访客分布）")

        # 7. 直连 + 多页：几乎全 Direct 却每会话 >1.3 页（内部巡检/自测特征；
        #    偶发直连访客通常只看一页就跳出）
        if top_channels and sessions:
            _direct = sum(int(c.get("users", 0) or 0) for c in top_channels
                          if c.get("channel", "").lower() == "direct")
            _pps = (pageviews or 0) / sessions
            if _uc > 0 and _direct / _uc >= 0.90 and _pps >= 1.3:
                reasons.append(
                    f"Direct {_direct}/{_uc} 人"
                    f"（{_direct/_uc*100:.0f}%）且每会话 {_pps:.2f} 页"
                    f"（直连却翻多页，内部巡检/自测特征）")

        # 8. 零互动引荐域名（爬虫指纹）：某个域名送来 >=3 个会话却 0 个
        #    engagedSessions。真实来源即使转化差也几乎不会全零互动。
        #    2026-12-19 新增：12-18 的 aocr.org（9 会话 / 0 互动 / 0 秒 /
        #    每会话 1 页，分散 9 个页面）靠这条才能被抓到，前 7 条全部漏判。
        # 防御性过滤：direct / (not set) / 空 无法归因，不能当作可剔除来源，
        # 会话 <3 的样本太小（真实用户点开就走也是这个形态）。
        # 调用方 _fetch_ga4 已过滤一遍，这里再挡一次——否则将来换调用方
        # 或有人直接把 GA4 原始行传进来，就会误删真实访客。
        _cr = [c for c in (crawler_referrers or [])
               if (c.get("source") or "").lower()
               not in ("(direct)", "(not set)", "direct", "none", "")
               and int(c.get("sessions", 0) or 0) >= 3]
        if _cr:
            _cr = sorted(_cr, key=lambda x: -x["sessions"])
            _top_cr = _cr[0]
            _detail = "、".join(
                f"{c['source']}({c['sessions']}会话)" for c in _cr[:3])
            reasons.append(
                f"{len(_cr)} 个引荐域名零互动共 {sum(c['sessions'] for c in _cr)} 会话："
                f"{_detail}（有 referrer 却 0 互动，爬虫/抓取器特征）")

        # 9. 整体互动率地板：engagedSessions/sessions 过低说明多数会话是空跑。
        #    单列出来是因为它不依赖任何单一维度，是最后一层兜底。
        if sessions and engaged_sessions is not None and sessions >= 20:
            _eng_ratio = engaged_sessions / sessions
            if _eng_ratio < 0.30:
                reasons.append(
                    f"仅 {engaged_sessions}/{sessions} 个会话有互动"
                    f"（{_eng_ratio*100:.0f}%，<30% 地板，多数会话空跑）")

        # 10. 直连占比高 + 互动率低（2026-12-21 新增）
        #     12-20 的真实形态：16/21 会话是 Direct，全部 0 秒 0 互动，分散在
        #     9 个国家 12 个落地页。但特征 8（零互动引荐域名）抓不到它——因为
        #     Direct 没有 referrer 可归因，我当时特意把 direct 排除在剔除之外
        #     以免误伤真实访客，结果 76% 的噪音正好全走这条盲道。
        #     这条不依赖 referrer，只看「直连占比 × 整体互动率」这个组合。
        if top_channels and _uc > 0 and sessions:
            _direct = sum(int(c.get("users", 0) or 0) for c in top_channels
                          if c.get("channel", "").lower() == "direct")
            _dshare = _direct / _uc
            if _dshare >= 0.70 and (engagement_rate or 0) < 35:
                reasons.append(
                    f"Direct {_direct}/{_uc} 人（{_dshare*100:.0f}%）且整体互动率仅 "
                    f"{engagement_rate}%（直连为主却几乎无互动，疑似抓取/预览器）")

        low_confidence = (sessions or 0) < 5
        suspect = len(reasons) >= 2  # 命中 ≥2 个特征才判机器流量，避免单特征误判
        detail = ("; ".join(reasons)) if reasons else "未发现明显机器流量特征"
        return {
            "suspect": suspect,
            "low_confidence": low_confidence,
            "reasons": reasons,
            "detail": detail,
            "note": "基于维度特征推断，非 IP 级确认。内部自动化源已根治（站内工具不再上报 GA4）；"
                    "剩余多为外部爬虫（IP 不固定，GA4 IP 过滤治不了），无法根除，属互联网常态。",
        }

    def _fetch_ga4(self) -> dict:
        """获取 GA4 数据（昨日 + 周同比 + 月同比 + 流量来源 + 互动指标）"""
        if not GA4_PROPERTY_ID:
            print("   ⚠️ GA4 Property ID 未配置")
            return None
        
        try:
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            two_days_ago = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
            # 周同比：上周同日（D-7）；月同比：上月同日（D-30）
            # D 指昨天（yesterday = now-1），所以 D-7 = now-8、D-30 = now-31。
            # 2026-12-17 修复：原实现写成 now-7 / now-30，等于拿「昨天」跟
            # 「上周的前一天 / 上月的前一天」比，整体错位一天。实测 12-16(19人)
            # 对比 now-7 的 12-10(9人) 得出 +111.1%，而正确的上周同日 12-09 是
            # 22 人，真实同比为 -13.6%——把「下降」报成了「翻倍增长」。
            last_week_day = (datetime.now() - timedelta(days=8)).strftime("%Y-%m-%d")
            last_month_day = (datetime.now() - timedelta(days=31)).strftime("%Y-%m-%d")
            
            print(f"   🔍 正在调用 GA4 API ({yesterday})...")
            
            headers = self._get_ga4_auth_headers()
            if not headers:
                return None
            
            print("   ✅ GA4 服务账号认证成功")
            
            # === 核心指标：昨日 vs 前日 ===
            # 注意：GA4 Data API 多 dateRange 查询返回的行序不保证与请求顺序一致（实测为逆序），
            # 若直接取 rows[0] 会把前日数据当成昨日。改为两次独立单日期查询，确保不错位。
            core_metrics = [
                {"name": "activeUsers"},
                {"name": "sessions"},
                {"name": "screenPageViews"},
                {"name": "engagementRate"},
                {"name": "averageSessionDuration"},
                {"name": "bounceRate"}
            ]

            def query_day(day: str):
                """单日期查询核心指标，返回 metricValues 列表或 None"""
                payload = {
                    "dateRanges": [{"startDate": day, "endDate": day}],
                    "metrics": core_metrics,
                    "dimensions": []
                }
                res = self._ga4_run_report(headers, payload)
                if not res or "rows" not in res or not res["rows"]:
                    return None
                return res["rows"][0].get("metricValues", [])

            yesterday_vals = query_day(yesterday)
            if yesterday_vals is None:
                print(f"   ⚠️ GA4 核心指标返回空数据（{yesterday}）")
                return None

            print(f"   📤 GA4 昨日({yesterday})指标: {[v.get('value') for v in yesterday_vals]}")
            yesterday_users = int(yesterday_vals[0].get("value", "0"))
            yesterday_sessions = int(yesterday_vals[1].get("value", "0"))
            yesterday_pageviews = int(yesterday_vals[2].get("value", "0"))
            yesterday_engagement = self._parse_ga4_rate(yesterday_vals[3].get("value", "0"))
            yesterday_avg_duration = int(float(yesterday_vals[4].get("value", "0")))
            yesterday_bounce = self._parse_ga4_rate(yesterday_vals[5].get("value", "0"))

            two_days_ago_vals = query_day(two_days_ago)
            two_days_ago_users = 0
            if two_days_ago_vals:
                two_days_ago_users = int(two_days_ago_vals[0].get("value", "0"))

            day_trend = "N/A"
            if two_days_ago_users > 0:
                change = ((yesterday_users - two_days_ago_users) / two_days_ago_users) * 100
                day_trend = f"+{change:.1f}%" if change >= 0 else f"{change:.1f}%"

            print(f"   📊 GA4 核心数据: {yesterday_users} 访客, {yesterday_sessions} 会话, 跳出率 {yesterday_bounce}%")

            # === 7 日滚动口径（D-7..D-1）===
            # 单日样本常只有 1-15 会话，跳出率天天 >80% 属噪声。
            # report_advice.generate_advice 的跳出率/时长告警改用此滚动口径 + 最低会话门槛；
            # 单日值仍原样展示在流量总览里，不做隐藏。
            roll_start = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
            roll_result = self._ga4_run_report(headers, {
                "dateRanges": [{"startDate": roll_start, "endDate": yesterday}],
                "metrics": core_metrics,
                "dimensions": []
            })
            roll_vals = roll_result.get("rows", [{}])[0].get("metricValues") if (roll_result and roll_result.get("rows")) else None
            if roll_vals:
                print(f"   📤 GA4 7日滚动({roll_start}~{yesterday}): {[v.get('value') for v in roll_vals]}")
            else:
                print("   ⚠️ GA4 7日滚动口径返回空数据，告警回退到单日值")
            
            # === 周同比（昨日 vs 上周同日 D-7） ===
            week_payload = {
                "dateRanges": [
                    {"startDate": last_week_day, "endDate": last_week_day}
                ],
                "metrics": [{"name": "activeUsers"}],
                "dimensions": []
            }
            week_result = self._ga4_run_report(headers, week_payload)
            week_users = 0
            if week_result and "rows" in week_result:
                week_users = int(week_result["rows"][0].get("metricValues", [{}])[0].get("value", "0"))
            week_trend = "N/A"
            if week_users > 0:
                w_change = ((yesterday_users - week_users) / week_users) * 100
                week_trend = f"+{w_change:.1f}%" if w_change >= 0 else f"{w_change:.1f}%"
            
            # === 月同比（昨日 vs 上月同日 D-30） ===
            month_payload = {
                "dateRanges": [
                    {"startDate": last_month_day, "endDate": last_month_day}
                ],
                "metrics": [{"name": "activeUsers"}],
                "dimensions": []
            }
            month_result = self._ga4_run_report(headers, month_payload)
            month_total = 0
            if month_result and "rows" in month_result:
                month_total = int(month_result["rows"][0].get("metricValues", [{}])[0].get("value", "0"))
            month_trend = "N/A"
            if month_total > 0:
                m_change = ((yesterday_users - month_total) / month_total) * 100
                month_trend = f"+{m_change:.1f}%" if m_change >= 0 else f"{m_change:.1f}%"
            
            # === 流量来源渠道 Top5 ===
            channel_payload = {
                "dateRanges": [{"startDate": yesterday, "endDate": yesterday}],
                # engagedSessions：2026-12-23 加。运营建议里的「自然搜索占比」
                # 此前用 activeUsers 做分子分母，两边都含爬虫——12-22 报
                # 「4/51 人（8%）」，而真实有互动的自然搜索只有 1 个会话。
                # 有了这个字段就能算有效口径，不必再拿被污染的分母下结论。
                "metrics": [{"name": "activeUsers"}, {"name": "sessions"},
                            {"name": "engagedSessions"}],
                "dimensions": [{"name": "sessionDefaultChannelGroup"}],
                "orderBys": [{"metric": {"metricName": "activeUsers"}, "desc": True}],
                "limit": 5
            }
            channel_result = self._ga4_run_report(headers, channel_payload)
            top_channels = []
            if channel_result and "rows" in channel_result:
                for row in channel_result["rows"]:
                    ch_name = row.get("dimensionValues", [{}])[0].get("value", "N/A")
                    ch_users = int(row.get("metricValues", [{}])[0].get("value", "0"))
                    ch_sessions = int(row.get("metricValues", [{}])[1].get("value", "0"))
                    ch_engaged = int(row.get("metricValues", [{}, {}, {}])[2].get("value", "0")) \
                        if len(row.get("metricValues", [])) > 2 else 0
                    top_channels.append({"channel": ch_name, "users": ch_users,
                                         "sessions": ch_sessions, "engaged": ch_engaged})
            
            # === 零互动引荐域名（爬虫指纹）===
            # 2026-12-19：12-18 有 32 访客、OKR 报 100% 达标，实际 36 个会话里
            # 只有 10 个 engagedSessions。元凶是 aocr.org 一家送来 9 个会话：
            # 每会话 0 秒、0 互动、恰好 1 页，且分散在 9 个不同页面（9-01 至今
            # 仅出现过这一天）。而 _assess_bot_traffic 原有 7 个特征一条都没命中，
            # 于是爬虫被当成真实增长写进日报。
            # 这里按 source 维度取 engagedSessions，找出「有明确 referrer、
            # 会话>=3、但零互动」的域名——真实用户极少出现这种形态。
            # 只剔除带明确 referrer 的会话；direct / (not set) 不参与剔除，
            # 因为它们无法归因到具体来源，误删会伤到真实访客。
            referrer_payload = {
                "dateRanges": [{"startDate": yesterday, "endDate": yesterday}],
                "metrics": [{"name": "sessions"}, {"name": "activeUsers"},
                            {"name": "engagedSessions"}],
                "dimensions": [{"name": "sessionSource"}],
                "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
                "limit": 50,
            }
            referrer_result = self._ga4_run_report(headers, referrer_payload)
            crawler_referrers = []
            if referrer_result and "rows" in referrer_result:
                for row in referrer_result["rows"]:
                    src = row.get("dimensionValues", [{}])[0].get("value", "")
                    mv = row.get("metricValues", [])
                    r_sess = int(mv[0].get("value", "0")) if len(mv) > 0 else 0
                    r_users = int(mv[1].get("value", "0")) if len(mv) > 1 else 0
                    r_eng = int(mv[2].get("value", "0")) if len(mv) > 2 else 0
                    if not src or src.lower() in ("(direct)", "(not set)", "direct", ""):
                        continue
                    if r_sess >= 3 and r_eng == 0:
                        crawler_referrers.append({
                            "source": src, "sessions": r_sess, "users": r_users,
                        })
            crawler_sessions = sum(c["sessions"] for c in crawler_referrers)
            crawler_users = sum(c["users"] for c in crawler_referrers)

            # === Top 国家/地区 Top5 ===
            country_payload = {
                "dateRanges": [{"startDate": yesterday, "endDate": yesterday}],
                "metrics": [{"name": "activeUsers"}],
                "dimensions": [{"name": "country"}],
                "orderBys": [{"metric": {"metricName": "activeUsers"}, "desc": True}],
                "limit": 5
            }
            country_result = self._ga4_run_report(headers, country_payload)
            top_countries = []
            if country_result and "rows" in country_result:
                for row in country_result["rows"]:
                    country = row.get("dimensionValues", [{}])[0].get("value", "N/A")
                    users = int(row.get("metricValues", [{}])[0].get("value", "0"))
                    top_countries.append({"country": country, "users": users})
            
            # === Top 页面 Top10 ===
            pages_payload = {
                "dateRanges": [{"startDate": yesterday, "endDate": yesterday}],
                "metrics": [{"name": "screenPageViews"}],
                "dimensions": [{"name": "pagePath"}, {"name": "pageTitle"}],
                "orderBys": [{"metric": {"metricName": "screenPageViews"}, "desc": True}],
                "limit": 10
            }
            pages_result = self._ga4_run_report(headers, pages_payload)
            top_pages = []
            if pages_result and "rows" in pages_result:
                for row in pages_result["rows"]:
                    dims = row.get("dimensionValues", [])
                    path = dims[0].get("value", "") if len(dims) > 0 else ""
                    title = dims[1].get("value", "") if len(dims) > 1 else ""
                    views = int(row.get("metricValues", [{}])[0].get("value", "0"))
                    if path and views > 0:
                        top_pages.append({"path": path, "title": title, "views": views})
            # 按 path 去重：同一路径因 pageTitle 不同产生多条时只保留 views 最高的一条
            top_pages = self._dedup_top_pages(top_pages)

            # === 机器/自刷流量特征判断（基于维度+比率，无需 IP；IP 排除仍是正解）===
            # engagedSessions 总量：GA4 的 engagementRate 定义就是
            # engagedSessions / sessions，故可直接推算，省一次 API 调用。
            _engaged_total = int(round((yesterday_engagement or 0) / 100
                                       * (yesterday_sessions or 0)))
            bot_assessment = self._assess_bot_traffic(
                top_channels, top_countries,
                yesterday_users, yesterday_sessions, yesterday_pageviews,
                yesterday_bounce, yesterday_engagement,
                avg_duration=yesterday_avg_duration,
                avg_duration_7d=(float(roll_vals[4].get("value", "0"))
                                 if roll_vals else None),
                crawler_referrers=crawler_referrers,
                engaged_sessions=_engaged_total,
            )
            # 剔除爬虫后的真实值。原始值保留不覆盖，否则会破坏与历史日报的
            # 环比可比性（昨天的数字含爬虫，今天不含）。两个值同时输出，
            # 由渲染层决定用哪个：OKR 达标用 clean，趋势对比用原始。
            clean_users = max(0, (yesterday_users or 0) - crawler_users)
            clean_sessions = max(0, (yesterday_sessions or 0) - crawler_sessions)

            return {
                "report_date": yesterday,
                "visitors": yesterday_users,
                "sessions": yesterday_sessions,
                "requests": yesterday_pageviews,
                "visitors_trend": day_trend,
                "week_trend": week_trend,
                "month_trend": month_trend,
                "bounce_rate": yesterday_bounce,
                "avg_session_duration": yesterday_avg_duration,
                "engagement_rate": yesterday_engagement,
                # 7 日滚动口径；core_metrics 顺序: activeUsers, sessions, screenPageViews,
                # engagementRate, averageSessionDuration, bounceRate
                "bounce_rate_7d": self._parse_ga4_rate(roll_vals[5].get("value", "0")) if roll_vals else yesterday_bounce,
                "engagement_rate_7d": self._parse_ga4_rate(roll_vals[3].get("value", "0")) if roll_vals else yesterday_engagement,
                # 不截断：截断会把 174.89 -> 174，且低值（如 0.5）会变成 0 造成误判
                "avg_session_duration_7d": float(roll_vals[4].get("value", "0")) if roll_vals else yesterday_avg_duration,
                "sessions_7d": int(roll_vals[1].get("value", "0")) if roll_vals else yesterday_sessions,
                "visitors_7d": int(roll_vals[0].get("value", "0")) if roll_vals else yesterday_users,
                "top_channels": top_channels,
                "top_countries": top_countries,
                "top_pages": top_pages,
                "bot_traffic_assessment": bot_assessment,
                # 爬虫剔除结果（2026-12-19 新增）
                "crawler_referrers": crawler_referrers,
                "crawler_sessions": crawler_sessions,
                "crawler_users": crawler_users,
                "clean_visitors": clean_users,
                "clean_sessions": clean_sessions,
                "engaged_sessions": _engaged_total,
                # 真实访客锚点（2026-12-21）：engagedSessions 是 GA4 直接测量值，
                # 定义是有互动会话（>10 秒 / ≥2 页 / 有转化事件），不是估算。
                # 用它取代 activeUsers 作为「真人」口径：12-18~20 实测每天
                # 70-80% 会话是 0 秒 0 互动，activeUsers 系统性虚高约 5 倍。
                # 注：这是会话级而非用户级；本站每个真实访客基本 1 个会话，
                # 两者近似相等，且会话级是可测的、不需要二次估算。
                "engaged_visitors": _engaged_total,
                "noise_ratio": round(
                    1 - (_engaged_total / (yesterday_sessions or 1)), 4),
            }
                
        except Exception as e:
            import traceback
            print(f"   ⚠️ GA4 API 获取失败: {e}")
            print(f"   ⚠️ GA4 traceback: {traceback.format_exc()[-500:]}")
        
        return None
    
    def _fetch_ga4_local_fallback(self) -> dict | None:
        """P3 FIX 2026-10-15: GA4 API 失败时，回退读本地 ga4_real_data.json 缓存。
        
        CI 的 GA4_SERVICE_ACCOUNT_JSON 可能过期/丢失，导致连续日报流量全 0（假信号）。
        本地 .env 有 GA4 配置，ga4_real_data.json 是本地拉取的缓存（30 天 metrics + daily 日数据）。
        
        回退条件：本地缓存存在、fresh、age_days <= 3。
        返回结构与 _fetch_ga4() 一致（visitors, sessions, requests, bounce_rate 等）。
        """
        ga4_local_path = REPORTS_DIR / "real_data" / "ga4_real_data.json"
        if not ga4_local_path.exists():
            print(f"   ⚠️ GA4 本地回退: {ga4_local_path} 不存在")
            return None
        try:
            with open(ga4_local_path, encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            print(f"   ⚠️ GA4 本地回退: 读取失败 {e}")
            return None
        
        # 检查 freshness：只接受 fresh 且 age_days <= 3 的缓存
        freshness = d.get("freshness_info", {})
        if not freshness.get("fresh"):
            print(f"   ⚠️ GA4 本地回退: 缓存不 fresh（reason={freshness.get('reason')}）")
            return None
        age_days = freshness.get("age_days", 999)
        if age_days > 3:
            print(f"   ⚠️ GA4 本地回退: 缓存过期 age_days={age_days}")
            return None
        
        data_date = d.get("data_date", "")
        metrics = d.get("metrics", {})
        daily = d.get("daily", [])
        
        # 从 daily 数组取 data_date 对应数据（昨日）
        yesterday_data = None
        for day in daily:
            if day.get("date") == data_date:
                yesterday_data = day
                break
        
        _single_day_missing = False
        if yesterday_data:
            visitors = int(yesterday_data.get("activeUsers", 0) or 0)
            sessions = int(yesterday_data.get("sessions", 0) or 0)
            pageviews = int(yesterday_data.get("pageviews", 0) or 0)
        else:
            # daily 里没有 data_date：GA4 单日数据未回填（延迟）。
            # 2026-11-02 曾把 30 天聚合 metrics（activeUsers=172）误当"单日访客"，
            # 而 daily 单日实际为个位数（~2~20）。绝不用聚合冒充单日：
            # 标缺失并返回 0，由调用方/卡片明确标注，避免误导。
            print(f"   ⚠️ GA4 本地回退: daily 里没有 {data_date}（GA4 单日未回填），标单日缺失，不用聚合 metrics 冒充")
            _single_day_missing = True
            visitors = 0
            sessions = 0
            pageviews = 0
        
        # 映射到 _fetch_ga4() 返回结构
        bounce_rate = round(metrics.get("bounceRate", 0) * 100, 1)
        engagement_rate = round(metrics.get("engagementRate", 0) * 100, 1)
        avg_session_duration = metrics.get("averageSessionDuration", 0)
        
        # top_pages 映射
        top_pages = []
        for p in d.get("top_pages", [])[:10]:
            top_pages.append({
                "path": p.get("path", ""),
                "views": int(p.get("pageviews", 0) or 0)
            })
        # 按 path 去重
        top_pages = self._dedup_top_pages(top_pages)

        # top_channels 映射
        top_channels = []
        for c in d.get("traffic_sources", [])[:5]:
            top_channels.append({
                "channel": c.get("channel", ""),
                "users": int(c.get("activeUsers", 0) or 0),
                "sessions": int(c.get("sessions", 0) or 0),
                "engagement_rate": c.get("engagementRate", 0)
            })
        
        result = {
            "report_date": data_date,
            "visitors": visitors,
            "sessions": sessions,
            "requests": pageviews,
            "bounce_rate": bounce_rate,
            "avg_session_duration": avg_session_duration,
            "engagement_rate": engagement_rate,
            "top_pages": top_pages,
            "top_channels": top_channels,
            # 2026-12-21：与 _fetch_ga4 保持同口径。回退路径没有 bot 判定
            # （缺 country 维度），但「有效访客」能算：GA4 的 engagementRate
            # 定义就是 engagedSessions/sessions，乘回去即可，无需额外查询。
            "engaged_sessions": int(round((engagement_rate or 0) / 100 * (sessions or 0))),
            "engaged_visitors": int(round((engagement_rate or 0) / 100 * (sessions or 0))),
            "noise_ratio": round(1 - (engagement_rate or 0) / 100, 4),
            "crawler_referrers": [],
            "crawler_users": 0,
            "crawler_sessions": 0,
            "clean_visitors": visitors,
            "_age_days": age_days,  # 内部标记，供 data_status 使用
            "_single_day_missing": _single_day_missing,  # True=daily 缺目标单日（GA4 未回填），visitors 为 0 非真实
        }
        
        print(f"   ✅ GA4 本地回退: {visitors} 访客, {sessions} 会话, {pageviews} PV（data_date={data_date}）")
        return result

    @staticmethod
    def _dedup_top_pages(pages: list[dict]) -> list[dict]:
        """按 path 去重：同一 path 保留 views 最高的条目。
        解决 GA4 同一路径因 pageTitle 不同（如 v3.0/v4.0）产生多条重复条目的问题。"""
        seen: dict[str, dict] = {}
        for p in pages:
            path = p.get("path", "")
            views = p.get("views", 0)
            if path not in seen or views > seen[path].get("views", 0):
                seen[path] = p
        return list(seen.values())

    def _parse_ga4_rate(self, value: str) -> float:
        """解析 GA4 返回的比率值（如 0.6543 → 65.4%）"""
        try:
            return round(float(value) * 100, 1)
        except:
            return 0.0
    
    def _scan_content_quality(self, report_date: str = None) -> dict:
        """扫描本地内容质量
        report_date: 日报报告日期（昨日），用于统计"昨日新增"文章
        """
        result = {
            "total_posts": 0,
            "new_posts": 0,
            "pending_posts": 0,
            "placeholder_articles": 0,
            "empty_links": 0,
            "missing_alt": 0,
            # 新增：让扫描范围与草稿口径可见，避免「占位符 0 篇 ✅」与
            # 站点巡检的占位符告警并存却无人发现范围不一致
            "content_pages_scanned": 0,
            "root_pages_scanned": 0,
            "drafts_in_posts_dir": 0,
        }

        if not CONTENT_DIR.exists():
            print(f"   ⚠️ 内容目录不存在: {CONTENT_DIR}")
            return result

        # 默认统计昨日新增；优先取 frontmatter date，其次文件名日期前缀
        report_date = report_date or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

        # 扫描范围：content/posts/*.md（文章）+ content/ 根级 *.md（站点页）
        # 修复前只扫 content/posts/，导致 contact.md / search.md / pricing.md 等
        # 13 个根级页面完全不被日报检查，占位符问题在此盲区里从未被看到。
        files = []
        if POSTS_DIR.exists():
            files.extend(sorted(POSTS_DIR.glob("*.md")))
        root_pages = sorted(CONTENT_DIR.glob("*.md"))
        files.extend(root_pages)

        # 扫描草稿目录：content/_draft/ 和 content/drafts/ 下的所有 .md 文件
        # 这些文件的 front-matter 不一定有 draft:true，用目录级判定确保不漏检
        draft_dirs = [d for d in (CONTENT_DIR / "_draft", CONTENT_DIR / "drafts") if d.exists()]
        draft_files = [f for d in draft_dirs for f in sorted(d.glob("*.md"))]
        result["pending_posts"] += len(draft_files)

        posts = [f for f in files if f.parent == POSTS_DIR]
        result["total_posts"] = len(posts)
        result["root_pages_scanned"] = len(root_pages)
        result["content_pages_scanned"] = len(files)

        for post in files:
            try:
                content = post.read_text(encoding='utf-8', errors='replace')
                fm_text, body = _split_front_matter(content)

                if post.parent == POSTS_DIR:
                    # 统计 report_date 当天新增的文章（frontmatter date 优先，文件名前缀兜底）
                    post_date = None
                    if fm_text:
                        dm = re.search(r'^date:\s*["\']?([\d-]+)', fm_text, re.MULTILINE)
                        if dm:
                            post_date = dm.group(1)
                    if post_date == report_date or (not post_date and post.name.startswith(report_date)):
                        result["new_posts"] += 1

                # 检查是否草稿：读 front-matter 的 draft 字段。
                # 修复前只看文件名（'_draft' in name），从不读 draft 字段，
                # 导致 draft:true 的文章被当成已发布（漏检）。
                if _is_truthy_draft(fm_text):
                    result["pending_posts"] += 1
                    # 草稿应放在 content/_draft/；放在 content/posts/ 属仓库卫生问题，
                    # 单独计数，不混进「草稿待审」这一业务指标
                    if post.parent == POSTS_DIR:
                        result["drafts_in_posts_dir"] += 1

                # 检查占位符（只扫正文，剥离 HTML 标签避免 <input placeholder="..."> 误报）
                if _PLACEHOLDER_BODY_RE.search(_strip_html_tags(body)):
                    result["placeholder_articles"] += 1

                # 检查空链接
                if re.search(r'\[([^\]]+)\]\(\s*\)', content):
                    result["empty_links"] += 1

                # 检查图片 Alt 缺失（排除相对路径但无alt文本的情况）
                for img_match in re.finditer(r'!\[([^\]]*)\]\([^)]+\)', content):
                    alt_text = img_match.group(1).strip()
                    if not alt_text:
                        result["missing_alt"] += 1

            except Exception as e:
                print(f"   ⚠️ 扫描文件失败: {post.name}")

        return result
    
    def _fetch_travelpayouts(self) -> dict:
        """获取 Travelpayouts 数据（昨日汇总：点击、订单、佣金）

        AUDIT-RV-002: inits_count 字段自 2026-09-16 起 6+ 天系统性未上报
        （daily_2026-09-16..22 均为 0，同期 redirects_count 有点击）。
        不能把「字段=0」与「字段缺失」混为一谈：前者是无活动，后者是采集断链。
        通过 tp_inits_unreported 显式标注，日报据此显示 INITS_UNAVAILABLE
        而非「0」，避免读者把「未上报」当「0 展示」误判为转化率问题。
        """
        if not TRAVELPAYOUTS_API_TOKEN:
            print("   ⚠️ Travelpayouts API Token 未配置")
            return None
        
        try:
            url = "https://api.travelpayouts.com/statistics/v1/execute_query"
            headers = {
                "X-Access-Token": TRAVELPAYOUTS_API_TOKEN,
                "Content-Type": "application/json"
            }
            
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            
            # 使用聚合查询获取昨日汇总数据
            payload = {
                "fields": [
                    "redirects_count",
                    "inits_count",
                    "searches_count",
                    "paid_actions_count",
                    "paid_profit_usd_sum"
                ],
                "filters": [
                    {"field": "date", "op": "eq", "value": yesterday}
                ],
                "offset": 0,
                "limit": 1
            }
            
            print(f"   🔍 正在调用 Travelpayouts API ({yesterday})...")
            response = requests.post(url, headers=headers, json=payload, timeout=30)

            if response.status_code == 200:
                result = response.json()
                # Travelpayouts 可能返回 "results" 或 "data" 字段
                rows = result.get("results", []) or result.get("data", [])
                if not rows:
                    print(f"   ℹ️ Travelpayouts API 返回空数据（昨日无活动），原始响应: {str(result)[:300]}")
                
                clicks = 0
                bookings = 0
                revenue = 0.0
                inits_unreported = False

                if rows:
                    row = rows[0]
                    clicks = int(row.get("redirects_count", 0) or 0)
                    bookings = int(row.get("paid_actions_count", 0) or 0)
                    revenue = float(row.get("paid_profit_usd_sum", 0) or 0)
                    inits = int(row.get("inits_count", 0) or 0)
                    searches = int(row.get("searches_count", 0) or 0)
                    # AUDIT-RV-002: 点击 > 0 而 inits_count 字段缺失或为 0 → 系统性未上报。
                    # 与「无活动」区分：无活动时 clicks == 0，此时 inits_count=0 是合理真值。
                    if clicks > 0 and (inits == 0 or "inits_count" not in row):
                        inits_unreported = True
                        print(f"   ⚠️ Travelpayouts inits_count 未上报（clicks={clicks}, inits={inits}）—— "
                              f"该字段系统性不可得，日报将标 INITS_UNAVAILABLE")
                    print(f"   📊 Travelpayouts: 展示 {inits}, 搜索 {searches}, 点击 {clicks}, 订单 {bookings}, 佣金 ${revenue:.2f}")
                else:
                    print(f"   📊 Travelpayouts: 昨日暂无数据（正常）")
                    inits = 0
                    searches = 0
                
                return {
                    "tp_clicks": clicks,
                    "tp_bookings": bookings,
                    "tp_revenue": round(revenue, 2),
                    "tp_inits": inits,
                    "tp_searches": searches,
                    "tp_inits_unreported": inits_unreported,
                    "top_converting_article": "N/A",
                    "affiliate_revenue": round(revenue, 2)
                }
            else:
                print(f"   ⚠️ Travelpayouts API 响应 {response.status_code}: {response.text[:200]}")
                
        except Exception as e:
            print(f"   ⚠️ Travelpayouts API 获取失败: {e}")
        
        return None
    
    def _fetch_nordvpn(self) -> dict:
        """获取 NordVPN 联盟数据
        Impact.com 使用异步导出机制，无法在日报中实时获取数据。
        返回带可用性标记的数据，让日报显示"未接入"而非误导性的 0。
        """
        print("   ℹ️ NordVPN/Impact.com: 需手动查看 Impact.com 后台获取数据")
        return {"nord_available": False}
    
    def _fetch_mailerlite(self) -> dict:
        """获取 MailerLite 订阅数据（总订阅数 + 昨日新增）
        2026-09-23 AUDIT-OPS-005：token 已在模块顶层用 ml_utils.clean_token() 剥离 BOM。
        """
        if not MAILERLITE_API_TOKEN:
            print("   ⚠️ MailerLite API Token 未配置")
            return None

        try:
            headers = {
                "Authorization": f"Bearer {MAILERLITE_API_TOKEN}",
                "Content-Type": "application/json"
            }
            
            # 获取总订阅者数
            total_subscribers = 0
            try:
                # 遍历分页统计订阅者总数（新版 API 的 meta 无 total，需分页累计）
                page_cursor = None
                _seen = 0
                while True:
                    params = {"limit": 100}
                    if page_cursor:
                        params["cursor"] = page_cursor
                    resp = requests.get(
                        "https://connect.mailerlite.com/api/subscribers",
                        headers=headers,
                        params=params,
                        timeout=15
                    )
                    if resp.status_code != 200:
                        err = resp.text[:150]
                        print(f"   ⚠️ MailerLite API 响应 {resp.status_code}: {err}")
                        return {"ml_available": False,
                                "ml_error": f"MailerLite API 认证失败（HTTP {resp.status_code}），请检查 MAILERLITE_API_TOKEN"}
                    data = resp.json()
                    _seen += len(data.get("data", []))
                    page_cursor = (data.get("meta") or {}).get("next_cursor")
                    if not page_cursor:
                        break
                    if _seen >= 10000:  # 安全上限
                        break
                total_subscribers = _seen
            except Exception as e:
                print(f"   ⚠️ MailerLite 总订阅获取失败: {e}")
                return {"ml_available": False, "ml_error": f"MailerLite API 请求异常: {e}"}
            
            # 获取昨日新增订阅者
            # 2026-12-17 修复：原实现带 params={"sort": "created_at:desc"}，
            # 而 MailerLite v2 的 /subscribers 不接受 sort 参数，直接返回 HTTP 400。
            # 代码只在 status_code == 200 时统计，400 不抛异常，于是 new_subscribers
            # 恒为 0——93 份日报（2026-09-16 起）全部显示"昨日新增 0"，而同期总订阅
            # 从 3 涨到 18。2026-12-16 实际有 8 人订阅，被报成 0。
            # filter[created_at] 同样不被支持（Allowed: group, automation, status,
            # subscribed_from, subscribed_to），所以改用拉全量后本地按日期筛选。
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            new_subscribers = 0
            try:
                cursor = None
                scanned = 0
                while True:
                    params = {"limit": 100}
                    if cursor:
                        params["cursor"] = cursor
                    resp = requests.get(
                        "https://connect.mailerlite.com/api/subscribers",
                        headers=headers,
                        params=params,
                        timeout=15,
                    )
                    if resp.status_code != 200:
                        # 不再静默吞掉：API 失败必须让调用方看见，否则又变回假 0
                        print(f"   ⚠️ MailerLite 昨日新增查询 HTTP {resp.status_code}: "
                              f"{resp.text[:150]}")
                        raise RuntimeError(f"MailerLite subscribers HTTP {resp.status_code}")
                    payload = resp.json()
                    for sub in payload.get("data", []):
                        if (sub.get("created_at") or "")[:10] == yesterday:
                            new_subscribers += 1
                    scanned += len(payload.get("data", []))
                    cursor = (payload.get("meta") or {}).get("next_cursor")
                    if not cursor or scanned >= 10000:
                        break
            except Exception as e:
                print(f"   ⚠️ MailerLite 昨日新增获取失败: {e}")
                # 明确标记不可用，避免把"查询失败"渲染成"新增 0"
                return {"ml_available": False,
                        "ml_error": f"昨日新增查询失败: {e}"}
            
            return {
                "ml_available": True,
                "ml_total_subscribers": total_subscribers,
                "ml_new_subscribers": new_subscribers
            }
            
        except Exception as e:
            print(f"   ⚠️ MailerLite API 获取失败: {e}")
        
        return None
    
    def _fetch_github_actions(self) -> dict:
        """获取 GitHub Actions 工作流运行状态（博客生成 + 日报推送 + 社媒分发）"""
        if not GITHUB_TOKEN:
            print("   ⚠️ GitHub Token 未配置")
            return None
        
        try:
            headers = {
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Accept": "application/vnd.github.v3+json"
            }
            
            base_url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/runs"
            today_day = datetime.now().strftime("%Y-%m-%d")
            # 当前正在运行的 run（GitHub Actions 自动注入），排除自身避免把
            # 「本实例还没跑完」误判成「未运行」——日报推送工作流的自指矛盾。
            current_run_id = str(os.environ.get("GITHUB_RUN_ID", ""))
            # GITHUB_WORKFLOW_REF 形如 owner/repo/.github/workflows/x.yml@main，
            # 用于识别「本次正在跑的就是哪个 workflow」，从而修正自指谎报：
            # 这份日报本身就是日报推送工作流的产物，不能报告说它没跑。
            _wf_ref = os.environ.get("GITHUB_WORKFLOW_REF", "") or ""
            current_workflow_path = (
                ".github/" + _wf_ref.split(".github/", 1)[1].split("@", 1)[0]
                if ".github/workflows/" in _wf_ref else None
            )
            
            # 按工作流文件路径精确匹配，避免 "Social Engine Daily" 等名称干扰日报状态
            REPORT_WORKFLOW_PATHS = {".github/workflows/feishu-daily-report.yml"}
            BLOG_WORKFLOW_PATHS = {".github/workflows/weekly-blog-update.yml"}
            SOCIAL_WORKFLOW_PATHS = {
                ".github/workflows/social-engine-daily.yml",
                ".github/workflows/social_distributor.yml",
            }

            # 各工作流的最小「完成窗口」（天）= 触发周期 + 1 天缓冲。
            # 原实现用 report_day（仅昨日）过滤，weekly-blog-update.yml 的 cron 是
            # '0 0 * * 1'（每周一 00:00 UTC）——除周一外每天都查不到完成记录，日报
            # 每周 6 天把一个健康的周更渲染成「状态未知（近 2 天无完成记录）」。
            # 那不是失败信号，是阈值套错：周更本来就不该在周二被期待。
            WORKFLOW_WINDOW_DAYS = {
                "blog": 8,   # 周更 + 1 天缓冲
                "report": 2,  # 日更
                "social": 2,  # 日更
            }
            # 关键修复：API 查询窗口必须 ≥ 最宽的 workflow 窗口。原实现查询
            # [昨日, 今日] 2 天窗口，却声明博客窗口 8 天——8 天前失败过的
            # weekly-blog-update 根本进不了 runs 列表，paths_total=0 →
            # 「⚪ 状态未知（8 天内该 workflow 无任何完成记录）」，把静默失败
            # 伪装成「没跑」。这才是「两个状态未知是假告警」的真正根因。
            widest_window_days = max(WORKFLOW_WINDOW_DAYS.values())
            query_since = (datetime.now() - timedelta(days=widest_window_days)).strftime("%Y-%m-%d")
            
            result = {}
            runs = []  # 预定义避免作用域问题
            api_ok, api_error = False, "未发起请求"
            try:
                # 必须服务端过滤 + 翻页。历史 bug：只取 per_page=100 的最新 run，
                # 而本仓库每天 128+ 次提交、每次提交触发 Error Alert + Post-deploy，
                # 最新 100 条覆盖不到 24 小时前。本工作流 00:30 UTC 触发，
                # report_day=昨日的 run 落在窗口外 → _completed_runs 恒为空 →
                # gh_report_success 恒 None → 日报把自己渲染成「未运行」。
                # daily_2026-09-18.json 已复现该假声明，而同日 chinabound-bot 的
                # OKR 快照提交（if: send_report.outcome == 'success'）证明发送实际成功。
                page_size = 100  # GitHub API max per_page=100; 200 会被静默截断
                # 窗口放宽到 widest_window_days 后需相应提高翻页上限：本仓库每天
                # 128+ 次提交 × (Error Alert + Post-deploy + Site Health + Snapshot + Ops Dashboard)
                # ≈ 500~800 run/日，8 天窗口 ≈ 4000~6400 条。原 20 页=2000 条不够用
                # （实测 weekly-blog-update 在 10-19 跑完但 paths_total=0，因分页只覆盖
                # 最近 2000 条，周一的 run 落在位置 2001+ 被截断）。
                # 现 80 页=8000 条留足余量，~80 秒 API 调用可接受。
                for page in range(1, 81):  # 最多 80 页 = 8000 条，覆盖最宽 workflow 窗口
                    resp = requests.get(
                        base_url,
                        headers=headers,
                        params={
                            "per_page": page_size,
                            "page": page,
                            "status": "completed",
                            "created": f"{query_since}..{today_day}",
                        },
                        timeout=15,
                    )
                    if resp.status_code != 200:
                        api_error = f"HTTP {resp.status_code} (page {page})"
                        print(f"   ⚠️ GitHub API 响应 {resp.status_code}: {resp.text[:200]}")
                        break
                    batch = resp.json().get("workflow_runs", [])
                    runs.extend(batch)
                    api_ok = True
                    if len(batch) < page_size:
                        break  # 已到最后一页
            except Exception as e:
                api_error = str(e)[:120]
                print(f"   ⚠️ GitHub API 查询失败: {e}")
            # 「未运行」原来把 API 失败、仓库无记录、当日无完成 run 三种情况混为一谈，
            # 现在把 API 结果暴露出来让渲染端区分（见 _ci_state_str）
            result["gh_api_ok"] = api_ok
            result["gh_api_error"] = None if api_ok else api_error
            result["gh_runs_total"] = len(runs)
            result["gh_query_window_days"] = widest_window_days

            # P1 FIX 2026-10-24: 通用 API 查询有分页上限（最多 1000 条），
            # 周更 blog 的 run 在 10 天窗口内可能被 1000+ 条其他 workflow run 挤到第 11 页之后。
            # 修复：对每个关键 workflow 单独用 /actions/workflows/{id}/runs 查询，
            # 该接口不受通用分页限制，确保周更 run 一定被找到。
            _wf_id_cache = {}
            def _get_wf_id(workflow_path):
                # 2.2 修复：workflows 列表默认只返回第一页（30 条），本仓库有 50+ 个
                # workflow——周更的 weekly-blog-update.yml 若不在前 30 个，wf_id 取不到，
                # 回退查询就静默跳过（print 都没打），通用查询 1000 条截断后周更 run
                # 彻底丢失 → 11-28 日报把 11-23 成功的周更误报成「⚪ 未运行」。
                # 修法：翻页取全量 workflows（per_page=100，至多 3 页=300 个），
                # 取不到 path 时打日志而非静默。
                if not _wf_id_cache.get("__all_loaded__"):
                    wf_url = f"{base_url.replace('/runs', '')}/workflows"
                    for wf_page in range(1, 4):
                        try:
                            wf_resp = requests.get(
                                wf_url, headers=headers, timeout=10,
                                params={"per_page": 100, "page": wf_page},
                            )
                        except Exception as e:
                            print(f"   ⚠️ workflows 列表查询失败（page {wf_page}）: {str(e)[:100]}")
                            break
                        if wf_resp.status_code != 200:
                            print(f"   ⚠️ workflows 列表 HTTP {wf_resp.status_code}（page {wf_page}）")
                            break
                        batch = wf_resp.json().get("workflows", [])
                        for wf in batch:
                            _wf_id_cache[wf["path"]] = wf["id"]
                        if len(batch) < 100:
                            break  # 已到最后一页
                    _wf_id_cache["__all_loaded__"] = True
                if workflow_path not in _wf_id_cache:
                    print(f"   ⚠️ workflows 列表中找不到 {workflow_path}（共缓存 {len([k for k in _wf_id_cache if k != '__all_loaded__'])} 个），回退查询跳过")
                return _wf_id_cache.get(workflow_path)

            def _fallback_query(workflow_path, since_day, today_day_str):
                """per-workflow 回退查询：不受通用 API 1000 条分页限制"""
                wf_id = _get_wf_id(workflow_path)
                if not wf_id:
                    return []
                wf_run_url = f"{base_url.replace('/actions/runs', '')}/actions/workflows/{wf_id}/runs"
                fallback_runs = []
                try:
                    for page in range(1, 21):
                        resp = requests.get(
                            wf_run_url,
                            headers=headers,
                            params={
                                "per_page": 100,
                                "page": page,
                                "status": "completed",
                                "created": f"{since_day}..{today_day_str}",
                            },
                            timeout=15,
                        )
                        if resp.status_code != 200:
                            break
                        batch = resp.json().get("workflow_runs", [])
                        fallback_runs.extend(batch)
                        if len(batch) < 100:
                            break
                except Exception:
                    pass
                return fallback_runs

            # 补充 per-workflow 查询（避免分页截断导致周更 run 丢失）
            _today_str = datetime.now().strftime("%Y-%m-%d")
            _all_workflow_paths = BLOG_WORKFLOW_PATHS | REPORT_WORKFLOW_PATHS | SOCIAL_WORKFLOW_PATHS
            _fallback_added = 0
            for wf_path in _all_workflow_paths:
                wf_id = _get_wf_id(wf_path)
                if not wf_id:
                    continue
                since_day = (datetime.now() - timedelta(days=widest_window_days)).strftime("%Y-%m-%d")
                fallback = _fallback_query(wf_path, since_day, _today_str)
                existing_ids = {str(r["id"]) for r in runs}
                new_runs = [r for r in fallback if str(r.get("id")) not in existing_ids]
                if new_runs:
                    runs.extend(new_runs)
                    _fallback_added += len(new_runs)
            if _fallback_added > 0:
                print(f"   🔧 Per-workflow 回退查询补充了 {_fallback_added} 条 run")

            def _completed_runs(paths, since_day):
                """since_day 起、已完成、排除当前 run、按创建时间倒序。

                原先用 startswith(report_day) 只认昨日当天，周更工作流必然落空。
                改为 >= since_day 的比较，窗口由调用方按工作流周期传入。
                """
                return sorted(
                    [r for r in runs
                     if r.get("path") in paths
                     and r.get("status") == "completed"
                     and str(r.get("id")) != current_run_id
                     and (r.get("created_at") or "")[:10] >= since_day],
                    key=lambda r: r.get("created_at") or "",
                    reverse=True,
                )

            def _path_runs(paths):
                """该 workflow 路径在查询窗口内的全部已完成 run。"""
                return [r for r in runs if r.get("path") in paths]

            def _summarize(kind, paths, window_days):
                """三态汇总：success / failure / no_runs，附失败次数与最近失败时间。

                原先只存 conclusion == "success" 的布尔值；真正谎报的是 API 查询
                窗口窄于声明窗口，导致 failure 根本没进 runs 列表 → paths_total=0
                → 「⚪ 状态未知」，把静默失败伪装成「没跑」。这里把结论、时间、
                失败次数一并落盘，渲染端才能把 failure 显式告警而非降级为未知。
                """
                since = (datetime.now() - timedelta(days=window_days)).strftime("%Y-%m-%d")
                result[f"gh_{kind}_window_days"] = window_days
                result[f"gh_{kind}_paths_total"] = len(_path_runs(paths))
                w_runs = _completed_runs(paths, since)
                result[f"gh_{kind}_window_runs"] = len(w_runs)
                fails = [r for r in w_runs if r.get("conclusion") != "success"]
                result[f"gh_{kind}_failure_count"] = len(fails)
                result[f"gh_{kind}_latest_failure_time"] = (
                    fails[0].get("created_at") if fails else None)
                if w_runs:
                    latest = w_runs[0]
                    conclusion = latest.get("conclusion")
                    result[f"gh_{kind}_success"] = conclusion == "success"
                    result[f"gh_{kind}_state"] = "success" if conclusion == "success" else "failure"
                    result[f"gh_{kind}_conclusion"] = conclusion
                    result[f"gh_{kind}_run_time"] = latest.get("created_at", "")
                    result[f"gh_{kind}_display_title"] = latest.get("display_title", "N/A")
                    # 假绿灯修复（2026-11-16）：blog workflow 跑完 exit 0 不等于"生成成功"。
                    # weekly-blog-update 在 content_quality_failed / unexpected_error（网络）时
                    # 仍可能 workflow 结论=success（生成器 catch 后 exit 0）。
                    # 交叉校验 generation_events.outcome：只有 outcome=success 才 ✅，
                    # 否则降为 🔴 并暴露真实生成结果（杜绝「workflow 成功但 0 篇产出」假绿）。
                    if kind == "blog":
                        try:
                            import json as _json, os as _os
                            from pathlib import Path as _Path
                            _gen = _Path("reports/content_generation/generation_events.jsonl")
                            _gen_outcome, _gen_reason = None, None
                            if _gen.exists():
                                for _l in _gen.read_text(encoding="utf-8").splitlines()[:0] or []:
                                    pass
                                for _l in reversed([x for x in _gen.read_text(encoding="utf-8").splitlines() if x.strip()][:5]):
                                    _e = _json.loads(_l)
                                    _gen_outcome = _e.get("outcome")
                                    _gen_reason = _e.get("reason") or _e.get("error_message") or ""
                                    break
                            if _gen_outcome and _gen_outcome != "success":
                                result[f"gh_{kind}_success"] = False
                                result[f"gh_{kind}_state"] = "failure"
                                result[f"gh_{kind}_conclusion"] = f"failure({_gen_outcome})"
                                result[f"gh_{kind}_gen_outcome"] = _gen_outcome
                                result[f"gh_{kind}_gen_reason"] = str(_gen_reason)[:120]
                        except Exception:
                            pass  # 交叉校验失败不影响主状态（保持 workflow 结论）
                else:
                    result[f"gh_{kind}_success"] = None
                    result[f"gh_{kind}_state"] = "no_runs"
                    result[f"gh_{kind}_conclusion"] = None
                    result[f"gh_{kind}_run_time"] = None
                # 自指修正：本实例正在跑该 workflow 时，不能把自己渲染成「未运行」——
                # 这份日报本身就是它的产物。窗口内此前的失败计数仍保留，不掩盖故障。
                if current_run_id and current_workflow_path in paths:
                    result[f"gh_{kind}_running"] = True
                    result[f"gh_{kind}_success"] = True
                    result[f"gh_{kind}_state"] = "success"
                    if not result.get(f"gh_{kind}_run_time"):
                        result[f"gh_{kind}_run_time"] = datetime.now(timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ")

            for kind, paths, window in (
                ("blog", BLOG_WORKFLOW_PATHS, WORKFLOW_WINDOW_DAYS["blog"]),
                ("report", REPORT_WORKFLOW_PATHS, WORKFLOW_WINDOW_DAYS["report"]),
                ("social", SOCIAL_WORKFLOW_PATHS, WORKFLOW_WINDOW_DAYS["social"]),
            ):
                try:
                    _summarize(kind, paths, window)
                    if kind == "report":
                        print(f"   📋 日报工作流: {result.get('gh_report_state')} -> "
                              f"{result.get('gh_report_conclusion', 'N/A')}")
                    if result.get(f"gh_{kind}_success") is False:
                        _label = {"blog": "博客生成", "report": "日报推送",
                                  "social": "社媒分发"}.get(kind, kind)
                        print(f"   🔴 {_label}工作流在跑但失败：{window} 天内 "
                              f"{result.get(f'gh_{kind}_failure_count') or 1} 次失败，最近 "
                              f"{result.get(f'gh_{kind}_latest_failure_time', 'N/A')}")
                except Exception as e:
                    print(f"   ⚠️ GitHub {kind} 工作流查询失败: {e}")
                    result[f"gh_{kind}_success"] = None
                    result[f"gh_{kind}_state"] = None
            
            return result if result else None
            
        except Exception as e:
            print(f"   ⚠️ GitHub Actions API 获取失败: {e}")
        
        return None
    
    def _generate_todos(self, data: dict) -> list:
        """生成高优先级待办列表"""
        todos = []
        
        if data.get("placeholder_articles", 0) > 0:
            todos.append(f"修复 {data['placeholder_articles']} 篇占位符残留文章")
        
        if data.get("empty_links", 0) > 0:
            todos.append(f"处理 {data['empty_links']} 处空链接残留")
        
        if data.get("missing_alt", 0) > 0:
            todos.append(f"补充 {data['missing_alt']} 处图片 Alt 文本")
        
        if data.get("gsc_errors", 0) > 0:
            todos.append(f"修复 GSC 索引错误 {data['gsc_errors']} 个")
        
        if data.get("pending_posts", 0) > 0:
            todos.append(f"审核并发布 {data['pending_posts']} 篇草稿文章")
        
        return todos
    
    def run(self) -> bool:
        """执行日报推送"""
        print("=" * 60)
        print("🌍 ChinaBound Travel 飞书每日日报")
        print("=" * 60)
        
        # 收集数据
        data = self.collect_data()

        # 保存 OKR 快照（计划=今日待办，供日报复盘）
        daily_plan = [{"task": t, "priority": "high", "period": "今日"} for t in data.get("high_priority_todos", [])]
        okr_utils.save_snapshot("daily", okr_utils.period_key("daily"), daily_plan, data)
        
        # 构建卡片
        print("📝 构建飞书卡片...")
        card = self.build_daily_card(data)
        
        # 发送消息
        print("📤 发送飞书消息...")
        success = self.send_card_message(card)
        
        # 保存日报记录
        self._save_report(data)
        
        print("=" * 60)
        print(f"{'✅ 日报推送完成' if success else '❌ 日报推送失败'}")
        print("=" * 60)
        
        return success
    
    def _save_report(self, data: dict):
        """保存日报记录"""
        reports_dir = BLOG_ROOT / "reports" / "feishu_daily"
        reports_dir.mkdir(parents=True, exist_ok=True)
        
        # 文件名必须与 feishu-daily-report.yml 的 check-duplicate 步骤对齐（daily_${TODAY}.json），
        # 否则去重闸门永远读不到文件，重复触发会重复推送飞书。
        # 用 UTC 与 workflow 的 TODAY=$(date -u +%Y-%m-%d) 保持同一口径。
        utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        report_path = reports_dir / f"daily_{utc_today}.json"
        
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        
        print(f"📁 日报已保存: {report_path}")


def main():
    """主函数"""
    parser = argparse.ArgumentParser(description="ChinaBound Travel 飞书每日日报推送")
    parser.add_argument("--dry-run", action="store_true",
                        help="仅采集数据并打印日报卡片与待办，不发送飞书")
    args = parser.parse_args()

    reporter = FeishuDailyReporter()

    if args.dry_run:
        print("=" * 60)
        print("🧪 DRY RUN - 仅预览日报内容，不发送飞书")
        print("=" * 60)
        data = reporter.collect_data()
        card = reporter.build_daily_card(data)
        print(json.dumps(card, ensure_ascii=False, indent=2))
        print("\n📌 高优先级待办：")
        todos = data.get("high_priority_todos", [])
        if todos:
            for i, t in enumerate(todos, 1):
                print(f"  {i}. {t}")
        else:
            print("  ✅ 所有正常，无待处理问题")
        return 0

    success = reporter.run()
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
